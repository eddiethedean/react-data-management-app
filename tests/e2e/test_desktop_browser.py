"""Desktop Chromium regressions exercising a real, disposable demo server."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile
from urllib.parse import parse_qs, urlparse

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


@pytest.fixture(scope="session")
def demo_database_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Seed once per worker. The CLI processes exit before tests copy the database."""
    template = tmp_path_factory.mktemp("browser-template")
    env = _system_environment(template, _free_port())
    env["ADMIN_BOOTSTRAP_PASSWORD"] = SYSTEM_PASSWORD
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
    return template / "system.db"


@pytest.fixture()
def demo_server(tmp_path, demo_database_template):
    copyfile(demo_database_template, tmp_path / "system.db")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = _system_environment(tmp_path, port)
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


def _answer(page: Page, action: str) -> None:
    """Pick a button in the open confirmation dialog."""
    dialog = page.locator("dialog[open]")
    dialog.get_by_role("button", name=action, exact=True).click()
    expect(dialog).to_have_count(0)


def test_react_desktop_discards_review_for_previous_source(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()

        source = page.locator(".route-card").first
        provider = source.get_by_label("Provider")
        provider.select_option("postgres")
        source.get_by_role("combobox", name="Schema").select_option("public")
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


def test_react_edit_preserves_saved_actions_until_explicitly_cleared(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Saved decisions")
        source, destination = page.locator(".route-card").all()
        source.get_by_label("Provider").select_option("postgres")
        source.get_by_role("combobox", name="Schema").select_option("public")
        source.get_by_label("Table").select_option("asset_inventory")
        base_api = f"{demo_server}/api/ui/v1"
        page.route(
            f"{base_api}/catalog/postgres/scan",
            lambda route: route.fulfill(
                json={
                    "items": [
                        {"detector": "ssn", "column": "unit_name", "count": "1"},
                        {"detector": "ssn", "column": "score", "count": "1"},
                    ]
                }
            ),
            times=1,
        )
        source.get_by_role("button", name="Review source schema").click()
        unit = page.locator(".finding-row").filter(has_text="unit_name")
        score = page.locator(".finding-row").filter(has_text="score")
        unit.get_by_label("Action").select_option("hash")
        score.get_by_label("Action").select_option("remove")
        destination.get_by_label("Provider").select_option("postgres")
        destination.get_by_role("combobox", name="Schema").select_option("public")
        destination.get_by_label("Table").select_option("__new__")
        destination.get_by_label("New table name").fill("saved_decisions")
        page.get_by_role("button", name="Save pipeline").click()

        page.get_by_role("row").filter(has_text="Saved decisions").get_by_role(
            "button", name="Edit"
        ).click()
        source.get_by_role("button", name="Review source schema").click()
        expect(unit).to_contain_text("Saved decision")
        expect(unit.get_by_label("Action")).to_have_value("hash")
        expect(score.get_by_label("Action")).to_have_value("remove")
        page.get_by_label("Pipeline name").fill("Saved decisions edited")
        with page.expect_response(
            lambda response: (
                response.url == f"{base_api}/pipelines" and response.request.method == "POST"
            )
        ) as saved:
            page.get_by_role("button", name="Save pipeline").click()
        response = saved.value
        assert response.ok, response.text()
        actions = response.json()["pipeline"]["guardrail_actions"]
        assert {action["column"]: action["action"] for action in actions} == {
            "unit_name": "hash",
            "score": "remove",
        }

        review_keys = iter(("a" * 64, "b" * 64))
        page.get_by_role("row").filter(has_text="Saved decisions edited").get_by_role(
            "button", name="Edit", exact=True
        ).click()
        page.route(
            f"{base_api}/catalog/postgres/scan",
            lambda route: route.fulfill(
                json={
                    "items": [
                        {
                            "detector": "ssn",
                            "column": "score",
                            "count": "1",
                            "review_key": next(review_keys),
                        }
                    ]
                }
            ),
        )
        source.get_by_role("button", name="Review source schema").click()
        expect(score).to_contain_text("1 match")
        expect(score.get_by_role("option", name="No longer needed")).to_have_count(0)
        score.get_by_label("Action").select_option(label="Not sensitive, keep values")
        expect(score.get_by_label("Action")).to_have_value("keep")
        source.get_by_role("button", name="Review source again").click()
        expect(score).to_contain_text("Changed since you kept it")
        expect(score.get_by_label("Action")).to_have_value("")
        page.unroute(f"{base_api}/catalog/postgres/scan")
        unit.get_by_label("Action").select_option(label="No longer needed")
        save = page.get_by_role("button", name="Save pipeline")
        score.get_by_label("Action").select_option("")
        expect(save).to_be_disabled()
        score.get_by_label("Action").select_option("remove")
        with page.expect_response(
            lambda response: (
                response.url == f"{base_api}/pipelines" and response.request.method == "POST"
            )
        ) as saved:
            save.click()
        response = saved.value
        assert response.ok, response.text()
        actions = response.json()["pipeline"]["guardrail_actions"]
        assert {action["column"]: action["action"] for action in actions} == {"score": "remove"}


def test_react_edit_round_trips_generated_foundry_filename(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        base_api = f"{demo_server}/api/ui/v1"
        headers = {"X-CSRF-Token": page.request.get(f"{base_api}/session").json()["csrf_token"]}
        namespaces = page.request.get(f"{base_api}/catalog/mss/namespaces").json()["items"]
        created = page.request.post(
            f"{base_api}/pipelines",
            headers=headers,
            data={
                "name": "Foundry export",
                "source_provider": "postgres",
                "source_namespace": "public",
                "source_object": "asset_inventory",
                "destination_provider": "mss",
                "destination_namespace": namespaces[0]["name"],
                "destination_object": "__new__",
                "destination_table_new": "edited_export",
                "write_mode": "replace",
            },
        )
        assert created.ok, created.text()
        page.reload()
        page.get_by_role("row").filter(has_text="Foundry export").get_by_role(
            "button", name="Edit"
        ).click()
        page.get_by_role("button", name="Review source schema").click()
        expect(page.get_by_label("New Parquet file name")).to_have_value("edited_export")
        page.get_by_label("Pipeline name").fill("Renamed Foundry export")
        with page.expect_response(
            lambda response: (
                response.url == f"{base_api}/pipelines" and response.request.method == "POST"
            )
        ) as saved:
            page.get_by_role("button", name="Save pipeline").click()
        response = saved.value
        assert response.ok, response.text()
        pipeline = response.json()["pipeline"]
        assert pipeline["destination_create"] is True
        assert pipeline["destination_object"] == "edited_export.snappy.parquet"
        assert pipeline["destination_locator"] == created.json()["pipeline"]["destination_locator"]


def test_react_clears_new_table_key_when_editing_the_destination(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Change keyed destination")
        source, destination = page.locator(".route-card").all()
        source.get_by_label("Provider").select_option("csv")
        source.locator("input[type=file]").set_input_files(
            {"name": "source.csv", "mimeType": "text/csv", "buffer": b"id,value\n1,west\n"}
        )
        source.get_by_role("button", name="Review source schema").click()
        destination.get_by_label("Provider").select_option("postgres")
        destination.get_by_role("combobox", name="Schema").select_option("public")
        destination.get_by_label("Table").select_option("__new__")
        destination.get_by_label("New table name").fill("keyed_target")
        page.get_by_label("Auto-increment key name").fill("generated_id")
        page.get_by_role("button", name="Save pipeline").click()

        pipeline = page.get_by_role("row").filter(has_text="Change keyed destination")
        pipeline.get_by_role("button", name="Edit").click()
        expect(page.get_by_label("Auto-increment key name")).to_have_value("generated_id")
        destination.get_by_role("combobox", name="Table").select_option("readiness_events")
        expect(page.get_by_label("Auto-increment key name")).to_have_count(0)
        source.get_by_role("button", name="Review source schema").click()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/ui/v1/pipelines") and response.request.method == "POST"
            )
        ) as saved:
            page.get_by_role("button", name="Save pipeline").click()
        assert saved.value.ok, saved.value.text()
        result = saved.value.json()["pipeline"]
        assert result["destination_object"] == "readiness_events"
        assert result["write_policy"]["auto_increment_primary_key"] == ""


def _pick_object(card, provider: str, labels: tuple[str, str], values) -> None:
    card.get_by_label("Provider").select_option(provider)
    card.get_by_role("combobox", name=labels[0]).select_option(**values[0])
    card.get_by_role("combobox", name=labels[1]).select_option(**values[1])


def test_react_swap_uses_a_supported_write_mode(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Swapped route")
        source, destination = page.locator(".route-card").all()
        _pick_object(
            source,
            "mss",
            ("Dataset", "File"),
            ({"index": 1}, {"value": "mission_orders.parquet"}),
        )
        _pick_object(
            destination,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "asset_inventory"}),
        )
        expect(page.get_by_label("Write mode")).to_have_value("append")
        page.get_by_role("button", name="Swap source and destination").click()
        expect(page.get_by_label("Write mode")).to_have_value("replace")
        source.get_by_role("button", name="Review source schema").click()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/ui/v1/pipelines") and response.request.method == "POST"
            )
        ) as saved:
            page.get_by_role("button", name="Save pipeline").click()
        assert saved.value.ok, saved.value.text()
        pipeline = saved.value.json()["pipeline"]
        assert (pipeline["destination_provider"], pipeline["write_mode"]) == ("mss", "replace")


def _replace_mss_connection(page: Page, demo_server: str, dataset_rid: str = "") -> None:
    """Save MSS again. Without a default dataset the connection stays untested."""
    base_api = f"{demo_server}/api/ui/v1"
    headers = {"X-CSRF-Token": page.request.get(f"{base_api}/session").json()["csrf_token"]}
    assert page.request.delete(f"{base_api}/connections/mss", headers=headers).ok
    changes = {"endpoint": "https://mss.demo.invalid", "token": "fake-mss-token-for-demo-only"}
    if dataset_rid:
        changes["dataset_rid"] = dataset_rid
    saved = page.request.put(
        f"{base_api}/connections/mss",
        headers=headers,
        data={"revision": "", "changes": changes, "clear_fields": [], "replace_all": False},
    )
    assert saved.ok, saved.text()
    page.reload()


def test_react_swap_requires_choosing_an_eligible_destination(demo_server) -> None:
    from app.connectors.fake import DEMO_RAW_DATASET

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        _replace_mss_connection(page, demo_server, DEMO_RAW_DATASET)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Swapped CSV source")
        source, destination = page.locator(".route-card").all()
        _pick_object(
            source,
            "mss",
            ("Dataset", "File"),
            ({"value": DEMO_RAW_DATASET}, {"value": "source_events.csv"}),
        )
        _pick_object(
            destination,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "asset_inventory"}),
        )
        page.get_by_role("button", name="Swap source and destination").click()
        source.get_by_role("button", name="Review source schema").click()
        expect(source.get_by_role("button", name="Review source again")).to_be_visible()
        save = page.get_by_role("button", name="Save pipeline")
        target = destination.get_by_role("combobox", name="File")
        expect(target).to_have_value("")
        expect(save).to_be_disabled()

        target.select_option("__new__")
        expect(save).to_be_disabled()
        destination.get_by_label("New Parquet file name").fill("chosen_target")
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/ui/v1/pipelines") and response.request.method == "POST"
            )
        ) as saved:
            save.click()
        assert saved.value.ok, saved.value.text()
        pipeline = saved.value.json()["pipeline"]
        assert pipeline["destination_object"] == "chosen_target.snappy.parquet"


def test_react_swap_clears_a_source_missing_from_the_catalog(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        base_api = f"{demo_server}/api/ui/v1"
        headers = {"X-CSRF-Token": page.request.get(f"{base_api}/session").json()["csrf_token"]}
        namespaces = page.request.get(f"{base_api}/catalog/mss/namespaces").json()["items"]
        created = page.request.post(
            f"{base_api}/pipelines",
            headers=headers,
            data={
                "name": "Missing source",
                "source_provider": "mss",
                "source_namespace": namespaces[0]["name"],
                "source_object": "missing.parquet",
                "destination_provider": "postgres",
                "destination_namespace": "public",
                "destination_object": "asset_inventory",
                "write_mode": "append",
            },
        )
        assert created.ok, created.text()
        page.reload()
        page.get_by_role("row").filter(has_text="Missing source").get_by_role(
            "button", name="Edit"
        ).click()
        source, destination = page.locator(".route-card").all()
        page.get_by_role("button", name="Swap source and destination").click()
        source.get_by_role("button", name="Review source schema").click()
        expect(source.get_by_role("button", name="Review source again")).to_be_visible()
        save = page.get_by_role("button", name="Save pipeline")
        target = destination.get_by_role("combobox", name="File")
        expect(target).to_have_value("")
        expect(save).to_be_disabled()

        target.select_option("mission_orders.parquet")
        with page.expect_response(
            lambda response: (
                response.url == f"{base_api}/pipelines" and response.request.method == "POST"
            )
        ) as saved:
            save.click()
        assert saved.value.ok, saved.value.text()
        assert saved.value.json()["pipeline"]["destination_object"] == "mission_orders.parquet"


@pytest.mark.parametrize("file_name", ["Orders.PARQUET", "archive/orders.parquet"])
def test_react_foundry_file_the_server_would_rename_is_not_a_destination(
    demo_server, file_name: str
) -> None:
    def add_file(route: Route) -> None:
        response = route.fetch()
        body = response.json()
        example = next(item for item in body["items"] if item["name"] == "mission_orders.parquet")
        locator = {**example["locator"], "file_paths": [file_name]}
        body["items"].append(
            {**example, "name": file_name, "display_name": file_name, "locator": locator}
        )
        route.fulfill(response=response, json=body)

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/catalog/mss/objects?*", add_file)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Foundry file name")
        source, destination = page.locator(".route-card").all()
        _pick_object(
            source,
            "mss",
            ("Dataset", "File"),
            ({"index": 1}, {"value": file_name}),
        )
        _pick_object(
            destination,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "asset_inventory"}),
        )
        page.get_by_role("button", name="Swap source and destination").click()
        source.get_by_role("button", name="Review source schema").click()
        expect(source.get_by_role("button", name="Review source again")).to_be_visible()
        target = destination.get_by_role("combobox", name="File")
        expect(target).to_have_value("")
        expect(target.locator('option[value="mission_orders.parquet"]')).to_have_count(1)
        expect(target.locator(f'option[value="{file_name}"]')).to_have_count(0)
        expect(page.get_by_role("button", name="Save pipeline")).to_be_disabled()


def test_react_first_dataset_makes_an_untested_provider_a_source(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        _replace_mss_connection(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        source, destination = page.locator(".route-card").all()
        source_option = source.locator('option[value="mss"]')
        swap = page.get_by_role("button", name="Swap source and destination")
        source.get_by_label("Provider").select_option("postgres")
        destination.get_by_label("Provider").select_option("mss")
        expect(source_option).to_be_disabled()
        expect(swap).to_be_disabled()

        destination.get_by_role("button", name="Create a Foundry dataset").click()
        destination.get_by_label("Parent folder RID").fill("ri.compass.main.folder.demo")
        destination.get_by_label("Dataset name").fill("First dataset")
        destination.get_by_role("button", name="Create dataset").click()
        expect(destination.get_by_text("Created dataset First dataset")).to_be_visible()
        expect(source_option).to_be_enabled()
        expect(source_option).to_have_text("MSS")
        destination.get_by_role("combobox", name="File").select_option("")
        expect(swap).to_be_enabled()


def test_react_swap_reads_a_saved_foundry_destination(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Saved Foundry target")
        source, destination = page.locator(".route-card").all()
        _pick_object(
            source,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "asset_inventory"}),
        )
        _pick_object(
            destination,
            "mss",
            ("Dataset", "File"),
            ({"index": 1}, {"value": "mission_orders.parquet"}),
        )
        source.get_by_role("button", name="Review source schema").click()
        page.get_by_role("button", name="Save pipeline").click()
        page.get_by_role("row").filter(has_text="Saved Foundry target").get_by_role(
            "button", name="Edit"
        ).click()
        page.get_by_role("button", name="Swap source and destination").click()
        expect(source.get_by_role("combobox", name="File")).to_have_value("mission_orders.parquet")
        source.get_by_role("button", name="Review source schema").click()
        expect(page.locator(".schema-preview tbody tr").first).to_be_visible()
        page.get_by_label("Write mode").select_option("append")
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/ui/v1/pipelines") and response.request.method == "POST"
            )
        ) as saved:
            page.get_by_role("button", name="Save pipeline").click()
        assert saved.value.ok, saved.value.text()
        pipeline = saved.value.json()["pipeline"]
        assert pipeline["source_locator"]["file_paths"] == ["mission_orders.parquet"]
        assert pipeline["destination_object"] == "asset_inventory"


def test_react_save_error_is_visible_and_readable(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 800})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Bad table name")
        source, destination = page.locator(".route-card").all()
        source.get_by_label("Provider").select_option("csv")
        source.locator("input[type=file]").set_input_files(
            {"name": "source.csv", "mimeType": "text/csv", "buffer": b"id,value\n1,west\n"}
        )
        source.get_by_role("button", name="Review source schema").click()
        _pick_object(
            destination,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "__new__"}),
        )
        name = destination.get_by_label("New table name")
        name.fill("bad name!")
        page.get_by_role("button", name="Save pipeline").click()
        error = page.get_by_role("alert")
        expect(error).to_contain_text("letters, numbers, or underscores")
        expect(error).not_to_contain_text("pydantic")
        expect(error).to_be_in_viewport()
        expect(page.locator(".save-feedback")).to_be_focused()
        name.fill("good_name")
        page.get_by_role("button", name="Save pipeline").click()
        expect(page.get_by_role("row").filter(has_text="Bad table name")).to_be_visible()
        expect(error).to_have_count(0)


def test_react_unfinished_pipeline_needs_confirmation_to_discard(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        connections = page.get_by_role("link", name="Connections", exact=True)
        connections.click()
        page.get_by_role("link", name="Pipelines", exact=True).click()
        new = page.get_by_role("button", name="New pipeline")
        name = page.get_by_label("Pipeline name")
        discard = page.get_by_role("dialog", name="Discard your unsaved pipeline changes?")
        new.click()
        new.click()
        expect(name).to_have_value("")
        expect(discard).to_have_count(0)

        name.fill("Unfinished")
        cancel = page.locator("form").get_by_role("button", name="Cancel")
        for leave in (
            new.click,
            cancel.click,
            connections.click,
            page.get_by_role("button", name="Sign out").click,
            lambda: page.evaluate("history.back()"),
        ):
            leave()
            expect(discard.get_by_role("button", name="Cancel")).to_be_focused()
            page.keyboard.press("Escape")
            expect(discard).to_have_count(0)
            expect(page).to_have_url(f"{demo_server}/pipeline")
            expect(name).to_have_value("Unfinished")

        assert page.request.get(f"{demo_server}/api/ui/v1/session").json()["authenticated"]
        connections.click()
        _answer(page, "Discard changes")
        expect(page.get_by_role("heading", name="Connections", exact=True)).to_be_visible()
        page.get_by_role("link", name="Pipelines", exact=True).click()
        new.click()
        name.fill("Discard on logout")
        page.get_by_role("button", name="Sign out").click()
        _answer(page, "Discard changes")
        expect(page.get_by_role("heading", name="Welcome back")).to_be_visible()
        assert not page.request.get(f"{demo_server}/api/ui/v1/session").json()["authenticated"]


def test_react_unconnected_provider_cannot_be_chosen(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        base_api = f"{demo_server}/api/ui/v1"
        headers = {"X-CSRF-Token": page.request.get(f"{base_api}/session").json()["csrf_token"]}
        assert page.request.delete(f"{base_api}/connections/mss", headers=headers).ok
        page.reload()
        page.get_by_role("button", name="New pipeline").click()
        for card in page.locator(".route-card").all():
            option = card.locator('option[value="mss"]')
            expect(option).to_have_text("MSS (not connected)")
            expect(option).to_be_disabled()
            expect(card.locator('option[value="postgres"]')).to_be_enabled()
        page.get_by_role("link", name="set up its connection").first.click()
        expect(page.get_by_role("heading", name="Connections", exact=True)).to_be_visible()


def test_react_desktop_transfer_stages_and_reopened_history(demo_server, tmp_path) -> None:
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
        destination.get_by_role("combobox", name="Schema").select_option("public")
        destination.get_by_label("Table").select_option("__new__")
        destination.get_by_label("New table name").fill("desktop_react_transfer")
        page.get_by_role("button", name="Save pipeline").click()

        pipeline = page.get_by_role("row").filter(has_text="Desktop CSV transfer")
        pipeline.get_by_role("button", name="Run", exact=True).click()
        stages = page.get_by_role("list", name="Transfer stages")
        expect(stages.locator('[aria-current="step"]')).to_be_visible()
        monitor = page.locator(".run-panel")
        expect(monitor.get_by_role("heading", name="Transfer succeeded", exact=True)).to_be_visible(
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
        run_id = parse_qs(urlparse(run_url).query)["run_id"][0]
        # Put the real completion event beyond the API's first 200 events.
        with sqlite3.connect(tmp_path / "system.db") as db:
            db.execute(
                "UPDATE pipeline_run_events SET sequence = sequence + 205 WHERE run_id = ?",
                (run_id,),
            )
            db.executemany(
                """INSERT INTO pipeline_run_events
                   (id, run_id, sequence, occurred_at, level, stage, message, detail_json)
                   VALUES (?, ?, ?, ?, 'info', 'queued', 'Earlier event', '')""",
                (
                    (f"earlier-{sequence}", run_id, sequence, "2026-01-01 00:00:00")
                    for sequence in range(1, 206)
                ),
            )
            db.execute(
                "UPDATE pipeline_runs SET next_event_sequence = next_event_sequence + 205 WHERE id = ?",
                (run_id,),
            )
        history = page.get_by_role("heading", name="Recent transfers")
        expect(history).to_be_visible()
        held: list[Route] = []
        page.route("**/api/ui/v1/pipelines", lambda route: held.append(route), times=1)

        # A run can be restored before the separate saved pipeline list returns.
        page.reload()
        expect(
            monitor.get_by_role("heading", name="Transfer succeeded", exact=True)
        ).to_be_visible()
        expect(monitor.get_by_text("desktop.csv", exact=True)).to_be_visible()
        expect(monitor.get_by_text("public.desktop_react_transfer", exact=True)).to_be_visible()
        expect(history).to_have_count(0)
        held[0].continue_()
        expect(history).to_be_visible()
        expect(page.locator(".history-panel")).to_contain_text("Desktop CSV transfer")
        assert page.url == run_url

        page.locator(".history-panel").get_by_role("button", name="Open", exact=True).click()
        expect(monitor.get_by_text("public.desktop_react_transfer", exact=True)).to_be_visible()
        expect(monitor.locator(".event-list")).to_contain_text("Transfer succeeded.")
        monitor.get_by_text("Run schema and row counts", exact=True).click()
        expect(monitor.get_by_role("table", name="Source schema")).to_contain_text("region")

        wire_timestamp = page.request.get(f"{demo_server}/api/ui/v1/runs/{run_id}").json()["run"][
            "queued_at"
        ]
        instant = datetime.fromisoformat(wire_timestamp)
        assert instant.tzinfo == UTC
        localized = page.evaluate("(time) => new Date(time).toLocaleString()", wire_timestamp)
        monitor.get_by_text("Timing and run ID", exact=True).click()
        queued = monitor.locator(".run-timing div").filter(has_text="Queued").locator("time")
        expect(queued).to_have_attribute("title", localized)
        expect(queued).to_be_visible()

        # Keep the selected run ID after a failed fetch and retry it from history.
        details_url = f"{demo_server}/api/ui/v1/runs/{run_id}?latest=true&limit=8"
        monitor.get_by_role("button", name="Close", exact=True).click()
        page.route(
            details_url,
            lambda route: route.fulfill(status=503, json={"detail": "Run details unavailable."}),
            times=1,
        )
        open_run = page.locator(".history-panel").get_by_role("button", name="Open", exact=True)
        open_run.click()
        expect(page.get_by_role("alert")).to_contain_text("Run details unavailable.")
        expect(page).to_have_url(run_url)
        expect(monitor).to_have_count(0)
        with page.expect_response(details_url) as details:
            open_run.click()
        assert details.value.ok
        expect(monitor.get_by_text("public.desktop_react_transfer", exact=True)).to_be_visible()
        expect(monitor.locator(".event-list")).to_contain_text("Transfer succeeded.")
        expect(page.get_by_role("alert")).to_have_count(0)

        # Bookmarked URLs from the rollout still open the same React run.
        run_detail = page.request.get(f"{demo_server}/api/ui/v1/runs/{run_id}").json()["run"]
        page.goto(f"{run_url}&legacy=1")
        expect(page.get_by_text("Run schema and row counts", exact=True)).to_be_visible()
        page.goto(f"{demo_server}/pipeline?pipeline_id={run_detail['pipeline_id']}")
        expect(history).to_be_visible()
        expect(page.locator(".history-panel")).to_contain_text("Desktop CSV transfer")
        page.goto(run_url)
        expect(
            monitor.get_by_role("heading", name="Transfer succeeded", exact=True)
        ).to_be_visible()

        # A cancelled run uses its persisted outcome instead of the completion steps.
        pipeline.get_by_role("button", name="Run", exact=True).click()
        monitor.get_by_role("button", name="Request cancellation").click()
        expect(monitor.get_by_role("heading", name="Transfer cancelled", exact=True)).to_be_visible(
            timeout=15000
        )
        expect(stages).to_have_count(0)
        expect(monitor.locator(".metric").filter(has_text="Verification")).to_contain_text(
            "Not completed"
        )

        pipeline.get_by_role("button", name="More actions for Desktop CSV transfer").click()
        page.get_by_role("button", name="Delete Desktop CSV transfer").click()
        _answer(page, "Delete pipeline")
        expect(page.get_by_role("heading", name="Transfers from deleted pipelines")).to_be_visible()
        page.goto(f"{demo_server}/pipeline")
        page.get_by_role("button", name="Deleted pipeline runs").click()
        archived = page.locator(".history-panel")
        expect(archived.get_by_role("button", name="Open")).to_have_count(2)
        record = archived.get_by_role("row").filter(has_text=run_id[:8])
        expect(record).to_contain_text("public.desktop_react_transfer")
        record.get_by_role("button", name="Open").click()
        expect(
            monitor.get_by_role("heading", name="Transfer succeeded", exact=True)
        ).to_be_visible()
        expect(page).to_have_url(run_url)
        expect(archived).to_be_visible()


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


def test_react_desktop_small_workspace_and_account_recovery(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1024, "height": 768})
        _react_login(page, demo_server)
        expect(page.get_by_text("DEMO", exact=True)).to_be_visible()
        page.goto(f"{demo_server}/admin/audit")
        detail = page.get_by_role("button", name="Details", exact=True).first
        expect(detail).to_be_in_viewport()
        assert detail.evaluate(
            "(button) => button.getBoundingClientRect().right <= "
            "button.closest('.table-wrap').getBoundingClientRect().right"
        )

        page.goto(f"{demo_server}/security")
        databricks = page.locator(".connection-card").filter(
            has=page.get_by_role("heading", name="Databricks", exact=True)
        )
        expect(databricks.get_by_role("button", name="Test connection")).to_be_in_viewport()
        editor = databricks.locator(".connection-editor")
        expect(editor).not_to_have_attribute("open", "")
        editor.get_by_text("Edit credentials").click()
        expect(editor.get_by_role("button", name="Save changes")).to_be_visible()
        editor.get_by_role("button", name="Save changes").scroll_into_view_if_needed()
        expect(page.get_by_role("link", name="Account", exact=True)).to_be_in_viewport()

        page.route(
            "**/api/ui/v1/account",
            lambda route: route.fulfill(status=503, json={"detail": "Account unavailable."}),
            times=1,
        )
        page.goto(f"{demo_server}/profile")
        expect(page.get_by_role("heading", name="Account", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_have_text("Account unavailable.")
        page.get_by_role("button", name="Retry loading Account").click()
        expect(page.get_by_role("heading", name="Personal details")).to_be_visible()
        expect(page.get_by_role("alert")).to_have_count(0)

        _choose_theme(page, "light")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Welcome back")).to_be_visible()
        page.reload()
        expect(page.get_by_role("heading", name="Welcome back")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")


def test_react_admin_promotion_confirmation_refresh_and_focus(demo_server) -> None:
    target_id = "promotion-target"
    target_email = "promotion.target@example.gov"
    unverified_email = "promotion.unverified@example.gov"
    promoted = False
    directory_requests: list[dict[str, list[str]]] = []
    promotion_calls = 0
    outcomes = ["rejected", "lost", "success"]

    def account(email: str, *, verified: bool = True, roles: list[str] | None = None) -> dict:
        return {
            "id": target_id if email == target_email else "promotion-unverified",
            "email": email,
            "full_name": "Promotion Target",
            "status": "active",
            "roles": roles or ["user"],
            "verified": verified,
            "created_at": "2026-01-01T00:00:00Z",
        }

    def handle_team_api(route: Route) -> None:
        nonlocal promoted, promotion_calls
        request = route.request
        path = urlparse(request.url).path
        if request.method == "GET" and path.endswith("/admin/users"):
            query = parse_qs(urlparse(request.url).query)
            directory_requests.append(query)
            page_number = int(query.get("page", ["1"])[0])
            items = (
                []
                if page_number == 1
                else [
                    account(
                        target_email, roles=["administrator", "user"] if promoted else ["user"]
                    ),
                    account(unverified_email, verified=False),
                ]
            )
            route.fulfill(json={"items": items, "page": page_number, "pages": 2, "total": 26})
            return
        if request.method == "POST" and path.endswith(f"/{target_id}/promote"):
            promotion_calls += 1
            outcome = outcomes[promotion_calls - 1]
            if outcome == "rejected":
                route.fulfill(
                    status=409,
                    headers={"X-Support-Reference": "ref-aabbccddeeff0011"},
                    json={"detail": "Promotion was rejected."},
                )
            elif outcome == "lost":
                route.abort()
            else:
                promoted = True
                route.fulfill(json={"result": "promoted"})
            return
        route.continue_()

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/admin/users**", handle_team_api)
        page.goto(f"{demo_server}/admin/users")
        page.get_by_placeholder("Search name or email").fill("promotion")
        page.locator(".filter-row select").select_option("active")
        page.get_by_role("button", name="Filter").click()
        expect(page.get_by_text("Page 1 of 2 · 26 accounts")).to_be_visible()
        page.get_by_role("button", name="Next").click()
        target = page.get_by_role("row").filter(has_text=target_email)
        promote = target.get_by_role("button", name="Promote")
        expect(promote).to_be_visible()
        expect(
            page.get_by_role("row")
            .filter(has_text=unverified_email)
            .get_by_role("button", name="Promote")
        ).to_have_count(0)
        assert directory_requests[-1].get("q") == ["promotion"]
        assert directory_requests[-1].get("status_filter") == ["active"]
        assert directory_requests[-1].get("page") == ["2"]

        promote.click()
        dialog = page.get_by_role("dialog", name="Make administrator")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text(target_email)
        expect(dialog).to_contain_text("Their current sessions will end")
        expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
        expect(dialog.get_by_role("button", name="Make administrator")).to_be_enabled()
        assert promotion_calls == 0
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(promote).to_be_focused()

        promote.click()
        dialog = page.get_by_role("dialog", name="Make administrator")
        page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="Make administrator")).to_be_focused()
        page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
        dialog.get_by_role("button", name="Cancel").click()
        expect(dialog).to_have_count(0)
        expect(promote).to_be_focused()
        assert promotion_calls == 0

        promote.click()
        dialog = page.get_by_role("dialog", name="Make administrator")
        dialog.get_by_role("button", name="Make administrator").click()
        expect(dialog.get_by_role("alert")).to_contain_text("Promotion was rejected.")
        expect(dialog).to_contain_text("ref-aabbccddeeff0011")
        expect(dialog.locator("#promotion-dialog-feedback")).to_be_focused()
        expect(dialog.get_by_role("button", name="Make administrator")).to_be_enabled()
        assert directory_requests[-1].get("q") == ["promotion"]
        assert directory_requests[-1].get("status_filter") == ["active"]
        assert directory_requests[-1].get("page") == ["2"]

        dialog.get_by_role("button", name="Make administrator").click()
        expect(dialog.get_by_role("alert")).to_contain_text("response was lost")
        expect(dialog.get_by_role("button", name="Make administrator")).to_be_enabled()
        assert directory_requests[-1].get("q") == ["promotion"]
        assert directory_requests[-1].get("status_filter") == ["active"]
        assert directory_requests[-1].get("page") == ["2"]

        dialog.get_by_role("button", name="Make administrator").click()
        expect(dialog).to_have_count(0)
        expect(page.get_by_role("status")).to_contain_text("The account is now an administrator")
        expect(page.get_by_role("heading", name="Accounts")).to_be_focused()
        expect(
            page.get_by_role("row")
            .filter(has_text=target_email)
            .get_by_role("button", name="Promote")
        ).to_have_count(0)
        assert directory_requests[-1].get("q") == ["promotion"]
        assert directory_requests[-1].get("status_filter") == ["active"]
        assert directory_requests[-1].get("page") == ["2"]
        assert promotion_calls == 3


def test_react_invitation_role_defaults_and_admin_requires_confirmation(demo_server) -> None:
    invitations: list[dict] = []

    def handle_invitations(route: Route) -> None:
        if route.request.method == "POST":
            body = route.request.post_data_json or {}
            invitations.append(body)
            route.fulfill(
                json={
                    "id": f"invite-{len(invitations)}",
                    "email": body["email"],
                    "role": body["role_name"],
                    "expires_at": "2026-12-31T00:00:00Z",
                }
            )
            return
        route.continue_()

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/admin/invitations**", handle_invitations)
        page.goto(f"{demo_server}/admin/users")
        recipient = page.get_by_label("Invitee email")
        role = page.get_by_label("Invitation role")
        expect(role).to_have_value("user")

        recipient.fill("new.member@example.gov")
        page.get_by_role("button", name="Send invite").click()
        expect(
            page.get_by_role("status").filter(
                has_text="Invitation sent to new.member@example.gov as User"
            )
        ).to_be_visible()
        assert invitations == [{"email": "new.member@example.gov", "role_name": "user"}]

        role.select_option("administrator")
        recipient.fill("new.admin@example.gov")
        page.get_by_role("button", name="Send invite").click()
        expect(
            page.get_by_role("dialog", name="Invite new.admin@example.gov as an administrator?")
        ).to_be_visible()
        _answer(page, "Cancel")
        assert len(invitations) == 1

        page.get_by_role("button", name="Send invite").click()
        _answer(page, "Send administrator invite")
        expect(
            page.get_by_role("status").filter(
                has_text="Invitation sent to new.admin@example.gov as Administrator"
            )
        ).to_be_visible()
        assert invitations[-1] == {"email": "new.admin@example.gov", "role_name": "administrator"}


def test_react_audit_filters_follow_bookmarks_history_and_current_request(demo_server) -> None:
    held: list[Route] = []
    requests: list[dict[str, list[str]]] = []
    reference = "ref-0123456789abcdef"

    def respond_audit(route: Route) -> None:
        query = parse_qs(urlparse(route.request.url).query)
        requests.append(query)
        event_type = query.get("event_type", [""])[0].strip()[:100]
        outcome = query.get("outcome", [""])[0].strip()[:40]
        requested_page = int(query.get("page", ["1"])[0])
        if event_type == "slow.event":
            held.append(route)
            return
        pages = 1 if event_type.startswith("ref-") else 3
        page_number = min(requested_page, pages)
        item = {
            "id": f"audit-{event_type or 'all'}-{page_number}",
            "event_type": "admin.user.promoted"
            if event_type.startswith("ref-")
            else event_type or "auth.login",
            "outcome": outcome or "success",
            "occurred_at": "2026-12-08T12:00:00Z",
            "actor": "admin@example.gov",
            "target": "member@example.gov",
            "request_id": reference,
            "detail": {"source": "desktop test"},
        }
        total = 1 if pages == 1 else 101
        route.fulfill(
            json={
                "items": [item],
                "total": total,
                "page": page_number,
                "pages": pages,
                "event_type": event_type,
                "outcome": outcome,
            }
        )

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/admin/audit**", respond_audit)
        page.goto(f"{demo_server}/admin/audit?event_type=auth.login&outcome=success&page=2")
        event_filter = page.get_by_placeholder("Event type or reference")
        outcome_filter = page.locator(".filter-row select")
        expect(event_filter).to_have_value("auth.login")
        expect(outcome_filter).to_have_value("success")
        expect(page.get_by_text("Page 2 of 3 · 101 events")).to_be_visible()
        expect(page.get_by_role("row").filter(has_text="auth.login")).to_be_visible()

        page.get_by_role("button", name="Next").click()
        expect(page).to_have_url(
            f"{demo_server}/admin/audit?event_type=auth.login&outcome=success&page=3"
        )
        expect(page.get_by_text("Page 3 of 3 · 101 events")).to_be_visible()
        page.get_by_role("button", name="Previous").click()
        expect(page).to_have_url(
            f"{demo_server}/admin/audit?event_type=auth.login&outcome=success&page=2"
        )
        page.reload()
        expect(page.get_by_text("Page 2 of 3 · 101 events")).to_be_visible()

        page.goto(f"{demo_server}/admin/audit?event_type=auth.login&outcome=legacy_outcome&page=99")
        expect(outcome_filter).to_have_value("legacy_outcome")
        expect(page.get_by_text("Page 3 of 3 · 101 events")).to_be_visible()
        expect(page).to_have_url(
            f"{demo_server}/admin/audit?event_type=auth.login&outcome=legacy_outcome&page=3"
        )
        event_filter.fill(reference)
        event_filter.press("Enter")
        expect(page.get_by_role("row").filter(has_text="admin.user.promoted")).to_be_visible()
        expect(event_filter).to_have_value(reference)
        expect(outcome_filter).to_have_value("legacy_outcome")
        expect(page).to_have_url(
            f"{demo_server}/admin/audit?event_type={reference}&outcome=legacy_outcome"
        )
        page.go_back()
        expect(event_filter).to_have_value("auth.login")
        expect(outcome_filter).to_have_value("legacy_outcome")
        expect(page.get_by_text("Page 3 of 3 · 101 events")).to_be_visible()
        page.go_forward()
        expect(event_filter).to_have_value(reference)
        expect(page.get_by_role("row").filter(has_text="admin.user.promoted")).to_be_visible()

        page.goto(f"{demo_server}/admin/audit?event_type=auth.login&outcome=blocked&page=invalid")
        expect(page.get_by_text("Page 1 of 3 · 101 events")).to_be_visible()
        expect(page).to_have_url(
            f"{demo_server}/admin/audit?event_type=auth.login&outcome=blocked&page=1"
        )
        assert requests[-1]["page"] == ["1"]

        slow_audit_url = (
            f"{demo_server}/api/ui/v1/admin/audit?event_type=slow.event&outcome=&page=1"
        )
        with page.expect_request(slow_audit_url):
            page.goto(f"{demo_server}/admin/audit?event_type=slow.event")
        expect(page.get_by_text("Loading…")).to_be_visible()
        event_filter.fill("auth.login")
        page.get_by_role("button", name="Filter").click()
        expect(page.get_by_role("row").filter(has_text="auth.login")).to_be_visible()
        assert len(held) == 1
        with page.expect_request_finished(lambda request: request.url == slow_audit_url):
            held[0].fulfill(
                json={
                    "items": [
                        {
                            "id": "stale",
                            "event_type": "slow.event",
                            "outcome": "failure",
                            "occurred_at": "2026-12-08T12:00:00Z",
                            "actor": "",
                            "target": "",
                            "request_id": reference,
                            "detail": {},
                        }
                    ],
                    "total": 1,
                    "page": 1,
                    "pages": 1,
                    "event_type": "slow.event",
                    "outcome": "",
                }
            )
        page.evaluate(
            "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
        )
        expect(page.get_by_role("row").filter(has_text="slow.event")).to_have_count(0)
        expect(page).to_have_url(f"{demo_server}/admin/audit?event_type=auth.login")


def test_react_new_postgres_connection_uses_port_and_ssl_defaults(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("link", name="Connections", exact=True).click()
        card = page.locator(".connection-card").filter(
            has=page.get_by_role("heading", name="PostgreSQL", exact=True)
        )
        card.get_by_text("Edit credentials", exact=True).click()
        card.get_by_role("button", name="Delete", exact=True).click()
        _answer(page, "Delete credentials")
        expect(card.get_by_text("Set up connection", exact=True)).to_be_visible()
        editor = card.locator(".connection-editor")
        if editor.get_attribute("open") is None:
            editor.locator("summary").click()

        expect(card.get_by_placeholder("5432", exact=True)).to_have_value("5432")
        expect(card.locator("select[required]")).to_have_value("require")
        card.get_by_placeholder("db.example.internal", exact=True).fill("postgres.demo.invalid")
        card.get_by_placeholder("analytics", exact=True).fill("analytics")
        card.get_by_placeholder("user.name.ctr", exact=True).fill("demo")
        card.get_by_placeholder("Enter database password", exact=True).fill("local-demo-fixture")
        card.get_by_role("button", name="Save connection", exact=True).click()
        expect(card.get_by_text("Connected", exact=True)).to_be_visible()


def test_react_audit_reapplies_current_filter_after_error(demo_server) -> None:
    requests: list[str] = []
    failure = "Audit temporarily unavailable."

    def respond_audit(route: Route) -> None:
        requests.append(route.request.url)
        if len(requests) == 1:
            route.fulfill(status=503, json={"detail": failure})
        else:
            route.continue_()

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/admin/audit?*", respond_audit)
        page.get_by_role("link", name="Audit log").click()
        expect(page.get_by_text(failure, exact=False)).to_be_visible()
        expect(page.get_by_role("heading", name="No matching events")).to_have_count(0)

        page.get_by_role("button", name="Filter", exact=True).click()
        expect(page.get_by_role("table")).to_be_visible()
        expect(page.get_by_text(failure, exact=False)).to_have_count(0)
        expect(page).to_have_url(f"{demo_server}/admin/audit")
        assert len(requests) == 2
        assert requests[0] == requests[1]


def test_react_skip_link_preserves_deep_link_and_works_in_both_themes(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        for theme in ("dark", "light"):
            _choose_theme(page, theme)
            deep_link = f"{demo_server}/admin/audit?event_type=auth.login&outcome=success&saved=1"
            page.goto(deep_link)
            expect(page.get_by_role("heading", name="Audit log", exact=True)).to_be_visible()
            page.evaluate("window.focus(); document.activeElement && document.activeElement.blur()")
            page.keyboard.press("Tab")
            skip = page.get_by_role("link", name="Skip to main content")
            expect(skip).to_be_focused()
            expect(skip).to_be_in_viewport()
            page.keyboard.press("Enter")
            main = page.locator("#main-content")
            expect(main).to_be_focused()
            expect(page).to_have_url(deep_link)
            page.keyboard.press("Tab")
            expect(main.get_by_placeholder("Event type or reference")).to_be_focused()


def test_react_parity_screens_render_at_desktop_width_in_both_themes(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        screens = [
            ("/admin/users", "Team"),
            ("/admin/audit?event_type=auth.login&outcome=success&page=1", "Audit log"),
            ("/admin/diagnostics", "Live diagnostics"),
        ]

        for theme in ("dark", "light"):
            _choose_theme(page, theme)
            for path, heading in screens:
                page.goto(f"{demo_server}{path}")
                expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                if heading == "Team":
                    expect(page.get_by_label("Invitation role")).to_have_value("user")
                    expect(page.get_by_role("combobox", name="Account status")).to_be_visible()
                    expect(page.get_by_role("textbox", name="Search name or email")).to_be_visible()
                elif heading == "Audit log":
                    expect(page.get_by_role("combobox", name="Event outcome")).to_have_value(
                        "success"
                    )
                    expect(
                        page.get_by_role("textbox", name="Event type or reference")
                    ).to_be_visible()
                    header = page.get_by_role("columnheader", name="Event", exact=True)
                    contrast = header.evaluate("""element => {
                        function luminance(rgb) {
                            const [r,g,b] = rgb.match(/[0-9]+/g).map(value => {
                                const v = Number(value) / 255;
                                return v <= 0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4;
                            });
                            return 0.2126*r + 0.7152*g + 0.0722*b;
                        }
                        const text = luminance(getComputedStyle(element).color);
                        const panel = luminance(getComputedStyle(element.closest('.panel')).backgroundColor);
                        return (Math.max(text,panel)+0.05)/(Math.min(text,panel)+0.05);
                    }""")
                    assert contrast >= 4.5
                    expect(page.get_by_placeholder("Event type or reference")).to_have_value(
                        "auth.login"
                    )
                else:
                    expect(
                        page.get_by_text(
                            "A stopped Databricks cluster or SQL warehouse can start and incur charges when the saved connection allows startup."
                        )
                    ).to_be_visible()

            page.get_by_role("button", name="Sign out").click()
            expect(page.get_by_role("heading", name="Welcome back", exact=True)).to_be_visible()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            expect(
                page.get_by_text("Demo mode uses simulated provider data", exact=False)
            ).to_be_visible()
            expect(page.get_by_label("Password", exact=True)).to_have_attribute("type", "password")
            expect(page.get_by_role("button", name="Show password")).to_be_visible()
            if theme == "dark":
                _react_login(page, demo_server)


def test_react_sign_in_password_demo_and_federated_controls(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{demo_server}/login")
        expect(
            page.get_by_text("Demo mode uses simulated provider data", exact=False)
        ).to_be_visible()
        password = page.get_by_label("Password", exact=True)
        password_value = "System-Test-48!Harbor"
        password.fill(password_value)
        expect(password).to_have_attribute("type", "password")
        password.focus()
        page.keyboard.press("Tab")
        show_password = page.get_by_role("button", name="Show password")
        expect(show_password).to_be_focused()
        page.keyboard.press("Enter")
        password = page.get_by_label("Password", exact=True)
        expect(password).to_have_attribute("type", "text")
        expect(password).to_have_value(password_value)
        page.keyboard.press("Enter")
        expect(page.get_by_label("Password", exact=True)).to_have_attribute("type", "password")
        page.get_by_label("Email address").fill("admin@example.gov")
        page.get_by_role("button", name="Sign in").click()
        expect(page.get_by_role("heading", name="Pipelines", exact=True)).to_be_visible()

        standard = browser.new_page()

        def standard_session(route: Route) -> None:
            response = route.fetch()
            body = response.json()
            body["features"]["demo"] = False
            route.fulfill(response=response, json=body)

        standard.route("**/api/ui/v1/session", standard_session)
        standard.goto(f"{demo_server}/login")
        expect(
            standard.get_by_text("Demo mode uses simulated provider data", exact=False)
        ).to_have_count(0)

        federated = browser.new_page()
        federated_login_requests = 0
        authenticated = False

        def federated_session(route: Route) -> None:
            body = {
                "authenticated": authenticated,
                "user": {
                    "id": "federated-user",
                    "email": "federated@example.gov",
                    "full_name": "Federated Operator",
                    "organization": "",
                    "job_title": "",
                    "phone": "",
                    "status": "active",
                    "roles": ["administrator"],
                    "preferred_color_mode": "dark",
                    "email_verified": True,
                }
                if authenticated
                else None,
                "csrf_token": "test-session-csrf-proof",
                "api_base": "/api/ui/v1",
                "mount_path": "",
                "authentication_mode": "trusted_header",
                "features": {"registration": False, "local_password": False, "demo": False},
            }
            route.fulfill(json=body)

        def federated_login(route: Route) -> None:
            nonlocal authenticated, federated_login_requests
            federated_login_requests += 1
            authenticated = True
            route.fulfill(json={"next": "/pipeline"})

        federated.route("**/api/ui/v1/session", federated_session)
        federated.route("**/api/ui/v1/auth/federated", federated_login)
        federated.goto(f"{demo_server}/login")
        expect(
            federated.get_by_role("button", name="Continue with organization sign-in")
        ).to_be_visible()
        expect(federated.get_by_label("Password", exact=True)).to_have_count(0)
        federated.get_by_role("button", name="Continue with organization sign-in").click()
        expect(federated.get_by_text("Federated Operator")).to_be_visible()
        assert federated_login_requests == 1


def test_react_shell_explains_javascript_and_bundle_recovery(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        no_javascript = browser.new_page(java_script_enabled=False)
        no_javascript.goto(f"{demo_server}/login")
        expect(no_javascript.get_by_role("heading", name="Loading Data Mover")).to_be_visible()
        expect(
            no_javascript.get_by_text(
                "If this page remains open, enable JavaScript or check that the app bundle is available, then reload Data Mover."
            )
        ).to_be_visible()

        blocked_bundle = browser.new_page()
        blocked_bundle.route("**/assets/react/assets/*.js", lambda route: route.abort())
        blocked_bundle.goto(f"{demo_server}/login")
        expect(blocked_bundle.get_by_role("heading", name="Loading Data Mover")).to_be_visible()
        expect(
            blocked_bundle.get_by_text(
                "If this page remains open, enable JavaScript or check that the app bundle is available, then reload Data Mover."
            )
        ).to_be_visible()


def test_react_diagnostics_cost_warning_and_route_matrix_consent(demo_server) -> None:
    readiness_requests: list[Route] = []
    matrix_bodies: list[dict] = []

    def handle_diagnostics(route: Route) -> None:
        path = urlparse(route.request.url).path
        if route.request.method == "POST" and path.endswith("/admin/diagnostics"):
            readiness_requests.append(route)
            return
        if route.request.method == "POST" and path.endswith("/admin/diagnostics/matrix/previews"):
            matrix_bodies.append(route.request.post_data_json or {})
            route.fulfill(json={"id": "matrix-preview"})
            return
        route.continue_()

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.route("**/api/ui/v1/admin/diagnostics**", handle_diagnostics)
        page.goto(f"{demo_server}/admin/diagnostics")
        warning = page.get_by_text(
            "A stopped Databricks cluster or SQL warehouse can start and incur charges when the saved connection allows startup."
        )
        readiness = page.locator(".readiness-launch button")
        expect(warning).to_be_visible()
        expect(readiness).to_have_attribute("aria-describedby", "readiness-cost-warning")

        _choose_theme(page, "light")
        expect(warning).to_be_visible()
        readiness.click()
        expect(readiness).to_have_text("Submitting…")
        expect(warning).to_be_visible()
        assert len(readiness_requests) == 1
        readiness_requests[0].fulfill(json={"run": {"id": "mock-readiness-run"}, "replayed": False})

        consent = page.locator(".consent-row input")
        consent.check()
        expect(consent).to_be_checked()
        page.get_by_role("button", name="Save test plan").click()
        expect(page.get_by_role("status").filter(has_text="Test plan saved")).to_be_visible()
        assert len(matrix_bodies) == 1 and matrix_bodies[0]["startup"] is True


def test_react_csv_switch_and_long_pipeline_name(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1024, "height": 768})
        _react_login(page, demo_server)
        source, destination = page.locator(".route-card").nth(0), page.locator(".route-card").nth(1)
        picker = source.locator("input[type=file]")
        name = "inventory_" * 12
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill(name)
        source.get_by_label("Provider").select_option("csv")
        picker.set_input_files(
            {"name": "regions.csv", "mimeType": "text/csv", "buffer": b"id,region\n1,west\n"}
        )
        source.get_by_role("button", name="Review source schema").click()
        destination.get_by_label("Provider").select_option("postgres")
        destination.get_by_role("combobox", name="Schema").select_option("public")
        destination.get_by_label("Table").select_option("__new__")
        destination.get_by_label("New table name").fill("demo_regions")
        save = page.get_by_role("button", name="Save pipeline")
        with page.expect_request(
            lambda r: r.method == "POST" and r.url.endswith("/pipelines")
        ) as request:
            save.click()
        submitted = request.value.post_data_json
        assert isinstance(submitted, dict)
        original = submitted["source_upload_id"]
        assert original
        saved = page.get_by_role("row").filter(has_text=name)
        edit = saved.get_by_role("button", name="Edit")
        refresh = page.get_by_role("button", name="Refresh history")
        expect(refresh).to_be_visible()
        for width in (1024, 1440):
            page.set_viewport_size({"width": width, "height": 800})
            expect(refresh).to_be_in_viewport()
            expect(edit).to_be_in_viewport()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert saved.evaluate(
                "(row) => {const box=row.closest('.table-wrap');return box.scrollWidth<=box.clientWidth+1}"
            )
        page.get_by_role("button", name="New pipeline").click()
        source.get_by_label("Provider").select_option("csv")
        picker.set_input_files(
            {"name": "salaries.csv", "mimeType": "text/csv", "buffer": b"id,salary\n1,50000\n"}
        )
        expect(source).to_contain_text("salaries.csv")
        edit.click()
        _answer(page, "Discard changes")
        expect(picker).to_have_value("")
        expect(source).to_contain_text("regions.csv")
        expect(source).not_to_contain_text("salaries.csv")
        source.get_by_role("button", name="Review source schema").click()
        expect(page.locator(".schema-preview")).to_contain_text("region")
        with page.expect_request(
            lambda r: r.method == "POST" and r.url.endswith("/pipelines")
        ) as edited:
            save.click()
        updated = edited.value.post_data_json
        assert isinstance(updated, dict)
        assert updated["source_upload_id"] == original
        expect(save).to_have_count(0)


def test_react_lost_live_updates_are_visible_and_recover_without_resubmission(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        _react_login(page, demo_server)
        requests = []
        held: list[Route] = []
        completed = {
            "run": {
                "id": "demo-run",
                "status": "succeeded",
                "data_impact": "verified",
                "events": [],
            }
        }

        def monitor(route: Route):
            requests.append(route.request.method)
            if len(requests) == 2:
                route.abort("internetdisconnected")
                return
            if len(requests) > 2:
                held.append(route)
                return
            route.fulfill(
                json={
                    "run": {
                        "id": "demo-run",
                        "status": "validating",
                        "data_impact": "",
                        "events": [],
                    }
                }
            )

        page.route("**/api/ui/v1/runs/demo-run?*", monitor)
        page.goto(f"{demo_server}/pipeline?run_id=demo-run")
        live = page.locator(".run-panel")
        expect(live.get_by_role("alert")).to_contain_text("Last updated")
        expect(live).not_to_contain_text("No change recorded")
        expect(live).to_contain_text("Update unavailable")
        live.get_by_role("button", name="Refresh transfer").click()
        expect(live.get_by_role("button", name="Refreshing…")).to_be_disabled()
        held.pop().fulfill(json=completed)
        expect(live.get_by_role("heading", name="Transfer succeeded")).to_be_visible()
        expect(live.get_by_role("alert")).to_have_count(0)
        expect(live.locator(".metric").filter(has_text="Destination")).to_contain_text("Verified")
        assert requests == ["GET", "GET", "GET"]


def test_react_account_and_connection_feedback_near_action(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        _react_login(page, demo_server)
        page.goto(f"{demo_server}/profile")
        page.get_by_label("Organization").fill("Demo")
        page.get_by_role("button", name="Save profile").click()
        expect(page.get_by_text("Profile updated.")).to_be_in_viewport()
        page.get_by_label("Current password", exact=True).fill(SYSTEM_PASSWORD)
        page.get_by_label("New password", exact=True).fill("Desktop-48!New-Password")
        page.get_by_label("Confirm new password", exact=True).fill("Desktop-48!Mismatched")
        page.get_by_role("button", name="Update password").click()
        expect(page.get_by_role("alert")).to_contain_text("do not match")
        expect(page.get_by_role("alert")).to_be_in_viewport()
        expect(page.get_by_text("Profile updated.")).to_have_count(0)
        page.goto(f"{demo_server}/security")
        card = page.locator(".connection-card").filter(has_text="PostgreSQL")
        card.get_by_text("Edit credentials").click()
        card.get_by_label("Application name").fill("Review")
        save = card.get_by_role("button", name="Save changes")
        save.click()
        notice = card.get_by_text("PostgreSQL connection settings saved.")
        expect(notice).to_be_in_viewport()
        card.get_by_label("Application name").fill("Second")
        page.route(
            "**/connections/postgres",
            lambda route: route.fulfill(status=503, json={"detail": "Save unavailable."}),
            times=1,
        )
        save.click()
        expect(card.get_by_role("alert")).to_be_in_viewport()
        expect(notice).to_have_count(0)


def test_react_missing_account_tokens_offer_recovery(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        for route in ("registration/verify", "invitations/accept", "password/reset"):
            page.goto(f"{demo_server}/{route}")
            expect(page.get_by_role("heading", name="This link is incomplete")).to_be_visible()
            expect(page.locator("form")).to_have_count(0)
            expect(page.get_by_role("link", name="Return to sign in")).to_have_attribute(
                "href", "/login"
            )
        page.get_by_role("link", name="Request a new reset link").click()
        expect(page).to_have_url(f"{demo_server}/password/forgot")


def test_react_report_can_retry_on_same_completed_run(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        _react_login(page, demo_server)
        page.goto(f"{demo_server}/admin/diagnostics")
        page.route("**/runs/*/report", lambda r: r.fulfill(status=503), times=2)
        page.get_by_role("button", name="Start readiness check").click()
        retry = page.get_by_role("button", name="Retry report")
        expect(retry).to_be_visible(timeout=20000)
        url = page.url
        with page.expect_response("**/runs/*/report") as failed:
            page.get_by_role("button", name="Refresh", exact=True).click()
        assert failed.value.status == 503
        retry.click()
        expect(page.get_by_role("button", name="Copy report")).to_be_enabled()
        expect(retry).to_have_count(0)
        assert (
            "readiness report"
            in page.get_by_label("Sanitized support report preview").input_value()
        )
        assert page.url == url


def test_react_reload_errors_keep_action_results_and_typing_focus(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        _react_login(browser.new_page(), demo_server)
        page = browser.new_page()
        _react_login(page, demo_server)
        page.goto(f"{demo_server}/profile")
        revoke = page.get_by_role("button", name="Revoke").first
        expect(revoke).to_be_visible()
        page.route(
            "**/account/activity",
            lambda route: route.fulfill(status=503, json={"detail": "Activity unavailable."}),
        )
        revoke.click()
        expect(page.get_by_text("Session revoked.")).to_be_visible()
        expect(page.get_by_role("alert")).to_contain_text("Activity unavailable.")

        attempt = {
            "id": "attempt",
            "status": "starting",
            "last_state": "PENDING",
            "requested_at": "2026-01-01T00:00:00Z",
            "poll_count": 1,
            "error_summary": "",
        }
        failing = False

        def attempts(route: Route) -> None:
            if failing:
                route.fulfill(status=503, json={"detail": "Status unavailable."})
            else:
                route.fulfill(json={"items": [attempt]})

        page.route("**/connections/databricks/compute-attempts", attempts)
        page.goto(f"{demo_server}/security")
        card = page.locator(".connection-card").filter(has_text="PostgreSQL")
        card.get_by_text("Edit credentials").click()
        field = card.get_by_label("Application name")
        field.fill("Review")
        card.get_by_role("button", name="Save changes").click()
        saved = card.get_by_text("PostgreSQL connection settings saved.")
        expect(saved).to_be_visible()
        expect(field).to_have_value("")
        field.click()
        page.keyboard.type("abc")
        failing = True
        expect(page.get_by_role("alert")).to_contain_text("Status unavailable.")
        page.keyboard.type("def")
        expect(field).to_have_value("abcdef")
        expect(saved).to_be_visible()
        expect(card.get_by_role("alert")).to_have_count(0)


def test_react_deleting_pipeline_updates_open_archive_and_blocks_retry(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        _react_login(page, demo_server)
        deleted = False
        pipeline = {
            "id": "saved-route",
            "name": "Saved route",
            "source_provider": "csv",
            "destination_provider": "postgres",
            "write_mode": "append",
            "updated_at": "2026-01-01T00:00:00Z",
        }

        def run() -> dict[str, object]:
            return {
                "id": "failed-run",
                "pipeline_id": None if deleted else "saved-route",
                "status": "failed",
                "stage": "loading",
                "attempt": 1,
                "queued_at": "2026-01-01T00:00:00Z",
                "retryable": True,
                "events": [],
            }

        def remove(route: Route) -> None:
            nonlocal deleted
            assert route.request.method == "DELETE"
            deleted = True
            route.fulfill(json={"deleted": True})

        def archive(route: Route) -> None:
            items = [run()] if deleted else []
            route.fulfill(json={"items": items, "page": 1, "pages": 1, "total": len(items)})

        page.route(
            "**/api/ui/v1/pipelines",
            lambda route: route.fulfill(json={"items": [] if deleted else [pipeline]}),
        )
        page.route("**/api/ui/v1/pipelines/saved-route", remove)
        page.route("**/history/deleted-pipelines?*", archive)
        page.route("**/runs/failed-run?*", lambda route: route.fulfill(json={"run": run()}))
        page.goto(f"{demo_server}/pipeline?run_id=failed-run")
        monitor = page.locator(".run-panel")
        retry = monitor.get_by_role("button", name="Retry with new run")
        expect(retry).to_be_visible()
        page.get_by_role("button", name="Deleted pipeline runs").click()
        history = page.locator(".history-panel")
        expect(history).to_contain_text("No transfers from deleted pipelines.")
        page.get_by_role("button", name="More actions for Saved route").click()
        page.get_by_role("button", name="Delete Saved route").click()
        _answer(page, "Delete pipeline")
        expect(history.get_by_role("button", name="Open")).to_have_count(1)
        expect(retry).to_have_count(0)
        expect(monitor).to_contain_text("its pipeline was deleted")
        page.reload()
        expect(monitor).to_contain_text("its pipeline was deleted")
        expect(retry).to_have_count(0)


def _choose_theme(page: Page, theme: str) -> None:
    # The first toggle switches away from the computer's setting.
    page.emulate_media(color_scheme="light" if theme == "dark" else "dark")
    if page.locator("html").get_attribute("data-theme") != theme:
        page.get_by_role("button", name="Toggle color theme").click()
    expect(page.locator("html")).to_have_attribute("data-theme", theme)


def _mock_pipelines(page: Page, items: list[dict]) -> None:
    page.route(
        "**/api/ui/v1/pipelines",
        lambda route: (
            route.fulfill(json={"items": items})
            if route.request.method == "GET"
            else route.continue_()
        ),
    )


def _listed_pipeline(index: int, status: str = "", active: bool = False) -> dict:
    return {
        "id": f"route-{index}",
        "name": f"Route {index}",
        "source_provider": "postgres",
        "source_namespace": "public",
        "source_object": "asset_inventory",
        "source_upload_id": None,
        "destination_provider": "postgres",
        "destination_namespace": "public",
        "destination_object": "copy",
        "destination_create": True,
        "write_mode": "append",
        "source_locator": None,
        "destination_locator": None,
        "write_policy": None,
        "guardrail_actions": [],
        "updated_at": "2026-01-01T00:00:00Z",
        "has_active_run": active,
        "last_run": {
            "id": f"run-{index}",
            "status": status,
            "queued_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:01:00Z",
            "error_summary": "",
        }
        if status
        else None,
    }


def test_react_run_and_edit_stay_visible_in_a_long_list(demo_server) -> None:
    items = [_listed_pipeline(index) for index in range(1, 26)]
    items[24]["has_active_run"] = True
    items[2] = _listed_pipeline(3, "failed")
    started: list[Route] = []
    finished = {
        "id": "new-run",
        "pipeline_id": "route-25",
        "status": "failed",
        "stage": "loading",
        "data_impact": "rolled_back",
        "source_rows": "3",
        "source_rows_measured": True,
        "loaded_rows": "3",
        "loaded_rows_measured": True,
        "error_summary": "The source column “region” is not in the destination table.",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:01:05Z",
        "events": [
            {
                "sequence": 1,
                "level": "error",
                "message": "Load refused.",
                "occurred_at": "2026-01-01T00:01:05Z",
            }
        ],
    }

    def start(route: Route) -> None:
        started.append(route)
        route.fulfill(json={"run": finished, "replayed": False})

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _react_login(page, demo_server)
        _mock_pipelines(page, items)
        page.route(
            "**/pipelines/route-25/runs?*",
            lambda route: route.fulfill(json={"items": [], "page": 1, "pages": 1, "total": 0}),
        )
        page.route("**/pipelines/route-25/runs", start)
        page.reload()
        last = page.get_by_role("row").filter(has_text="Route 25")

        # Cancelling while lists still load must also return focus.
        catalogs: list[Route] = []
        page.route("**/catalog/postgres/namespaces", lambda route: catalogs.append(route), times=2)
        edit = last.get_by_role("button", name="Edit", exact=True)
        edit.click()
        heading = page.get_by_role("heading", name="Edit pipeline")
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()
        page.locator("form").get_by_role("button", name="Cancel").click()
        expect(heading).to_have_count(0)
        expect(edit).to_be_disabled()
        for route in catalogs:
            route.continue_()
        expect(edit).to_be_focused()

        run = last.get_by_role("button", name="Run", exact=True)
        run.click()
        expect(page.get_by_role("dialog", name="“Route 25” is already running")).to_be_visible()
        _answer(page, "Cancel")
        expect(run).to_be_focused()
        assert started == []
        run.click()
        _answer(page, "Run again")
        result = page.get_by_role("heading", name="Transfer failed", exact=True)
        expect(result).to_be_focused()
        expect(result).to_be_in_viewport()
        assert len(started) == 1
        panel = page.locator(".run-panel")
        expect(panel).to_contain_text("“region” is not in the destination table")
        expect(panel.locator(".run-outcome")).to_contain_text("0 rows kept.")
        expect(panel.locator(".run-outcome")).to_contain_text("after 1 min 5 s.")
        expect(panel).not_to_contain_text("LIVE TRANSFER")
        panel.get_by_role("button", name="Close", exact=True).click()
        expect(run).to_be_focused()

        page.get_by_label("Last result").select_option("failed")
        rows = page.locator(".saved-routes tbody tr")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Route 3")
        expect(rows).to_contain_text("Failed")
        page.get_by_label("Last result").select_option("succeeded")
        page.get_by_role("button", name="Show all pipelines").click()
        expect(rows).to_have_count(25)


def test_react_retry_warns_while_another_transfer_is_active(demo_server) -> None:
    item = _listed_pipeline(1, "failed", active=True)
    failed = {
        "id": "run-1",
        "pipeline_id": "route-1",
        "status": "failed",
        "stage": "loading",
        "data_impact": "unchanged",
        "error_summary": "The destination was unavailable.",
        "retryable": True,
        "events": [],
    }
    retries: list[Route] = []

    def retry(route: Route) -> None:
        retries.append(route)
        route.fulfill(json={"run": failed | {"id": "run-2", "status": "queued"}, "replayed": False})

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _react_login(page, demo_server)
        _mock_pipelines(page, [item, _listed_pipeline(2, "succeeded")])
        page.route("**/api/ui/v1/runs/run-1*", lambda route: route.fulfill(json={"run": failed}))
        page.route("**/api/ui/v1/runs/run-1/retry", retry)
        page.goto(f"{demo_server}/pipeline")

        # A newer run failed while an earlier one is still active, so both filters list it.
        rows = page.locator(".saved-routes tbody tr")
        for option in ("active", "failed"):
            page.get_by_label("Last result").select_option(option)
            expect(rows).to_have_count(1)
            expect(rows).to_contain_text("Route 1")
            expect(rows).to_contain_text("An earlier run is still active")

        rows.get_by_role("button", name="Open last run of Route 1").click()
        button = page.get_by_role("button", name="Retry with new run")
        button.click()
        expect(page.get_by_role("dialog", name="“Route 1” is already running")).to_be_visible()
        _answer(page, "Cancel")
        expect(button).to_be_focused()
        assert retries == []
        button.click()
        _answer(page, "Retry anyway")
        expect(page.get_by_role("heading", name="Transfer queued")).to_be_visible()
        assert len(retries) == 1


@pytest.mark.parametrize("action", ["run", "retry"])
def test_react_outdated_active_run_check_still_warns(demo_server, action: str) -> None:
    failed = {
        "id": "run-1",
        "pipeline_id": "route-1",
        "status": "failed",
        "stage": "loading",
        "data_impact": "unchanged",
        "error_summary": "The destination was unavailable.",
        "retryable": True,
        "events": [],
    }
    idle = [_listed_pipeline(1, "failed")]
    held: list[Route] = []
    posts: list[Route] = []

    def submit(route: Route) -> None:
        posts.append(route)
        route.fulfill(json={"run": failed | {"id": "run-2", "status": "queued"}, "replayed": False})

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _react_login(page, demo_server)
        _mock_pipelines(page, idle)
        page.route("**/api/ui/v1/runs/run-1*", lambda route: route.fulfill(json={"run": failed}))
        page.route("**/api/ui/v1/runs/run-1/retry", submit)
        page.route("**/api/ui/v1/pipelines/route-1/runs", submit)
        page.goto(f"{demo_server}/pipeline")
        row = page.locator(".saved-routes tbody tr")
        button = row.get_by_role("button", name="Run", exact=True)
        if action == "retry":
            row.get_by_role("button", name="Open last run of Route 1").click()
            button = page.get_by_role("button", name="Retry with new run")
        expect(button).to_be_enabled()

        # Hold the check, then let a newer refresh report a transfer started elsewhere.
        elsewhere = _listed_pipeline(1, "validating", active=True)
        elsewhere["last_run"]["id"] = "run-elsewhere"
        _mock_pipelines(page, [elsewhere])
        page.route("**/api/ui/v1/pipelines", lambda route: held.append(route), times=1)
        with page.expect_request("**/api/ui/v1/pipelines"):
            button.click()
        page.get_by_role("button", name="Refresh", exact=True).click()
        expect(row).to_contain_text("Validating")
        assert len(held) == 1
        held[0].fulfill(json={"items": idle})

        dialog = page.get_by_role("dialog", name="“Route 1” is already running")
        expect(dialog).to_be_visible()
        assert posts == []
        _answer(page, "Cancel")
        expect(button).to_be_focused()
        assert posts == []
        button.click()
        expect(dialog).to_be_visible()
        _answer(page, "Run again" if action == "run" else "Retry anyway")
        expect(page.get_by_role("heading", name="Transfer queued")).to_be_visible()
        assert len(posts) == 1


def test_react_warns_when_the_server_reports_an_active_transfer(demo_server) -> None:
    # Another session starts a transfer after the list is checked, so only the server knows.
    submissions: list[dict] = []

    def submit(route: Route) -> None:
        body = route.request.post_data_json
        assert body is not None
        submissions.append(body)
        if body["allow_concurrent"]:
            run = {"id": "run-2", "pipeline_id": "route-1", "status": "queued", "events": []}
            route.fulfill(json={"run": run, "replayed": False})
        else:
            detail = "This pipeline is already running."
            route.fulfill(status=409, json={"detail": detail, "code": "run_active"})

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _react_login(page, demo_server)
        _mock_pipelines(page, [_listed_pipeline(1)])
        page.route("**/api/ui/v1/pipelines/route-1/runs", submit)
        page.goto(f"{demo_server}/pipeline")
        button = page.locator(".saved-routes tbody").get_by_role("button", name="Run", exact=True)
        dialog = page.get_by_role("dialog", name="“Route 1” is already running")

        button.click()
        expect(dialog).to_be_visible()
        _answer(page, "Cancel")
        expect(button).to_be_focused()
        expect(page.get_by_role("alert")).to_have_count(0)
        assert [body["allow_concurrent"] for body in submissions] == [False]

        button.click()
        expect(dialog).to_be_visible()
        _answer(page, "Run again")
        expect(page.get_by_role("heading", name="Transfer queued")).to_be_visible()
        assert [body["allow_concurrent"] for body in submissions] == [False, False, True]
        assert len({body["idempotency_key"] for body in submissions}) == 1


def test_react_delayed_list_refresh_cannot_replace_a_newer_one(demo_server) -> None:
    held: list[Route] = []
    old = [_listed_pipeline(1, "failed", active=True), _listed_pipeline(2)]
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _react_login(page, demo_server)
        _mock_pipelines(page, old)
        page.goto(f"{demo_server}/pipeline")
        rows = page.locator(".saved-routes tbody tr")
        expect(rows).to_have_count(2)

        # The list reloads by itself while a transfer is active. Hold that request.
        page.route("**/api/ui/v1/pipelines", lambda route: held.append(route), times=1)
        for _ in range(100):
            if held:
                break
            page.wait_for_timeout(100)
        _mock_pipelines(page, [_listed_pipeline(1, "succeeded")])
        page.get_by_role("button", name="Refresh", exact=True).click()
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Succeeded")

        assert len(held) == 1
        with page.expect_response("**/api/ui/v1/pipelines"):
            held[0].fulfill(json={"items": old})
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => setTimeout(done)))")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Succeeded")


def test_react_renames_a_pipeline_without_reviewing_its_source(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.get_by_role("button", name="New pipeline").click()
        save = page.get_by_role("button", name="Save pipeline")
        status = page.locator("#save-status")
        expect(status).to_have_text("Give the pipeline a name.")
        page.get_by_label("Pipeline name").fill("Before rename")
        expect(status).to_have_text("Choose a source.")
        source, destination = page.locator(".route-card").all()
        _pick_object(
            source,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "asset_inventory"}),
        )
        _pick_object(
            destination,
            "postgres",
            ("Schema", "Table"),
            ({"value": "public"}, {"value": "__new__"}),
        )
        destination.get_by_label("New table name").fill("renamed_copy")
        expect(status).to_contain_text("Review the source schema")
        expect(save).to_be_disabled()
        source.get_by_role("button", name="Review source schema").click()
        expect(status).to_have_text("Ready to save.")
        save.click()
        expect(page.get_by_role("status").filter(has_text="Saved “Before rename”")).to_be_visible()

        row = page.get_by_role("row").filter(has_text="Before rename")
        expect(row).to_contain_text("Never run")
        row.get_by_role("button", name="Edit", exact=True).click()
        expect(status).to_have_text("No changes to save yet.")
        page.get_by_label("Pipeline name").fill("After rename")
        expect(status).to_contain_text("Only the name changed")
        with page.expect_request(lambda request: request.method == "PATCH") as renamed:
            save.click()
        assert renamed.value.post_data_json == {"name": "After rename"}
        expect(page.get_by_role("row").filter(has_text="After rename")).to_be_visible()


def test_react_ended_session_returns_after_sign_in_and_keeps_an_unsaved_draft(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.goto(f"{demo_server}/admin/users")
        expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()
        expect(page).to_have_title("Team · Data Mover")
        page.context.clear_cookies()
        page.get_by_role("button", name="Filter", exact=True).click()
        expect(page.get_by_text("Your session ended.", exact=False)).to_be_visible()
        page.get_by_label("Email address").fill("admin@example.gov")
        page.get_by_label("Password", exact=True).fill(SYSTEM_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()

        page.goto(f"{demo_server}/pipeline")
        page.get_by_role("button", name="New pipeline").click()
        page.get_by_label("Pipeline name").fill("Keep this draft")
        page.context.clear_cookies()
        page.locator(".route-card").first.get_by_label("Provider").select_option("postgres")
        expect(page.get_by_role("link", name="Sign in on a new tab")).to_be_visible()
        expect(page.get_by_label("Pipeline name")).to_have_value("Keep this draft")
        with page.context.expect_page() as opened:
            page.get_by_role("link", name="Sign in on a new tab").click()
        sign_in = opened.value
        sign_in.get_by_label("Email address").fill("admin@example.gov")
        sign_in.get_by_label("Password", exact=True).fill(SYSTEM_PASSWORD)
        sign_in.get_by_role("button", name="Sign in").click()
        expect(sign_in.get_by_role("heading", name="Pipelines", exact=True)).to_be_visible()
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role("link", name="Sign in on a new tab")).to_have_count(0)
        expect(page.get_by_label("Pipeline name")).to_have_value("Keep this draft")


def test_react_sign_in_and_unknown_pages_follow_the_computers_color_setting(demo_server) -> None:
    background = "() => getComputedStyle(document.body).backgroundColor"
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        colors = []
        for scheme in ("light", "dark"):
            page = browser.new_page(color_scheme=scheme)
            page.goto(f"{demo_server}/login")
            expect(page.get_by_role("heading", name="Welcome back")).to_be_visible()
            colors.append(page.evaluate(background))
            response = page.goto(f"{demo_server}/no-such-page")
            assert response is not None and response.status == 404
            expect(page.get_by_role("heading", name="This page doesn’t exist")).to_be_visible()
            expect(page).to_have_title("Page not found · Data Mover")
            expect(page.locator(".brand-mark")).to_have_text("DM")
            assert page.evaluate(background) == colors[-1]
        assert colors == ["rgb(243, 246, 249)", "rgb(11, 18, 32)"]

        page = browser.new_page(color_scheme="light")
        _react_login(page, demo_server)
        html = page.locator("html")
        for scheme, color in zip(("light", "dark"), colors, strict=True):
            page.emulate_media(color_scheme=scheme)
            page.reload()
            expect(page.get_by_role("heading", name="Pipelines", exact=True)).to_be_visible()
            assert html.get_attribute("data-theme") is None
            assert page.evaluate(background) == color
        page.get_by_role("button", name="Toggle color theme").click()
        expect(html).to_have_attribute("data-theme", "light")
        page.reload()
        expect(page.get_by_role("heading", name="Pipelines", exact=True)).to_be_visible()
        expect(html).to_have_attribute("data-theme", "light")
        assert page.evaluate(background) == colors[0]


def test_react_audit_shows_routine_events_only_on_request(demo_server) -> None:
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _react_login(page, demo_server)
        page.request.get(f"{demo_server}/api/ui/v1/catalog/postgres/namespaces")
        page.goto(f"{demo_server}/admin/audit")
        used = page.get_by_role("row").filter(has_text="api_token.used")
        expect(page.get_by_role("row").filter(has_text="auth.login").first).to_be_visible()
        expect(used).to_have_count(0)
        page.get_by_role("checkbox", name="Show routine events").click()
        expect(page.get_by_role("checkbox", name="Show routine events")).to_be_checked()
        expect(used.first).to_be_visible()
        expect(page).to_have_url(f"{demo_server}/admin/audit?routine=1")
        used.first.get_by_role("button", name="Details").click()
        page.keyboard.press("Tab")
        expect(page.locator(".audit-detail pre")).to_be_focused()
