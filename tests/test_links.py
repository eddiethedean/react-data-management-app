from __future__ import annotations

import pytest

from app.config import Settings
from app.services.links import public_url


@pytest.mark.parametrize(
    ("base", "path", "query", "expected"),
    [
        (
            "https://workbench.example.mil/s/session-token/p/8765",
            "/invitations/accept",
            {"token": "token/with spaces+symbols"},
            "https://workbench.example.mil/s/session-token/p/8765/invitations/accept?token=token%2Fwith+spaces%2Bsymbols",
        ),
        (
            "http://127.0.0.1:8000",
            "/login",
            {"next": "/pipeline"},
            "http://127.0.0.1:8000/login?next=%2Fpipeline",
        ),
    ],
)
def test_public_url_preserves_mount_and_encodes_query(base, path, query, expected) -> None:
    assert public_url(Settings(public_base_url=base), path, query=query) == expected
