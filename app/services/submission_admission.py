"""A persisted gate for new transfers and diagnostics during planned cutovers."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import false, func, select, update
from sqlalchemy.orm import Session

from app.db_compat import require_supported_dialect
from app.models import AuditEvent, utcnow

_EVENT_TYPE = "deployment.submissions"
_LOCK_KEY = 7_004_928_115  # Dedicated PostgreSQL transaction lock for this gate.


class SubmissionsPaused(RuntimeError):
    """An operator has paused new transfers and diagnostic suites."""

    def __init__(self) -> None:
        super().__init__("New transfers and diagnostic suites are paused for maintenance.")


def _lock_gate(db: Session, *, changing: bool) -> None:
    if require_supported_dialect(db) == "postgresql":
        lock = func.pg_advisory_xact_lock if changing else func.pg_advisory_xact_lock_shared
        db.execute(select(lock(_LOCK_KEY)))
        return
    # A zero-row write obtains SQLite's writer reservation without changing any
    # audit rows. The reservation lasts through the queue insert or gate change.
    db.execute(
        update(AuditEvent)
        .where(false())
        .values(id=AuditEvent.id)
        .execution_options(synchronize_session=False)
    )


def _latest_change(db: Session) -> AuditEvent | None:
    return db.scalar(
        select(AuditEvent)
        .where(AuditEvent.event_type == _EVENT_TYPE)
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        .limit(1)
    )


def submissions_paused(db: Session) -> bool:
    change = _latest_change(db)
    return change is not None and change.outcome == "paused"


def require_new_submission(db: Session) -> None:
    """Hold admission until the caller commits or rolls back a new queue row."""
    _lock_gate(db, changing=False)
    if submissions_paused(db):
        raise SubmissionsPaused()


def set_submissions_paused(db: Session, *, paused: bool) -> None:
    """Record an operator's change after admitted queue transactions settle."""
    _lock_gate(db, changing=True)
    previous = _latest_change(db)
    previously_paused = previous is not None and previous.outcome == "paused"
    if paused != previously_paused:
        now = utcnow()
        if previous is not None and previous.occurred_at >= now:
            now = previous.occurred_at + timedelta(microseconds=1)
        db.add(
            AuditEvent(
                event_type=_EVENT_TYPE,
                outcome="paused" if paused else "resumed",
                occurred_at=now,
            )
        )
    db.commit()
