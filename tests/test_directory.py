"""Unit tests for government directory lookup fail-open / fail-closed behavior."""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest

from app.config import get_settings
from app.services.directory import (
    DirectoryEligibilityError,
    DirectoryUnavailableError,
    validate_directory_email,
)


def _run(coro):
    return asyncio.run(coro)


def _json_transport(
    *, status_code: int = 200, payload: object | None = None
) -> httpx2.MockTransport:
    body = json.dumps(payload if payload is not None else {}).encode()

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status_code, content=body, request=request)

    return httpx2.MockTransport(handler)


@pytest.fixture()
def settings(access_app, monkeypatch):
    monkeypatch.setenv("DIRECTORY_LOOKUP_URL", "https://directory.example.gov/lookup")
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "example.gov")
    get_settings.cache_clear()
    return get_settings()


def test_no_directory_url_returns_none(access_app, monkeypatch):
    monkeypatch.setenv("DIRECTORY_LOOKUP_URL", "")
    monkeypatch.setenv("DIRECTORY_LOOKUP_REQUIRED", "false")
    get_settings.cache_clear()
    result = _run(validate_directory_email("user@example.gov", get_settings()))
    assert result is None


def test_required_directory_without_url_raises(access_app, monkeypatch):
    monkeypatch.setenv("DIRECTORY_LOOKUP_URL", "")
    monkeypatch.setenv("DIRECTORY_LOOKUP_REQUIRED", "true")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="DIRECTORY_LOOKUP_URL"):
        get_settings()


def test_success_returns_record(settings):
    transport = _json_transport(
        payload={"email": "user@example.gov", "display_name": "User Example"}
    )
    record = _run(validate_directory_email("user@example.gov", settings, transport=transport))
    assert record is not None
    assert record.email == "user@example.gov"
    assert record.display_name == "User Example"


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    ("status", "payload"),
    [(404, {}), (200, {"email": "other@example.gov"})],
    ids=["missing", "mismatch"],
)
def test_directory_eligibility_depends_on_lookup_policy(settings, required, status, payload):
    settings = settings.model_copy(update={"directory_lookup_required": required})
    transport = _json_transport(status_code=status, payload=payload)
    check = validate_directory_email("user@example.gov", settings, transport=transport)
    if required:
        with pytest.raises(DirectoryEligibilityError):
            _run(check)
    else:
        assert _run(check) is None


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("failure", ["connect", "invalid-json"])
def test_directory_unavailable_depends_on_lookup_policy(settings, required, failure):
    settings = settings.model_copy(update={"directory_lookup_required": required})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if failure == "connect":
            raise httpx2.ConnectError("down", request=request)
        return httpx2.Response(200, content=b"not-json", request=request)

    check = validate_directory_email(
        "user@example.gov", settings, transport=httpx2.MockTransport(handler)
    )
    if required:
        with pytest.raises(DirectoryUnavailableError):
            _run(check)
    else:
        assert _run(check) is None


def test_nested_json_and_extended_name_are_supported(settings):
    payload = json.dumps(
        {
            "attributes": {
                "mail": ["user@example.gov"],
                "givenName": ["Casey"],
                "sn": ["Mover"],
            }
        }
    )
    record = _run(
        validate_directory_email(
            "user@example.gov",
            settings,
            transport=_json_transport(payload=payload),
        )
    )
    assert record is not None
    assert record.display_name == "Casey Mover"
