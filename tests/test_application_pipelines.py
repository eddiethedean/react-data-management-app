"""Policy enforcement at the pipeline command and persistence boundary."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.application.pipelines import (
    EnqueuePipelineCommand,
    PipelineCommands,
    PipelineDependencies,
    SavePipelineCommand,
)
from app.database import SessionLocal
from app.models import PipelineDefinition, PipelineRun, User
from app.services.pipeline_runs import snapshot_from_definition
from tests.helpers import ADMIN_EMAIL


@pytest.mark.parametrize(("blocked", "reason"), [("route", "supported"), ("writer", "writer")])
def test_command_policies_guard_save_and_enqueue(
    access_app, demo_connections, blocked, reason
) -> None:
    commands = PipelineCommands(
        PipelineDependencies(
            route_policy=lambda *_: blocked != "route", writer_policy=lambda _: blocked != "writer"
        )
    )
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        save = SavePipelineCommand(
            user=owner,
            name="Mission orders",
            source_provider="mss",
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_provider="postgres",
            destination_schema="public",
            destination_table="mission_orders",
            write_mode="append",
            available_providers={"mss", "postgres"},
        )
        with pytest.raises(ValueError, match=reason):
            commands.save(db, save)
        assert (
            db.scalar(select(PipelineDefinition).where(PipelineDefinition.name == save.name))
            is None
        )
        allowed = PipelineCommands()
        pipeline = allowed.save(db, save)
        enqueue = EnqueuePipelineCommand(
            user=owner,
            pipeline=pipeline,
            snapshot=snapshot_from_definition(pipeline),
            idempotency_token="submission-1",
        )
        with pytest.raises(ValueError, match=reason):
            commands.enqueue(db, enqueue)
        assert (
            db.scalar(select(PipelineRun).where(PipelineRun.pipeline_definition_id == pipeline.id))
            is None
        )
        run = allowed.enqueue(db, enqueue)
        assert run.idempotency_token == "submission-1"
        assert allowed.enqueue(db, enqueue).id == run.id
