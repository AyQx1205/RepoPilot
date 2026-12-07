"""重试决策：按异常分类，只有 retryable 才自动重试。

**唯一依据**：``RepoPilotError.retryable``。不在这里另写一套 if/else 判断
「哪个 code 该重试」——那会与异常类里的定义漂移。

**策略**：
- retryable 且未超过 ``max_retries`` → ``failed → queued``，attempt 递增
- fatal / needs_human / 超出次数 → 保持 ``failed``，等人工介入
"""

from __future__ import annotations

from dataclasses import dataclass

from repopilot.domain.types import TaskStatus
from repopilot.exceptions import RepoPilotError

__all__ = ["RetryDecision", "decide_retry"]


@dataclass(frozen=True, slots=True)
class RetryDecision:
    should_retry: bool
    reason: str
    error_class: str | None = None


def decide_retry(
    error: BaseException | None,
    *,
    attempt: int,
    max_retries: int,
    cancelled: bool = False,
) -> RetryDecision:
    """决定任务失败后是否自动重试。"""
    if cancelled:
        return RetryDecision(False, "任务被用户取消，不重试", "cancelled")

    if error is None:
        return RetryDecision(False, "任务已完成，无需重试")

    if not isinstance(error, RepoPilotError):
        # 未预期异常：不自动重试。让它暴露出来比静默重试更安全——
        # 未知错误重试可能放大破坏（如重复的外部写操作）。
        return RetryDecision(
            False,
            f"未预期异常 {type(error).__name__}，不自动重试",
            "fatal",
        )

    error_class = str(error.category.value)
    if not error.retryable:
        return RetryDecision(
            False,
            f"{error_class} 异常不可重试：{error.code}",
            error_class,
        )

    if attempt >= max_retries:
        return RetryDecision(
            False,
            f"retryable 异常已达最大重试次数 {max_retries}",
            error_class,
        )

    return RetryDecision(
        True,
        f"retryable 异常，第 {attempt}/{max_retries} 次失败，重新入队",
        error_class,
    )


def is_fatal_status(status: TaskStatus) -> bool:
    """终态判断的别名，供 Worker 决定是否需要写 failure_reason。"""
    return status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
