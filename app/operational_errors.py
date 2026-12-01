"""Collect structured failure events and persist them after the owning operation.

The platform log is always written first. Persistence is deliberately best effort:
an unavailable application database must never mask the original failure.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)
OPERATIONAL_ERROR_PREFIX = "error."
_MAX_ERRORS_PER_OPERATION = 64
_ERROR_OUTCOMES = frozenset(
    {"failed", "error", "rejected", "uncertain", "rate_limited", "blocked", "recoverable"}
)


@dataclass
class OperationalErrorBuffer:
    """Bounded, thread-safe request or worker-local collection."""

    _events: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _closed: bool = False
    _dropped: int = 0

    def add(self, event: dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                return
            if len(self._events) >= _MAX_ERRORS_PER_OPERATION:
                self._dropped += 1
                return
            self._events.append(event)

    def has_events(self) -> bool:
        with self._lock:
            return bool(self._events)

    def finish(self) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            if self._closed:
                return [], 0
            self._closed = True
            return self._events, self._dropped


_buffer: ContextVar[OperationalErrorBuffer | None] = ContextVar(
    "operational_error_buffer", default=None
)


@contextmanager
def collect_operational_errors() -> Iterator[OperationalErrorBuffer | None]:
    """Only the outer operation owns persistence; nested operations share its buffer."""

    if _buffer.get() is not None:
        yield None
        return
    buffer = OperationalErrorBuffer()
    token = _buffer.set(buffer)
    try:
        yield buffer
    finally:
        buffer.finish()
        _buffer.reset(token)


def capture_operational_error(
    event: str, outcome: str, fields: Mapping[str, object], *, logger: str, level: int
) -> None:
    """Capture only sanitized fields from the structured diagnostic registry."""

    buffer = _buffer.get()
    if buffer is None or outcome not in _ERROR_OUTCOMES:
        return
    if event == "http.request.completed":
        status = fields.get("status")
        # Missing URLs and ordinary authentication redirects are not useful
        # operational failures. The auth/rate-limit events have their own records.
        if not isinstance(status, int) or (status not in {400, 403, 409, 422} and status < 500):
            return
    # HTTP paths may contain tokens or identifiers; persist the matched route
    # template only. Arbitrary exception and provider error messages are excluded.
    detail = {
        key: value
        for key, value in fields.items()
        if key not in {"cause", "path", "event", "outcome"}
        and isinstance(value, (str, int, float, bool))
    }
    if event == "http.request.completed":
        detail.setdefault("error_code", f"http_{detail.get('status', 500)}")
    elif event == "http.request.failed":
        detail.setdefault("error_code", "request_unavailable")
    buffer.add(
        {
            "occurred_at": datetime.now(UTC).replace(tzinfo=None),
            "event_type": OPERATIONAL_ERROR_PREFIX + event,
            "outcome": outcome,
            "detail": {**detail, "logger": logger, "severity": logging.getLevelName(level)},
        }
    )


def persist_operational_errors(
    buffer: OperationalErrorBuffer | None,
    sessions: Callable[[], Session],
    *,
    route: str = "",
    source_ip: str = "",
    user_id: str = "",
) -> None:
    """Use a new session after the request or worker's transaction has closed."""

    if buffer is None:
        return
    events, dropped = buffer.finish()
    if not events:
        return
    # A failed HTTP response is often the result of a more specific structured
    # failure. Attach its response facts to that event rather than creating a
    # second nearly identical row for the same request.
    specific_by_request: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        request_id = str(event["detail"].get("request_id", ""))
        if request_id and event["event_type"] != "error.http.request.completed":
            specific_by_request.setdefault(request_id, []).append(event)
    combined = []
    for event in events:
        detail = event["detail"]
        specific = specific_by_request.get(str(detail.get("request_id", "")), [])
        if event["event_type"] == "error.http.request.completed" and specific:
            for other in specific:
                other["detail"].setdefault("http_request_status", detail.get("status"))
                other["detail"].setdefault("http_request_duration_ms", detail.get("duration_ms"))
            continue
        combined.append(event)
    try:
        from app.models import AuditEvent

        with sessions() as db:
            for event in combined:
                detail = event["detail"]
                if (
                    event["event_type"] == "error.http.request.completed"
                    and not route
                    and int(detail.get("status", 0)) < 500
                ):
                    continue
                if route:
                    detail.setdefault("route", route)
                if user_id:
                    detail.setdefault("user_id", user_id)
                if dropped:
                    detail["additional_events_omitted"] = dropped
                db.add(
                    AuditEvent(
                        occurred_at=event["occurred_at"],
                        event_type=event["event_type"],
                        outcome=event["outcome"],
                        request_id=str(detail.get("request_id", ""))[:64],
                        source_ip=source_ip[:64],
                        detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
                    )
                )
            db.commit()
    except Exception as exc:
        # Do not recursively capture failures of the audit database, or expose
        # a database exception's query/parameters to the browser or platform log.
        log.warning("Operational error persistence failed (%s)", type(exc).__name__)


def log_background_exception(
    logger: logging.Logger,
    message: str,
    sessions: Callable[[], Session],
    *,
    run_id: str = "",
) -> None:
    """Capture an exception raised by a worker after its database scope closed."""

    with collect_operational_errors() as errors:
        logger.exception(message, extra={"run_id": run_id})
        persist_operational_errors(errors, sessions)
