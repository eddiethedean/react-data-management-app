from __future__ import annotations

import json

import pytest

from scripts.check_test_coverage import BRANCH_FLOOR, MODULE_FLOORS, main


@pytest.mark.parametrize(
    ("scenario", "failure"),
    [
        ("at-floor", ""),
        ("low", "app/worker.py"),
        ("missing", "app/worker.py"),
        ("branches", "branch coverage"),
        ("empty", "branch coverage"),
    ],
)
def test_coverage_gate_reports_failing_threshold(tmp_path, capsys, scenario, failure) -> None:
    report = tmp_path / "coverage.json"
    files = {
        name: {"summary": {"percent_covered": minimum}} for name, minimum in MODULE_FLOORS.items()
    }
    if scenario == "low":
        files["app/worker.py"]["summary"]["percent_covered"] -= 1
    elif scenario == "missing":
        del files["app/worker.py"]
    covered, total = {"branches": (BRANCH_FLOOR - 1, 100), "empty": (0, 0)}.get(
        scenario, (BRANCH_FLOOR, 100)
    )
    report.write_text(
        json.dumps({"files": files, "totals": {"covered_branches": covered, "num_branches": total}})
    )
    assert main(report) == int(bool(failure))
    assert capsys.readouterr().err == (f"Coverage below floor: {failure}\n" if failure else "")
