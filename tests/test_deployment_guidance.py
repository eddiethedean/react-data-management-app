from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DOC = PROJECT_ROOT / "docs" / "deploy.md"


def _section(heading: str) -> str:
    text = DEPLOY_DOC.read_text(encoding="utf-8")
    match = re.search(rf"^#{{2,4}} {re.escape(heading)}$", text, re.MULTILINE)
    assert match, heading
    return re.split(r"^#{2,4} ", text[match.end() :], maxsplit=1, flags=re.MULTILINE)[0]


def _shell_blocks(heading: str) -> list[str]:
    blocks = re.findall(
        r"^```(?:bash|sh)\n(.*?)^\s*```",
        _section(heading),
        re.MULTILINE | re.DOTALL,
    )
    assert blocks, heading
    return blocks


def _commands(heading: str) -> str:
    blocks = _shell_blocks(heading)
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


def test_custom_ca_setup_precedes_migrations_and_manifest() -> None:
    guide = DEPLOY_DOC.read_text(encoding="utf-8")
    setup = _section("Custom CA certificates (optional)")
    for name in ("PIPELINE_CA_BUNDLE", "DIRECTORY_LOOKUP_CA_BUNDLE"):
        assert name in setup
        assert f"-E {name}" in _section("3. Register the server and publish")
    assert guide.index(setup) < guide.index("run-workbench.sh migrate")
    assert guide.index(setup) < guide.index("python -m app migrate")
    bundle = _section("Prepare and inspect a Connect bundle")
    assert bundle.index("#custom-ca-certificates-optional") < bundle.index(
        "rsconnect write-manifest"
    )
    assert "#custom-ca-certificates-optional" in _section("Prepare a maintenance checkout")


@pytest.mark.parametrize("mode", ["workbench", "local_password", "trusted_header"])
def test_posit_examples_pass_startup_validation(tmp_path: Path, monkeypatch, mode: str) -> None:
    def examples(heading: str) -> list[str]:
        return re.findall(r"^```dotenv\n(.*?)^```", _section(heading), re.MULTILINE | re.DOTALL)

    monkeypatch.chdir(tmp_path)
    recipe = (
        _section("Generate application secrets").split("<<'SECRETS'\n")[1].split("\nSECRETS")[0]
    )
    subprocess.run([sys.executable, "-c", recipe], check=True)
    env = tmp_path / ".env"
    assert env.stat().st_mode & 0o077 == 0
    shared = env.read_text() + examples("Add the shared settings")[0]
    workbench = examples("1. Configure the session")[0]
    connect, passwords, proxy = examples("1. Configure Connect values")
    config = {
        "workbench": workbench,
        "local_password": connect + passwords,
        "trusted_header": connect + proxy,
    }[mode]
    (tmp_path / "deployment/spool").mkdir(parents=True)
    values = dict(line.split("=", 1) for line in shlex.split(shared + config))
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    if mode == "workbench":
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://workbench.example.gov/s/test/p/8765")
    settings = Settings()
    assert settings.data_mover_mode == "real"
    assert settings.is_production == (mode != "workbench")
    if mode == "workbench":
        return

    assert settings.authentication_mode == mode
    assert settings.trusted_proxy_ip_set
    # Exercise the documented Bash branch without contacting Connect or registering a server.
    publish = _shell_blocks("3. Register the server and publish")[-1]
    result = subprocess.run(
        ["/bin/bash", "-eu", "-c", 'rsconnect() { printf "%s\\n" "$@"; }\n' + publish],
        env={**values, "bundle_dir": str(tmp_path), "PATH": ""},
        check=True,
        text=True,
        capture_output=True,
    )
    args = result.stdout.splitlines()
    assert args[:2] == ["deploy", "manifest"]
    assert args[-1] == str(tmp_path / "manifest.json")
    published = [args[i + 1] for i, arg in enumerate(args) if arg == "-E"]
    assert sorted(published) == sorted(values)
    assert "TRUSTED_PROXY_IPS" in published
    assert ("TRUSTED_IDENTITY_HEADER" in published) == (mode == "trusted_header")
    assert ("PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED" in published) == (mode == "local_password")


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
