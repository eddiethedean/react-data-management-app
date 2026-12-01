"""Email delivery contracts independent of FastAPI and SMTP implementations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

_URL_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


@dataclass(frozen=True)
class OutboundEmail:
    recipient: str
    subject: str
    body_text: str


class EmailTransport(Protocol):
    def send(self, message: OutboundEmail) -> None: ...


def email_action_url(text: str) -> str | None:
    """Return a validated absolute HTTP(S) URL for an email action button."""

    match = _URL_PATTERN.search(text)
    if not match:
        return None
    candidate = match.group(0).rstrip(".,;)")
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    try:
        parsed_port = parsed.port
    except ValueError:
        return None
    if parsed_port == 0:
        return None
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(ord(character) < 32 or ord(character) == 127 for character in candidate)
    ):
        return None
    return candidate
