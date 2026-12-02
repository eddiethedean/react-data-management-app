"""Bounded, owner-bound correction drafts for the native matrix preview form."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

from app.config import Settings
from app.services.diagnostic_matrix_catalog import DESTINATIONS, SCENARIOS, selected_cases

DRAFT_TTL_SECONDS = 20 * 60
MAX_DRAFT_TOKEN_LENGTH = 1500
_SELECTIONS = {"fanout", "remote", "full"}
_PROVISIONERS = ("mss", "mcscop")
_CASES = tuple(SCENARIOS)
_CATALOG_DIGEST = hashlib.sha256("\n".join(_CASES).encode()).hexdigest()
_ERRORS = {
    "matrix_subset_invalid": "Some selected cases are not available for this coverage option. Choose compatible cases before previewing again.",
    "matrix_subset_empty": "Choose at least one compatible case, or explicitly choose All compatible cases.",
    "matrix_scope_conflict": "Choose Only checked cases for your selected cases, or clear the checkboxes to use all compatible cases.",
    "matrix_selection_invalid": "The matrix selection or scratch approval is unavailable. Review your choices and try again.",
    "matrix_draft_unavailable": "The correction draft has expired or is unavailable. Choose the coverage and case scope again.",
}


@dataclass(frozen=True)
class MatrixDraft:
    selection: str = "fanout"
    reference: str = "postgres"
    case_scope: Literal["all", "subset"] = "all"
    case_ids: tuple[str, ...] = ()
    startup: bool = False
    provision: tuple[str, ...] = ()
    error_code: str = ""
    support_reference: str = ""

    @property
    def error(self) -> str:
        return _ERRORS.get(self.error_code, "")


def correction_draft(
    *,
    selection: str,
    reference: str,
    case_scope: str,
    case_ids: tuple[str, ...],
    startup: bool,
    provision: tuple[str, ...],
    error_code: str,
    support_reference: str,
) -> MatrixDraft:
    """Retain only catalog-owned values; never silently expand a subset."""
    safe_selection = selection if selection in _SELECTIONS else "fanout"
    safe_reference = reference if reference in DESTINATIONS else "postgres"
    allowed = selected_cases(safe_selection, safe_reference)
    valid = tuple(dict.fromkeys(key for key in case_ids if key in allowed))
    return MatrixDraft(
        selection=safe_selection,
        reference=safe_reference,
        case_scope="subset" if case_ids or case_scope not in {"", "all"} else "all",
        case_ids=valid,
        startup=startup,
        provision=tuple(p for p in _PROVISIONERS if p in provision),
        error_code=error_code if error_code in _ERRORS else "matrix_selection_invalid",
        support_reference=support_reference
        if re.fullmatch(r"ref-[0-9a-f]{16}", support_reference)
        else "",
    )


def _signature(payload: str, *, user_id: str, settings: Settings) -> str:
    return hmac.new(
        settings.csrf_secret.encode(),
        f"diagnostic-matrix-draft-v1:{_CATALOG_DIGEST}:{user_id}:{payload}".encode(),
        hashlib.sha256,
    ).hexdigest()


def encode_matrix_draft(draft: MatrixDraft, *, user_id: str, settings: Settings) -> str:
    # Case ordinals keep even a 55-case correction short enough for a local
    # theme-return URL. The signature binds the draft and support reference to
    # the initiating administrator; it conveys no permission to run anything.
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "t": int(time.time()),
                    "s": draft.selection,
                    "r": draft.reference,
                    "m": draft.case_scope,
                    "c": [_CASES.index(key) for key in draft.case_ids],
                    "a": draft.startup,
                    "p": list(draft.provision),
                    "e": draft.error_code,
                    "f": draft.support_reference,
                },
                separators=(",", ":"),
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    return f"{payload}.{_signature(payload, user_id=user_id, settings=settings)}"


def decode_matrix_draft(token: str, *, user_id: str, settings: Settings) -> MatrixDraft:
    invalid = MatrixDraft(case_scope="subset", error_code="matrix_draft_unavailable")
    if len(token) > MAX_DRAFT_TOKEN_LENGTH or not re.fullmatch(
        r"[A-Za-z0-9_-]+\.[0-9a-f]{64}", token
    ):
        return invalid
    payload, separator, signature = token.partition(".")
    if not separator or not hmac.compare_digest(
        _signature(payload, user_id=user_id, settings=settings), signature
    ):
        return invalid
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(data, dict):
            return invalid
        if not 0 <= int(time.time()) - data["t"] <= DRAFT_TTL_SECONDS:
            return invalid
        indices = data["c"]
        if not isinstance(indices, list) or any(
            type(i) is not int or not 0 <= i < len(_CASES) for i in indices
        ):
            return invalid
        return correction_draft(
            selection=data["s"],
            reference=data["r"],
            case_scope=data["m"],
            case_ids=tuple(_CASES[i] for i in indices),
            startup=data["a"] is True,
            provision=tuple(data["p"]),
            error_code=data["e"],
            support_reference=data["f"],
        )
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return invalid


def matrix_draft_path(token: str) -> str:
    return "/admin/diagnostics?" + urlencode({"matrix_draft": token})
