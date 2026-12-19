from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional

import requests

logger = logging.getLogger(__name__)


class HotelAPIError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class RateLimitedHotelClient:
    """Thread-safe hotel API client with strict rate limiting and resilient retries.

    The hotel backend is an older system capped at 5 req/sec. We enforce a lower
    default cap (e.g. 3.2 req/sec) and minimum spacing between requests across
    all threads (engine + Flask dashboard actions).
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        max_rps: float = 3.2,
        timeout_sec: float = 10.0,
        max_retries: int = 3,
        on_hotel_time: Optional[Callable[[str], None]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_rps = max(0.5, min(4.5, max_rps))
        self.min_interval = 1.0 / self.max_rps
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.on_hotel_time = on_hotel_time

        self._lock = threading.Lock()
        self._last_request_mono = 0.0
        self._recent_timestamps: Deque[float] = deque()
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

        # Telemetry
        self.total_requests = 0
        self.total_errors = 0
        self.total_retries = 0
        self.last_status_code: Optional[int] = None
        self.last_error: str = ""
        self.last_latency_ms: float = 0.0
        self.last_request_at: float = 0.0
        self.room_id_is_int: bool = True

    def _format_room(self, room: str | int) -> str | int:
        s = str(room).strip()
        if self.room_id_is_int and s.isdigit():
            return int(s)
        return s

    def reconfigure(self, base_url: str | None = None, api_key: str | None = None) -> None:
        with self._lock:
            if base_url:
                self.base_url = base_url.rstrip("/")
            if api_key is not None:
                self.api_key = api_key
                self._session.headers["Authorization"] = f"Bearer {self.api_key}"

    def stats(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            while self._recent_timestamps and now - self._recent_timestamps[0] > 1.0:
                self._recent_timestamps.popleft()
            return {
                "total_requests": self.total_requests,
                "total_errors": self.total_errors,
                "total_retries": self.total_retries,
                "rps_last_sec": len(self._recent_timestamps),
                "max_rps": self.max_rps,
                "last_status_code": self.last_status_code,
                "last_error": self.last_error,
                "last_latency_ms": round(self.last_latency_ms, 1),
            }

    def _wait_slot_locked(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_request_mono
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        # Also ensure sliding 1-second window stays strictly under 5 req/s
        now = time.monotonic()
        while self._recent_timestamps and now - self._recent_timestamps[0] >= 1.0:
            self._recent_timestamps.popleft()
        if len(self._recent_timestamps) >= int(self.max_rps):
            wait_for = 1.02 - (now - self._recent_timestamps[0])
            if wait_for > 0:
                time.sleep(wait_for)
            now = time.monotonic()
            while self._recent_timestamps and now - self._recent_timestamps[0] >= 1.0:
                self._recent_timestamps.popleft()
        self._last_request_mono = now
        self._recent_timestamps.append(now)

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        retry_on_server_error: bool = True,
    ) -> Dict[str, Any]:
        method = method.upper()
        norm_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{norm_path}"

        last_exc: Optional[Exception] = None
        attempts = self.max_retries + 1

        for attempt in range(attempts):
            with self._lock:
                self._wait_slot_locked()
                t0 = time.monotonic()
                try:
                    resp = self._session.request(
                        method=method,
                        url=url,
                        params=params,
                        json=json_body,
                        timeout=self.timeout_sec,
                    )
                    self.total_requests += 1
                    self.last_latency_ms = (time.monotonic() - t0) * 1000.0
                    self.last_status_code = resp.status_code
                    self.last_request_at = time.time()
                except requests.RequestException as exc:
                    self.total_requests += 1
                    self.total_errors += 1
                    self.last_error = str(exc)
                    last_exc = exc
                    if attempt < self.max_retries and (method == "GET" or retry_on_server_error):
                        self.total_retries += 1
                        backoff = (0.45 * (2**attempt)) + random.uniform(0.05, 0.25)
                        logger.warning("API network error on %s %s (%s); retry in %.2fs", method, norm_path, exc, backoff)
                        time.sleep(backoff)
                        continue
                    raise HotelAPIError(f"Network error on {method} {norm_path}: {exc}") from exc

            # Parse response outside lock
            data: Any
            try:
                data = resp.json() if resp.content else {}
            except ValueError:
                data = {"raw": resp.text}

            if isinstance(data, dict) and data.get("hotel_time") and self.on_hotel_time:
                try:
                    self.on_hotel_time(str(data["hotel_time"]))
                except Exception:
                    pass

            if 200 <= resp.status_code < 300:
                with self._lock:
                    self.last_error = ""
                return data if isinstance(data, dict) else {"data": data}

            # Retryable status codes
            retryable = resp.status_code in (429, 502, 503, 504) or (
                resp.status_code == 500 and (method == "GET" or retry_on_server_error)
            )
            err_msg = f"HTTP {resp.status_code} on {method} {norm_path}: {data}"
            with self._lock:
                self.total_errors += 1
                self.last_error = err_msg

            if retryable and attempt < self.max_retries:
                with self._lock:
                    self.total_retries += 1
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = max(0.3, min(10.0, float(retry_after)))
                    except ValueError:
                        delay = 0.8 * (2**attempt)
                else:
                    delay = (0.6 * (2**attempt)) + random.uniform(0.05, 0.3)
                logger.warning("%s; retrying in %.2fs (attempt %d/%d)", err_msg, delay, attempt + 1, self.max_retries)
                time.sleep(delay)
                last_exc = HotelAPIError(err_msg, status_code=resp.status_code, body=data)
                continue

            raise HotelAPIError(err_msg, status_code=resp.status_code, body=data)

        raise HotelAPIError(f"Exhausted retries on {method} {norm_path}: {last_exc}")

    # Typed API helpers
    def get_status(self) -> Dict[str, Any]:
        return self.request("GET", "/status")

    def get_rooms(self) -> Dict[str, Any]:
        return self.request("GET", "/rooms")

    def get_bookings(self) -> Dict[str, Any]:
        return self.request("GET", "/bookings")

    def get_events(self, after: int = 0) -> Dict[str, Any]:
        return self.request("GET", "/events", params={"after": int(after)})

    def assign_room(self, booking_id: str, room: str | int) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/assign",
            json_body={"booking_id": booking_id, "room": self._format_room(room)},
            retry_on_server_error=False,
        )

    def clean_room(self, room: str | int) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/clean",
            json_body={"room": self._format_room(room)},
            retry_on_server_error=False,
        )

    def repair_room(self, room: str | int) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/repair",
            json_body={"room": self._format_room(room)},
            retry_on_server_error=False,
        )

    def reply_message(self, message_id: str, text: str, topics: list[str], escalate: bool) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/reply",
            json_body={
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": bool(escalate),
            },
            retry_on_server_error=False,
        )
