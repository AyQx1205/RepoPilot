"""SQLAlchemy DeclarativeBase 与通用列类型。

**类型选择**（对应 DATA_MODEL.md）：
- UUID → ``Uuid(as_uuid=True)``：驱动层直接映射 ``uuid.UUID``，避免字符串比较坑。
- 时间 → ``DateTime(timezone=True)``：Postgres 映射为 ``TIMESTAMPTZ``。
- JSON → ``JSONB``：Postgres 原生 JSONB，支持索引与查询。
- 金额 → ``Numeric(10, 4)`` / ``Numeric(10, 6)``：不用 float，避免精度漂移。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, MetaData, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 统一命名约定：Alembic autogenerate 生成的约束名可预测。
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    """创建/更新时间。所有表都有，避免每张表重复写。"""

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UUIDPkMixin:
    """UUID 主键。"""

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
