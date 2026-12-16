"""DELAY FEED - flight status / delays via NaijaRadar.

This is NOT the inventory API. Inventory lives ONLY in FareBeep/travels247.py
(TRAVELS247_EMAIL + TRAVELS247_PASSWORD). The delay feed is a SEPARATE service
with its own key (DELAY_API_KEY, sent as X-API-Key). Nothing here may import
travels247, and nothing in travels247 may answer delay questions.

NaijaRadar developer API (naijaradar.ng/docs):
  GET {base}/v1/flights?flight=P47120&date=YYYY-MM-DD&type=Domestic&limit=50
      -> data[]: id, flight.iata, airline.name, route.origin.departure_time,
         route.destination.arrival_time
  GET {base}/v1/flights/{id}
      -> data: status.condition, status.delay_minutes, departure/arrival
         scheduled|estimated|actual|terminal|gate when published
  A call that returns flight data costs 2 credits off the NaijaRadar plan;
  empty results and 404s are free. Call only inside the 3-hour watch window.
  The /v1 field names for delay, gate, terminal and times are not fully
  documented, so the parsers read the documented names first and fall back
  to the names NaijaRadar's own payloads use.

status.py uses this client when DELAY_API_KEY is set and falls back to
Aviationstack otherwise.

Interface (stable - build against this):
    FlightStatusClient().get_status(flight_no, flight_date)
        -> {flight_no, scheduled_departure, actual_departure,
            status, delay_minutes, source} | None
"""
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx

logger = logging.getLogger("farebeep.flight_status")

DEFAULT_BASE_URL = "https://api.naijaradar.ng"
SOURCE_NAME = "naijaradar"

# Lagos (WAT) has no DST, so a fixed +01:00 offset is exact for local dates.
LAGOS_TZ = timezone(timedelta(hours=1))

# Values NaijaRadar uses for "not published" - treat them as unknown.
_EMPTY_MARKERS = {"n/a", "na", "null", "none", "-"}


class FlightStatusError(Exception):
    """The delay feed call failed."""


class FlightStatusNotConfigured(FlightStatusError):
    """Raised LOUDLY (never silent) until the delay feed is wired."""


def _dig(obj, *keys):
    """Nested dict lookup that never raises on a missing or non-dict level."""
    cur = obj
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _clean_str(value):
    """A trimmed non-empty string, or None for blanks and 'N/A' markers."""
    if isinstance(value, str):
        text = value.strip()
        if text and text.lower() not in _EMPTY_MARKERS:
            return text
    return None


def _minutes(value):
    """Whole minutes from a number (bools and strings are not minutes)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _normalize_flight_no(value) -> str:
    """'p4 7123' / 'P4 7123' -> 'P47123'."""
    return re.sub(r"\s+", "", str(value or "")).upper()


def _lagos_date(iso_text):
    """'2026-12-16T23:30:00Z' -> '2026-12-17' in Lagos (WAT) time.

    Departure times come back in UTC; a flight at 00:30 WAT shows as 23:30Z
    the day before, so compare on the Lagos calendar date, not the UTC one.
    Returns None when the value is missing or unparseable.
    """
    if not iso_text:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LAGOS_TZ).date().isoformat()


class FlightStatusClient:
    """NaijaRadar delay-feed client. Fails loud until DELAY_API_KEY is set."""

    def __init__(self, base_url: str = None, api_key: str = None,
                 http_client: httpx.Client = None):
        self.base_url = (base_url or os.getenv("DELAY_API_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key or os.getenv("DELAY_API_KEY")
        # None = open a short-lived client per call (and close it), so a
        # StatusService built per request never leaks an open connection pool.
        self._http = http_client

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _require_config(self):
        if not self.configured:
            raise FlightStatusNotConfigured(
                "Delay feed not wired: set DELAY_API_KEY (NaijaRadar API "
                "key, sent as X-API-Key) - DELAY_API_URL already defaults to "
                f"{DEFAULT_BASE_URL}. This is NOT the 247travels inventory "
                "login, do not reuse TRAVELS247_* here.")

    def _get(self, path: str, params: dict = None) -> dict:
        """One authenticated GET. Raises FlightStatusError on any failure."""
        url = f"{self.base_url}{path}"
        headers = {"X-API-Key": self.api_key or ""}
        try:
            if self._http is not None:
                resp = self._http.get(url, params=params or None,
                                      headers=headers)
            else:
                with httpx.Client(timeout=12.0) as http:
                    resp = http.get(url, params=params or None,
                                    headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as e:
            raise FlightStatusError(
                f"NaijaRadar call failed for {path}: {e}") from e
        return payload if isinstance(payload, dict) else {}

    def _find_row(self, flight_no: str, flight_date: str):
        """The search row for this flight number on this date, or None."""
        payload = self._get("/v1/flights", {
            "flight": flight_no,
            "date": flight_date,
            "type": "Domestic",
            "limit": 50,
        })
        rows = [r for r in (payload.get("data") or []) if isinstance(r, dict)]

        def row_code(row):
            return _normalize_flight_no(_dig(row, "flight", "iata"))

        # Only a row whose flight code matches is this flight. A row with no
        # code is never assumed to be ours - that would show a passenger
        # another flight's delay.
        same = [r for r in rows if row_code(r) == flight_no]
        if not same:
            return None
        # Prefer the row departing on the requested Lagos calendar date.
        for row in same:
            dep_time = _dig(row, "route", "origin", "departure_time")
            if _lagos_date(dep_time) == flight_date:
                return row
        return same[0]

    def _detail(self, flight_id) -> dict:
        """Detail payload for a flight id. A failed detail is logged, not fatal."""
        if not flight_id:
            return {}
        try:
            payload = self._get(f"/v1/flights/{flight_id}")
        except FlightStatusError as e:
            logger.warning("NaijaRadar detail failed for %s: %s",
                           flight_id, e)
            return {}
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def get_status(self, flight_no: str, flight_date: str) -> dict | None:
        """Live status for one flight on one date, or None on no match.

        Returns the contract keys plus detail fields when published:
        flight_no, airline, status, scheduled_departure, estimated_departure,
        actual_departure, scheduled_arrival, estimated_arrival, delay_minutes,
        arrival_delay_minutes, dep_terminal, dep_gate, arr_terminal, arr_gate,
        source. Raises FlightStatusNotConfigured until configured, and
        FlightStatusError when the call itself fails.
        """
        self._require_config()
        code = _normalize_flight_no(flight_no)
        if not code or not flight_date:
            return None
        row = self._find_row(code, flight_date)
        if row is None:
            return None
        return self._shape(code, row, self._detail(row.get("id")))

    # -- status.py / agent-compatible surface --------------------------------
    def flight_status(self, flight_iata: str, flight_date: str) -> str | None:
        """Raw status string ('delayed', 'scheduled', 'active', ...); None
        on no match or a failed call, as AviationstackClient does. A missing
        config still raises FlightStatusNotConfigured."""
        try:
            result = self.get_status(flight_iata, flight_date)
        except FlightStatusNotConfigured:
            raise
        except FlightStatusError as e:
            logger.warning("%s", e)
            return None
        return result.get("status") if result else None

    def flight_detail(self, flight_iata: str, flight_date: str) -> dict | None:
        """Full status in the same key shape as AviationstackClient.flight_detail."""
        try:
            result = self.get_status(flight_iata, flight_date)
        except FlightStatusNotConfigured:
            raise
        except FlightStatusError as e:
            logger.warning("%s", e)
            return None
        if not result:
            return None
        return {
            "flight_iata": result["flight_no"],
            "airline": result.get("airline"),
            "status": result.get("status"),
            "dep_scheduled": result.get("scheduled_departure"),
            "dep_estimated": result.get("estimated_departure"),
            "dep_delay_min": result.get("delay_minutes"),
            "dep_terminal": result.get("dep_terminal"),
            "dep_gate": result.get("dep_gate"),
            "arr_scheduled": result.get("scheduled_arrival"),
            "arr_estimated": result.get("estimated_arrival"),
            "arr_delay_min": result.get("arrival_delay_minutes"),
            "arr_terminal": result.get("arr_terminal"),
            "arr_gate": result.get("arr_gate"),
        }

    @staticmethod
    def _shape(flight_no: str, row: dict, detail: dict) -> dict:
        """Flatten the search row + detail payload into one status dict."""
        status_block = detail.get("status")
        if not isinstance(status_block, dict):
            status_block = {}

        condition = (_clean_str(status_block.get("condition"))
                     or _clean_str(detail.get("status"))
                     or _clean_str(_dig(detail, "flight", "flight_status"))
                     or _clean_str(_dig(row, "status", "condition"))
                     or _clean_str(row.get("status")))

        dep_sched = (_clean_str(_dig(detail, "departure", "scheduled"))
                     or _clean_str(_dig(row, "route", "origin",
                                        "departure_time")))
        dep_est = _clean_str(_dig(detail, "departure", "estimated"))
        dep_actual = _clean_str(_dig(detail, "departure", "actual"))
        arr_sched = (_clean_str(_dig(detail, "arrival", "scheduled"))
                     or _clean_str(_dig(row, "route", "destination",
                                        "arrival_time")))
        arr_est = _clean_str(_dig(detail, "arrival", "estimated"))

        delay = None
        for value in (status_block.get("delay_minutes"),
                      _dig(detail, "departure", "delay"),
                      _dig(detail, "flight", "departure_delay"),
                      _dig(row, "status", "delay_minutes"),
                      _dig(row, "departure", "delay")):
            delay = _minutes(value)
            if delay is not None:
                break

        arr_delay = None
        for value in (_dig(detail, "arrival", "delay"),
                      _dig(detail, "flight", "arrival_delay")):
            arr_delay = _minutes(value)
            if arr_delay is not None:
                break

        return {
            "flight_no": flight_no,
            "airline": (_clean_str(_dig(detail, "airline", "name"))
                        or _clean_str(_dig(row, "airline", "name"))),
            "status": condition.lower() if condition else None,
            "scheduled_departure": dep_sched,
            "estimated_departure": dep_est,
            # Only the published actual time; an estimate is not a departure.
            "actual_departure": dep_actual,
            "scheduled_arrival": arr_sched,
            "estimated_arrival": arr_est,
            "delay_minutes": delay,
            "arrival_delay_minutes": arr_delay,
            "dep_terminal": (_clean_str(_dig(detail, "departure", "terminal"))
                             or _clean_str(_dig(row, "route", "origin",
                                                "terminal"))),
            "dep_gate": _clean_str(_dig(detail, "departure", "gate")),
            "arr_terminal": (_clean_str(_dig(detail, "arrival", "terminal"))
                             or _clean_str(_dig(row, "route", "destination",
                                                "terminal"))),
            "arr_gate": _clean_str(_dig(detail, "arrival", "gate")),
            "source": SOURCE_NAME,
        }


__all__ = ["FlightStatusClient", "FlightStatusError",
           "FlightStatusNotConfigured"]
