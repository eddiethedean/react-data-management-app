"""Value-only pipeline authoring contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from app.application.dto import ActorContext, PipelineSummary
from app.domain.pipelines.guardrails import GuardrailAction


@dataclass(frozen=True)
class SavePipelineAuthoringCommand:
    name: str
    source_provider: str
    source_schema: str = ""
    source_table: str = ""
    destination_provider: str = ""
    destination_schema: str = ""
    destination_table: str = ""
    write_mode: str = ""
    destination_table_new: str = ""
    conflict_columns: str = ""
    column_type_overrides: dict[str, str] | None = None
    primary_key_columns: str = ""
    auto_increment_primary_key: str = ""
    source_upload_id: str = ""
    pipeline_id: str = ""
    guardrail_actions: list[GuardrailAction] = field(default_factory=list)
    guardrail_source_key: str | None = None
    source_branch: str = ""
    destination_branch: str = ""
    upsert_action: str = "ignore"


class PipelineAuthoringOperation(Protocol):
    def __call__(
        self, actor: ActorContext, command: SavePipelineAuthoringCommand
    ) -> PipelineSummary: ...
