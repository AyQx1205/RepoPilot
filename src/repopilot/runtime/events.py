"""事件记录：append-only 事件日志。

**事件表是权威数据源**：任务详情、执行轨迹、Token 统计、耗时、失败原因
全部从事件派生（决策 D9）。

Phase 1 用内存实现（:class:`InMemoryEventRecorder`）；
Phase 3 换成数据库实现，接口不变。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from repopilot.domain.types import Event, EventType, Phase, new_id, utc_now
from repopilot.logging import get_logger

__all__ = ["EventRecorder", "InMemoryEventRecorder"]

logger = get_logger(__name__)


@runtime_checkable
class EventRecorder(Protocol):
    """事件记录器协议。"""

    def record(
        self,
        event_type: EventType,
        *,
        payload: dict[str, Any] | None = None,
        phase: Phase | None = None,
        iteration: int = 0,
    ) -> Event:
        """记录一条事件。"""
        ...

    def events(self, task_id: str | None = None) -> list[Event]:
        """取事件列表（按 seq 升序）。"""
        ...


class InMemoryEventRecorder:
    """内存事件记录器。

    **seq 单调递增**：前端据此增量拉取，也能检测事件丢失。
    """

    def __init__(self, task_id: str | None = None, trace_id: str | None = None) -> None:
        self._task_id = task_id or str(new_id())
        self._trace_id = trace_id
        self._events: list[Event] = []
        self._seq_by_task: dict[str, int] = defaultdict(int)

    @property
    def task_id(self) -> str:
        return self._task_id

    def record(
        self,
        event_type: EventType,
        *,
        payload: dict[str, Any] | None = None,
        phase: Phase | None = None,
        iteration: int = 0,
        run_id: str | None = None,
    ) -> Event:
        """记录一条事件。"""
        self._seq_by_task[self._task_id] += 1
        event = Event(
            task_id=self._task_id,
            run_id=run_id,
            seq=self._seq_by_task[self._task_id],
            event_type=event_type,
            phase=phase,
            iteration=iteration,
            trace_id=self._trace_id,
            payload=payload or {},
            created_at=utc_now(),
        )
        self._events.append(event)
        logger.debug(
            "event_recorded",
            event_type=str(event_type),
            seq=event.seq,
            phase=str(phase) if phase else None,
        )
        return event

    def events(self, task_id: str | None = None) -> list[Event]:
        """取事件列表。

        **必须按 UUID 值比较，不能按字符串比较**：pydantic 会把
        ``UUID`` 规范化成带连字符的形式，而调用方可能传 32 位无连字符的
        hex（``uuid4().hex``）。字符串比较会让查询恒返回空——这个坑很隐蔽，
        因为写入侧不报错，只有读取侧静默丢数据。

        非 UUID 形式的 task_id 直接抛 ``ValueError``：``record()`` 本身也
        要求 UUID，这里保持一致，**不做静默降级**（静默返回空列表正是
        上面那个 bug 的形态）。
        """
        target = UUID(str(task_id or self._task_id))
        return [e for e in self._events if e.task_id == target]

    def events_by_type(self, event_type: EventType) -> list[Event]:
        """按类型过滤。"""
        return [e for e in self._events if e.event_type == event_type]

    def count(self) -> int:
        return len(self._events)

    def clear(self) -> None:
        self._events.clear()
        self._seq_by_task.clear()
