"""Private, persistent secrets for local development only."""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path


def _private_local_value(path: Path, make_value: Callable[[], str]) -> str:
    """Load or atomically create a private local value."""
    path.parent.mkdir(  # skylos: ignore[SKY-D215] Internal callers pass fixed local paths; request data cannot select a secret location.
        mode=0o700, parents=True, exist_ok=True
    )
    try:
        descriptor = os.open(  # skylos: ignore[SKY-D215] Internal callers use fixed repository-local paths, never request data.
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        temporary_fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(temporary_fd, 0o600)
            with os.fdopen(temporary_fd, "wb") as handle:
                handle.write(make_value().encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary_path, path)
            except FileExistsError:
                # Another local process won the atomic create race.
                pass
        finally:
            temporary_path.unlink(missing_ok=True)
        descriptor = os.open(  # skylos: ignore[SKY-D215] Internal callers use fixed repository-local paths, never request data.
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )

    with os.fdopen(descriptor, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & 0o077
            or metadata.st_uid != os.getuid()
        ):
            raise RuntimeError("The local development secret must be a private owned file.")
        encoded_key = handle.read(129).strip()

    if not encoded_key or len(encoded_key) > 128:
        raise RuntimeError("The local development secret file is invalid.")
    return encoded_key.decode("ascii")


def development_api_token_key_ring(path: Path) -> dict[str, str]:
    """Keep the previous random key readable; use an independent key for new writes."""

    def read_key(key_path: Path) -> str:
        encoded_key = _private_local_value(
            key_path, lambda: base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        )
        try:
            decoded_key = base64.b64decode(encoded_key, validate=True)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("The local development encryption key file is invalid.") from exc
        if len(decoded_key) != 32:
            raise RuntimeError("The local development encryption key file is invalid.")
        return encoded_key

    return {
        "development-v1": read_key(path),
        "development-v2": read_key(path.with_name(path.name + "-v2")),
    }


def development_password(path: Path) -> str:
    """Load or atomically create a stable password for a disposable local demo account."""

    return _private_local_value(path, lambda: secrets.token_urlsafe(24))


def main() -> None:
    """Print a private, persistent value for repository-local launch scripts."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "kind",
        choices=(
            "api-token-key-ring",
            "demo-password",
            "workbench-admin-password",
            "workbench-user-password",
        ),
    )
    kind = parser.parse_args().kind
    repository_root = Path(__file__).resolve().parents[1]
    if kind == "api-token-key-ring":
        print(json.dumps(development_api_token_key_ring(repository_root / ".dev-api-token-key")))
    elif kind == "demo-password":
        print(development_password(repository_root / ".dev-demo-admin-password"))
    elif kind == "workbench-admin-password":
        print(development_password(repository_root / ".dev-workbench-admin-password"))
    else:
        print(development_password(repository_root / ".dev-workbench-password"))


if __name__ == "__main__":
    main()
