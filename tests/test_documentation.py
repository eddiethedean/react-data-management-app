from __future__ import annotations

import re
import tomllib
from datetime import date
from pathlib import Path

from packaging.version import Version

from app import APP_VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (PROJECT_ROOT / name).read_text(encoding="utf-8")


def test_calendar_release_versions_are_recorded_in_order() -> None:
    configuration = tomllib.loads(_read("pyproject.toml"))
    changelog = _read("CHANGELOG.md")

    assert configuration["project"]["version"] == APP_VERSION
    lockfile = tomllib.loads(_read("uv.lock"))
    package = next(item for item in lockfile["package"] if item["name"] == "access-registry")
    assert Version(package["version"]) == Version(APP_VERSION)
    releases = re.findall(r"^## \[(\d{6}\.\d+)\] — (\d{4}-\d{2}-\d{2})$", changelog, re.MULTILINE)
    assert releases[0][0] == APP_VERSION
    assert len({version for version, _ in releases}) == len(releases)
    dates = [date.fromisoformat(day) for _, day in releases]
    assert dates == sorted(dates, reverse=True)
    assert APP_VERSION.split(".")[0] == dates[0].strftime("%d%m%y")
    for (version, day), (previous, earlier) in zip(releases, releases[1:], strict=False):
        if day == earlier and version[:6] == previous[:6]:
            assert int(version.split(".")[1]) > int(previous.split(".")[1])
    assert "DDMMYY.X" in changelog
    assert "Semantic Versioning" not in changelog


def test_demo_replacement_warning_and_default_seed_protection() -> None:
    security = " ".join(_read("SECURITY.md").split())
    contributing = " ".join(_read("CONTRIBUTING.md").split())
    assert re.search(r"default seed[^.]*checks[^.]*preserves unknown or real bundles", security)
    assert re.search(
        r"seed-demo-connections --replace[^.]*only[^.]*disposable demo database", contributing
    )
    assert "the exact source/destination pair is approved" not in _read("docs/architecture.md")


def test_documented_routes_match_remote_roles_and_csv_source_only() -> None:
    section = (
        _read("DATA_MOVER_README.md")
        .split("## Supported movement paths", 1)[1]
        .split("\n## ", 1)[0]
    )
    assert "capability-driven" in section
    remotes = {"MSS", "MCS-COP", "PostgreSQL"}
    routes = {}
    for line in section.splitlines():
        if line.startswith("| "):
            source, targets, _ = (part.strip() for part in line.strip("|").split("|"))
            routes[source] = set(targets.split(", "))
    for source in remotes | {"CSV upload"}:
        assert routes[source] == remotes
    assert all("CSV upload" not in targets for targets in routes.values())
    for name in ("docs/architecture.md", "docs/deploy.md", "docs/data-pipelines.md"):
        text = " ".join(_read(name).split())
        assert "CSV is source-only" in text
        assert re.search(r"PostgreSQL, MSS, and MCS-COP writ(?:es|ers) default to enabled", text)
        assert "MCS-COP is destination-only" not in text and "MCSCOP remain opt-in" not in text


def test_connection_guide_distinguishes_new_unchanged_and_metadata_only_edits() -> None:
    guide = " ".join(_read("docs/user-guide.md").split())
    architecture = " ".join(_read("docs/architecture.md").split())
    assert re.search(r"new connection[^.]*encrypted[^.]*connection check", guide)
    assert re.search(r"enter only the fields[^.]*Save changes", guide)
    assert re.search(r"same normalized bundle[^.]*keeps[^.]*check result", guide)
    assert re.search(r"expiry-only[^.]*without contacting the provider", guide, re.I)
    assert re.search(
        r"identical normalized bundle[^.]*neither re-encrypted nor retested", architecture
    )
    for text in (guide, architecture):
        assert "saving alone never marks a connection connected" not in text
        assert "Save stores credentials as `untested`" not in text


def test_markdown_checker_validates_cross_file_and_same_file_anchors(tmp_path, monkeypatch) -> None:
    from scripts import check_docs

    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    (tmp_path / "target.md").write_text(
        """# A heading: with `code` · text

## Repeat
## Repeat

Setext title
------------

<a id="explicit"></a>

```md
# Not a real heading
```
""",
        encoding="utf-8",
    )
    (tmp_path / "source.md").write_text(
        """# Local section

[valid local](#local-section)
[valid cross-file](target.md#a-heading-with-code--text)
[duplicate](target.md#repeat-1)
[setext](target.md#setext-title)
[explicit](target.md#explicit)
[broken local](#missing-local)
[broken cross-file](target.md#not-a-real-heading)
[broken path](absent.md#somewhere)
[external](https://example.invalid/#not-checked)
[source lines](example.py#L3)
""",
        encoding="utf-8",
    )
    (tmp_path / "example.py").touch()
    errors, files, links = check_docs.find_broken_links()
    assert files == 2
    assert links == 9
    assert errors == [
        "source.md: missing section: #missing-local",
        "source.md: missing section: target.md#not-a-real-heading",
        "source.md: missing target: absent.md#somewhere",
    ]


def test_markdown_checker_skips_dependencies_and_build_output(tmp_path, monkeypatch) -> None:
    from scripts import check_docs

    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    (tmp_path / "README.md").write_text("[project link](#project)\n\n# Project\n", encoding="utf-8")
    for location in ("frontend/node_modules/package", "build/lib/migrations"):
        generated = tmp_path / location
        generated.mkdir(parents=True)
        (generated / "README.md").write_text("[missing](./unpublished.md)\n", encoding="utf-8")

    assert check_docs.find_broken_links() == ([], 1, 1)


def test_configuration_reference_names_all_settings() -> None:
    from app.config import Settings

    configuration = _read("docs/configuration.md")
    missing = sorted(
        name.upper() for name in Settings.model_fields if f"`{name.upper()}`" not in configuration
    )
    assert not missing
    assert "rsconnect deploy manifest" in configuration
    assert "Connect deployment helper" not in configuration


def test_current_schema_head_documented() -> None:
    from app.schema import head_revision

    revision = head_revision()
    for path in ("migrations/README.md", "docs/README.md", "SECURITY.md"):
        assert f"`{revision}`" in _read(path)


def test_markdown_checker_uses_rendered_targets_and_reference_links(tmp_path, monkeypatch) -> None:
    from scripts import check_docs

    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    (tmp_path / "target.md").write_text(
        """# Visible heading

<!--
# Hidden heading
<a id="hidden-anchor"></a>
-->

Example: `<a id="example-anchor"></a>`

```md
# Fenced heading
<a id="fenced-anchor"></a>
```

> ## Quoted heading

<a id="real-anchor"></a>
""",
        encoding="utf-8",
    )
    (tmp_path / "source.md").write_text(
        """[valid full reference][visible]
[valid collapsed][]
[valid shortcut]
[hidden heading](target.md#hidden-heading)
[hidden HTML](target.md#hidden-anchor)
[inline example](target.md#example-anchor)
[missing reference][missing]
![reference image][image]
`[ignored code](missing.md)`
<!-- [ignored comment](missing.md) -->

[visible]: target.md#visible-heading
[valid collapsed]: target.md#quoted-heading
[valid shortcut]: target.md#real-anchor
[missing]: target.md#fenced-heading
[image]: missing.png
""",
        encoding="utf-8",
    )
    errors, files, links = check_docs.find_broken_links()
    assert files == 2
    assert links == 8
    assert errors == [
        "source.md: missing section: target.md#hidden-heading",
        "source.md: missing section: target.md#hidden-anchor",
        "source.md: missing section: target.md#example-anchor",
        "source.md: missing section: target.md#fenced-heading",
        "source.md: missing target: missing.png",
    ]
