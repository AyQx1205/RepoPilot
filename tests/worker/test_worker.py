"""Worker 集成测试：真 PG + 真 Redis，pipeline 用假实现（不打模型）。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from repopilot.config import Settings, load_models_config
from repopilot.domain.types import StopReason, TaskStatus
from repopilot.infra.db.session import Database, make_session_factory
from repopilot.infra.queue import TaskQueue, make_redis
from repopilot.infra.store import PostgresTaskStore, TaskSnapshot
from repopilot.orchestrator.pipeline import TaskResult
from repopilot.worker.worker import Worker, WorkerConfig

DEFAULT_DB = "postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot"


@pytest.fixture
async def wdb() -> Any:
    db: Database = make_session_factory(DEFAULT_DB)
    from sqlalchemy import text

    async with db.session() as s:
        await s.execute(text("SELECT 1"))
        await s.execute(
            text(
                "TRUNCATE TABLE tool_calls, llm_calls, test_results, patches, "
                "run_events, task_runs, artifacts, workspaces, tasks, "
                "prompt_versions RESTART IDENTITY CASCADE"
            )
        )
        await s.commit()
    yield db
    await db.close()


@pytest.fixture
def redis_url() -> str:
    import os

    return os.environ.get("REPOPILOT_REDIS_URL", "redis://localhost:6380/0")


@pytest.fixture
async def wqueue(redis_url: str) -> Any:
    client = make_redis(redis_url)
    q = TaskQueue(client)
    keys = await client.keys("repopilot:*")
    if keys:
        await client.delete(*keys)
    yield q
    await q.close()


@pytest.fixture
def wsettings(tmp_path: Any) -> Settings:
    return Settings(
        workspace_root=tmp_path / "workspaces",
        execution_backend="local",  # 测试不打真实容器
    )


@pytest.fixture
def fake_llm() -> Any:
    class _LLM:
        async def aclose(self) -> None:
            return None

    return _LLM()


def make_worker(
    db: Any,
    queue: Any,
    settings: Any,
    fake_llm: Any,
    *,
    max_retries: int = 2,
) -> Worker:
    return Worker(
        db=db,
        queue=queue,
        settings=settings,
        models_config=load_models_config(),
        llm_factory=lambda: fake_llm,
        config=WorkerConfig(worker_id="test-worker", max_retries=max_retries),
    )


def make_snapshot(**overrides: object) -> TaskSnapshot:
    from datetime import UTC, datetime
    from uuid import uuid4

    values: dict[str, object] = {
        "task_id": uuid4().hex,
        "repo_url": "https://github.com/example/repo.git",
        "local_path": None,
        "issue": "fix the bug in calc module",
        "status": TaskStatus.QUEUED,
        "config_snapshot": {"model": "qwen3.7-flash", "trace_id": "t1"},
        "budget_cny": 5.0,
        "max_iterations": 3,
        "current_run_id": None,
        "failure_reason": None,
        "trace_id": "t1",
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        "finished_at": None,
    }
    values.update(overrides)
    return TaskSnapshot(**values)  # type: ignore[arg-type]


class _FakePipeline:
    """替代 TaskPipeline：可配置成功/失败/取消，不调 LLM。"""

    def __init__(self, *, outcome: str = "success", **kwargs: Any) -> None:
        self.outcome = outcome
        self.kwargs = kwargs
        self.run_calls = 0

    async def run(self, **kwargs: Any) -> TaskResult:
        self.run_calls += 1
        self.cancel_check = kwargs.get("cancel_check")
        # 真 pipeline 会在开头记 task.created；假实现也要记，
        # 否则测不到 Worker 的 flush 链路。
        from repopilot.domain.types import EventType

        self.kwargs["recorder"].record(EventType.TASK_CREATED)
        result = TaskResult(
            task_id=kwargs["task_id"],
            status=TaskStatus.COMPLETED,
            stop_reason=StopReason.COMPLETED,
        )
        if self.outcome == "failure":
            result.status = TaskStatus.FAILED
            result.error = "fake pipeline failure"
            result.stop_reason = StopReason.ERROR
        elif self.outcome == "cancel":
            result.status = TaskStatus.CANCELLED
            result.stop_reason = StopReason.CANCELLED
        return result


class _FakeWorkspace:
    """不克隆仓库、不联网的假工作空间。"""

    def __init__(self, root: Any) -> None:
        self.root = root

    def cleanup(self) -> None:
        return None


def patch_pipeline(
    monkeypatch: pytest.MonkeyPatch, outcome: str = "success"
) -> list[_FakePipeline]:
    created: list[_FakePipeline] = []

    def factory(**kwargs: Any) -> _FakePipeline:
        pipeline = _FakePipeline(outcome=outcome, **kwargs)
        created.append(pipeline)
        return pipeline

    def fake_build_workspace(**kwargs: Any) -> _FakeWorkspace:
        from pathlib import Path

        return _FakeWorkspace(Path(kwargs["workspace_root"]))

    monkeypatch.setattr("repopilot.worker.worker.TaskPipeline", factory)
    monkeypatch.setattr("repopilot.worker.worker.build_workspace", fake_build_workspace)
    return created


class TestWorkerConcurrency:
    async def test_two_workers_one_task_executed_once(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        """两个 Worker 同时处理同一任务，只有一个真正执行。"""
        pipelines = patch_pipeline(monkeypatch)
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)
        await wqueue.enqueue(snapshot.task_id)

        worker_a = make_worker(wdb, wqueue, wsettings, fake_llm)
        worker_b = make_worker(wdb, wqueue, wsettings, fake_llm)

        await asyncio.gather(
            worker_a.process_task(snapshot.task_id),
            worker_b.process_task(snapshot.task_id),
        )

        assert sum(p.run_calls for p in pipelines) == 1

    async def test_claim_lost_returns_false_without_execution(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any
    ) -> None:
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot(status=TaskStatus.RUNNING)
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        assert not await worker.process_task(snapshot.task_id)


class TestWorkerStateFlow:
    async def test_success_moves_to_reviewing(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        patch_pipeline(monkeypatch, outcome="success")
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        assert await worker.process_task(snapshot.task_id)

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.REVIEWING

    async def test_pipeline_failure_marks_failed(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        patch_pipeline(monkeypatch, outcome="failure")
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm, max_retries=0)
        await worker.process_task(snapshot.task_id)

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.failure_reason is not None

    async def test_events_flushed_to_database(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        patch_pipeline(monkeypatch, outcome="success")
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        await worker.process_task(snapshot.task_id)

        run_id = await store.get_run_id(snapshot.task_id)
        assert run_id is not None
        from repopilot.infra.events import DbEventRecorder

        recorder = DbEventRecorder(task_id=snapshot.task_id, run_id=run_id, db=wdb)
        events = await recorder.load_events()
        assert any(e.event_type.value == "task.created" for e in events)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))

    async def test_cancelled_before_start_skips_pipeline(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        pipelines = patch_pipeline(monkeypatch)
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)
        await wqueue.request_cancel(snapshot.task_id)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        await worker.process_task(snapshot.task_id)

        assert all(p.run_calls == 0 for p in pipelines)
        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.CANCELLED

    async def test_cancellation_flag_cleared_after_run(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        patch_pipeline(monkeypatch)
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)
        await wqueue.request_cancel(snapshot.task_id)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        await worker.process_task(snapshot.task_id)
        assert not await wqueue.is_cancelled(snapshot.task_id)

    async def test_cancel_check_is_passed_to_pipeline(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any, monkeypatch: Any
    ) -> None:
        """取消回调必须贯穿到 Agent 循环，否则运行中取消不会生效。"""
        pipelines = patch_pipeline(monkeypatch)
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot()
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        await worker.process_task(snapshot.task_id)

        assert len(pipelines) == 1
        assert pipelines[0].cancel_check is not None
        assert await pipelines[0].cancel_check() is False
        await wqueue.request_cancel(snapshot.task_id)
        assert await pipelines[0].cancel_check() is True


class TestWorkerRecovery:
    async def test_running_task_marked_failed_on_restart(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any
    ) -> None:
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot(status=TaskStatus.RUNNING)
        await store.create(snapshot)
        run_id = await store.create_run(snapshot.task_id, 1)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        requeued, failed = await worker.recover_orphans()

        assert (requeued, failed) == (0, 1)
        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert "重启" in (loaded.failure_reason or "")

        from sqlalchemy import text

        async with wdb.session() as session:
            result = await session.execute(
                text("SELECT status, error_class FROM task_runs WHERE id = :id"),
                {"id": uuid.UUID(str(run_id))},
            )
            row = result.one()
        assert row.status == "failed"
        assert row.error_class == "orphan"

    async def test_queued_task_re_enqueued_on_restart(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any
    ) -> None:
        store = PostgresTaskStore(wdb)
        snapshot = make_snapshot(status=TaskStatus.QUEUED)
        await store.create(snapshot)

        worker = make_worker(wdb, wqueue, wsettings, fake_llm)
        requeued, failed = await worker.recover_orphans()

        assert (requeued, failed) == (1, 0)
        assert await wqueue.pending_count() == 1

    async def test_recovery_is_idempotent(
        self, wdb: Any, wqueue: Any, wsettings: Any, fake_llm: Any
    ) -> None:
        store = PostgresTaskStore(wdb)
        await store.create(make_snapshot(status=TaskStatus.RUNNING))
        worker = make_worker(wdb, wqueue, wsettings, fake_llm)

        assert await worker.recover_orphans() == (0, 1)
        assert await worker.recover_orphans() == (0, 0)
