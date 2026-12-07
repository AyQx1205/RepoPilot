"""Redis 队列与状态机集成测试（真 Redis）。"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from repopilot.domain.types import TaskStatus
from repopilot.infra.queue import TaskQueue, make_redis
from repopilot.infra.state_machine import (
    TRANSITIONS,
    can_transition,
    is_terminal,
    require_transition,
)


@pytest.fixture
async def queue(redis_url: str):
    client = make_redis(redis_url)
    q = TaskQueue(client)
    # 每个测试前清空队列与相关 key，避免串扰
    keys = await client.keys("repopilot:*")
    if keys:
        await client.delete(*keys)
    yield q
    await q.close()


class TestTaskQueue:
    async def test_enqueue_dequeue_roundtrip(self, queue: TaskQueue) -> None:
        task_id = uuid.uuid4().hex
        assert await queue.enqueue(task_id)
        assert await queue.pending_count() == 1
        assert await queue.dequeue(timeout_s=1) == task_id
        assert await queue.pending_count() == 0

    async def test_dequeue_timeout_returns_none(self, queue: TaskQueue) -> None:
        assert await queue.dequeue(timeout_s=0.1) is None

    async def test_fractional_timeout_does_not_block_forever(self, queue: TaskQueue) -> None:
        """回归：timeout 被 int() 截断成 0 会让 BRPOP 无限阻塞，Worker 永久挂起。"""
        import time

        start = time.monotonic()
        assert await queue.dequeue(timeout_s=0.2) is None
        assert time.monotonic() - start < 2.0

    async def test_dedup_prevents_double_enqueue(self, queue: TaskQueue) -> None:
        task_id = uuid.uuid4().hex
        assert await queue.enqueue(task_id)
        assert not await queue.enqueue(task_id)
        assert await queue.pending_count() == 1

    async def test_clear_dedup_allows_retry(self, queue: TaskQueue) -> None:
        task_id = uuid.uuid4().hex
        await queue.enqueue(task_id)
        await queue.dequeue(timeout_s=1)
        assert not await queue.enqueue(task_id)  # 去重键还在
        await queue.clear_dedup(task_id)
        assert await queue.enqueue(task_id)  # 清掉后可重新入队

    async def test_cancel_flag_cross_process(self, queue: TaskQueue, redis_url: str) -> None:
        task_id = uuid.uuid4().hex
        assert not await queue.is_cancelled(task_id)
        await queue.request_cancel(task_id)
        assert await queue.is_cancelled(task_id)
        # 真正的另一个客户端连接（模拟另一个 Worker 进程）
        other = TaskQueue(make_redis(redis_url))
        try:
            assert await other.is_cancelled(task_id)
        finally:
            await other.close()
        await queue.clear_cancel(task_id)
        assert not await queue.is_cancelled(task_id)

    async def test_two_consumers_no_duplicate(self, queue: TaskQueue) -> None:
        """两个消费者并发弹出，每个 task_id 只能被一个人拿到。"""
        ids = [uuid.uuid4().hex for _ in range(10)]
        for task_id in ids:
            await queue.enqueue(task_id)

        consumed: list[str] = []

        async def consumer() -> None:
            while True:
                item = await queue.dequeue(timeout_s=0.2)
                if item is None:
                    return
                consumed.append(item)

        await asyncio.gather(consumer(), consumer())
        assert sorted(consumed) == sorted(ids)
        assert len(consumed) == len(set(consumed))


class TestCancelFlag:
    async def test_local_cancel_is_immediate(self, queue: TaskQueue) -> None:
        from repopilot.infra.queue import CancelFlag

        flag = CancelFlag(queue, uuid.uuid4().hex)
        assert not await flag.is_set()
        flag.cancel_local()
        assert await flag.is_set()  # 无 Redis 往返

    async def test_remote_cancel_is_visible(self, queue: TaskQueue) -> None:
        from repopilot.infra.queue import CancelFlag

        task_id = uuid.uuid4().hex
        flag = CancelFlag(queue, task_id)
        await queue.request_cancel(task_id)
        assert await flag.is_set()


class TestStateMachine:
    def test_all_documentated_transitions_present(self) -> None:
        assert TaskStatus.QUEUED in TRANSITIONS[TaskStatus.PENDING]
        assert TaskStatus.RUNNING in TRANSITIONS[TaskStatus.QUEUED]
        assert TaskStatus.REVIEWING in TRANSITIONS[TaskStatus.RUNNING]
        assert TaskStatus.COMPLETED in TRANSITIONS[TaskStatus.REVIEWING]
        assert TaskStatus.QUEUED in TRANSITIONS[TaskStatus.FAILED]

    def test_illegal_transitions_rejected(self) -> None:
        assert not can_transition(TaskStatus.PENDING, TaskStatus.COMPLETED)
        assert not can_transition(TaskStatus.FAILED, TaskStatus.COMPLETED)
        assert not can_transition(TaskStatus.COMPLETED, TaskStatus.RUNNING)

    def test_require_transition_raises_with_details(self) -> None:
        with pytest.raises(ValueError, match="非法状态流转"):
            require_transition(TaskStatus.CANCELLED, TaskStatus.COMPLETED)

    def test_failed_is_not_terminal(self) -> None:
        assert not is_terminal(TaskStatus.FAILED)
        assert is_terminal(TaskStatus.COMPLETED)
        assert is_terminal(TaskStatus.CANCELLED)
        assert not is_terminal(TaskStatus.REVIEWING)

    def test_terminal_has_no_outgoing_edges(self) -> None:
        assert TRANSITIONS[TaskStatus.COMPLETED] == frozenset()
        assert TRANSITIONS[TaskStatus.CANCELLED] == frozenset()
