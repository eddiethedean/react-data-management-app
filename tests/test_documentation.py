from __future__ import annotations

import tomllib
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
    positions = [
        changelog.index(f"## [{version}]") for version in (APP_VERSION, "140926.1", "140926.0")
    ]
    assert positions == sorted(positions)
    assert "Product releases use `DDMMYY.X`" in changelog
    assert "Semantic Versioning" not in changelog


def test_current_docs_describe_capability_routes_and_repeatable_demo_seeding() -> None:
    maintained_docs = (
        "README.md",
        "DATA_MOVER_README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "docs/architecture.md",
        "docs/troubleshooting.md",
    )
    content = "\n".join(_read(name) for name in maintained_docs)

    assert "Route compatibility is capability-driven" in " ".join(content.split())
    assert "checks the seeded connections" in content
    assert "preserves unknown or real bundles" in " ".join(content.split())
    assert "Use `seed-demo-connections --replace` only for a disposable demo database." in content
    assert "the exact source/destination pair is approved" not in content


def test_current_docs_describe_all_remote_roles_and_csv_source_only() -> None:
    current_docs = (
        "README.md",
        "DATA_MOVER_README.md",
        "SECURITY.md",
        "docs/architecture.md",
        "docs/configuration.md",
        "docs/data-pipelines.md",
        "docs/deploy.md",
        "docs/faq.md",
        "docs/runbooks/pipeline-worker.md",
        "docs/user-guide.md",
    )
    content = "\n".join(_read(name) for name in current_docs)

    assert "MSS, MCS-COP, and PostgreSQL are source- and destination-capable" in content
    assert "MSS, MCS-COP, and PostgreSQL can each be used as a source or destination" in content
    assert "CSV is source-only" in content
    assert "PostgreSQL, MSS, and MCS-COP writes default to enabled" in content
    assert "MCS-COP is destination-only" not in content
    assert "MCSCOP remain opt-in" not in content


def test_current_docs_describe_change_aware_connection_testing() -> None:
    current_docs = (
        "README.md",
        "SECURITY.md",
        "docs/architecture.md",
        "docs/faq.md",
        "docs/troubleshooting.md",
        "docs/user-guide.md",
    )
    content = "\n".join(_read(name) for name in current_docs)

    assert "Saving a new connection" in content
    assert "enter only the fields you want to" in content
    assert "without contacting the provider" in " ".join(content.split())
    assert "Submitting the same normalized bundle" in content
    assert "neither re-encrypted nor retested" in " ".join(content.split())
    assert "saving alone never marks a connection connected" not in content
    assert "Save stores credentials as `untested`" not in content


def test_configuration_reference_lists_less_common_settings() -> None:
    configuration = _read("docs/configuration.md")

    for setting in (
        "APP_NAME",
        "DB_POOL_SIZE",
        "RATE_LIMIT_LOGIN_PER_SOURCE",
        "EMAIL_MAX_ATTEMPTS",
        "PASSWORD_HASH_SCHEME",
        "PASSWORD_BLOCKLIST_PATH",
        "PIPELINE_MAX_RUN_SECONDS",
        "PIPELINE_RUN_RETENTION_DAYS",
    ):
        assert setting in configuration

    assert "rsconnect deploy manifest" in configuration
    assert "Connect deployment helper" not in configuration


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
