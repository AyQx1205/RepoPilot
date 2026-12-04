"""任务存储与依赖注入。

Phase 1 用内存实现；Phase 3 换成数据库实现，:class:`TaskStore` 协议不变。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from repopilot.api.schemas import CreateTaskRequest
from repopilot.domain.types import TaskStatus, utc_now
from repopilot.runtime.events import EventRecorder, InMemoryEventRecorder

__all__ = ["InMemoryTaskStore", "TaskRecord", "TaskStore", "new_task_id"]

# 响应头与请求头里的 trace id 字段名
TRACE_HEADER = "X-Trace-Id"


def new_task_id() -> str:
    """生成任务 ID。"""
    return uuid4().hex


@dataclass
class TaskRecord:
    """任务记录（内存态）。"""

    task_id: str
    request: CreateTaskRequest
    status: TaskStatus = TaskStatus.PENDING
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    trace_id: str | None = None
    result: Any | None = None
    error: str | None = None
    # 事件记录器必须绑定本任务的 task_id / trace_id，否则 /events 查不到事件。
    # 用 init=False + __post_init__ 构造：task_id 就在本 dataclass 里，
    # 让调用方再传一遍必然出错。
    recorder: EventRecorder = field(init=False)
    workspace: Any | None = None

    def __post_init__(self) -> None:
        self.recorder = InMemoryEventRecorder(task_id=self.task_id, trace_id=self.trace_id)

    def touch(self, status: TaskStatus | None = None) -> None:
        """更新状态与时间戳。"""
        if status is not None:
            self.status = status
        self.updated_at = utc_now()


@runtime_checkable
class TaskStore(Protocol):
    """任务存储协议。"""

    def create(self, record: TaskRecord) -> None:
        """保存新任务。"""
        ...

    def get(self, task_id: str) -> TaskRecord | None:
        """取任务，不存在返回 None。"""
        ...

    def list(self) -> list[TaskRecord]:
        """列出全部任务（按创建时间倒序）。"""
        ...


class InMemoryTaskStore:
    """内存任务存储。

    **并发说明**：Phase 1 是单进程，用普通 dict 即可。
    Phase 3 引入多 worker 时必须换成数据库实现——内存态跨进程不可见。
    """

    def __init__(self) -> None:
        self._records: dict[str, TaskRecord] = {}

    def create(self, record: TaskRecord) -> None:
        if record.task_id in self._records:
            raise ValueError(f"任务已存在：{record.task_id}")
        self._records[record.task_id] = record

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def list(self) -> list[TaskRecord]:
        return sorted(self._records.values(), key=lambda r: r.created_at, reverse=True)

    def __len__(self) -> int:
        return len(self._records)
