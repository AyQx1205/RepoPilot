"""任务状态机：合法流转的单一定义。

**为什么要显式状态机**：Phase 1 的状态变更散落在 API 与 pipeline 里，没有
统一校验。Phase 3 引入并发 Worker 后，非法流转（如 ``failed → completed``）
会导致状态不一致且难以排查。这里把合法边集中定义，所有流转都经过
:meth:`TRANSITIONS` 校验。

**重试边**：``failed → queued`` 只允许 retryable 异常；fatal / needs_human
不自动重试。这个判断由 Worker 的异常分类决定，状态机只负责"边是否存在"。
"""

from __future__ import annotations

from repopilot.domain.types import TaskStatus

__all__ = ["TRANSITIONS", "can_transition", "is_terminal", "require_transition"]

TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.QUEUED, TaskStatus.FAILED}),
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset({TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.CANCELLED}),
    TaskStatus.REVIEWING: frozenset(
        {TaskStatus.COMPLETED, TaskStatus.RUNNING, TaskStatus.CANCELLED}
    ),
    TaskStatus.FAILED: frozenset({TaskStatus.QUEUED}),  # 仅 retryable
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}

TERMINAL = frozenset({TaskStatus.COMPLETED, TaskStatus.CANCELLED})


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    """判断流转是否合法。"""
    return target in TRANSITIONS.get(current, frozenset())


def is_terminal(status: TaskStatus) -> bool:
    """终态判断。``failed`` 不是终态——retryable 失败可重排。"""
    return status in TERMINAL


def require_transition(current: TaskStatus, target: TaskStatus) -> None:
    """非法流转直接抛错，不允许静默忽略。"""
    if not can_transition(current, target):
        raise ValueError(
            f"非法状态流转：{current.value} → {target.value}；"
            f"允许的下一步：{[s.value for s in TRANSITIONS.get(current, frozenset())]}"
        )
