"""Desktop Chromium regressions exercising a real, disposable demo server."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time

import httpx2
import pytest
from playwright.sync_api import expect, sync_playwright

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


def test_desktop_connection_diagnostics_and_transfer(demo_server, tmp_path) -> None:
    """Verify actual swaps, visibility controls, layout, reports, and transfer progress."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=demo_server)
        page = context.new_page()
        page.set_default_timeout(15000)
        errors: list[str] = []
        failed_responses: list[int] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "response",
            lambda response: (
                failed_responses.append(response.status) if response.status >= 500 else None
            ),
        )
        try:
            page.goto(demo_server + "/login")
            page.locator("[name=email]").fill("admin@example.gov")
            page.locator("[name=password]").fill(SYSTEM_PASSWORD)
            page.get_by_role("button", name="Continue to workspace").click()
            page.wait_for_url(lambda url: not url.endswith("/login"))
            page.goto(demo_server + "/security")
            # Capture current administrator documentation views only from the isolated demo.
            assert (
                "Transfers are simulated" in page.locator("footer.hedron-app-footer").inner_text()
            )
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
                for provider in ("mss", "mcscop", "postgres", "databricks"):
                    card = page.locator(f"#secret-slot-{provider}")
                    expect(card.locator("input[data-credential-reveal-input]")).to_have_value("")
                    expect(card.locator("[data-credential-reveal-entered]")).to_be_disabled()
                    if provider in {"mss", "mcscop"}:
                        profile = card.locator("[name=ca_profile]").bounding_box()
                        date = card.locator("[name=token_expires_at]").bounding_box()
                        assert profile and date and abs(profile["y"] - date["y"]) <= 3
                expect(
                    page.get_by_text(
                        "Saved values stay hidden; enter only the fields you want to change."
                    ).first
                ).to_be_visible()
                suffix = "" if theme == "dark" else "-light"
                page.screenshot(
                    path=str(tmp_path / f"connection-credentials{suffix}.jpg"),
                    full_page=True,
                    type="jpeg",
                    quality=92,
                    animations="disabled",
                )
                page.goto(demo_server + "/admin/diagnostics")
                expect(
                    page.get_by_text(
                        "If your Databricks connection allows automatic startup", exact=False
                    )
                ).to_be_visible()
                expect(page.get_by_text("Preview an approved diagnostic target")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
                page.screenshot(
                    path=str(tmp_path / f"live-diagnostics{suffix}.jpg"),
                    full_page=True,
                    type="jpeg",
                    quality=92,
                    animations="disabled",
                )
                page.goto(demo_server + "/security")
            card = page.locator("#secret-slot-postgres")
            card.locator("[name=sslmode]").select_option("verify-full")
            card.locator("[name=connect_timeout]").fill("30")
            with page.expect_response(
                lambda r: (
                    r.request.method == "POST" and r.url.endswith("/security/secrets/postgres")
                )
            ) as rejected:
                card.get_by_role("button", name="Save changes", exact=True).click()
            assert rejected.value.status == 400
            expect(
                card.get_by_text(
                    "Changing the connection server or TLS trust settings", exact=False
                ).first
            ).to_be_visible()
            expect(card.locator("[name=sslmode]")).to_have_value("verify-full")
            expect(card.locator("[name=connect_timeout]")).to_have_value("30")
            password = card.locator("[name=password]")
            toggle = card.locator("#postgres-password-visibility")
            expect(password).to_have_value("")
            expect(toggle).to_be_disabled()
            password.fill("synthetic-browser-password")
            expect(toggle).to_be_enabled()
            toggle.click()
            expect(password).to_have_attribute("type", "text")
            password.fill("")
            expect(password).to_have_attribute("type", "password")
            expect(toggle).to_be_disabled()
            password.fill("fake-postgres-password-for-demo-only")
            with page.expect_response(
                lambda r: (
                    r.request.method == "POST" and r.url.endswith("/security/secrets/postgres")
                )
            ) as corrected:
                card.get_by_role("button", name="Save changes", exact=True).click()
            assert corrected.value.status == 200
            expect(password).to_have_value("")
            foundry = page.locator("#secret-slot-mss")
            foundry.locator("[name=token_expires_at]").fill("2035-01-02T12:00")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/security/secrets/mss")
            ) as expiry:
                foundry.get_by_role("button", name="Save changes", exact=True).click()
            assert expiry.value.status == 200
            expect(foundry.get_by_text("Clear entered expiry", exact=True)).to_be_visible()
            profile = foundry.locator("[name=ca_profile]").bounding_box()
            date = foundry.locator("[name=token_expires_at]").bounding_box()
            assert profile and date and abs(profile["y"] - date["y"]) <= 3
            page.goto(demo_server + "/admin/diagnostics")
            page.get_by_role("button", name="Run connection checks").click()
            expect(page.locator("#diagnostic-announcement")).to_contain_text(
                "Connection checks succeeded", timeout=15000
            )
            expect(page.get_by_role("button", name="Run connection checks")).to_be_enabled()
            preview = page.get_by_role("textbox", name="Support report preview")
            expect(preview).to_be_visible()
            expect(preview).to_have_attribute("readonly", "")
            canonical_report = preview.input_value()
            assert canonical_report.endswith("\n")
            assert "Report format: report-v1" in canonical_report
            assert "Mode: demo" in canonical_report and "Run status: succeeded" in canonical_report
            assert "Fixture: not applicable (no linked transfer)" in canonical_report
            copy = page.get_by_role("button", name="Copy report")
            expect(copy).to_be_visible()
            copy.click()
            expect(page.get_by_role("button", name="Report copied")).to_be_visible()
            assert page.evaluate("navigator.clipboard.readText()") == canonical_report
            with page.expect_download() as downloaded:
                page.get_by_role("link", name="Download report").click()
            assert downloaded.value.suggested_filename == "data-mover-readiness-report.txt"
            assert downloaded.value.path().read_bytes() == canonical_report.encode("utf-8")
            report_url = page.url
            # Simulate denied clipboard access; the browser must select the existing preview.
            page.reload()
            expect(preview).to_have_value(canonical_report)
            page.evaluate(
                "Object.defineProperty(navigator, 'clipboard', {configurable:true,value:{writeText:() => Promise.reject(new DOMException('Denied', 'NotAllowedError'))}})"
            )
            page.get_by_role("button", name="Copy report").click()
            expect(page.locator("#diagnostic-announcement")).to_contain_text(
                "Clipboard access is unavailable"
            )
            expect(preview).to_be_focused()
            assert preview.evaluate(
                "(el) => el.selectionStart === 0 && el.selectionEnd === el.value.length"
            )
            assert preview.input_value() == canonical_report
            # Both desktop themes preserve the exact selectable text and layout.
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.goto(report_url)
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                expect(preview).to_have_value(canonical_report)
                assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
                assert page.locator("#diagnostic-report-fallback").count() == 1
            no_js = browser.new_context(
                java_script_enabled=False,
                storage_state=context.storage_state(),
                viewport={"width": 1280, "height": 900},
            )
            try:
                native = no_js.new_page()
                native.goto(report_url)
                native_preview = native.get_by_role("textbox", name="Support report preview")
                expect(native_preview).to_be_visible()
                expect(native_preview).to_have_value(canonical_report)
                with native.expect_download() as native_download:
                    native.get_by_role("link", name="Download report").click()
                assert native_download.value.path().read_bytes() == canonical_report.encode("utf-8")
            finally:
                no_js.close()
            page.goto(demo_server + "/pipeline?configure=true")
            expect(page.get_by_text("Source route", exact=True)).to_be_visible()
            page.locator("[name=pipeline_name]").fill("Browser regression route")

            def choose(name: str, value: str) -> None:
                control = page.locator(f"[name={name}]")
                if control.input_value() == value:
                    return
                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/pipeline/preview")
                ) as preview:
                    if control.evaluate("(element) => element.tagName") == "SELECT":
                        control.select_option(value)
                    else:
                        control.fill(value)
                        control.press("Tab")
                assert preview.value.status == 200
                page.locator(".htmx-request").first.wait_for(state="hidden")
                expect(control).to_have_value(value)

            choose("source_provider", "mss")
            expect(page.locator("input[name=source_schema]")).to_be_visible()
            choose("source_schema", "ri.foundry.main.dataset.demo-operations")
            choose("source_table", "mission_orders.parquet")
            choose("destination_provider", "postgres")
            choose("destination_schema", "public")
            choose("destination_table", "mission_orders")
            choose("write_mode", "append")
            page.get_by_role("button", name="Save and Run", exact=True).click()
            expect(page.locator("#pipeline-run-monitor")).to_contain_text(
                "Transfer succeeded.", timeout=45000
            )
            old_run_id = page.evaluate("new URL(location.href).searchParams.get('run_id')")
            assert old_run_id
            # A completed run must not steal focus from an explicit new route.
            page.goto(demo_server + "/pipeline")
            page.get_by_role("tab", name="Route setup").click()
            page.get_by_role("button", name="Configure route").click()
            expect(page.get_by_role("tab", name="Route setup")).to_have_attribute(
                "aria-selected", "true"
            )
            expect(page.locator("#pipeline-form")).to_be_visible()
            workflow = page.locator("#pipeline-workflow-status")
            expect(workflow).to_contain_text("In progress")
            expect(workflow).to_contain_text("Next")
            expect(workflow).not_to_contain_text("Succeeded")
            # A real late status fragment from the old run must not restore its summary.
            page.evaluate(
                "(url) => htmx.ajax('GET', url, {target: '#pipeline-run-monitor', swap: 'outerHTML'})",
                f"/pipeline/runs/{old_run_id}/status",
            )
            expect(workflow).to_have_attribute("data-new-route", "true")
            expect(workflow).not_to_contain_text("Succeeded")
            page.screenshot(path=str(tmp_path / "configure-after-transfer.png"), full_page=True)

            # Correcting a rejected CSV replaces its earlier transient notification.
            choose("source_provider", "csv")
            csv_scope = page.locator('#hedron-toast [data-toast-scope="csv-inspection"]')
            page.locator('input[name="csv_file"]').set_input_files(
                {"name": "bad.csv", "mimeType": "text/csv", "buffer": b"id,id\n1,2\n"}
            )
            expect(csv_scope).to_contain_text("column names must be unique")
            expect(page.locator("#pipeline-csv-upload-state")).to_contain_text("Scan failed")
            page.locator(".htmx-request, .htmx-settling").first.wait_for(state="hidden")
            page.locator('input[name="csv_file"]').set_input_files(
                {"name": "corrected.csv", "mimeType": "text/csv", "buffer": b"id,label\n1,alpha\n"}
            )
            expect(csv_scope).to_have_count(1)
            expect(csv_scope).to_contain_text("Scanned corrected.csv")
            expect(page.locator("#hedron-toast")).not_to_contain_text("column names must be unique")
            expect(page.locator("#pipeline-csv-upload-state")).to_contain_text("Scan complete")
            expect(
                page.get_by_text("Source and destination connections are ready.", exact=False)
            ).to_be_visible()
            page.locator(".htmx-request, .htmx-settling").first.wait_for(state="hidden")
            page.screenshot(path=str(tmp_path / "csv-corrected-feedback.png"), full_page=True)

            # Rapid health checks identify the provider while replacing only
            # the previous health-check toast, not other independent feedback.
            page.goto(demo_server + "/security")
            page.get_by_role("tab", name="Status", exact=True).click()
            health_scope = page.locator('#hedron-toast [data-toast-scope^="connection-health:"]')
            for i, provider in enumerate(("MSS", "MCS-COP", "PostgreSQL", "Databricks")):
                page.get_by_role("button", name="Test connection", exact=True).nth(i).click()
                expect(health_scope).to_have_count(1)
                expect(health_scope).to_contain_text(provider + ": Connection is ready.")
                page.locator(".htmx-request, .htmx-settling").first.wait_for(state="hidden")
            page.screenshot(path=str(tmp_path / "connection-health-feedback.png"), full_page=True)
            expect(health_scope).to_have_count(0, timeout=6000)
            # An incomplete MSS check is independent of the next Databricks result.
            page.get_by_role("tab", name="Credentials", exact=True).click()
            mss = page.locator("#secret-slot-mss")
            mss.locator('[name="clear_dataset_rid"]').check()
            mss.get_by_role("button", name="Save changes", exact=True).click()
            page.locator(".htmx-request, .htmx-settling").first.wait_for(state="hidden")
            page.get_by_role("tab", name="Status", exact=True).click()
            page.locator("#test-connection-mss").click()
            warning = page.locator('[data-toast-scope="connection-health:mss"]')
            expect(warning).to_contain_text("MSS:")
            expect(warning).to_have_class(re.compile("hedron-toast-warning"))
            page.locator(".htmx-request, .htmx-settling").first.wait_for(state="hidden")
            page.locator("#test-connection-databricks").click()
            expect(
                page.locator('[data-toast-scope="connection-health:databricks"]')
            ).to_contain_text("Databricks: Connection is ready.")
            expect(warning).to_be_visible()
            page.screenshot(
                path=str(tmp_path / "connection-independent-feedback.png"), full_page=True
            )
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.goto(demo_server + "/admin/users")
                own_row = page.get_by_role("row").filter(has_text="admin@example.gov")
                expect(own_row.get_by_text("Current account", exact=True)).to_be_visible()
                expect(own_row.get_by_role("button", name="Disable")).to_have_count(0)
                assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
                suffix = "" if theme == "dark" else "-light"
                page.screenshot(
                    path=str(tmp_path / f"team{suffix}.jpg"),
                    full_page=True,
                    type="jpeg",
                    quality=92,
                    animations="disabled",
                )

            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.goto(
                    demo_server + "/admin/audit?event_type=pipeline.run.completed&outcome=success"
                )
                expect(page.locator("#audit-results-region")).to_contain_text(
                    "pipeline.run.completed"
                )
                expect(page.get_by_text("Errors only", exact=True)).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
                suffix = "" if theme == "dark" else "-light"
                page.screenshot(
                    path=str(tmp_path / f"audit-activity{suffix}.jpg"),
                    full_page=True,
                    type="jpeg",
                    quality=92,
                    animations="disabled",
                )
            assert not errors, errors
            assert not failed_responses, failed_responses
        except Exception:
            # Do not capture a page with a credential typed into a visible input.
            for field in page.locator("input[data-credential-reveal-input]").all():
                field.fill("")
            page.screenshot(path=str(tmp_path / "desktop-failure.png"), full_page=True)
            raise
        finally:
            browser.close()


def test_desktop_smoke_transfer(demo_server, tmp_path):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=demo_server)
        page = context.new_page()
        try:
            page.goto(demo_server + "/login")
            page.locator("[name=email]").fill("admin@example.gov")
            page.locator("[name=password]").fill(SYSTEM_PASSWORD)
            page.get_by_role("button", name="Continue to workspace").click()
            page.wait_for_url(lambda url: not url.endswith("/login"))
            page.goto(demo_server + "/admin/diagnostics")
            page.get_by_role("button", name="Create preview").click()
            expect(page.get_by_role("button", name="Accept this preview")).to_be_visible()
            page.get_by_role("button", name="Accept this preview").click()
            launch = page.get_by_role("button", name="Run CSV to PostgreSQL smoke transfer")
            expect(launch).to_be_visible()
            page.get_by_text("Preview an approved diagnostic target", exact=True).locator(
                ".."
            ).screenshot(path=str(tmp_path / "smoke-preview.png"), animations="disabled")
            launch.click()
            expect(page.locator("#diagnostic-announcement")).to_contain_text(
                "Smoke transfer succeeded", timeout=30000
            )
            preview = page.get_by_role("textbox", name="Support report preview")
            expect(preview).to_be_visible()
            expect(page.get_by_text("Scratch cleanup: removed.", exact=True)).to_be_visible()
            expect(
                page.get_by_text(
                    "Readback: verified · expected rows: 6 · observed rows: 6", exact=True
                )
            ).to_be_visible()
            canonical = preview.input_value()
            assert "Diagnostic readback: verified" in canonical
            assert "expected rows: 6; observed destination rows: 6" in canonical
            assert "resource state: removed" in canonical
            with page.expect_download() as download:
                page.get_by_role("link", name="Download report").click()
            assert download.value.path().read_text() == canonical
            page.get_by_role("button", name="Copy report").click()
            assert page.evaluate("navigator.clipboard.readText()") == canonical
            run_url = page.url
            page.reload()
            expect(preview).to_have_value(canonical)
            assert page.url == run_url
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                expect(preview).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                page.locator("#diagnostic-run").screenshot(
                    path=str(tmp_path / f"smoke-result-{theme}.png"), animations="disabled"
                )
        finally:
            browser.close()


def test_desktop_route_matrix(demo_server, tmp_path):
    """Run a seeded policy with the actual admin preview, worker, and report UI."""
    import os
    from pathlib import Path

    output = Path(os.environ.get("DATA_MOVER_MATRIX_CAPTURE_DIR", str(tmp_path)))
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=demo_server)
        page = context.new_page()
        try:
            page.goto(demo_server + "/login")
            page.locator("[name=email]").fill("admin@example.gov")
            page.locator("[name=password]").fill(SYSTEM_PASSWORD)
            page.get_by_role("button", name="Continue to workspace").click()
            page.wait_for_url(lambda url: not url.endswith("/login"))
            page.goto(demo_server + "/admin/diagnostics")
            plan = page.locator("#diagnostic-matrix-setup")
            expect(plan).to_be_visible()
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                expect(plan).to_be_visible()
                suffix = "" if theme == "dark" else "-light"
                page.screenshot(
                    path=str(output / f"live-diagnostics{suffix}.jpg"),
                    type="jpeg",
                    quality=88,
                    full_page=True,
                    animations="disabled",
                )
            selection = page.locator("#diagnostic-matrix-selection")
            reference = page.locator("#diagnostic-matrix-reference")
            subset = plan.get_by_text("Optional: choose a smaller case subset")
            subset.click()
            append_case = plan.locator("[value='matrix.csv.postgres.append']")
            expect(reference).to_be_hidden()
            expect(append_case).to_be_disabled()
            expect(plan.locator('input[name="case_ids"]:enabled')).to_have_count(4)
            plan.screenshot(
                path=str(output / "diagnostic-matrix-fanout-choices.png"), animations="disabled"
            )
            selection.select_option("remote")
            expect(reference).to_be_visible()
            reference.select_option("postgres")
            expect(plan.locator('input[name="case_ids"]:enabled')).to_have_count(4)
            expect(plan.locator("[value='matrix.mss.postgres.create']")).to_be_visible()
            expect(append_case).to_be_disabled()
            plan.screenshot(
                path=str(output / "diagnostic-matrix-reference-choices.png"), animations="disabled"
            )
            selection.select_option("full")
            expect(reference).to_be_hidden()
            expect(append_case).to_be_enabled()
            append_case.check()
            selection.select_option("fanout")
            expect(append_case).not_to_be_checked()
            expect(append_case).to_be_disabled()
            case_scope = page.locator("#diagnostic-matrix-case-scope")
            expect(case_scope).to_have_value("subset")
            assert case_scope.evaluate("(element) => !element.checkValidity()")
            case_scope.select_option("all")
            assert case_scope.evaluate("(element) => element.checkValidity()")
            selection.select_option("full")
            expect(plan.locator('input[name="case_ids"]:enabled')).to_have_count(55)
            plan.locator("[value='matrix.csv.postgres.append']").check()
            plan.locator("[value='matrix.csv.mss.replace']").check()
            plan.get_by_role("button", name="Preview route matrix").click()
            expect(plan.get_by_text("1 bound · 1 unavailable · 53 not selected")).to_be_visible()
            expect(plan.get_by_text("Seed, verify, then write", exact=False)).to_be_visible()
            plan.get_by_role("button", name="Accept route plan").click()
            expect(plan.get_by_role("button", name="Run accepted route matrix")).to_be_visible()
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                expect(plan.get_by_role("button", name="Run accepted route matrix")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                plan.screenshot(
                    path=str(output / f"diagnostic-matrix-preview-{theme}.png"),
                    animations="disabled",
                )
            plan.get_by_role("button", name="Run accepted route matrix").click()
            report = page.get_by_role("textbox", name="Support report preview")
            expect(report).to_be_visible(timeout=45000)
            canonical = report.input_value()
            assert "Suite version: route-matrix-v1" in canonical
            assert "matrix_seed_verified" in canonical
            assert "matrix_transfer_verified" in canonical
            assert "expected rows: 8; observed destination rows: 8" in canonical
            assert "dm_diag_" not in canonical
            assert "matrix.csv.mss.replace]: blocked" in canonical
            with page.expect_download() as download:
                page.get_by_role("link", name="Download report").click()
            assert download.value.path().read_text() == canonical
            page.get_by_role("button", name="Copy report").click()
            assert page.evaluate("navigator.clipboard.readText()") == canonical
            for width, height, theme in ((1440, 1000, "dark"), (1280, 900, "light")):
                context.add_cookies(
                    [{"name": "data_mover_color_mode", "value": theme, "url": demo_server}]
                )
                page.set_viewport_size({"width": width, "height": height})
                page.reload()
                expect(report).to_have_value(canonical)
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                page.locator("#diagnostic-run").screenshot(
                    path=str(output / f"diagnostic-matrix-result-{theme}.png"),
                    animations="disabled",
                )
                page.locator("#diagnostic-checks").screenshot(
                    path=str(output / f"diagnostic-matrix-checks-{theme}.png"),
                    animations="disabled",
                )

            # The server independently validates the native form, even when
            # JavaScript is unavailable, and preserves the compatible draft.
            native = browser.new_context(
                java_script_enabled=False,
                storage_state=context.storage_state(),
                viewport={"width": 1280, "height": 900},
            )
            try:
                native_page = native.new_page()
                native_page.goto(demo_server + "/admin/diagnostics")
                native_plan = native_page.locator("#diagnostic-matrix-setup")
                native_plan.get_by_text("Optional: choose a smaller case subset").click()
                native_plan.locator("[value='matrix.csv.postgres.append']").check()
                native_plan.locator("[value='matrix.csv.postgres.create']").check()
                with native_page.expect_response(
                    lambda r: (
                        r.request.method == "POST"
                        and r.url.endswith("/admin/diagnostics/matrix/preview")
                    )
                ) as rejected:
                    native_plan.get_by_role("button", name="Preview route matrix").click()
                assert rejected.value.status == 303
                native_page.wait_for_url(lambda url: "/admin/diagnostics?matrix_draft=" in url)
                ref = rejected.value.headers["x-support-reference"]
                expect(native_page.locator("#side-nav")).to_be_visible()
                expect(native_plan.get_by_text(f"Reference: {ref}", exact=True)).to_be_visible()
                expect(native_plan.locator('[name="case_scope"]')).to_have_value("subset")
                expect(
                    native_plan.get_by_text("Some selected cases are not available", exact=False)
                ).to_be_visible()
                expect(native_plan.locator("[value='matrix.csv.postgres.create']")).to_be_checked()
                expect(
                    native_plan.locator("[value='matrix.csv.postgres.append']")
                ).not_to_be_checked()
                current_url = native_page.url
                with native_page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/preferences/theme")
                ) as themed:
                    native_page.get_by_role("button", name="Apply mode").click()
                assert themed.value.status == 303
                native_page.wait_for_url(current_url, wait_until="load")
                expect(native_plan.get_by_text(f"Reference: {ref}", exact=True)).to_be_visible()
                expect(native_plan.locator("[value='matrix.csv.postgres.create']")).to_be_checked()
                native_page.screenshot(
                    path=str(output / "diagnostic-matrix-inline-error.png"),
                    full_page=True,
                    animations="disabled",
                )
            finally:
                native.close()
        finally:
            browser.close()
