"""SQLAlchemy SQLite/PostgreSQL compatibility for upserts and RETURNING."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from app.db_compat import insert_for, scalar_returning, supports_returning
from app.models import RateLimitBucket
from app.services.rate_limit import _increment


def test_sqlite_scalar_returning_reads_only_after_a_successful_write(access_app) -> None:
    from app.database import SessionLocal

    with SessionLocal() as db:
        assert not supports_returning(db)
        statement = insert_for(db, RateLimitBucket).values(
            scope="login:source",
            key_hash="new",
            window_started_at=datetime(2026, 8, 11),
            expires_at=datetime(2026, 8, 12),
            count=3,
        )
        column = RateLimitBucket.count
        assert (
            scalar_returning(
                db,
                statement,
                column,
                fallback=lambda: db.scalar(select(column).where(RateLimitBucket.key_hash == "new")),
            )
            == 3
        )
        missing = (
            update(RateLimitBucket).where(RateLimitBucket.key_hash == "missing").values(count=4)
        )
        assert (
            scalar_returning(
                db,
                missing,
                column,
                fallback=lambda: pytest.fail("Unexpected read after zero-row update"),
            )
            is None
        )


def test_rate_limit_increment_uses_sqlalchemy_upsert(access_app) -> None:
    from app.database import SessionLocal

    window = datetime(2026, 8, 11, 20, 37, tzinfo=UTC).replace(tzinfo=None)
    expires = datetime(2026, 8, 11, 20, 39, tzinfo=UTC).replace(tzinfo=None)
    with SessionLocal() as db:
        first = _increment(
            db,
            scope="login:source",
            key_hash="compat-test-key",
            window_started_at=window,
            expires_at=expires,
        )
        second = _increment(
            db,
            scope="login:source",
            key_hash="compat-test-key",
            window_started_at=window,
            expires_at=expires,
        )
        db.commit()
        stored = db.scalar(
            select(RateLimitBucket.count).where(
                RateLimitBucket.scope == "login:source",
                RateLimitBucket.key_hash == "compat-test-key",
            )
        )
    assert first == 1
    assert second == 2
    assert stored == 2
