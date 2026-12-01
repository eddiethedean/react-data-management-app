from __future__ import annotations

import pytest

from app.application.email import OutboundEmail, email_action_url
from app.config import Settings
from app.infrastructure.email import SmtpEmailTransport
from app.models import EmailOutbox
from app.services.mailer import _html_body as render_outbox_html


@pytest.mark.parametrize("render", ["smtp", "outbox"])
def test_email_html_escapes_values_and_only_links_valid_http_urls(render: str) -> None:
    settings = Settings(app_name="<img src=x onerror=alert(1)>")
    body = "Continue:\nhttps://example.test/accept?token=a&next=b"
    if render == "smtp":
        html = SmtpEmailTransport(settings)._html_body(
            OutboundEmail("person@example.test", "Invitation <script>alert(1)</script>", body)
        )
    else:
        html = render_outbox_html(
            EmailOutbox(subject="Invitation <script>alert(1)</script>", body_text=body), settings
        )

    assert "<img src=x" not in html
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'href="https://example.test/accept?token=a&amp;next=b"' in html
    assert "Continue to Data Mover" in html


@pytest.mark.parametrize(
    "text",
    ["javascript:alert(1)", "https://user:pass@example.test/path", "https://example.test:0/path"],
)
def test_email_action_url_rejects_unsafe_urls(text: str) -> None:
    assert email_action_url(text) is None


def test_email_action_url_accepts_http_and_https_urls() -> None:
    assert email_action_url("go to https://example.test/path") == "https://example.test/path"
    assert email_action_url("go to http://localhost:8000/path") == "http://localhost:8000/path"
