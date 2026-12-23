"""Workbench proxy Location behavior without a Docker deployment."""

import runpy
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/s/session/p/8000/login", "/proxy/8000/s/session/p/8000/login"),
        ("http://127.0.0.1:8787/s/session/login", "http://127.0.0.1:8787/s/session/login"),
        ("/proxy/8000/login", "/proxy/8000/login"),
        ("login", "login"),
        ("  ", ""),
    ],
)
def test_proxy_prefixes_only_path_absolute_locations(monkeypatch, location, expected) -> None:
    monkeypatch.setenv("REWRITE_PROXY_PREFIX", "/proxy/8000")
    monkeypatch.setenv("REWRITE_UPSTREAM", "http://app:8000")
    proxy = runpy.run_path(str(Path(__file__).parents[1] / "docker" / "location_rewrite_proxy.py"))
    assert proxy["_rewrite_location"](location) == expected
