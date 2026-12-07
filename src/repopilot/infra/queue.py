"""Redis 队列：只做唤醒信号，不做互斥的唯一保障。

**为什么 Redis 不做锁**：任务认领由 PostgreSQL 条件更新（``queued → running``）
完成，影响行数决定谁抢到。Redis 只负责把 task_id 放进列表并阻塞弹出。
这样即使 Redis 重启丢数据，Worker 仍可通过扫描 PG 里 ``queued`` 状态的任务补偿——
**权威数据源始终只有一个**。

**取消标志**：``repopilot:task:{id}:cancel``。协作式取消，Worker 每步检查，
不 kill -9。TTL 24h 防止永久残留。

**幂等入队**：同一 task_id 重复入队用 SETNX 去重键（短 TTL），避免任务被
执行两次。真正的互斥仍由 PG 条件更新兜底——去重键只是减少无效唤醒。
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import redis.asyncio as aioredis

from repopilot.logging import get_logger

__all__ = ["TaskQueue", "make_redis"]

logger = get_logger(__name__)

QUEUE_KEY = "repopilot:tasks:pending"
DEDUP_PREFIX = "repopilot:task:"
DEDUP_TTL_S = 3600
CANCEL_TTL_S = 86_400


def make_redis(url: str) -> aioredis.Redis:
    """创建 Redis 客户端（连接惰性建立）。"""
    return cast(aioredis.Redis, aioredis.from_url(url, decode_responses=True))  # type: ignore[no-untyped-call]


class TaskQueue:
    """任务唤醒队列。"""

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    async def enqueue(self, task_id: str) -> bool:
        """入队。返回 False 表示短时间内重复入队，被去重。"""
        dedup_key = f"{DEDUP_PREFIX}{task_id}:queued"
        added = await cast(Any, self._redis).set(dedup_key, "1", nx=True, ex=DEDUP_TTL_S)
        if not added:
            logger.debug("enqueue_deduplicated", task_id=task_id)
            return False
        await cast(Any, self._redis).lpush(QUEUE_KEY, task_id)
        logger.info("task_enqueued", task_id=task_id)
        return True

    async def dequeue(self, *, timeout_s: float = 1.0) -> str | None:
        """阻塞弹出一个 task_id。超时返回 None（让 Worker 有机会检查取消/退出）。"""
        # Redis 6+ 的 BRPOP timeout 支持浮点数。redis-py 的类型标注写的是 int，
        # 但协议层接受 double——用 int() 会把 0.1 截成 0，而 0 表示无限阻塞，
        # Worker 会永久挂起。这里保留 float，只忽略过严的类型标注。
        result = await cast(Any, self._redis).brpop([QUEUE_KEY], timeout=timeout_s)
        if result is None:
            return None
        return str(result[1])

    async def request_cancel(self, task_id: str) -> None:
        """设置取消标志（跨进程可见）。"""
        key = f"{DEDUP_PREFIX}{task_id}:cancel"
        await self._redis.set(key, "1", ex=CANCEL_TTL_S)
        logger.info("cancel_requested", task_id=task_id)

    async def is_cancelled(self, task_id: str) -> bool:
        """检查取消标志。"""
        key = f"{DEDUP_PREFIX}{task_id}:cancel"
        return bool(await cast(Any, self._redis).exists(key) > 0)

    async def clear_cancel(self, task_id: str) -> None:
        """任务结束后清理取消标志。"""
        await self._redis.delete(f"{DEDUP_PREFIX}{task_id}:cancel")

    async def clear_dedup(self, task_id: str) -> None:
        """允许任务再次入队（重试 / 人工重跑）。"""
        await self._redis.delete(f"{DEDUP_PREFIX}{task_id}:queued")

    async def pending_count(self) -> int:
        return int(await cast(Any, self._redis).llen(QUEUE_KEY))

    async def close(self) -> None:
        await self._redis.aclose()


class CancelFlag:
    """双通道取消标志：Redis 跨进程 + 进程内 asyncio.Event 快速响应。

    Worker 每步检查 :meth:`is_set`。同一进程内 ``cancel()`` 能立即唤醒，
    跨进程则靠 Redis 查询（有网络开销，但只在每步开头查一次）。
    """

    def __init__(self, queue: TaskQueue, task_id: str) -> None:
        self._queue = queue
        self._task_id = task_id
        self._local = asyncio.Event()

    def cancel_local(self) -> None:
        """同进程内立即置位（如 API 收到取消请求时通知 Worker）。"""
        self._local.set()

    async def is_set(self) -> bool:
        if self._local.is_set():
            return True
        return await self._queue.is_cancelled(self._task_id)
