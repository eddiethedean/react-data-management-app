"""Concurrency guards and control-flow errors for diagnostic checks."""

import fcntl
import hashlib
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import BigInteger, cast, create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.connectors.errors import ConnectorError, TransferErrorCode
from app.db_compat import require_supported_dialect


class DiagnosticAdministratorUnavailable(ConnectorError):
    def __init__(self) -> None:
        super().__init__(
            TransferErrorCode.PERMISSION_DENIED,
            "Administrator access is no longer available.",
            retryable=False,
        )


class DiagnosticCredentialsStale(ConnectorError):
    def __init__(self) -> None:
        super().__init__(
            TransferErrorCode.CREDENTIALS_STALE,
            "The saved connection changed during this diagnostic check.",
            retryable=False,
        )


class SmokeSettlementLeaseLost(RuntimeError):
    """The current supervisor no longer owns the smoke readback/cleanup phase."""


class DiagnosticCleanupUnavailable(ValueError):
    """The caller could not obtain or keep the scratch cleanup lock."""


@contextmanager
def diagnostic_cleanup_lock(
    db: Session, resource_id: str, *, automatic: bool = False
) -> Iterator[Callable[[], None]]:
    """Exclude hold release for the entire automatic attempt, including across commits."""
    dialect = require_supported_dialect(db)
    bind = db.get_bind()
    url = (bind if isinstance(bind, Engine) else bind.engine).url
    key = hashlib.sha256(f"diagnostic-cleanup:{resource_id}".encode()).digest()[:8]
    busy = "Automatic cleanup or hold confirmation is in progress for this resource. Retry shortly."
    if dialect == "postgresql":
        # A dedicated transaction keeps the lock across ledger commits and
        # avoids using a second slot from the application's connection pool.
        lock_engine = create_engine(url, poolclass=NullPool)
        try:
            with lock_engine.connect() as connection:
                lock = (
                    func.pg_try_advisory_xact_lock
                    if automatic
                    else func.pg_try_advisory_xact_lock_shared
                )
                lock_key = cast(int.from_bytes(key, signed=True), BigInteger)
                if not connection.scalar(select(lock(lock_key))):
                    raise DiagnosticCleanupUnavailable(busy)

                def require_held() -> None:
                    try:
                        connection.execute(select(1))
                    except DBAPIError as exc:
                        raise DiagnosticCleanupUnavailable(
                            "The diagnostic cleanup lock was lost. Check the resource before retrying."
                        ) from exc

                yield require_held
        finally:
            lock_engine.dispose()
        return

    if not url.database or url.database == ":memory:":
        raise DiagnosticCleanupUnavailable(
            "Scratch cleanup requires a file-backed SQLite database."
        )
    database = Path(url.database).expanduser().resolve()
    # Leave the file in place so all processes continue to lock the same inode.
    path = database.with_name(f".{database.name}.diagnostic-cleanup-{key.hex()}.lock")
    fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o666)
    with os.fdopen(fd, "rb") as lock_file:
        mode = fcntl.LOCK_EX if automatic else fcntl.LOCK_SH
        try:
            fcntl.flock(lock_file.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DiagnosticCleanupUnavailable(busy) from exc
        yield lambda: None
