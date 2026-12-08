"""持久化任务存储：状态流转用条件更新，不依赖 Redis 锁。

**为什么定义 TaskSnapshot 而不是复用 api.store.TaskRecord**：分层契约规定
``infra`` 不能依赖 ``api``。TaskRecord 依赖 api.schemas.CreateTaskRequest，
因此 infra 用自己的轻量 DTO，由 API 层在边界处转换。

**认领语义**：:meth:`claim` 用 ``UPDATE ... WHERE status='queued'`` 的影响行数
判断是否抢到。两个 Worker 并发调用，只有一个能拿到 1。这是"不重复执行"的
唯一保障；Redis 只负责唤醒，不参与互斥。

**UUID 语义**：所有 task_id 入参先用 ``UUID(str(x))`` 规范化，保持与 Phase 1
InMemoryEventRecorder 相同的值比较语义（32 位 hex 与带连字符形式等价）。
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import CursorResult, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from repopilot.domain.types import TaskStatus, utc_now
from repopilot.infra.db.models import TaskModel, TaskRunModel
from repopilot.infra.db.session import Database

__all__ = ["PostgresTaskStore", "TaskSnapshot"]


@dataclass(slots=True)
class TaskSnapshot:
    """任务的持久化快照（不依赖 api 层类型）。"""

    task_id: str
    repo_url: str | None
    local_path: str | None
    issue: str
    status: TaskStatus
    config_snapshot: dict[str, object]
    budget_cny: float
    max_iterations: int
    current_run_id: str | None
    failure_reason: str | None
    trace_id: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class PostgresTaskStore:
    """基于 PostgreSQL 的任务存储与状态机。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ---------------------------------------------------------------- 读
    async def get(self, task_id: str) -> TaskSnapshot | None:
        target = UUID(str(task_id))
        async with self._db.session() as session:
            result = await session.execute(select(TaskModel).where(TaskModel.id == target))
            model = result.scalar_one_or_none()
            return _to_snapshot(model) if model else None

    async def list(self, *, limit: int = 100, offset: int = 0) -> list[TaskSnapshot]:
        async with self._db.session() as session:
            result = await session.execute(
                select(TaskModel).order_by(TaskModel.created_at.desc()).limit(limit).offset(offset)
            )
            return [_to_snapshot(row) for row in result.scalars().all()]

    async def list_by_status(
        self, status: TaskStatus, *, limit: int = 100
    ) -> builtins.list[TaskSnapshot]:
        """按状态扫描（崩溃恢复与队列补偿用）。"""
        async with self._db.session() as session:
            result = await session.execute(
                select(TaskModel)
                .where(TaskModel.status == status.value)
                .order_by(TaskModel.created_at)
                .limit(limit)
            )
            return [_to_snapshot(row) for row in result.scalars().all()]

    # ---------------------------------------------------------------- 写
    async def create(self, snapshot: TaskSnapshot) -> None:
        """新建任务。重复 ID 直接失败（唯一约束），不静默覆盖。"""
        async with self._db.session() as session:
            session.add(
                TaskModel(
                    id=UUID(str(snapshot.task_id)),
                    repo_url=snapshot.repo_url or "",
                    problem_statement=snapshot.issue,
                    status=snapshot.status.value,
                    config_snapshot=snapshot.config_snapshot,
                    budget_cny=snapshot.budget_cny,
                    max_iterations=snapshot.max_iterations,
                    current_run_id=None,
                    failure_reason=None,
                    created_at=snapshot.created_at,
                    updated_at=snapshot.updated_at,
                    finished_at=None,
                )
            )
            await session.commit()

    async def transition(self, task_id: str, *, expected: TaskStatus, new: TaskStatus) -> bool:
        """条件状态流转。返回 False 表示当前状态不符（并发竞争或非法流转）。"""
        async with self._db.session() as session:
            result = await session.execute(
                update(TaskModel)
                .where(
                    TaskModel.id == UUID(str(task_id)),
                    TaskModel.status == expected.value,
                )
                .values(
                    status=new.value,
                    updated_at=utc_now(),
                    finished_at=(utc_now() if new in _TERMINAL else None),
                )
            )
            await session.commit()
            return bool(cast(CursorResult[tuple[()]], result).rowcount == 1)

    async def claim(self, task_id: str) -> bool:
        """Worker 认领：``queued → running``。"""
        return await self.transition(task_id, expected=TaskStatus.QUEUED, new=TaskStatus.RUNNING)

    async def mark_failed(self, task_id: str, reason: str) -> bool:
        """标记失败并记录原因（人类可读）。"""
        async with self._db.session() as session:
            result = await session.execute(
                update(TaskModel)
                .where(
                    TaskModel.id == UUID(str(task_id)),
                    TaskModel.status.notin_([s.value for s in _TERMINAL]),
                )
                .values(
                    status=TaskStatus.FAILED.value,
                    failure_reason=reason[:2000],
                    updated_at=utc_now(),
                    finished_at=utc_now(),
                )
            )
            await session.commit()
            return bool(cast(CursorResult[tuple[()]], result).rowcount == 1)

    async def clear_failure(self, task_id: str) -> None:
        """重试前清空上次失败原因。"""
        async with self._db.session() as session:
            await session.execute(
                text("UPDATE tasks SET failure_reason=NULL, updated_at=now() WHERE id=:id"),
                {"id": UUID(str(task_id))},
            )
            await session.commit()

    async def set_trace_id(self, task_id: str, trace_id: str) -> None:
        """trace_id 不在 tasks 表里（存在 config_snapshot），避免改 schema。"""
        async with self._db.session() as session:
            result = await session.execute(
                select(TaskModel).where(TaskModel.id == UUID(str(task_id)))
            )
            model = result.scalar_one_or_none()
            if model is None:
                return
            snapshot = dict(model.config_snapshot or {})
            snapshot["trace_id"] = trace_id
            model.config_snapshot = snapshot
            await session.commit()

    # ---------------------------------------------------------------- run
    async def create_run(self, task_id: str, attempt: int, *, run_id: str | None = None) -> str:
        """创建执行尝试，并把 task.current_run_id 指向它。

        ``uq_task_attempt`` 唯一约束防止并发重试产生重复 attempt。
        ``run_id`` 可显式指定（测试构造与恢复场景）。
        """
        resolved_run_id = UUID(str(run_id)) if run_id else uuid4()
        async with self._db.session() as session:
            session.add(
                TaskRunModel(
                    id=resolved_run_id,
                    task_id=UUID(str(task_id)),
                    attempt=attempt,
                    phase="prepare",
                    status="running",
                    started_at=utc_now(),
                )
            )
            await session.flush()
            await session.execute(
                update(TaskModel)
                .where(TaskModel.id == UUID(str(task_id)))
                .values(current_run_id=resolved_run_id, updated_at=utc_now())
            )
            await session.commit()
        return str(resolved_run_id)

    async def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        steps_used: int = 0,
        tokens_prompt: int = 0,
        tokens_completion: int = 0,
        cost_cny: float = 0,
        error_class: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """回填 run 结果（成功/失败/取消统一走这里）。"""
        async with self._db.session() as session:
            await session.execute(
                update(TaskRunModel)
                .where(TaskRunModel.id == UUID(str(run_id)))
                .values(
                    status=status,
                    steps_used=steps_used,
                    tokens_prompt=tokens_prompt,
                    tokens_completion=tokens_completion,
                    cost_cny=cost_cny,
                    error_class=error_class,
                    error_message=error_message[:2000] if error_message else None,
                    finished_at=utc_now(),
                    phase="report",
                )
            )
            await session.commit()

    # ---------------------------------------------------------------- workspace
    async def register_workspace(
        self,
        task_id: str,
        *,
        root_path: str,
        workspace_type: str,
        container_id: str | None = None,
        image: str | None = None,
        resource_limits: dict[str, object] | None = None,
        network_mode: str = "none",
    ) -> str:
        """登记工作空间——服务重启后据此扫描并清理僵尸目录/容器。"""
        from uuid import uuid4

        from repopilot.infra.db.models import WorkspaceModel

        ws_id = uuid4()
        async with self._db.session() as session:
            session.add(
                WorkspaceModel(
                    id=ws_id,
                    task_id=UUID(str(task_id)),
                    type=workspace_type,
                    root_path=root_path,
                    container_id=container_id,
                    image=image,
                    status="ready",
                    resource_limits=resource_limits or {},
                    network_mode=network_mode,
                    created_at=utc_now(),
                )
            )
            await session.commit()
        return str(ws_id)

    async def destroy_workspace(self, workspace_id: str) -> None:
        """幂等标记工作空间已销毁。"""
        from repopilot.infra.db.models import WorkspaceModel

        async with self._db.session() as session:
            await session.execute(
                update(WorkspaceModel)
                .where(
                    WorkspaceModel.id == UUID(str(workspace_id)),
                    WorkspaceModel.status != "destroyed",
                )
                .values(
                    status="destroyed",
                    destroyed_at=utc_now(),
                )
            )
            await session.commit()

    async def list_live_workspaces(self) -> builtins.list[dict[str, object]]:
        """扫描尚未销毁的工作空间（服务启动清理用）。"""
        from repopilot.infra.db.models import WorkspaceModel

        async with self._db.session() as session:
            result = await session.execute(
                select(WorkspaceModel).where(WorkspaceModel.status != "destroyed")
            )
            return [
                {
                    "id": row.id,
                    "task_id": row.task_id,
                    "root_path": row.root_path,
                    "container_id": row.container_id,
                    "status": row.status,
                }
                for row in result.scalars().all()
            ]

    async def next_attempt(self, task_id: str) -> int:
        """查询下次 attempt 序号（当前最大 + 1）。"""
        async with self._db.session() as session:
            result = await session.execute(
                text("SELECT COALESCE(MAX(attempt), 0) + 1 FROM task_runs WHERE task_id = :id"),
                {"id": UUID(str(task_id))},
            )
            return int(result.scalar_one())

    async def get_run_id(self, task_id: str) -> str | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(TaskModel.current_run_id).where(TaskModel.id == UUID(str(task_id)))
            )
            value = result.scalar_one_or_none()
            return str(value) if value else None

    async def append_to_session(
        self, session: AsyncSession, task_id: str, **values: object
    ) -> None:
        """在调用方的事务里更新任务——用于「改文件 + 记事件 + 改状态」同事务。"""
        await session.execute(
            update(TaskModel).where(TaskModel.id == UUID(str(task_id))).values(**values)
        )


_TERMINAL = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})


def _to_snapshot(model: TaskModel) -> TaskSnapshot:
    """ORM → DTO。所有 ID 统一输出 32 位 hex，与 Phase 1 API 保持一致。"""
    snapshot = dict(model.config_snapshot or {})
    repo_url = model.repo_url or None
    local_path = snapshot.get("local_path")
    return TaskSnapshot(
        task_id=model.id.hex,
        repo_url=repo_url,
        local_path=str(local_path) if local_path else None,
        issue=model.problem_statement,
        status=TaskStatus(model.status),
        config_snapshot=snapshot,
        budget_cny=float(model.budget_cny),
        max_iterations=model.max_iterations,
        current_run_id=model.current_run_id.hex if model.current_run_id else None,
        failure_reason=model.failure_reason,
        trace_id=str(snapshot["trace_id"]) if snapshot.get("trace_id") else None,
        created_at=model.created_at,
        updated_at=model.updated_at,
        finished_at=model.finished_at,
    )
