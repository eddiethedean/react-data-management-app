"""Sensitive-data guardrail decisions and value-free findings."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.domain.csv_inference import is_numeric_text

GuardrailDetector = Literal["foundry_metadata", "databricks_metadata", "ssn"]
GuardrailActionName = Literal["hash", "remove", "keep"]


class GuardrailAction(BaseModel):
    """A saved decision for one detector and source column."""

    detector: GuardrailDetector
    column: str = Field(min_length=1, max_length=256)
    action: GuardrailActionName
    source_key: str = Field(default="", max_length=64)
    # For "keep": the scan's keyed digest of the matched values that the person reviewed.
    review_key: str = Field(default="", max_length=64)

    @field_validator("column")
    @classmethod
    def validate_column(cls, value: str) -> str:
        # Column names are identifiers, not free-form labels. Trimming one can
        # bind a decision to a different column ("ssn" versus " ssn ").
        if not value.strip() or len(value) > 256:
            raise ValueError("Guardrail column names must be between 1 and 256 characters.")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Guardrail column names must not contain control characters.")
        return value

    @field_validator("source_key", "review_key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        if value and not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("Guardrail source identity is invalid.")
        return value

    @model_validator(mode="after")
    def validate_keep(self) -> GuardrailAction:
        # A content match can be an ordinary ID number, so a person may review it as
        # not sensitive. A provider's own marking is not open to that judgement.
        if self.action == "keep" and self.detector != "ssn":
            raise ValueError("Only a content-scan finding can be kept as not sensitive.")
        if (self.action == "keep") != bool(self.review_key):
            raise ValueError("Review the source again before keeping a column as not sensitive.")
        return self


@dataclass(frozen=True)
class GuardrailFinding:
    """A value-free summary of a column-level sensitivity finding."""

    detector: GuardrailDetector
    source: str
    column: str
    count: int | None = None
    action: GuardrailActionName | None = None
    outcome: str = "review_required"

    def as_dict(self) -> dict[str, object]:
        return {
            "detector": self.detector,
            "source": self.source,
            "column": self.column,
            "count": self.count,
            "action": self.action,
            "outcome": self.outcome,
        }


_SSN_PATTERN = re.compile(r"(?<!\d)(?!000|666|9\d\d)\d{3}[- ]?(?!00)\d{2}[- ]?(?!0000)\d{4}(?!\d)")


_SSN_NAME_HINTS = ("ssn", "socialsec", "socsec", "taxpayer")


def guardrail_source_key(
    provider: str,
    namespace: str = "",
    object_name: str = "",
    upload_id: str = "",
    *,
    review_context: Mapping[str, object] | None = None,
) -> str:
    """Bind review controls to the source selection that produced them."""

    provider_id = provider.casefold().strip()
    identity: list[object] = (
        [provider_id, upload_id.strip()]
        if provider_id == "csv"
        else [provider_id, namespace.strip(), object_name.strip()]
    )
    if review_context is not None:
        identity.append(dict(review_context))
    canonical = json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def databricks_review_context(locator: object) -> dict[str, object]:
    """Return non-secret identity facts that bind a Databricks review to its selection."""

    if isinstance(locator, BaseModel):
        try:
            values = locator.model_dump(mode="python", by_alias=False)
        except TypeError:
            values = locator.model_dump()
    elif isinstance(locator, Mapping):
        values = dict(locator)
    else:
        return {}
    if not isinstance(values, Mapping) or values.get("kind") != "databricks_table":
        return {}
    keys = (
        "workspace_id",
        "catalog",
        "schema_name",
        "table",
        "object_id",
        "connection_generation",
        "schema_fingerprint",
        "sensitivity_fingerprint",
    )
    return {key: str(values.get(key) or "") for key in keys}


def databricks_guardrail_source_key(locator: object, *, owner_id: str = "") -> str:
    """Hash a qualified Databricks identity plus its inspected review context."""

    context = databricks_review_context(locator)
    context["owner_id"] = owner_id
    namespace = json.dumps(
        [
            context.get("workspace_id", ""),
            context.get("catalog", ""),
            context.get("schema_name", ""),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return guardrail_source_key(
        "databricks",
        namespace,
        str(context.get("table", "")),
        review_context=context,
    )


def parse_guardrail_action_values(
    values: Sequence[str],
    *,
    expected_source_key: str | None = None,
    bind_source_key: bool = False,
) -> list[GuardrailAction]:
    """Decode repeated form values and discard choices from another source."""

    actions: list[GuardrailAction] = []
    seen: set[tuple[str, str]] = set()
    for raw_value in values:
        try:
            payload = json.loads(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("A sensitive-data action selection is invalid.") from exc
        if (
            not isinstance(payload, list)
            or len(payload) not in {3, 4}
            or not all(isinstance(item, str) for item in payload)
        ):
            raise ValueError("A sensitive-data action selection is invalid.")
        detector, column, action = payload[:3]
        if not action:
            continue
        submitted_source_key = payload[3] if len(payload) == 4 else ""
        if expected_source_key is not None and submitted_source_key != expected_source_key:
            continue
        try:
            parsed = GuardrailAction(
                detector=detector,
                column=column,
                action=action,
                source_key=(submitted_source_key if bind_source_key else ""),
            )
        except ValueError as exc:
            raise ValueError("Choose Hash or Remove for each sensitive-data finding.") from exc
        key = (parsed.detector, parsed.column)
        if key in seen:
            raise ValueError("Each detector and column can have only one action.")
        seen.add(key)
        actions.append(parsed)
    return actions


def guardrail_scan_matches_source(value: str, expected_source_key: str) -> bool:
    """Check that preview findings belong to the currently selected source."""

    if not value:
        return False
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return False
    return (
        isinstance(payload, Mapping)
        and payload.get("source_key") == expected_source_key
        and isinstance(payload.get("findings"), list)
    )


def parse_guardrail_scan_result(
    value: str, *, expected_source_key: str | None = None
) -> list[dict[str, object]]:
    """Validate value-free findings and reject results from another source."""

    if not value:
        return []
    try:
        payload = json.loads(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("The sensitive-data scan summary is invalid.") from exc
    if isinstance(payload, Mapping):
        if expected_source_key is not None and payload.get("source_key") != expected_source_key:
            return []
        payload = payload.get("findings")
    elif expected_source_key is not None:
        return []
    if not isinstance(payload, list) or len(payload) > 1_000:
        raise ValueError("The sensitive-data scan summary is invalid.")
    output: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            raise ValueError("The sensitive-data scan summary is invalid.")
        try:
            detector_value = str(item.get("detector") or "")
            if detector_value != "ssn":
                raise ValueError("The sensitive-data scan summary is invalid.")
            column = GuardrailAction(
                detector="ssn",
                column=str(item.get("column") or ""),
                action="hash",
            ).column
            count = int(item.get("count") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("The sensitive-data scan summary is invalid.") from exc
        if count < 1:
            raise ValueError("The sensitive-data scan summary is invalid.")
        key = ("ssn", column)
        if key in seen:
            continue
        seen.add(key)
        output.append(
            {
                "detector": "ssn",
                "source": "Content scan",
                "column": column,
                "count": count,
            }
        )
    return output


def configured_marker_values(value: str | Sequence[str] | None) -> frozenset[str]:
    """Normalize a comma-separated list of configured sensitivity markers."""

    if isinstance(value, str):
        candidates = re.split(r"[,;\n]", value)
    else:
        candidates = value or ()
    return frozenset(
        normalized for item in candidates if (normalized := normalize_marker(str(item)))
    )


def normalize_marker(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def matching_metadata_markers(metadata: object, configured: frozenset[str]) -> tuple[str, ...]:
    """Return only configured marker names found in a metadata tree.

    The result never contains arbitrary metadata text. Configured names are
    the only values that may cross the connector boundary.
    """

    if not configured:
        return ()
    hits: set[str] = set()

    def walk(value: object, *, key: str = "") -> None:
        if isinstance(value, Mapping):
            for child_key, child_value in value.items():
                walk(child_value, key=str(child_key))
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            for child in value:
                walk(child, key=key)
            return
        if isinstance(value, bool):
            if value and normalize_marker(key) in configured:
                hits.add(normalize_marker(key))
            return
        if not isinstance(value, (str, int, float)):
            return
        text = str(value)
        tokens = {normalize_marker(token) for token in re.findall(r"[\w.-]+", text)}
        direct = normalize_marker(text)
        hits.update((tokens | {direct}) & configured)
        if normalize_marker(key) in configured and text.strip().casefold() in {
            "true",
            "yes",
            "1",
            "sensitive",
        }:
            hits.add(normalize_marker(key))

    walk(metadata)
    return tuple(sorted(hits))


def _ssn_match(value: object) -> tuple[Literal["", "full", "padded"], str]:
    """Classify one cell and return its matched digits.

    "padded" means leading zeros had to be restored to match.
    """

    if value is None:
        return "", ""
    if isinstance(value, bool):
        return "", ""
    padded = False
    text = str(value).strip()
    if isinstance(value, (int, float, Decimal)) or is_numeric_text(text):
        # Numeric storage can discard leading zeros and retain a decimal
        # scale. Restore the nine-digit form only for finite whole values;
        # rounding a fractional value could invent a sensitivity finding.
        # Schema examples and text columns also carry numeric values as text.
        try:
            number = Decimal(text)
        except InvalidOperation:
            return "", ""
        if (
            not number.is_finite()
            or not 0 <= number <= 999_999_999
            or number != number.to_integral_value()
        ):
            return "", ""
        digits = str(int(number))
        # Text can still hold its leading zeros, and then nothing had to be restored.
        written = re.split(r"[.eE]", text.lstrip("+"), maxsplit=1)[0]
        padded = len(digits) < 9 and not (isinstance(value, str) and len(written) == 9)
        text = digits.zfill(9)
    matches = _SSN_PATTERN.findall(text)
    if not matches:
        return "", ""
    digits = " ".join(re.sub(r"[- ]", "", match) for match in matches)
    return ("padded" if padded else "full"), digits


def contains_supported_ssn(value: object) -> bool:
    """Check one cell without returning or retaining any matched source text."""

    return bool(_ssn_match(value)[0])


def _names_ssn(column: str) -> bool:
    name = normalize_marker(column)
    return any(hint in name for hint in _SSN_NAME_HINTS)


@dataclass
class _ColumnMatches:
    full: int = 0
    padded: int = 0
    digest: int = 0


class SsnScan:
    """Collect one source scan's matches by column; no matched value leaves this object.

    Restoring leading zeros makes almost every seven- or eight-digit ID look like an SSN.
    Those shorter numbers count only when the column's name suggests an SSN or the column
    also holds a full nine-digit match.
    """

    def __init__(self, key: bytes, *, ignored_columns: Iterable[str] = ()) -> None:
        self._key = key
        self._ignored = frozenset(ignored_columns)
        self._columns: dict[str, _ColumnMatches] = {}

    def add(self, frame: Any) -> None:
        for column in map(str, frame.columns):
            if column in self._ignored:
                continue
            found = self._columns.setdefault(column, _ColumnMatches())
            for value in frame.get_column(column).to_list():
                kind, digits = _ssn_match(value)
                if not kind:
                    continue
                if kind == "full":
                    found.full += 1
                else:
                    found.padded += 1
                # A sum does not depend on row or batch order, which a source can change
                # between two scans, and needs no memory for each value.
                cell = hmac.digest(self._key, digits.encode(), "sha256")
                found.digest = (found.digest + int.from_bytes(cell)) % (1 << 256)

    def findings(self) -> list[dict[str, object]]:
        """Return the count and the review key of each flagged column."""

        return [
            {
                "detector": "ssn",
                "source": "Content scan",
                "column": column,
                "count": found.full + found.padded,
                "review_key": self._review_key(column, found),
            }
            for column, found in sorted(self._columns.items())
            if found.full or (found.padded and _names_ssn(column))
        ]

    def _review_key(self, column: str, found: _ColumnMatches) -> str:
        """Identify the matched values, so a "keep" decision covers only what was reviewed."""

        facts = json.dumps([column, found.full + found.padded, f"{found.digest:x}"])
        return hmac.new(self._key, facts.encode(), hashlib.sha256).hexdigest()


def action_lookup(actions: Sequence[GuardrailAction]) -> dict[tuple[str, str], GuardrailActionName]:
    return {(action.detector, action.column): action.action for action in actions}


__all__ = [
    "GuardrailAction",
    "GuardrailActionName",
    "GuardrailDetector",
    "SsnScan",
    "GuardrailFinding",
    "action_lookup",
    "configured_marker_values",
    "contains_supported_ssn",
    "databricks_guardrail_source_key",
    "databricks_review_context",
    "guardrail_scan_matches_source",
    "guardrail_source_key",
    "matching_metadata_markers",
    "parse_guardrail_action_values",
    "parse_guardrail_scan_result",
]
