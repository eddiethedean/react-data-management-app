from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DOC = PROJECT_ROOT / "docs" / "deploy.md"


def _section(heading: str) -> str:
    text = DEPLOY_DOC.read_text(encoding="utf-8")
    match = re.search(rf"^#{{2,4}} {re.escape(heading)}$", text, re.MULTILINE)
    assert match, heading
    return re.split(r"^#{2,4} ", text[match.end() :], maxsplit=1, flags=re.MULTILINE)[0]


def _commands(heading: str) -> str:
    blocks = re.findall(
        r"^```(?:bash|sh)\n(.*?)^\s*```",
        _section(heading),
        re.MULTILINE | re.DOTALL,
    )
    assert blocks, heading
    return " ".join(" ".join(blocks).replace("\\\n", " ").split())


def test_deployment_guide_has_only_workbench_and_connect_paths() -> None:
    deploy = DEPLOY_DOC.read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", deploy, re.MULTILINE) == [
        "Before you start",
        "Workbench",
        "Connect",
        "Operator reference",
        "Related documentation",
    ]
    assert "(#workbench)" in deploy and "(#connect)" in deploy
    assert "SQLite Connect" not in deploy
    assert "connect-sqlite-demo.md" not in deploy


def test_connect_deployment_is_postgres_only() -> None:
    deploy = DEPLOY_DOC.read_text(encoding="utf-8")

    assert re.search(r"\*\*Connect\*\*[^.]*persistent[^.]*PostgreSQL", deploy)
    assert "postgresql+psycopg://" in _section("Before you start")
    assert "PostgreSQL `DATABASE_URL`" in deploy
    assert "sqlite:///" not in deploy


def test_connect_deployment_uses_native_rsconnect_commands() -> None:
    deploy = DEPLOY_DOC.read_text(encoding="utf-8")

    publish = _commands("3. Register the server and publish")
    assert publish.index("rsconnect add") < publish.index("rsconnect deploy manifest")
    assert "rsconnect write-manifest fastapi" in _commands("Prepare and inspect a Connect bundle")
    assert "deploy-connect.sh" not in deploy
    assert "DATA_MOVER_SOURCE_DIR" not in deploy
    assert "DATA_MOVER_ENV_FILE" not in deploy
    assert "make demo" not in deploy
    assert "fake connectors" not in deploy
    assert "DATA_MOVER_MODE=real" in deploy
    assert "scripts/run-workbench.sh web" in _commands("2. Prepare the database and start")


def test_connect_deployment_has_direct_publish_safeguards() -> None:
    deploy = DEPLOY_DOC.read_text(encoding="utf-8")

    publish = _commands("3. Register the server and publish").split("rsconnect deploy manifest", 1)[
        1
    ]
    bundle = _commands("Prepare and inspect a Connect bundle")
    environment = set(re.findall(r"-E ([A-Z_]+)\b", publish))
    for setting in (
        "APP_ENV",
        "DATABASE_URL",
        "JWT_SECRET",
        "SESSION_PEPPER",
        "CSRF_SECRET",
        "API_TOKEN_ENCRYPTION_KEYS",
        "PIPELINE_SPOOL_ROOT",
        "PIPELINE_ALLOWED_HTTPS_HOSTS",
    ):
        assert setting in environment

    assert "git archive HEAD app migrations alembic.ini requirements.txt" in bundle
    assert '--python "$(command -v python)"' in bundle
    assert '--title "Data Mover" --new --no-verify' in publish
    assert "Review the printed file list before publishing." in deploy
    assert "deployment/spool/.keep" in bundle
    assert "No separate worker, email service, janitor, cookie proxy, or Nginx rule" in deploy


def test_connect_redeploy_verifies_by_default_and_has_a_guarded_fallback() -> None:
    redeploy = _commands("Redeploy on Connect")
    fallback = _section("Redeploy with manual verification")

    assert "rsconnect deploy manifest" in redeploy
    assert "--guid YOUR_EXISTING_CONTENT_GUID" in redeploy
    assert '"$bundle_dir/manifest.json"' in redeploy
    assert "--no-verify" not in redeploy
    assert (
        fallback.index("(#limit-access-during-maintenance)")
        < fallback.index("--guid YOUR_EXISTING_CONTENT_GUID --no-verify")
        < fallback.index("(#verify-the-active-bundle)")
        < fallback.index("restore the recorded sharing settings")
    )
    assert "(#roll-back-a-connect-redeploy)" in fallback


def test_connect_redeploy_prepares_local_spool_before_schema_checks() -> None:
    redeploy = _section("Redeploy on Connect")
    maintenance = _commands("Prepare a maintenance checkout")

    assert redeploy.index("(#prepare-a-maintenance-checkout)") < redeploy.index("app schema-status")
    assert maintenance.index('mkdir -p "$PIPELINE_SPOOL_ROOT"') < maintenance.index(
        'chmod 700 "$PIPELINE_SPOOL_ROOT"'
    )


def test_connect_rolls_back_a_schema_change_after_publish_failure() -> None:
    redeploy = _section("Redeploy on Connect")
    rollback = _section("Roll back a Connect redeploy")
    resume = _section("Resume submissions")
    migration_guide = (PROJECT_ROOT / "migrations" / "README.md").read_text(encoding="utf-8")

    assert redeploy.index("fails after migration") < redeploy.index(
        "(#roll-back-a-connect-redeploy)"
    )
    assert "even if the previous bundle is still active" in " ".join(redeploy.split())
    assert (
        rollback.index("../migrations/README.md#restore-a-postgresql-backup")
        < rollback.index("app schema-status")
        < rollback.index("set Connect's `DATABASE_URL`")
        < rollback.index("unlock the content")
    )
    assert rollback.index("last verified bundle") < rollback.index("(#verify-the-active-bundle)")
    assert rollback.index(
        "maintenance checkout of the restored release, [resume submissions]"
    ) < rollback.index("restore the recorded sharing settings")
    assert "of the verified active release" in resume
    assert "pg_dump --format=custom" in migration_guide
    assert "pg_restore --exit-on-error" in migration_guide
