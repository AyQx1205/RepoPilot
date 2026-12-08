"""API 异步模式集成测试：队列 + 独立 Worker，创建请求不等待 Agent。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from git import Repo
from httpx import ASGITransport

from repopilot.api.app import create_app
from repopilot.config import load_settings
from repopilot.domain.types import TaskStatus
from repopilot.infra.db.session import Database, make_session_factory
from repopilot.infra.queue import TaskQueue, make_redis
from repopilot.infra.store import PostgresTaskStore

DB_URL = "postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot_test"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo_path(tmp_path: Path) -> Path:
    root = tmp_path / "calcproj"
    (root / "tests").mkdir(parents=True)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return root


def create_payload(repo_path: Path, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "local_path": str(repo_path),
        "issue": "add(1, 2) 应该返回 3，但实际返回 -1",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
async def adb() -> Any:
    db: Database = make_session_factory(DB_URL)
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
async def aqueue(redis_url: str) -> Any:
    client = make_redis(redis_url)
    q = TaskQueue(client)
    keys = await client.keys("repopilot:*")
    if keys:
        await client.delete(*keys)
    yield q
    await q.close()


@pytest.fixture
async def async_client(repo_path: Any, adb: Any, aqueue: Any, tmp_path: Any) -> Any:
    settings, models_config = load_settings(
        REPO_ROOT / "config" / "models.yaml", require_api_key=False
    )
    settings.workspace_root = tmp_path / "workspaces"

    def never_called() -> Any:
        raise AssertionError("队列模式不该在 API 进程内执行 Agent")

    app = create_app(
        settings=settings,
        models_config=models_config,
        llm_factory=never_called,
        queue=aqueue,
        db=adb,
        configure_logs=False,
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


class TestAsyncCreation:
    @pytest.mark.asyncio
    async def test_create_task_is_fast_and_does_not_run_agent(
        self, async_client: Any, repo_path: Any
    ) -> None:
        """创建任务 < 200ms，且不在 API 进程内执行流水线。"""
        payload = create_payload(repo_path, issue="fix the calculation bug")
        start = time.monotonic()
        response = await async_client.post("/api/v1/tasks", json=payload)
        elapsed_ms = (time.monotonic() - start) * 1000

        assert response.status_code == 202
        assert elapsed_ms < 200, f"创建耗时 {elapsed_ms:.0f}ms，超过 200ms"
        body = response.json()
        assert body["status"] == "queued"

    @pytest.mark.asyncio
    async def test_created_task_is_persisted_in_postgres(
        self, async_client: Any, repo_path: Any
    ) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        response = await async_client.post("/api/v1/tasks", json=payload)
        task_id = response.json()["task_id"]

        # 直接读库验证，不依赖 API 查询路径（与 fixture 共用同一个 loop）
        store = PostgresTaskStore(make_session_factory(DB_URL))
        snapshot = await store.get(task_id)
        assert snapshot is not None
        assert snapshot.status == TaskStatus.QUEUED

    @pytest.mark.asyncio
    async def test_cancel_endpoint_sets_redis_flag(
        self, async_client: Any, repo_path: Any, aqueue: Any
    ) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        created = await async_client.post("/api/v1/tasks", json=payload)
        task_id = created.json()["task_id"]

        response = await async_client.post(f"/api/v1/tasks/{task_id}/cancel")
        assert response.status_code == 202

        assert await aqueue.is_cancelled(task_id)

    def test_create_app_rejects_half_configured_queue(self, repo_path: Any) -> None:
        settings, models_config = load_settings(
            REPO_ROOT / "config" / "models.yaml", require_api_key=False
        )
        client = make_redis("redis://localhost:6380/0")
        q = TaskQueue(client)
        try:
            with pytest.raises(ValueError, match="同时注入"):
                create_app(
                    settings=settings,
                    models_config=models_config,
                    queue=q,
                    configure_logs=False,
                )
        finally:
            import asyncio

            asyncio.run(q.close())


class TestHumanReview:
    @pytest.mark.asyncio
    async def test_approve_moves_reviewing_to_completed(
        self, async_client: Any, repo_path: Any, adb: Any
    ) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        created = await async_client.post("/api/v1/tasks", json=payload)
        task_id = created.json()["task_id"]

        store = PostgresTaskStore(adb)
        await store.transition(task_id, expected=TaskStatus.PENDING, new=TaskStatus.QUEUED)
        await store.claim(task_id)
        await store.transition(task_id, expected=TaskStatus.RUNNING, new=TaskStatus.REVIEWING)

        response = await async_client.post(f"/api/v1/tasks/{task_id}/approve")
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        snapshot = await store.get(task_id)
        assert snapshot is not None
        assert snapshot.status == TaskStatus.COMPLETED
        assert snapshot.finished_at is not None

    @pytest.mark.asyncio
    async def test_approve_rejects_non_reviewing_status(
        self, async_client: Any, repo_path: Any
    ) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        created = await async_client.post("/api/v1/tasks", json=payload)
        task_id = created.json()["task_id"]
        response = await async_client.post(f"/api/v1/tasks/{task_id}/approve")
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_reject_requeues_for_new_attempt(
        self, async_client: Any, repo_path: Any, adb: Any
    ) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        created = await async_client.post("/api/v1/tasks", json=payload)
        task_id = created.json()["task_id"]
        store = PostgresTaskStore(adb)
        await store.transition(task_id, expected=TaskStatus.PENDING, new=TaskStatus.QUEUED)
        await store.claim(task_id)
        await store.transition(task_id, expected=TaskStatus.RUNNING, new=TaskStatus.REVIEWING)

        response = await async_client.post(f"/api/v1/tasks/{task_id}/reject")
        assert response.status_code == 200
        assert response.json()["status"] == "queued"
        snapshot = await store.get(task_id)
        assert snapshot is not None
        assert snapshot.status == TaskStatus.QUEUED

    @pytest.mark.asyncio
    async def test_query_latency_under_100ms(self, async_client: Any, repo_path: Any) -> None:
        payload = create_payload(repo_path, issue="fix the calculation bug")
        created = await async_client.post("/api/v1/tasks", json=payload)
        task_id = created.json()["task_id"]

        start = time.monotonic()
        response = await async_client.get(f"/api/v1/tasks/{task_id}")
        elapsed_ms = (time.monotonic() - start) * 1000
        assert response.status_code == 200
        assert elapsed_ms < 100, f"查询耗时 {elapsed_ms:.0f}ms，超过 100ms"
