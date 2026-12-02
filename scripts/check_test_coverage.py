"""Keep critical paths from regressing behind the aggregate coverage number."""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Initial floors are intentionally achievable with the existing regression
# suite; raise them as each module's remaining production branches are tested.
MODULE_FLOORS = {
    "app/services/secrets.py": 90,
    "app/services/databricks_compute.py": 85,
    "app/services/transfer_engine.py": 77,
    "app/services/live_diagnostics.py": 68,
    "app/services/diagnostic_scratch.py": 68,
    "app/services/diagnostic_reports.py": 90,
    "app/services/diagnostic_smoke.py": 65,
    "app/services/diagnostic_smoke_fixture.py": 80,
    "app/ui/routes/diagnostics.py": 79,
    "app/ui/routes/security.py": 70,
    "app/services/pipeline_preflight.py": 76,
    "app/worker.py": 55,
    "app/schema.py": 65,
}
BRANCH_FLOOR = 70


def main(path: Path) -> int:
    data = json.loads(path.read_text())
    files = data["files"]
    failures = []
    for module, minimum in MODULE_FLOORS.items():
        coverage = files.get(module, {}).get("summary", {}).get("percent_covered", 0)
        print(f"{module}: {coverage:.2f}% (minimum {minimum}%)")
        if coverage < minimum:
            failures.append(module)
    totals = data["totals"]
    branches = 100 * totals["covered_branches"] / max(1, totals["num_branches"])
    print(f"Branch coverage: {branches:.2f}% (minimum {BRANCH_FLOOR}%)")
    if branches < BRANCH_FLOOR:
        failures.append("branch coverage")
    if failures:
        print("Coverage below floor: " + ", ".join(failures), file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
