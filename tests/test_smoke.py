"""Application shell and authenticated account smoke coverage."""

import pytest
from fastapi.testclient import TestClient

from tests.helpers import ADMIN_EMAIL, API, csrf_headers, web_login


@pytest.mark.parametrize(("path", "status"), [("/health", "ok"), ("/ready", "ready")])
def test_service_status(client: TestClient, path, status):
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"status": status}


def test_login_and_profile(client: TestClient):
    page = client.get("/login")
    assert page.status_code == 200 and 'id="root"' in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get(f"{API}/account").status_code == 401
    web_login(client)
    account = client.get(f"{API}/account")
    assert account.status_code == 200
    assert account.json()["user"]["email"] == ADMIN_EMAIL
    assert client.post(f"{API}/auth/logout", headers=csrf_headers(client)).status_code == 200
    assert client.get(f"{API}/account").status_code == 401


def test_logout_clears_stale_browser_state_without_an_active_session(client: TestClient):
    response = client.post(f"{API}/auth/logout")
    assert response.status_code == 200
    cleared = response.headers.get_list("set-cookie")
    assert any(
        header.startswith("access_registry_access=") and "Max-Age=0" in header for header in cleared
    )


def test_slow_connection_check_allows_concurrent_health_request(
    client, demo_connections, monkeypatch
):
    import asyncio
    import threading

    import httpx2

    from app import api

    web_login(client)
    headers = csrf_headers(client)
    started = threading.Event()
    release = threading.Event()
    original = api.test_user_connection

    def wait_for_health(*args, **kwargs):
        started.set()
        assert release.wait(timeout=5), "Health request blocked by provider check"
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "test_user_connection", wait_for_health)

    async def check():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=client.app),
            base_url="http://testserver",
            cookies=client.cookies,
        ) as browser:
            pending = asyncio.create_task(
                browser.post(f"{API}/connections/postgres/test", headers=headers)
            )
            try:
                assert await asyncio.to_thread(started.wait, 5)
                response = await browser.get("/health")
                assert response.json() == {"status": "ok"}
                assert not pending.done()
            finally:
                release.set()
                result = await pending
            assert result.status_code == 200, result.text
            assert result.json()["provider"] == "postgres"

    asyncio.run(check())
