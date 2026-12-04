"""领域层：共享类型与不依赖任何上层的基础模型。

本包是分层架构的最底层，**不得 import 任何其他 repopilot 子包**
（由 import-linter 强制）。
"""

from repopilot.domain.types import (
    PHASE_ORDER,
    TERMINAL_STATUSES,
    CostRecord,
    Event,
    EventType,
    Phase,
    StopReason,
    TaskStatus,
    TokenUsage,
    ToolPermission,
    new_id,
    utc_now,
)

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
