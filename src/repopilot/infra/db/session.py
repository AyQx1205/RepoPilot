"""异步引擎与会话工厂。

**为什么用 ``async_sessionmaker`` 而不是``sessionmaker``**：异步驱动（asyncpg）
要求所有 DB IO 都在事件循环中；同步 Session 会在 async 代码里阻塞或抛
MissingGreenlet。

**为什么 ``expire_on_commit=False``**：默认行为会在 commit 后让所有属性过期，
后续读取会触发一次隐式 SELECT。在 Worker 中这会造成大量无谓查询，且对象
脱离会话上下文后访问会直接报错。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

__all__ = ["Database", "make_session_factory"]


def make_session_factory(url: str, *, echo: bool = False) -> Database:
    """创建引擎与会话工厂（不建立连接，连接是惰性的）。"""
    engine = create_async_engine(
        url,
        echo=echo,
        pool_pre_ping=True,  # 长时间空闲后自动探测断连
        pool_size=10,
        max_overflow=20,
    )
    return Database(engine, async_sessionmaker(engine, expire_on_commit=False))


class Database:
    """数据库句柄：持有引擎与会话工厂，负责生命周期。"""

    def __init__(self, engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.engine = engine
        self.sessions = sessions

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """取一个会话，退出时自动关闭（提交/回滚由调用方负责）。"""
        async with self.sessions() as session:
            yield session

    async def close(self) -> None:
        """释放连接池。服务关闭 / Worker 退出时调用。"""
        await self.engine.dispose()
