"""DELAY FEED (NaijaRadar) - guardrails and parsing.

The client must fail LOUDLY until wired, so nobody mistakes silence for
"no delays" and nobody plugs inventory creds into it; once wired it reads
the NaijaRadar /v1/flights search + /v1/flights/:id detail.
"""
import httpx
import pytest

from FareBeep.flight_status import (
    FlightStatusClient, FlightStatusError, FlightStatusNotConfigured,
)

BASE = "https://api.naijaradar.ng"


def _client(handler):
    transport = httpx.MockTransport(handler)
    return FlightStatusClient(base_url=BASE, api_key="nr_live_test",
                              http_client=httpx.Client(transport=transport))


def _search_payload():
    return {
        "success": True,
        "message": "Domestic flights fetched for 2026-12-16",
        "data": [{
            "id": "api-P47120_LOS_ABV_2026-12-16",
            "flight": {"iata": "P47120", "number": "47120"},
            "airline": {"name": "Air Peace"},
            "route": {
                "origin": {"airport_code": "LOS", "city": "Lagos",
                           "terminal": "1D",
                           "departure_time": "2026-12-16T08:00:00.000Z"},
                "destination": {"airport_code": "ABV", "city": "Abuja",
                                "arrival_time": "2026-12-16T09:10:00.000Z"},
            },
        }],
        "meta": {"page": 1, "limit": 50, "total": 1, "creditsCharged": 2},
    }


def _detail_payload():
    return {
        "success": True,
        "message": "Flight fetched successfully",
        "data": {
            "id": "api-P47120_LOS_ABV_2026-12-16",
            "flight": {"iata": "P47120"},
            "airline": {"name": "Air Peace"},
            "status": {"condition": "delayed", "delay_minutes": 45},
            "departure": {"terminal": "1D", "gate": "B12", "delay": 45,
                          "scheduled": "2026-12-16T07:00:00Z",
                          "estimated": "2026-12-16T07:45:00Z",
                          "actual": None},
            "arrival": {"terminal": "B", "gate": None, "delay": 40,
                        "scheduled": "2026-12-16T08:15:00Z",
                        "estimated": "2026-12-16T08:55:00Z"},
        },
        "meta": {"creditsCharged": 2},
    }


def test_unconfigured_client_is_not_configured(monkeypatch):
    monkeypatch.delenv("DELAY_API_URL", raising=False)
    monkeypatch.delenv("DELAY_API_KEY", raising=False)
    assert FlightStatusClient().configured is False


def test_unconfigured_status_raises_loudly(monkeypatch):
    monkeypatch.delenv("DELAY_API_URL", raising=False)
    monkeypatch.delenv("DELAY_API_KEY", raising=False)
    with pytest.raises(FlightStatusNotConfigured):
        FlightStatusClient().get_status("P47123", "2026-09-10")


def test_get_status_reads_search_then_detail():
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params),
                     request.headers.get("X-API-Key")))
        if request.url.path == "/v1/flights":
            return httpx.Response(200, json=_search_payload())
        if request.url.path == "/v1/flights/api-P47120_LOS_ABV_2026-12-16":
            return httpx.Response(200, json=_detail_payload())
        return httpx.Response(404, json={"success": False})

    result = _client(handler).get_status("p4 7120", "2026-12-16")

    assert seen[0][0] == "/v1/flights"
    assert seen[0][1]["flight"] == "P47120"
    assert seen[0][1]["date"] == "2026-12-16"
    assert seen[0][2] == "nr_live_test"
    assert result["flight_no"] == "P47120"
    assert result["status"] == "delayed"
    assert result["delay_minutes"] == 45
    assert result["scheduled_departure"] == "2026-12-16T07:00:00Z"
    assert result["estimated_departure"] == "2026-12-16T07:45:00Z"
    # detail has actual: None - an estimate must not pose as a departure
    assert result["actual_departure"] is None
    assert result["dep_gate"] == "B12"
    assert result["dep_terminal"] == "1D"
    assert result["arr_gate"] is None          # null stays unknown
    assert result["arrival_delay_minutes"] == 40
    assert result["airline"] == "Air Peace"
    assert result["source"] == "naijaradar"


def test_no_matching_row_returns_none():
    def handler(request):
        return httpx.Response(200, json={"success": True, "data": []})

    assert _client(handler).get_status("P47120", "2026-12-16") is None


def test_other_flight_number_in_rows_is_ignored():
    payload = _search_payload()
    payload["data"][0]["flight"]["iata"] = "UN504"

    def handler(request):
        return httpx.Response(200, json=payload)

    assert _client(handler).get_status("P47120", "2026-12-16") is None


def test_row_without_flight_code_is_ignored():
    payload = _search_payload()
    del payload["data"][0]["flight"]

    def handler(request):
        return httpx.Response(200, json=payload)

    # never fall back to an unidentified row - that could be another flight
    assert _client(handler).get_status("P47120", "2026-12-16") is None


def test_utc_previous_day_matches_lagos_date():
    # 00:30 WAT on the 17th comes back as 23:30Z on the 16th
    payload = _search_payload()
    payload["data"][0]["route"]["origin"]["departure_time"] = \
        "2026-12-16T23:30:00.000Z"

    def handler(request):
        if request.url.path == "/v1/flights":
            return httpx.Response(200, json=payload)
        return httpx.Response(200, json=_detail_payload())

    assert _client(handler).get_status("P47120", "2026-12-17") is not None


def test_detail_failure_falls_back_to_search_row():
    def handler(request):
        if request.url.path == "/v1/flights":
            return httpx.Response(200, json=_search_payload())
        return httpx.Response(502, text="bad gateway")

    result = _client(handler).get_status("P47120", "2026-12-16")
    assert result["flight_no"] == "P47120"
    assert result["status"] is None
    assert result["scheduled_departure"] == "2026-12-16T08:00:00.000Z"


def test_search_failure_raises():
    def handler(request):
        return httpx.Response(500, text="boom")

    with pytest.raises(FlightStatusError):
        _client(handler).get_status("P47120", "2026-12-16")


def test_flight_status_returns_condition_string():
    def handler(request):
        if request.url.path == "/v1/flights":
            return httpx.Response(200, json=_search_payload())
        return httpx.Response(200, json=_detail_payload())

    assert _client(handler).flight_status("P47120", "2026-12-16") == "delayed"


def test_flight_detail_matches_aviationstack_shape():
    def handler(request):
        if request.url.path == "/v1/flights":
            return httpx.Response(200, json=_search_payload())
        return httpx.Response(200, json=_detail_payload())

    detail = _client(handler).flight_detail("P47120", "2026-12-16")
    assert detail["flight_iata"] == "P47120"
    assert detail["status"] == "delayed"
    assert detail["dep_delay_min"] == 45
    assert detail["dep_scheduled"] == "2026-12-16T07:00:00Z"
    assert detail["arr_terminal"] == "B"
