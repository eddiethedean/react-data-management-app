"""Short, diagnostic-only Databricks I/O budgets; normal transfers are unchanged."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from app.connectors.errors import ConnectorError, TransferErrorCode

# A slow provider must not hide cancellation or shutdown until its normal
# multi-minute SDK retry budget expires.
_MAX_PROBE_SECONDS = 10.0
_MAX_SOCKET_SECONDS = 5.0


class DiagnosticDatabricksBudget:
    def __init__(
        self,
        deadline: datetime,
        clock: Callable[[], datetime],
        stopping: Callable[[], bool],
    ) -> None:
        self.deadline = min(deadline, clock() + timedelta(seconds=_MAX_PROBE_SECONDS))
        self.clock = clock
        self.stopping = stopping

    def remaining(self) -> float:
        remaining = (self.deadline - self.clock()).total_seconds()
        if self.stopping() or remaining <= 0:
            raise ConnectorError(
                TransferErrorCode.CONNECTION_TIMEOUT,
                "The Databricks diagnostic probe exceeded its available time.",
                retryable=True,
            )
        return remaining

    def socket_timeout(self) -> float:
        return min(_MAX_SOCKET_SECONDS, self.remaining())


_active_budget: ContextVar[DiagnosticDatabricksBudget | None] = ContextVar(
    "databricks_diagnostic_io_budget", default=None
)


def current_databricks_budget() -> DiagnosticDatabricksBudget | None:
    return _active_budget.get()


@contextmanager
def databricks_diagnostic_io(
    deadline: datetime,
    *,
    clock: Callable[[], datetime],
    stopping: Callable[[], bool],
) -> Iterator[None]:
    budget = DiagnosticDatabricksBudget(deadline, clock, stopping)
    token = _active_budget.set(budget)
    try:
        budget.remaining()
        yield
    finally:
        _active_budget.reset(token)
