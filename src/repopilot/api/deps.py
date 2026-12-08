"""依赖注入。

**为什么不用全局变量**：项目要求「禁止用全局变量共享状态」。
所有依赖都挂在 ``app.state`` 上，通过 ``Depends`` 取，测试可以覆盖。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, Header, Request

from repopilot.api.store import TRACE_HEADER, InMemoryTaskStore, TaskRecord, TaskStore
from repopilot.config import ModelsConfig, Settings
from repopilot.llm.base import LLMClient

__all__ = [
    "LLMFactory",
    "get_llm_factory",
    "get_models_config",
    "get_queue",
    "get_settings",
    "get_store",
    "get_task_or_404",
    "get_trace_id",
]

# LLM 客户端工厂：每个任务一个实例（避免跨任务共享连接状态）
LLMFactory = Callable[[], LLMClient]


def get_store(request: Request) -> TaskStore:
    """取任务存储。"""
    store = getattr(request.app.state, "store", None)
    if store is None:
        store = InMemoryTaskStore()
        request.app.state.store = store
    return store


def get_queue(request: Request) -> Any | None:
    """取任务队列。未注入表示 Phase 1 的 BackgroundTasks 模式（测试用）。"""
    return getattr(request.app.state, "queue", None)


def get_settings(request: Request) -> Settings:
    """取运行时设置。"""
    return request.app.state.settings  # type: ignore[no-any-return]


def get_models_config(request: Request) -> ModelsConfig:
    """取模型配置。"""
    return request.app.state.models_config  # type: ignore[no-any-return]


def get_llm_factory(request: Request) -> LLMFactory:
    """取 LLM 客户端工厂。"""
    return request.app.state.llm_factory  # type: ignore[no-any-return]


def get_trace_id(
    x_trace_id: Annotated[str | None, Header(alias=TRACE_HEADER)] = None,
) -> str:
    """从请求头取 trace_id，没有则生成。

    **trace_id 必须贯穿全流程**（项目可观测性要求）：请求头 → 响应头 →
    日志 contextvar → 事件记录。
    """
    if x_trace_id and x_trace_id.strip():
        # 限制长度与字符，避免日志注入与超长 header
        cleaned = x_trace_id.strip()[:64]
        if all(c.isalnum() or c in "-_." for c in cleaned):
            return cleaned
    return uuid4().hex


def get_task_or_404(task_id: str, store: TaskStore) -> TaskRecord:
    """取任务，不存在抛 404。"""
    from fastapi import HTTPException

    record = store.get(task_id)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error_code": "task_not_found",
                "message": f"任务不存在：{task_id}",
            },
        )
    return record


def _snapshot_to_record(snapshot: Any) -> TaskRecord:
    """持久化快照 → API 层 TaskRecord（在 api 边界做转换，infra 不依赖 api）。"""
    from repopilot.api.schemas import CreateTaskRequest

    return TaskRecord(
        task_id=snapshot.task_id,
        request=CreateTaskRequest(
            repo_url=snapshot.repo_url,
            local_path=snapshot.local_path,
            issue=snapshot.issue,
            max_iterations=snapshot.max_iterations,
            budget_cny=snapshot.budget_cny,
            model=snapshot.config_snapshot.get("model"),
        ),
        status=snapshot.status,
        created_at=snapshot.created_at,
        updated_at=snapshot.updated_at,
        trace_id=snapshot.trace_id,
    )


async def get_task_dep(
    task_id: str,
    request: Request,
    store: Annotated[TaskStore, Depends(get_store)],
) -> TaskRecord:
    """路径参数 + 存储 → 任务记录（不存在 404）。

    队列模式的任务只写 PostgreSQL，不在内存 store 里——必须从 DB 读，
    否则所有查询接口都返回 404。
    """
    if getattr(request.app.state, "queue", None) is not None:
        from repopilot.infra.store import PostgresTaskStore

        db = getattr(request.app.state, "db", None)
        if db is None:
            raise RuntimeError("队列模式必须注入 db")
        snapshot = await PostgresTaskStore(db).get(task_id)
        if snapshot is None:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=404,
                detail={
                    "error_code": "task_not_found",
                    "message": f"任务不存在：{task_id}",
                },
            )
        return _snapshot_to_record(snapshot)
    return get_task_or_404(task_id, store)


def get_app_state(request: Request) -> Any:
    """取 app.state（供后台任务函数使用）。"""
    return request.app.state
