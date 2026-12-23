from __future__ import annotations

from app.config import get_settings
from app.dev_trace import dev_trace, is_dev_trace_enabled


def test_dev_trace_off_by_default_under_pytest(capsys, monkeypatch) -> None:
    assert is_dev_trace_enabled() is False
    dev_trace("should-be-silent", path="/login")
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("ACCESS_REGISTRY_DEV_TRACE", "1")
    dev_trace("route", path="/login")
    assert capsys.readouterr().out == "[access-registry:dev] route path='/login'\n"


def test_dev_trace_force_flag(monkeypatch) -> None:
    monkeypatch.setenv("ACCESS_REGISTRY_DEV_TRACE", "1")
    assert is_dev_trace_enabled() is True
    monkeypatch.setenv("ACCESS_REGISTRY_DEV_TRACE", "0")
    assert is_dev_trace_enabled() is False


def test_dev_trace_respects_app_env_when_forced_off_cleared(monkeypatch) -> None:
    monkeypatch.delenv("ACCESS_REGISTRY_DEV_TRACE", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    assert is_dev_trace_enabled() is False

    monkeypatch.setenv("APP_ENV", "development")
    get_settings.cache_clear()
    assert is_dev_trace_enabled() is True
