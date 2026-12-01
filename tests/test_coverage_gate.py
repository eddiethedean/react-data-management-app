from __future__ import annotations

import json

from scripts.check_test_coverage import MODULE_FLOORS, main


def test_critical_coverage_gate_rejects_low_or_missing_modules_and_low_branch_coverage(
    tmp_path,
) -> None:
    report = tmp_path / "coverage.json"
    payload = {
        "files": {
            name: {"summary": {"percent_covered": minimum}}
            for name, minimum in MODULE_FLOORS.items()
        },
        "totals": {"covered_branches": 70, "num_branches": 100},
    }
    report.write_text(json.dumps(payload))
    assert main(report) == 0
    payload["totals"]["covered_branches"] = 50
    report.write_text(json.dumps(payload))
    assert main(report) == 1
    payload["totals"]["covered_branches"] = 70
    del payload["files"]["app/worker.py"]
    report.write_text(json.dumps(payload))
    assert main(report) == 1
