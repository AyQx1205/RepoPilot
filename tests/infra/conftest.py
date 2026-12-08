"""基础设施集成测试：使用真实 PostgreSQL / Redis（docker-compose 启动）。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from repopilot.infra.db.models import TaskModel
from repopilot.infra.db.session import Database, make_session_factory

DEFAULT_URL = "postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot_test"
REDIS_URL = os.environ.get("REPOPILOT_REDIS_URL", "redis://localhost:6380/0")


def should_skip() -> bool:
    """未显式要求时不跳过——CI 必须起 compose 服务。"""
    return os.environ.get("REPOPILOT_SKIP_INFRA_TESTS") == "1"


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    """每个测试前清空全部业务表，保证独立；连不上直接失败（不静默跳过）。"""
    handle = make_session_factory(os.environ.get("REPOPILOT_DATABASE_URL", DEFAULT_URL))
    async with handle.session() as session:
        await session.execute(text("SELECT 1"))
        await session.execute(
            text(
                "TRUNCATE TABLE tool_calls, llm_calls, test_results, patches, "
                "run_events, task_runs, artifacts, workspaces, tasks, "
                "prompt_versions RESTART IDENTITY CASCADE"
            )
        )
        await session.commit()
    yield handle
    await handle.close()


@pytest.fixture
async def session(db: Database) -> AsyncIterator[AsyncSession]:
    async with db.session() as s:
        yield s
        await s.rollback()


@pytest.fixture
def redis_url() -> str:
    return REDIS_URL


def new_task(**overrides: object) -> TaskModel:
    """构造一个合法任务记录。"""
    values: dict[str, object] = {
        "id": uuid4(),
        "repo_url": "https://github.com/example/repo.git",
        "problem_statement": "test problem",
        "status": "pending",
        "config_snapshot": {"model": "qwen3.7-flash"},
        "budget_cny": 5.0,
        "max_iterations": 3,
    }
    values.update(overrides)
    return TaskModel(**values)  # type: ignore[arg-type]
