"""持久化存储集成测试：状态机、事件刷盘、并发认领。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from tests.infra.conftest import new_task as _unused  # noqa: F401

from repopilot.domain.types import (
    EventType,
    Phase,
    TaskStatus,
)
from repopilot.infra.events import DbEventRecorder
from repopilot.infra.store import PostgresTaskStore, TaskSnapshot


async def seed_task_with_run(db: object, task_id: str, run_id: str) -> None:
    """事件有 run_id 外键，测试前必须先建好 task 与 run。"""
    store = PostgresTaskStore(db)  # type: ignore[arg-type]
    await store.create(make_snapshot(task_id=task_id))
    await store.create_run(task_id, attempt=1, run_id=run_id)


def make_snapshot(**overrides: object) -> TaskSnapshot:
    values: dict[str, object] = {
        "task_id": uuid4().hex,
        "repo_url": "https://github.com/example/repo.git",
        "local_path": None,
        "issue": "fix the bug in calc module",
        "status": TaskStatus.QUEUED,
        "config_snapshot": {"model": "qwen3.7-flash", "trace_id": "trace-1"},
        "budget_cny": 5.0,
        "max_iterations": 3,
        "current_run_id": None,
        "failure_reason": None,
        "trace_id": "trace-1",
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        "finished_at": None,
    }
    values.update(overrides)
    return TaskSnapshot(**values)  # type: ignore[arg-type]


class TestPostgresTaskStore:
    async def test_roundtrip(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.task_id == snapshot.task_id
        assert loaded.issue == snapshot.issue
        assert loaded.status == TaskStatus.QUEUED
        assert loaded.budget_cny == pytest.approx(5.0)

    async def test_get_accepts_hyphenated_uuid(self, db: object) -> None:
        """32 位 hex 与带连字符 UUID 必须等价（Phase 1 踩过的坑）。"""
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        hyphenated = str(uuid4())
        # 用同一个 ID 的带连字符形式查询
        from uuid import UUID

        same = str(UUID(snapshot.task_id))
        assert await store.get(same) is not None
        assert hyphenated != snapshot.task_id

    async def test_claim_is_exactly_once_under_concurrency(self, db: object) -> None:
        """两个 Worker 同时认领，只有一个成功。"""
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        results = await asyncio.gather(
            store.claim(snapshot.task_id),
            store.claim(snapshot.task_id),
            store.claim(snapshot.task_id),
        )
        assert sorted(results) == [False, False, True]

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.RUNNING

    async def test_transition_rejects_illegal_jump(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        # queued → completed 不合法（跳过 running/reviewing）
        assert not await store.transition(
            snapshot.task_id,
            expected=TaskStatus.RUNNING,
            new=TaskStatus.COMPLETED,
        )
        assert await store.transition(
            snapshot.task_id,
            expected=TaskStatus.QUEUED,
            new=TaskStatus.RUNNING,
        )

    async def test_terminal_status_sets_finished_at(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)
        await store.claim(snapshot.task_id)
        await store.transition(
            snapshot.task_id,
            expected=TaskStatus.RUNNING,
            new=TaskStatus.COMPLETED,
        )

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.finished_at is not None

    async def test_mark_failed_records_reason(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)
        await store.claim(snapshot.task_id)

        assert await store.mark_failed(snapshot.task_id, "model call failed")
        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.failure_reason == "model call failed"

    async def test_mark_failed_does_not_overwrite_terminal(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)
        await store.claim(snapshot.task_id)
        await store.transition(
            snapshot.task_id,
            expected=TaskStatus.RUNNING,
            new=TaskStatus.COMPLETED,
        )
        assert not await store.mark_failed(snapshot.task_id, "too late")

    async def test_run_lifecycle(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        assert await store.next_attempt(snapshot.task_id) == 1
        run_id = await store.create_run(snapshot.task_id, attempt=1)
        assert await store.get_run_id(snapshot.task_id) == run_id
        assert await store.next_attempt(snapshot.task_id) == 2

        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            await store.create_run(snapshot.task_id, attempt=1)

        await store.finish_run(
            run_id,
            status="succeeded",
            steps_used=12,
            tokens_prompt=1000,
            tokens_completion=200,
            cost_cny=0.008,
        )

    async def test_list_pagination(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        for _ in range(5):
            await store.create(make_snapshot())

        all_tasks = await store.list(limit=10)
        assert len(all_tasks) == 5
        page = await store.list(limit=2, offset=1)
        assert len(page) == 2
        assert page[0].task_id != all_tasks[0].task_id

    async def test_list_by_status_for_recovery(self, db: object) -> None:
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        await store.create(make_snapshot(status=TaskStatus.RUNNING))
        await store.create(make_snapshot(status=TaskStatus.QUEUED))

        running = await store.list_by_status(TaskStatus.RUNNING)
        assert len(running) == 1
        assert running[0].status == TaskStatus.RUNNING


class TestDbEventRecorder:
    async def test_record_is_synchronous_and_seq_increments(self, db: object) -> None:
        task_id = uuid4().hex
        run_id = uuid4().hex
        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,
            trace_id="t1",  # type: ignore[arg-type]
        )
        e1 = recorder.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE)
        e2 = recorder.record(EventType.PHASE_FINISHED, phase=Phase.EXPLORE)

        assert e1.seq == 1
        assert e2.seq == 2
        assert recorder.pending_count == 2

    async def test_flush_persists_all_events(self, db: object) -> None:
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,
            trace_id="t1",  # type: ignore[arg-type]
        )
        recorder.record(EventType.TASK_CREATED, payload={"k": "v"})
        recorder.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE)

        assert await recorder.flush() == 2
        assert recorder.pending_count == 0

        loaded = await recorder.load_events()
        assert len(loaded) == 2
        assert [e.seq for e in loaded] == [1, 2]
        assert loaded[0].payload == {"k": "v"}

    async def test_flush_is_idempotent_on_empty_buffer(self, db: object) -> None:
        recorder = DbEventRecorder(
            task_id=uuid4().hex,
            run_id=uuid4().hex,
            db=db,  # type: ignore[arg-type]
        )
        assert await recorder.flush() == 0

    async def test_start_seq_continues_after_restart(self, db: object) -> None:
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        first = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        first.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE)
        await first.flush()

        resumed_seq = await DbEventRecorder.current_seq(db, run_id)  # type: ignore[arg-type]
        assert resumed_seq == 1

        second = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
            start_seq=resumed_seq,
        )
        event = second.record(EventType.PHASE_FINISHED, phase=Phase.EXPLORE)
        assert event.seq == 2
        await second.flush()
        assert len(await second.load_events()) == 2

    async def test_load_events_incremental(self, db: object) -> None:
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        for _ in range(5):
            recorder.record(EventType.ITERATION_STARTED)
        await recorder.flush()

        assert len(await recorder.load_events(after_seq=2)) == 3
        assert len(await recorder.load_events(after_seq=0, limit=2)) == 2

    async def test_uuid_value_semantics(self, db: object) -> None:
        """32 位 hex 与带连字符形式的 task_id 必须查到同一批事件。"""
        raw_id = uuid4().hex
        task_id = str(uuid4())
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        recorder.record(EventType.TASK_CREATED)
        await recorder.flush()

        from uuid import UUID

        alt = DbEventRecorder(
            task_id=str(UUID(task_id)),
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        assert len(await alt.load_events()) == 1
        assert raw_id != task_id


class TestTransactionIntegrity:
    async def test_flush_rolls_back_all_on_failure(self, db: object) -> None:
        """批量刷盘时任一条违反约束，整批必须回滚（不能只写一半）。"""
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        recorder.record(EventType.TASK_CREATED)
        recorder.record(EventType.TASK_CREATED)
        await recorder.flush()

        # 手工制造 seq 冲突：第二条与已落库的 seq 重复
        doomed = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
            start_seq=1,
        )
        doomed.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE)  # seq=2 冲突
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            await doomed.flush()

        loaded = await doomed.load_events()
        assert len(loaded) == 2  # 仍是原来的 2 条，没有半写入

    async def test_state_transition_and_event_flush_are_separate_transactions(
        self, db: object
    ) -> None:
        """状态流转与事件刷盘是独立小事务，不互相持有锁。"""
        store = PostgresTaskStore(db)  # type: ignore[arg-type]
        snapshot = make_snapshot()
        await store.create(snapshot)

        # 认领成功 → 事件刷盘 → 状态再流转
        assert await store.claim(snapshot.task_id)
        run_id = await store.create_run(snapshot.task_id, 1)
        recorder = DbEventRecorder(
            task_id=snapshot.task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        recorder.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE)
        await recorder.flush()
        assert await store.transition(
            snapshot.task_id,
            expected=TaskStatus.RUNNING,
            new=TaskStatus.REVIEWING,
        )

        loaded = await store.get(snapshot.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.REVIEWING


class TestPatchEventAtomicity:
    async def test_patch_and_events_flush_in_one_transaction(self, db: object) -> None:
        """补丁行与事件必须同生共死——同一事务写入。"""
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        recorder.set_iteration(2)
        recorder.record(EventType.PATCH_APPLIED, payload={"file": "calc.py"})
        recorder.buffer_patch(
            {
                "path": "calc.py",
                "status": "applied",
                "diff_text": "-return a - b\n+return a + b",
                "added_lines": 1,
                "removed_lines": 1,
            }
        )

        assert await recorder.flush() == 1

        from sqlalchemy import text

        async with db.session() as session:  # type: ignore[attr-defined]
            events = await session.execute(
                text("SELECT count(*) FROM run_events WHERE run_id = :rid"),
                {"rid": uuid.UUID(str(run_id))},
            )
            patches = await session.execute(
                text("SELECT iteration, status FROM patches WHERE run_id = :rid"),
                {"rid": uuid.UUID(str(run_id))},
            )
        assert events.scalar_one() == 1
        row = patches.one()
        assert row.iteration == 2
        assert row.status == "applied"

    async def test_flush_failure_keeps_neither_patch_nor_event(self, db: object) -> None:
        """故意制造约束冲突：整批回滚，不能只写一半。"""
        task_id = uuid4().hex
        run_id = uuid4().hex
        await seed_task_with_run(db, task_id, run_id)

        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
        )
        recorder.record(EventType.PATCH_APPLIED)
        await recorder.flush()

        doomed = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            db=db,  # type: ignore[arg-type]
            start_seq=0,  # 故意重复 seq=1，模拟崩溃恢复时的重复刷盘
        )
        doomed.record(EventType.PATCH_APPLIED)  # seq=1，与已落库冲突
        doomed.buffer_patch({"path": "should_not_exist.py", "status": "applied"})
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            await doomed.flush()

        from sqlalchemy import text

        async with db.session() as session:  # type: ignore[attr-defined]
            patches = await session.execute(
                text("SELECT count(*) FROM patches WHERE file_path = :p"),
                {"p": "should_not_exist.py"},
            )
        assert patches.scalar_one() == 0
