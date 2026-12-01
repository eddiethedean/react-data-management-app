from __future__ import annotations

import tomllib
from datetime import datetime
from pathlib import Path

from app import APP_VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _requirements(path: Path) -> list[str]:
    return [
        line.partition("#")[0].strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#") and line.partition("#")[0].strip()
    ]


def test_connect_requirements_match_project_runtime_dependencies() -> None:
    configuration = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    assert (
        _requirements(PROJECT_ROOT / "requirements.txt") == configuration["project"]["dependencies"]
    )


def test_project_version_uses_date_release_format() -> None:
    configuration = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    version = configuration["project"]["version"]
    assert version == APP_VERSION
    date_part, revision = version.split(".")
    release_date = datetime.strptime(date_part, "%d%m%y")
    assert date_part == release_date.strftime("%d%m%y")
    assert revision == str(int(revision))
    assert int(revision) >= 0


def test_connect_requirements_exclude_development_tools() -> None:
    requirements = _requirements(PROJECT_ROOT / "requirements.txt")

    assert not any(
        package in requirement.casefold()
        for requirement in requirements
        for package in ("basedpyright", "pytest", "ruff", "rsconnect", "playwright")
    )


def test_project_requirements_only_bound_hedron_to_its_tested_feature_line() -> None:
    configuration = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    requirements = [
        *configuration["project"]["dependencies"],
        *configuration["project"]["optional-dependencies"]["dev"],
    ]

    for requirement in requirements:
        if requirement.startswith(("hedron", "setuptools")):
            continue
        assert "<" not in requirement

    assert [requirement for requirement in requirements if requirement.startswith("hedron")] == [
        "hedron>=1.1.1,<2",
        "hedron-posit>=1.0.10,<2",
    ]


def test_workbench_compose_requires_generated_passwords() -> None:
    compose = (PROJECT_ROOT / "docker/compose.workbench.yml").read_text()

    assert "PWB_TESTUSER_PASSWD: ${PWB_TESTUSER_PASSWD:?Run docker/workbench-compose.sh" in compose
    assert (
        "ADMIN_BOOTSTRAP_PASSWORD: ${ADMIN_BOOTSTRAP_PASSWORD:?Run docker/workbench-compose.sh"
        in compose
    )
