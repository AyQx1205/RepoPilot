"""Alembic 环境：从项目配置读取数据库 URL，导入全部 ORM 模型供 autogenerate 使用。"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from repopilot.infra.db.base import Base
from repopilot.infra.db import models  # noqa: F401 - 导入模型以注册到 metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    """优先环境变量，其次项目默认（对应 docker-compose.yml）。"""
    return os.environ.get(
        "REPOPILOT_DATABASE_URL",
        "postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot",
    )


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连接数据库。"""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：同步引擎执行迁移（Alembic 的 DDL 不需要 async）。"""
    url = _database_url()
    # asyncpg 的 URL 不能直接给同步引擎，换成 psycopg 不可用；
    # 用 sync 驱动别名：把 +asyncpg 去掉即用 SQLAlchemy 默认 psycopg2——
    # 本项目没装 psycopg2，因此改为让 Alembic 用 async 引擎 + run_sync。
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = url

    import asyncio

    from sqlalchemy.ext.asyncio import async_engine_from_config

    async def _run() -> None:
        connectable = async_engine_from_config(
            configuration,
            prefix="sqlalchemy.",
            poolclass=pool.NullPool,
        )
        async with connectable.connect() as connection:
            await connection.run_sync(_do_migrations)
        await connectable.dispose()

    asyncio.run(_run())


def _do_migrations(connection: object) -> None:
    """在同步连接上执行迁移（由 run_sync 调用）。"""
    context.configure(
        connection=connection,  # type: ignore[arg-type]
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
