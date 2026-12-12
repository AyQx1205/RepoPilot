"""共享类型与领域模型。

本模块是**最底层**（``domain``），不得 import 任何上层模块。

内容：
- 任务状态与阶段枚举
- 事件类型与事件模型（append-only 事件日志的单元）
- 工具权限级别
- Token 用量与成本记录
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

__all__ = [
    "PHASE_ORDER",
    "TERMINAL_STATUSES",
    "CostRecord",
    "Event",
    "EventType",
    "Phase",
    "StopReason",
    "TaskStatus",
    "TokenUsage",
    "ToolPermission",
    "new_id",
    "utc_now",
]


def utc_now() -> datetime:
    """当前 UTC 时间（带时区）。所有时间戳统一用 UTC，避免跨时区比较出错。"""
    return datetime.now(UTC)


def new_id() -> UUID:
    """生成新 UUID。"""
    return uuid4()


# ------------------------------------------------------------------ 状态
class TaskStatus(StrEnum):
    """任务状态。

    流转：``pending → queued → running → reviewing → completed``
    异常出口：``failed`` / ``cancelled``

    Phase 1 是同步执行，``queued`` 可能被跳过；Phase 3 引入队列后完整流转。
    """

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    REVIEWING = "reviewing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
)


class Phase(StrEnum):
    """Agent 执行阶段。

    **阶段即权限边界**：每个阶段有独立工具白名单。``explore`` 阶段拿不到
    ``apply_patch``——这是防止「没看清问题就动手」的结构性保障，
    而不是靠 prompt 说「请先别改」。
    """

    PREPARE = "prepare"
    EXPLORE = "explore"
    PLAN = "plan"
    FIX = "fix"
    VERIFY = "verify"
    REPORT = "report"


PHASE_ORDER: tuple[Phase, ...] = (
    Phase.PREPARE,
    Phase.EXPLORE,
    Phase.PLAN,
    Phase.FIX,
    Phase.VERIFY,
    Phase.REPORT,
)


class ToolPermission(StrEnum):
    """工具权限级别。

    - ``L0`` 只读：可任意执行（读文件、搜索、git status/diff）。
    - ``L1`` 可撤销写：需要记录 + 人工审核兜底（apply_patch）。
    - ``L2`` 不可逆写：**Phase 1 不提供任何 L2 工具**（删除文件、push、
      执行任意 shell）。要新增 L2 工具必须经过显式评审。
    """

    L0_READONLY = "L0"
    L1_REVERSIBLE_WRITE = "L1"
    L2_IRREVERSIBLE_WRITE = "L2"


class StopReason(StrEnum):
    """Agent 循环停止原因。每个值都对应一个可测试的退出路径。"""

    COMPLETED = "completed"  # 模型声明完成
    MAX_STEPS = "max_steps"  # 步数耗尽
    BUDGET_EXCEEDED = "budget_exceeded"  # 成本预算耗尽
    WALL_CLOCK_TIMEOUT = "wall_clock_timeout"  # 墙钟超时
    NO_PROGRESS = "no_progress"  # 连续多轮无改善
    REPEATED_ACTION = "repeated_action"  # 重复动作检测触发
    PHASE_LIMIT = "phase_limit"  # 阶段级上限
    CANCELLED = "cancelled"  # 人工取消
    ERROR = "error"  # 未预期异常
    NEEDS_HUMAN = "needs_human"  # 触发人工接管


# ------------------------------------------------------------------ 事件
class EventType(StrEnum):
    """事件类型。

    事件表是**权威数据源**：任务详情、执行轨迹、Token 统计、耗时、失败原因
    全部从事件派生。事件 append-only，不可修改。
    """

    TASK_CREATED = "task.created"
    TASK_STATUS_CHANGED = "task.status_changed"
    PHASE_STARTED = "phase.started"
    PHASE_FINISHED = "phase.finished"
    LLM_REQUEST = "llm.request"
    LLM_RESPONSE = "llm.response"
    TOOL_CALL = "tool.call"
    TOOL_RESULT = "tool.result"
    # 同一动作重复调用。payload 带 count / hard_stop / state_version，
    # 用于解释"为什么被叫停"——只记重复不记次数，事后无法区分
    # 「提醒一次后模型改了思路」与「一直卡到硬阈值」。
    TOOL_REPEAT = "tool.repeat"
    PATCH_APPLIED = "patch.applied"
    PATCH_REJECTED = "patch.rejected"
    TEST_FINISHED = "test.finished"
    ITERATION_STARTED = "iteration.started"
    ITERATION_FINISHED = "iteration.finished"
    BUDGET_WARNING = "budget.warning"
    TIER_BREACH = "budget.tier_breach"  # 越过 32k 档告警
    CONTEXT_TRIMMED = "context.trimmed"
    STOP = "agent.stop"
    ERROR = "error"


class Event(BaseModel):
    """一条不可变事件。

    ``seq`` 由存储层分配，保证单任务内单调递增——前端据此增量拉取，
    也能检测事件丢失。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    id: UUID = Field(default_factory=new_id)
    task_id: UUID
    run_id: UUID | None = None
    seq: int = Field(default=0, ge=0, description="任务内序号，由存储层分配")
    event_type: EventType
    phase: Phase | None = None
    iteration: int = Field(default=0, ge=0)
    trace_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


# ------------------------------------------------------------------ Token 与成本
class TokenUsage(BaseModel):
    """Token 用量。

    **必须区分 ``reasoning_tokens`` 与 ``cached_tokens``**：否则成本异常时
    无法定位原因是「思考太多」还是「缓存没命中」。不可得时为 ``None``，
    **不得静默填 0**（0 会被误读成「确实没有」）。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0, description="含思维链 token")
    total_tokens: int = Field(ge=0)
    reasoning_tokens: int | None = Field(
        default=None, ge=0, description="思维链 token；usage 中不可得时为 None"
    )
    cached_tokens: int | None = Field(
        default=None, ge=0, description="缓存命中输入 token；不可得时为 None"
    )


class CostRecord(BaseModel):
    """一次模型调用的成本记录。

    ``pricing_tier`` 是阶梯计价模型特有的必需字段：没有它，事后无法区分
    「成本低是因为省」与「成本高是因为越档」。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    model: str
    usage: TokenUsage
    cost_cny: float | None = Field(
        default=None, ge=0, description="成本不可算时为 None，不静默记 0"
    )
    pricing_tier: str | None = Field(
        default=None, description="命中的阶梯档位，如 tier_32k；无阶梯模型为 None"
    )
    latency_ms: int = Field(ge=0)
    enable_thinking: bool = False
    retry_count: int = Field(default=0, ge=0)
    prompt_version: str = ""
