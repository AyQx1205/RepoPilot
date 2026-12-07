"""Agent Runtime：可控、可观测、可恢复的执行引擎。

**分层职责**：
- ``loop.py``：有界循环（唯一的循环形式）。
- ``budget.py``：成本 / 步数 / 墙钟三重上限。
- ``guard.py``：重复动作检测与无进展检测。
- ``events.py``：append-only 事件记录。
"""

from repopilot.runtime.budget import Budget, PhaseLimits, StepCounter
from repopilot.runtime.events import EventRecorder, InMemoryEventRecorder
from repopilot.runtime.guard import ActionGuard, ProgressGuard
from repopilot.runtime.loop import (
    AgentLoop,
    AgentLoopConfig,
    AgentLoopResult,
    CancelCheck,
    ContextTrimmer,
    ToolCallRecord,
)

__all__ = [
    "ActionGuard",
    "AgentLoop",
    "AgentLoopConfig",
    "AgentLoopResult",
    "Budget",
    "CancelCheck",
    "ContextTrimmer",
    "EventRecorder",
    "InMemoryEventRecorder",
    "PhaseLimits",
    "ProgressGuard",
    "StepCounter",
    "ToolCallRecord",
]
