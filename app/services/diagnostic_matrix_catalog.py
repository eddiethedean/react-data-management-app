"""Versioned, application-owned diagnostic route, policy and fixture catalog."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from decimal import Decimal

from app.domain.locators import (
    DatabricksAppendPolicy,
    DatabricksCreatePolicy,
    DatabricksReplacePolicy,
    FoundryReplaceFilePolicy,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresUpsertPolicy,
    WritePolicy,
)
from app.services.diagnostic_smoke_fixture import COLUMNS, CONTENT, EXPECTED, PROFILE_TYPES

SUITE = "route-matrix-v1"
PREFIX = "matrix."
PROVIDERS = ("csv", "postgres", "mss", "mcscop", "databricks")
DESTINATIONS = PROVIDERS[1:]
LABELS = {
    "csv": "CSV",
    "postgres": "PostgreSQL",
    "mss": "MSS",
    "mcscop": "MCS-COP",
    "databricks": "Databricks",
}
POLICIES = {
    "postgres": ("create", "append", "upsert-update", "upsert-ignore", "replace", "recreate"),
    "mss": ("replace",),
    "mcscop": ("replace",),
    "databricks": ("create", "append", "replace"),
}
POLICY_LABELS = {
    "create": "create",
    "append": "append",
    "upsert-update": "upsert (update)",
    "upsert-ignore": "upsert (ignore)",
    "replace": "replace",
    "recreate": "recreate schema",
}
DISJOINT = (
    (7, "seed-seven", 11, Decimal("11.25"), True, "baseline"),
    (8, "seed-eight", -2, Decimal("100.00"), False, None),
)
CONFLICT = (
    (1, "seed-one", 99, Decimal("99.99"), False, "baseline"),
    (2, "seed-two", -8, Decimal("-100.00"), True, None),
    DISJOINT[0],
)


@dataclass(frozen=True)
class Scenario:
    source: str
    destination: str
    mode: str

    @property
    def key(self) -> str:
        return f"{PREFIX}{self.source}.{self.destination}.{self.mode}"

    @property
    def label(self) -> str:
        action = (
            "committed file replace"
            if self.destination in {"mss", "mcscop"}
            else POLICY_LABELS[self.mode]
        )
        return f"{LABELS[self.source]} → {LABELS[self.destination]}: {action}"

    @property
    def seed(self) -> bool:
        return self.mode != "create"

    @property
    def write_mode(self) -> str:
        return (
            "upsert"
            if self.mode.startswith("upsert")
            else "replace"
            if self.mode == "recreate"
            else self.mode
        )

    @property
    def required_modes(self) -> set[str]:
        return {"create", self.write_mode}

    def policy(self, *, seed: bool = False) -> WritePolicy:
        if self.destination == "postgres":
            if seed or self.mode == "create":
                return PostgresReplacePolicy(primary_key_columns=["id"])
            if self.mode == "append":
                return PostgresAppendPolicy(primary_key_columns=["id"])
            if self.mode.startswith("upsert"):
                return PostgresUpsertPolicy(
                    conflict_columns=["id"],
                    action="update" if self.mode == "upsert-update" else "ignore",
                )
            return PostgresReplacePolicy(
                primary_key_columns=["id"],
                schema_policy="recreate" if self.mode == "recreate" else "require_compatible",
            )
        if self.destination in {"mss", "mcscop"}:
            return FoundryReplaceFilePolicy()
        if seed or self.mode == "create":
            return DatabricksCreatePolicy()
        return DatabricksAppendPolicy() if self.mode == "append" else DatabricksReplacePolicy()

    def columns(self, *, seed: bool = False) -> tuple[str, ...]:
        return COLUMNS + ("obsolete",) if seed and self.mode == "recreate" else COLUMNS

    def types(self, *, seed: bool = False) -> tuple[str, ...]:
        return PROFILE_TYPES + ("text",) if seed and self.mode == "recreate" else PROFILE_TYPES

    def input_rows(self, *, seed: bool = False) -> tuple[tuple, ...]:
        if not seed:
            return EXPECTED
        rows = CONFLICT if self.mode.startswith("upsert") else DISJOINT
        return tuple(row + ("old",) for row in rows) if self.mode == "recreate" else rows

    def expected(self, *, seed: bool = False) -> tuple[tuple, ...]:
        if seed or self.mode in {"create", "replace", "recreate"}:
            return self.input_rows(seed=seed)
        if self.mode == "append":
            return EXPECTED + DISJOINT
        if self.mode == "upsert-update":
            return EXPECTED + (DISJOINT[0],)
        return CONFLICT + EXPECTED[2:]

    def content(self, *, seed: bool = False) -> bytes:
        if not seed:
            return CONTENT
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(self.columns(seed=True))
        for row in self.input_rows(seed=True):
            writer.writerow([str(v).lower() if type(v) is bool else v for v in row])
        return stream.getvalue().encode()


SCENARIOS = {
    case.key: case
    for source in PROVIDERS
    for destination in DESTINATIONS
    for mode in POLICIES[destination]
    for case in (Scenario(source, destination, mode),)
}
REPORT_CASE_LABELS = {
    check: label
    for case in SCENARIOS.values()
    for check, label in (
        (case.key, case.label),
        *([(case.key + ".seed", case.label + " — seed")] if case.seed else []),
    )
}


PROVISION_CASES = {"matrix.provision.mss": "mss", "matrix.provision.mcscop": "mcscop"}
REPORT_CASE_LABELS.update(
    {
        key: f"{LABELS[provider]}: create scratch dataset"
        for key, provider in PROVISION_CASES.items()
    }
)


def scenario_for_check(check: str) -> tuple[Scenario, bool]:
    seed = check.endswith(".seed")
    case = SCENARIOS.get(check.removesuffix(".seed"))
    if case is None or (seed and not case.seed):
        raise ValueError("Unknown diagnostic matrix phase.")
    return case, seed


def selected_cases(selection: str, reference: str = "", subset: tuple[str, ...] = ()) -> set[str]:
    if selection == "full":
        selected = set(SCENARIOS)
    elif selection == "fanout":
        selected = {
            case.key
            for case in SCENARIOS.values()
            if case.source == "csv" and case.mode == POLICIES[case.destination][0]
        }
    elif selection == "remote":
        if reference not in DESTINATIONS:
            raise ValueError("Select an approved reference destination.")
        selected = {
            case.key
            for case in SCENARIOS.values()
            if case.source != "csv"
            and case.destination == reference
            and case.mode == POLICIES[reference][0]
        }
    else:
        raise ValueError("Select a diagnostic matrix coverage option.")
    if subset:
        if len(set(subset)) != len(subset) or not set(subset) <= selected:
            raise ValueError("Select only case IDs in the requested coverage option.")
        selected.intersection_update(subset)
    return selected


def rows_match(actual: list[tuple], expected: tuple[tuple, ...]) -> bool:
    """Strict typed comparison, including unique keys and decimal scale."""
    if len(actual) != len(expected) or any(not row or type(row[0]) is not int for row in actual):
        return False
    by_key = {row[0]: row for row in actual}
    return len(by_key) == len(expected) and all(
        row[0] in by_key
        and len(row) == len(by_key[row[0]])
        and all(
            type(a) is type(b)
            and a == b
            and (not isinstance(b, Decimal) or a.as_tuple().exponent == b.as_tuple().exponent)
            for a, b in zip(by_key[row[0]], row, strict=True)
        )
        for row in expected
    )
