"""验证表结构与约束真的生效——不是只检查表存在。"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.infra.conftest import new_task

from repopilot.infra.db.models import RunEventModel, TaskRunModel


class TestSchema:
    async def test_all_ten_tables_exist(self, session: AsyncSession) -> None:
        result = await session.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' "
                "AND tablename != 'alembic_version' ORDER BY tablename"
            )
        )
        tables = {row[0] for row in result}
        assert tables == {
            "artifacts",
            "llm_calls",
            "patches",
            "prompt_versions",
            "run_events",
            "task_runs",
            "tasks",
            "test_results",
            "tool_calls",
            "workspaces",
        }

    async def test_uuid_and_timestamptz_columns(self, session: AsyncSession) -> None:
        result = await session.execute(
            text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name='tasks' AND column_name='id'"
            )
        )
        assert result.scalar_one() == "uuid"

        result = await session.execute(
            text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name='tasks' AND column_name='created_at'"
            )
        )
        assert result.scalar_one() == "timestamp with time zone"

    async def test_jsonb_column(self, session: AsyncSession) -> None:
        result = await session.execute(
            text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name='tasks' AND column_name='config_snapshot'"
            )
        )
        assert result.scalar_one() == "jsonb"

    async def test_task_attempt_unique_constraint(self, session: AsyncSession) -> None:
        task = new_task()
        session.add(task)
        await session.flush()

        for attempt in (1, 1):
            session.add(
                TaskRunModel(
                    id=uuid4(),
                    task_id=task.id,
                    attempt=attempt,
                    phase="prepare",
                    status="running",
                    started_at=task.created_at,
                )
            )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async def test_run_event_seq_unique_constraint(self, session: AsyncSession) -> None:
        task = new_task()
        run = TaskRunModel(
            id=uuid4(),
            task_id=task.id,
            attempt=1,
            phase="explore",
            status="running",
            started_at=task.created_at,
        )
        session.add_all([task, run])
        await session.flush()

        for seq in (1, 1):
            session.add(
                RunEventModel(
                    id=uuid4(),
                    run_id=run.id,
                    task_id=task.id,
                    seq=seq,
                    trace_id="trace-1",
                    span_name="agent.run",
                    event_type="run.started",
                    phase="explore",
                    created_at=task.created_at,
                )
            )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async def test_cost_null_is_preserved_not_zero(self, session: AsyncSession) -> None:
        """成本不可得时必须是 NULL，不能静默记 0。"""
        task = new_task()
        run = TaskRunModel(
            id=uuid4(),
            task_id=task.id,
            attempt=1,
            phase="explore",
            status="running",
            started_at=task.created_at,
        )
        session.add_all([task, run])
        await session.flush()

        await session.execute(
            text(
                "INSERT INTO llm_calls (id, run_id, model, prompt_version, phase, "
                "prompt_tokens, completion_tokens, latency_ms, created_at, cost_cny, "
                "reasoning_tokens, cached_tokens, enable_thinking, retry_count) VALUES "
                "(:id, :run_id, 'qwen3.7-flash', 'v1.0.0', 'explore', 100, 50, 10, "
                "now(), NULL, NULL, NULL, true, 0)"
            ),
            {"id": uuid4(), "run_id": run.id},
        )
        await session.flush()

        result = await session.execute(
            text("SELECT cost_cny, reasoning_tokens, cached_tokens FROM llm_calls")
        )
        row = result.one()
        assert row.cost_cny is None
        assert row.reasoning_tokens is None
        assert row.cached_tokens is None

    async def test_foreign_key_cascade(self, session: AsyncSession) -> None:
        """删除任务应级联删除其 run 与 events。"""
        task = new_task()
        run = TaskRunModel(
            id=uuid4(),
            task_id=task.id,
            attempt=1,
            phase="explore",
            status="running",
            started_at=task.created_at,
        )
        event = RunEventModel(
            id=uuid4(),
            run_id=run.id,
            task_id=task.id,
            seq=1,
            trace_id="trace-1",
            span_name="agent.run",
            event_type="run.started",
            phase="explore",
            created_at=task.created_at,
        )
        session.add(task)
        await session.flush()
        session.add(run)
        await session.flush()
        session.add(event)
        await session.flush()

        await session.delete(task)
        await session.flush()

        result = await session.execute(text("SELECT count(*) FROM run_events"))
        assert result.scalar_one() == 0

    async def test_numeric_precision(self, session: AsyncSession) -> None:
        """金额必须保留 4 位小数，不能浮点漂移。"""
        task = new_task(budget_cny=5.1234)
        session.add(task)
        await session.flush()
        await session.refresh(task)

        assert task.budget_cny == Decimal("5.1234")

    async def test_status_conditional_update_returns_rowcount(self, session: AsyncSession) -> None:
        """Worker 认领的核心：条件更新靠影响行数判断，不依赖 Redis 锁。"""
        task = new_task(status="queued")
        session.add(task)
        await session.flush()

        claimed = await session.execute(
            text("UPDATE tasks SET status='running' WHERE id=:id AND status='queued'"),
            {"id": task.id},
        )
        assert claimed.rowcount == 1

        second_claim = await session.execute(
            text("UPDATE tasks SET status='running' WHERE id=:id AND status='queued'"),
            {"id": task.id},
        )
        assert second_claim.rowcount == 0
