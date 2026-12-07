"""数据库事件记录器：同步 record + 异步事务 flush。

**为什么不改 EventRecorder 协议为异步**：21 处 ``recorder.record()`` 调用全在
runtime / orchestrator 的同步代码中。改成 async 会侵入 Phase 1 已验证的全部
核心循环，收益（少一个 buffer）远小于风险。

**事务语义**：``record()`` 只写入进程内缓冲；``flush()`` 在一个事务里批量落库。
调用方（Worker）负责在阶段边界与任务结束时 flush。这样"一次 apply_patch 的
文件写入 + patches 行 + run_events 行"可以放在同一个事务里——失败时一起回滚。

**seq 分配**：由本记录器在缓冲阶段分配，单调递增；``start_seq`` 由 Worker 在
创建 run（或恢复 run）时传入，避免重启后 seq 从 1 重来撞唯一约束。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, text

from repopilot.domain.types import (
    Event,
    EventType,
    Phase,
    new_id,
    utc_now,
)
from repopilot.infra.db.models import RunEventModel
from repopilot.infra.db.session import Database
from repopilot.logging import get_logger

__all__ = ["DbEventRecorder"]

logger = get_logger(__name__)


class DbEventRecorder:
    """把事件缓冲到内存，再在单事务里写入 ``run_events``。"""

    def __init__(
        self,
        *,
        task_id: str,
        run_id: str,
        trace_id: str | None = None,
        db: Database,
        start_seq: int = 0,
    ) -> None:
        self._task_id = UUID(str(task_id))
        self._run_id = UUID(str(run_id))
        self._trace_id = trace_id or ""
        self._db = db
        self._seq = start_seq
        self._pending: list[Event] = []
        self._flushed: list[Event] = []

    @property
    def task_id(self) -> str:
        return str(self._task_id)

    @property
    def run_id(self) -> str:
        return str(self._run_id)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def record(
        self,
        event_type: EventType,
        *,
        payload: dict[str, object] | None = None,
        phase: Phase | None = None,
        iteration: int = 0,
        run_id: str | None = None,
    ) -> Event:
        """同步记录一条事件到缓冲，返回构造好的 Event（含分配的 seq）。"""
        self._seq += 1
        event = Event(
            id=new_id(),
            task_id=self._task_id,
            run_id=self._run_id,
            seq=self._seq,
            event_type=event_type,
            phase=phase,
            iteration=iteration,
            trace_id=self._trace_id,
            payload=payload or {},
            created_at=utc_now(),
        )
        self._pending.append(event)
        logger.debug(
            "event_buffered",
            event_type=str(event_type),
            seq=event.seq,
            pending=len(self._pending),
        )
        return event

    def events(self, task_id: str | None = None) -> list[Event]:
        """返回已缓冲 + 已刷盘的事件（同步视图）。

        **注意**：跨进程 / 跨 Worker 的完整历史必须用 :meth:`load_events`
        从数据库读取。本方法只服务于运行中的同步代码。
        """
        if task_id is not None and UUID(str(task_id)) != self._task_id:
            return []
        return [*self._flushed, *self._pending]

    async def flush(self) -> int:
        """把缓冲事件在**单事务**里写入数据库，返回写入条数。"""
        if not self._pending:
            return 0
        batch = list(self._pending)
        async with self._db.session() as session:
            session.add_all(
                [
                    RunEventModel(
                        id=e.id,
                        run_id=self._run_id,
                        task_id=self._task_id,
                        seq=e.seq,
                        trace_id=e.trace_id or "",
                        span_name=_span_name(e),
                        event_type=str(e.event_type),
                        phase=str(e.phase) if e.phase else "report",
                        step_index=e.iteration or None,
                        payload=e.payload,
                        latency_ms=None,
                        status="ok",
                        created_at=e.created_at,
                    )
                    for e in batch
                ]
            )
            await session.commit()
        self._flushed.extend(batch)
        self._pending.clear()
        logger.debug("events_flushed", count=len(batch), last_seq=self._seq)
        return len(batch)

    async def load_events(self, *, after_seq: int = 0, limit: int = 200) -> list[Event]:
        """从数据库按序拉取事件（API 增量查询用）。"""
        async with self._db.session() as session:
            result = await session.execute(
                select(RunEventModel)
                .where(
                    RunEventModel.task_id == self._task_id,
                    RunEventModel.seq > after_seq,
                )
                .order_by(RunEventModel.seq)
                .limit(limit)
            )
            rows = result.scalars().all()
        return [
            Event(
                id=row.id,
                task_id=row.task_id,
                run_id=row.run_id,
                seq=row.seq,
                event_type=EventType(row.event_type),
                phase=Phase(row.phase) if row.phase in Phase._value2member_map_ else None,
                iteration=row.step_index or 0,
                trace_id=row.trace_id,
                payload=row.payload,
                created_at=row.created_at,
            )
            for row in rows
        ]

    @classmethod
    async def current_seq(cls, db: Database, run_id: str) -> int:
        """恢复 run 时查询已落库的最大 seq。"""
        async with db.session() as session:
            result = await session.execute(
                text("SELECT COALESCE(MAX(seq), 0) FROM run_events WHERE run_id = :rid"),
                {"rid": UUID(str(run_id))},
            )
            return int(result.scalar_one())


def _span_name(event: Event) -> str:
    """从事件类型推导 span 名，供 Phase 5 链路追踪使用。"""
    name = str(event.event_type)
    if name.startswith("llm."):
        return "llm.chat"
    if name.startswith("tool.") or name.startswith("patch.") or name.startswith("test."):
        return f"tool.{name.split('.', 1)[1]}"
    if name.startswith("phase."):
        return name
    if name.startswith("iteration."):
        return "fix.loop"
    return "agent.run"
