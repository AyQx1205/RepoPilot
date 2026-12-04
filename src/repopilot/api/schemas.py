"""API 请求与响应模型。

**全部用 Pydantic 校验**，且请求模型统一 ``extra="forbid"``——
这是 D21 的落地方式：API **不提供任何凭据字段**，客户端一旦传
``token`` / ``password`` / ``ssh_key`` 之类字段，直接 422，
而不是静默忽略（静默忽略会让调用方误以为凭据生效了）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from repopilot.domain.types import TaskStatus
from repopilot.exceptions import BusinessError
from repopilot.workspace.git_ops import validate_public_repo_url

__all__ = [
    "CreateTaskRequest",
    "DiffResponse",
    "ErrorResponse",
    "EventListResponse",
    "EventResponse",
    "IterationResponse",
    "ReportResponse",
    "TaskDetailResponse",
    "TaskResponse",
]


class CreateTaskRequest(BaseModel):
    """创建任务请求。

    ``repo_url`` 与 ``local_path`` **二选一**。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    repo_url: str | None = Field(
        default=None,
        max_length=500,
        description="公开仓库 HTTPS 地址。只支持公开仓库，不接受任何凭据。",
    )
    local_path: str | None = Field(
        default=None,
        max_length=500,
        description="本地仓库路径（仅用于开发与测试）。",
    )
    issue: str = Field(
        min_length=10,
        max_length=20_000,
        description="问题描述。至少 10 个字符——太短的问题无法定位。",
    )
    max_iterations: int = Field(default=3, ge=1, le=10, description="fix/verify 最大迭代轮数。")
    budget_cny: float | None = Field(
        default=None, gt=0, description="单任务成本上限（人民币）。省略则用配置默认值。"
    )
    model: str | None = Field(
        default=None, max_length=100, description="显式指定模型。省略则按阶段路由解析。"
    )

    @field_validator("repo_url")
    @classmethod
    def _validate_repo_url(cls, value: str | None) -> str | None:
        """复用 workspace 层的校验——安全规则只应有一份实现。"""
        if value is None:
            return None
        try:
            return validate_public_repo_url(value)
        except BusinessError as exc:
            raise ValueError(f"{exc.message}（{exc.hint}）" if exc.hint else exc.message) from exc

    @model_validator(mode="after")
    def _exactly_one_source(self) -> CreateTaskRequest:
        if (self.repo_url is None) == (self.local_path is None):
            raise ValueError("repo_url 与 local_path 必须二选一，不能同时提供或同时省略")
        return self


class TaskResponse(BaseModel):
    """任务摘要。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    status: TaskStatus
    stop_reason: str | None = None
    repo_url: str | None = None
    local_path: str | None = None
    issue: str
    created_at: datetime
    updated_at: datetime
    trace_id: str | None = None
    iterations: int = 0
    incomplete_note: str = ""
    error: str | None = None
    budget: dict[str, Any] = Field(default_factory=dict)
    links: dict[str, str] = Field(default_factory=dict)


class IterationResponse(BaseModel):
    """单轮迭代结果。"""

    model_config = ConfigDict(extra="forbid")

    index: int
    patches_applied: int
    patches_rejected: int
    changed_files: list[str] = Field(default_factory=list)
    tests_passed: bool
    exit_code: int
    tests_total: int | None = None
    tests_passed_count: int | None = None
    tests_failed_count: int | None = None
    failures: list[dict[str, str]] = Field(default_factory=list)


class TaskDetailResponse(TaskResponse):
    """任务详情（含各阶段产物）。"""

    explore_conclusion: str = ""
    plan: str = ""
    iteration_details: list[IterationResponse] = Field(default_factory=list)


class DiffResponse(BaseModel):
    """任务 diff。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    diff: str
    changed_files: list[str] = Field(default_factory=list)
    status_summary: str = ""


class ReportResponse(BaseModel):
    """任务报告。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    markdown: str


class EventResponse(BaseModel):
    """单条事件。"""

    model_config = ConfigDict(extra="forbid")

    seq: int
    event_type: str
    phase: str | None = None
    iteration: int = 0
    trace_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class EventListResponse(BaseModel):
    """事件列表（支持增量拉取）。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    events: list[EventResponse]
    next_seq: int = Field(description="下次增量拉取应使用的 after_seq")
    has_more: bool = False


class ErrorResponse(BaseModel):
    """统一错误响应。"""

    model_config = ConfigDict(extra="forbid")

    error_code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None
