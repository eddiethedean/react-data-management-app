"""Native application-cookie coverage for Posit Connect."""

from contextlib import closing

from fastapi.testclient import TestClient

from app.security.cookies import (
    ACCESS_COOKIE,
    PREAUTH_CSRF_COOKIE,
    REFRESH_COOKIE,
    SESSION_CSRF_COOKIE,
)
from tests.helpers import API, preauth_proof, web_login


def test_native_connect_login_round_trip(access_app, monkeypatch):
    """Connect adds the content prefix to upstream cookies scoped at /."""
    monkeypatch.setenv("POSIT_PRODUCT", "CONNECT")
    mount = "/content/access-registry"
    connect_headers = {"RStudio-Connect-App-Base-URL": f"https://connect.example.gov{mount}/"}
    with closing(
        TestClient(access_app, root_path=mount, base_url="https://connect.example.gov")
    ) as client:
        issued = client.get(f"{mount}{API}/auth/preauth", headers=connect_headers)
        assert any(
            header.startswith(f"{PREAUTH_CSRF_COOKIE}=") and "Path=/;" in header
            for header in issued.headers.get_list("set-cookie")
        )
        web_login(client, mount=mount, headers=connect_headers)
        profile = client.get(f"{mount}{API}/account", headers=connect_headers)
        assert profile.status_code == 200
        for cookie_name in (ACCESS_COOKIE, REFRESH_COOKIE, SESSION_CSRF_COOKIE):
            assert (
                next(cookie for cookie in client.cookies.jar if cookie.name == cookie_name).path
                == "/"
            )
        refresh = client.cookies[REFRESH_COOKIE]
        csrf_proof = client.cookies[SESSION_CSRF_COOKIE]
        stale = {
            **connect_headers,
            "Cookie": f"{ACCESS_COOKIE}=expired; {REFRESH_COOKIE}={refresh}; {SESSION_CSRF_COOKIE}={csrf_proof}",
        }
        client.cookies.clear()
        refreshed = client.get(f"{mount}{API}/account", headers=stale)
        client.cookies.clear()
        duplicate = client.get(f"{mount}{API}/account", headers=stale)
        assert refreshed.status_code == duplicate.status_code == 200
        replacement = refreshed.cookies[REFRESH_COOKIE]
        assert replacement != refresh
        assert duplicate.cookies[REFRESH_COOKIE] == replacement


def test_connect_header_cannot_override_asgi_mount(access_app, monkeypatch):
    monkeypatch.setenv("POSIT_PRODUCT", "CONNECT")
    mount = "/content/example"
    with closing(TestClient(access_app, root_path=mount)) as client:
        response = client.get(
            f"{mount}/login",
            headers={"RStudio-Connect-App-Base-URL": "https://connect.example.gov/content/wrong/"},
        )
        assert response.status_code == 400
    monkeypatch.delenv("POSIT_PRODUCT")
    with closing(TestClient(access_app, root_path=mount)) as client:
        proof = preauth_proof(
            client,
            mount=mount,
            headers={"RStudio-Connect-App-Base-URL": f"https://spoofed.example.gov{mount}"},
        )
        assert proof
        assert (
            next(cookie for cookie in client.cookies.jar if cookie.name == PREAUTH_CSRF_COOKIE).path
            == mount
        )


def test_duplicate_connect_headers_are_rejected(access_app, monkeypatch):
    monkeypatch.setenv("POSIT_PRODUCT", "CONNECT")
    mount = "/content/example"
    header = ("RStudio-Connect-App-Base-URL", f"https://connect.example.gov{mount}")
    with closing(TestClient(access_app, root_path=mount)) as client:
        response = client.get(f"{mount}/login", headers=[header, header])
        assert response.status_code == 400


def test_mount_preserves_report_login_navigation_and_format(access_app):
    from urllib.parse import parse_qs, urlsplit

    mount = "/content/example"
    with closing(TestClient(access_app, root_path=mount, follow_redirects=False)) as client:
        report = f"{mount}/admin/diagnostics/runs/missing/report"
        for params in ({}, {"mode": "latest"}):
            response = client.get(report, headers={"Accept": "text/html"}, params=params)
            assert response.status_code == 303
            location = urlsplit(response.headers["location"])
            assert location.path == f"{mount}/login"
            assert parse_qs(location.query)["next"][0].startswith(
                "/admin/diagnostics/runs/missing/report"
            )
        web_login(client, mount=mount)
        assert client.get(report).status_code == 404
