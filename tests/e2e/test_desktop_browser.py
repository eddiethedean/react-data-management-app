"""Desktop Chromium regressions exercising a real, disposable demo server."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx2
import pytest
from playwright.sync_api import Page, Route, expect, sync_playwright

from tests.test_integration_system import (
    ISOLATED_CLI,
    PROJECT_ROOT,
    SYSTEM_PASSWORD,
    _free_port,
    _run_cli,
    _system_environment,
)

pytestmark = pytest.mark.desktop_browser


@pytest.fixture()
def demo_server(tmp_path):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = _system_environment(tmp_path, port)
    env["ADMIN_BOOTSTRAP_PASSWORD"] = SYSTEM_PASSWORD
    env["PIPELINE_BACKGROUND_POLL_SECONDS"] = "0.5"
    env["PIPELINE_SPOOL_ROOT"] = str(tmp_path / "spool")
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from app.services.diagnostic_scratch import endpoint_fingerprint

    env["DIAGNOSTIC_SCRATCH_APPROVALS"] = json.dumps(
        [
            {
                "approval_id": "demo-postgres-scratch",
                "provider": "postgres",
                "endpoint_fingerprint": endpoint_fingerprint(
                    "postgres", DEMO_CONNECTION_CREDENTIALS["postgres"]
                ),
                "namespace": {"schema": "staging"},
                "write_modes": ["create", "append", "upsert", "replace"],
                "matrix": {"allow_recreate": True},
                "cleanup": "automatic",
            }
        ]
    )
    (tmp_path / "spool").mkdir()
    _run_cli(env, "migrate")
    _run_cli(
        env,
        "create-admin",
        "--email",
        "admin@example.gov",
        "--password-env",
        "ADMIN_BOOTSTRAP_PASSWORD",
    )
    _run_cli(env, "seed-demo-connections", "--email", "admin@example.gov")
    log_path = tmp_path / "server.log"
    with log_path.open("w") as log:
        server = subprocess.Popen(
            [
                sys.executable,
                "-c",
                ISOLATED_CLI,
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx2.Client(base_url=base, trust_env=False) as client:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        pytest.fail("Demo server exited before readiness: " + log_path.read_text())
                    try:
                        if client.get("/health", timeout=1).status_code == 200:
                            break
                    except httpx2.HTTPError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail("Demo server did not become ready: " + log_path.read_text())
            yield base
        finally:
            if server.poll() is None:
                server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)


def _react_login(page: Page, demo_server: str) -> None:
    page.set_default_timeout(10000)
    page.goto(f"{demo_server}/pipeline")
    page.get_by_label("Email address").fill("admin@example.gov")
    page.get_by_label("Password").fill(SYSTEM_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", name="Pipelines", exact=True)).to_be_visible()


def test_react_desktop_discards_review_for_previous_source(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()

        source = page.locator(".route-card").first
        provider = source.get_by_label("Provider")
        provider.select_option("postgres")
        source.get_by_role("button", name="Load Schema").click()
        source.get_by_label("Schema").select_option("public")
        table = source.get_by_label("Table")
        table.select_option("asset_inventory")
        table.select_option("")
        expect(table).to_have_value("")
        review = source.get_by_role("button", name="Review source schema")
        expect(review).to_be_disabled()
        table.select_option("asset_inventory")

        held: list[Route] = []
        scan_url = "**/api/ui/v1/catalog/postgres/scan"
        page.route(scan_url, lambda route: held.append(route), times=1)
        with page.expect_request(scan_url):
            review.click()
        expect(source.get_by_role("button", name="Reviewing…")).to_be_disabled()
        provider.select_option("databricks")
        expect(review).to_be_disabled()

        with page.expect_request_finished(
            lambda request: request.url.endswith("/catalog/postgres/scan")
        ):
            held[0].fulfill(
                json={"items": [{"detector": "review_fixture", "column": "old_column", "count": 1}]}
            )
        # Let the browser process the scan payload and any resulting React render.
        page.evaluate(
            "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
        )
        expect(
            page.get_by_role("heading", name="Schema and sensitive-data findings")
        ).to_have_count(0)
        expect(provider).to_have_value("databricks")


def test_react_desktop_transfer_stages_and_reopened_history(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(
            viewport={"width": 1440, "height": 1000}, timezone_id="America/New_York"
        )
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Desktop CSV transfer")
        source, destination = page.locator(".route-card").all()
        source.get_by_label("Provider").select_option("csv")
        source.locator("input[type=file]").set_input_files(
            {
                "name": "desktop.csv",
                "mimeType": "text/csv",
                "buffer": b"id,region\n1,west\n2,east\n",
            }
        )
        source.get_by_role("button", name="Review source schema").click()
        expect(
            page.get_by_text("Review complete. No sensitive-data findings were detected.")
        ).to_be_visible()

        destination.get_by_label("Provider").select_option("postgres")
        destination.get_by_role("button", name="Load Schema").click()
        destination.get_by_label("Schema").select_option("public")
        destination.get_by_label("Table").select_option("__new__")
        destination.get_by_label("New table name").fill("desktop_react_transfer")
        page.get_by_role("button", name="Save pipeline").click()

        pipeline = page.get_by_role("row").filter(has_text="Desktop CSV transfer")
        pipeline.get_by_role("button", name="Run", exact=True).click()
        stages = page.get_by_role("list", name="Transfer stages")
        expect(stages.locator('[aria-current="step"]')).to_be_visible()
        monitor = page.locator(".run-panel")
        expect(monitor.get_by_role("heading", name="succeeded", exact=True)).to_be_visible(
            timeout=15000
        )
        expect(stages.locator('[data-state="complete"]')).to_have_count(5)
        expect(monitor.locator(".metric").filter(has_text="Verification")).to_contain_text("Exact")
        monitor.get_by_text("Run schema and row counts", exact=True).click()
        expect(monitor.get_by_role("table", name="Source schema")).to_contain_text("region")
        expect(monitor.get_by_role("table", name="Destination schema", exact=True)).to_contain_text(
            "region"
        )
        expect(monitor.locator(".run-count-evidence")).to_contain_text("Observed change")

        run_url = page.url
        assert "run_id=" in run_url
        history = page.get_by_role("heading", name="Recent transfers")
        expect(history).to_be_visible()
        held: list[Route] = []
        page.route("**/api/ui/v1/pipelines", lambda route: held.append(route), times=1)

        # A run can be restored before the separate saved pipeline list returns.
        page.reload()
        expect(monitor.get_by_role("heading", name="succeeded", exact=True)).to_be_visible()
        expect(history).to_have_count(0)
        held[0].continue_()
        expect(history).to_be_visible()
        expect(page.locator(".history-panel")).to_contain_text("Desktop CSV transfer")
        assert page.url == run_url

        run_id = run_url.split("run_id=", 1)[1]
        wire_timestamp = page.request.get(f"{demo_server}/api/ui/v1/runs/{run_id}").json()["run"][
            "queued_at"
        ]
        instant = datetime.fromisoformat(wire_timestamp)
        assert instant.tzinfo == UTC
        localized = page.evaluate("(time) => new Date(time).toLocaleString()", wire_timestamp)
        expect(monitor.locator(".metric").filter(has_text="Queued")).to_contain_text(localized)

        # Bookmarked URLs from the rollout still open the same React run.
        run_detail = page.request.get(f"{demo_server}/api/ui/v1/runs/{run_id}").json()["run"]
        page.goto(f"{run_url}&legacy=1")
        expect(page.get_by_text("Run schema and row counts", exact=True)).to_be_visible()
        page.goto(f"{demo_server}/pipeline?pipeline_id={run_detail['pipeline_id']}")
        expect(history).to_be_visible()
        expect(page.locator(".history-panel")).to_contain_text("Desktop CSV transfer")
        page.goto(run_url)
        expect(monitor.get_by_role("heading", name="succeeded", exact=True)).to_be_visible()

        # A cancelled run uses its persisted outcome instead of the completion steps.
        pipeline.get_by_role("button", name="Run", exact=True).click()
        monitor.get_by_role("button", name="Request cancellation").click()
        expect(monitor.get_by_role("heading", name="cancelled", exact=True)).to_be_visible(
            timeout=15000
        )
        expect(stages).to_have_count(0)
        expect(monitor.locator(".metric").filter(has_text="Verification")).to_contain_text(
            "Not completed"
        )


def test_react_desktop_inline_audit_and_account_feedback(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(
            viewport={"width": 1280, "height": 800}, user_agent="Chromium " + "desktop " * 40
        )
        _react_login(page, demo_server)
        page.get_by_role("link", name="Manage connections").click()
        expect(page.get_by_role("heading", name="Connections", exact=True)).to_be_visible()
        expect(page).to_have_url(f"{demo_server}/security")

        page.goto(f"{demo_server}/admin/audit")
        event = page.get_by_role("row").filter(has=page.get_by_role("button", name="Details")).first
        event.get_by_role("button", name="Details").press("Enter")
        heading = event.locator("xpath=following-sibling::tr[1]").get_by_role(
            "heading", name="Event details"
        )
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()
        expect(event.get_by_role("button", name="Close details")).to_have_attribute(
            "aria-expanded", "true"
        )
        event.get_by_role("button", name="Close details").click()
        expect(heading).to_have_count(0)

        page.goto(f"{demo_server}/profile")
        current = page.locator(".session-name").filter(has_text="This device")
        expect(current.get_by_text("This device", exact=True)).to_be_in_viewport()
        assert current.evaluate(
            "(row) => row.lastElementChild.getBoundingClientRect().right <= row.getBoundingClientRect().right + 1"
        )

        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Welcome back")).to_be_visible()
        page.goto(f"{demo_server}/password/reset?token=desktop-test-placeholder")
        page.get_by_label("New password", exact=True).fill("Desktop-48!New-Password")
        confirmation = page.get_by_label("Confirm password", exact=True)
        confirmation.fill("Desktop-48!Mismatched")
        page.get_by_role("button", name="Update password").click()
        expect(page.get_by_role("alert")).to_have_text("Passwords do not match.")
        expect(confirmation).to_be_focused()
        expect(confirmation).to_have_attribute("aria-invalid", "true")
        confirmation.fill("Desktop-48!New-Password")
        expect(page.get_by_role("alert")).to_have_count(0)
