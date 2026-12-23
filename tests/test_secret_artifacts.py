"""Secret-reference plan/report fixtures stay free of plaintext credential fields."""

from __future__ import annotations

import pytest

from scripts.verify_secret_artifacts import FIXTURES, main, walk


def test_representative_secret_artifacts_are_secret_free() -> None:
    assert {"plan.json", "report.json"} <= {p.name for p in FIXTURES.glob("*.json")}
    assert main() == 0


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("Api_Key", "x", "forbidden secret field"),
        ("message", "Bearer example", "secret-shaped value"),
    ],
)
def test_secret_scan_identifies_nested_path_without_echoing_value(field, value, reason) -> None:
    with pytest.raises(ValueError) as raised:
        list(walk({"checks": [{field: value}]}))
    assert str(raised.value) == f"{reason} at $.checks[0].{field}"
