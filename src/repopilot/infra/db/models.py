"""ORM 模型：完整落地 DATA_MODEL.md 的 10 张表。

**设计取舍**：
- 不定义 ``relationship()``。跨表查询全部显式 join，避免 ORM 隐式懒加载在
  async 场景下触发 MissingGreenlet——这是异步 SQLAlchemy 最常见的陷阱。
- 状态字段存 TEXT 而非 PG ENUM：新增状态只需改代码，不需要 ALTER TYPE。
- ``updated_at`` 用 ``onupdate`` 自动维护，避免每个调用方记得手动设置。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from repopilot.domain.types import utc_now
from repopilot.infra.db.base import Base

__all__ = [
    "ArtifactModel",
    "LlmCallModel",
    "PatchModel",
    "PromptVersionModel",
    "RunEventModel",
    "TaskModel",
    "TaskRunModel",
    "TestResultModel",
    "ToolCallModel",
    "WorkspaceModel",
]

# 所有时间字段统一带时区；Postgres 映射为 TIMESTAMPTZ。
TZ = DateTime(timezone=True)


class TaskModel(Base):
    """``tasks`` — 任务主表。"""

    __tablename__ = "tasks"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    repo_url: Mapped[str] = mapped_column(Text, nullable=False)
    base_commit: Mapped[str | None] = mapped_column(Text, nullable=True)
    problem_statement: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    config_snapshot: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    budget_cny: Mapped[float] = mapped_column(Numeric(10, 4), nullable=False)
    max_iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    current_run_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, onupdate=utc_now, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)

    __table_args__ = (
        Index("ix_tasks_status_created", "status", "created_at"),
        Index("ix_tasks_created", "created_at"),
    )


class ArtifactModel(Base):
    """``artifacts`` — 大文本产出物。

    定义在 TaskRunModel 之前，因为 ``test_results.output_artifact_id`` 引用它。
    """

    __tablename__ = "artifacts"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    storage: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (Index("ix_artifacts_task", "task_id", "created_at"),)


class TaskRunModel(Base):
    """``task_runs`` — 执行尝试。"""

    __tablename__ = "task_runs"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    steps_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_prompt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_completion: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cny: Mapped[float] = mapped_column(Numeric(10, 4), nullable=False, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)

    __table_args__ = (
        Index("uq_task_attempt", "task_id", "attempt", unique=True),
        Index("idx_runs_task", "task_id", "attempt"),
    )


class RunEventModel(Base):
    """``run_events`` — append-only 事件流（权威数据源）。"""

    __tablename__ = "run_events"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    span_name: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    step_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (
        Index("uq_run_seq", "run_id", "seq", unique=True),
        Index("idx_events_run_seq", "run_id", "seq"),
        Index("idx_events_task_created", "task_id", "created_at"),
        Index("idx_events_type", "event_type", "created_at"),
    )


class ToolCallModel(Base):
    """``tool_calls`` — 工具调用明细（从事件流派生的加速宽表）。"""

    __tablename__ = "tool_calls"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=False
    )
    event_request_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("run_events.id", ondelete="SET NULL"), nullable=True
    )
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    params_digest: Mapped[str] = mapped_column(String(12), nullable=False)
    params_redacted: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_toolcalls_run", "run_id", "created_at"),
        Index("idx_toolcalls_name_status", "tool_name", "status", "created_at"),
        Index("idx_toolcalls_digest", "run_id", "tool_name", "params_digest"),
    )


class LlmCallModel(Base):
    """``llm_calls`` — 模型调用明细。

    ``cost_cny`` 可为 NULL（供应商未返回 usage 或单价缺失），**不静默记 0**。
    ``reasoning_tokens`` / ``cached_tokens`` 同理：不可得时为 NULL。
    """

    __tablename__ = "llm_calls"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=False
    )
    event_request_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("run_events.id", ondelete="SET NULL"), nullable=True
    )
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pricing_tier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cost_cny: Mapped[float | None] = mapped_column(Numeric(10, 6), nullable=True)
    enable_thinking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_llmcalls_run", "run_id"),
        Index("idx_llmcalls_model_created", "model", "created_at"),
    )


class PatchModel(Base):
    """``patches`` — 代码变更记录。"""

    __tablename__ = "patches"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=False
    )
    iteration: Mapped[int] = mapped_column(Integer, nullable=False)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    hunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    added_lines: Mapped[int] = mapped_column(Integer, nullable=False)
    removed_lines: Mapped[int] = mapped_column(Integer, nullable=False)
    diff_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_patches_task", "task_id", "created_at"),
        Index("idx_patches_run_iter", "run_id", "iteration"),
    )


class TestResultModel(Base):
    """``test_results`` — 测试结果。

    ``exit_code`` 是判定通过的权威依据；解析出的 passed/failed 只用于展示。
    """

    __tablename__ = "test_results"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task_runs.id", ondelete="CASCADE"), nullable=False
    )
    iteration: Mapped[int] = mapped_column(Integer, nullable=False)
    command: Mapped[str] = mapped_column(Text, nullable=False)
    exit_code: Mapped[int] = mapped_column(Integer, nullable=False)
    total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    errors: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    failures_summary: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    output_artifact_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    timed_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (Index("idx_tests_task_iter", "task_id", "iteration"),)


class WorkspaceModel(Base):
    """``workspaces`` — 工作空间（用于孤儿清理）。"""

    __tablename__ = "workspaces"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    root_path: Mapped[str] = mapped_column(Text, nullable=False)
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    image: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    resource_limits: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    network_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )
    destroyed_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)

    __table_args__ = (
        Index("idx_ws_task", "task_id"),
        Index("idx_ws_status", "status"),
    )


class PromptVersionModel(Base):
    """``prompt_versions`` — Prompt 版本登记。"""

    __tablename__ = "prompt_versions"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    change_note: Mapped[str] = mapped_column(Text, nullable=False)
    target_models: Mapped[list[str]] = mapped_column(
        ARRAY(String(128)), nullable=False, default=list
    )
    eval_baseline: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, default=utc_now, server_default=func.now()
    )

    __table_args__ = (Index("uq_prompt_name_version", "name", "version", unique=True),)
