"""Application shell and authenticated account smoke coverage."""

from fastapi.testclient import TestClient

from tests.helpers import ADMIN_EMAIL, API, csrf_headers, web_login


def test_health(client: TestClient):
    assert client.get("/health").json() == {"status": "ok"}


def test_login_and_profile(client: TestClient):
    page = client.get("/login")
    assert page.status_code == 200 and 'id="root"' in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get(f"{API}/account").status_code == 401
    web_login(client)
    assert client.get(f"{API}/account").json()["user"]["email"] == ADMIN_EMAIL
    assert client.post(f"{API}/auth/logout", headers=csrf_headers(client)).status_code == 200
    assert client.get(f"{API}/account").status_code == 401


def test_logout_clears_stale_browser_state_without_an_active_session(client: TestClient):
    response = client.post(f"{API}/auth/logout")
    assert response.status_code == 200
    cleared = response.headers.get_list("set-cookie")
    assert any(
        header.startswith("access_registry_access=") and "Max-Age=0" in header for header in cleared
    )
