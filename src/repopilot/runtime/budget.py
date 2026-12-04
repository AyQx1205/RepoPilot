"""预算管理：成本、步数、墙钟三重上限。

**为什么需要独立模块**：SWE-agent 1.0 把限制散落在 model / tools / agent
三层，主线甚至缺 ``step_limit``。RepoPilot 用统一的 :class:`Budget`
集中管理所有上限。

**三重保护**（缺一不可）：

1. **成本预算**——防止烧钱。qwen3.7-flash 守住 32k 档时单任务仅 ¥0.05-0.35，
   但越档会涨 3 倍，仍需上限。
2. **步数上限**——防止无限循环。
3. **墙钟上限**——防止模型慢响应或工具卡死导致任务挂起。

**32k 档位监控**（D19）：记录每次调用的档位，越档时发出告警事件。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from repopilot.domain.types import CostRecord, StopReason
from repopilot.exceptions import BudgetExceededError, PhaseLimitExceededError

__all__ = ["Budget", "PhaseLimits", "StepCounter"]


@dataclass
class PhaseLimits:
    """单个阶段的执行上限。

    **统一结构**（避免 SWE-agent 那种散落各层的问题）。
    """

    max_steps: int = 30
    max_wall_clock_s: float = 600.0
    max_cost_cny: float | None = None

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps 必须 ≥ 1")
        if self.max_wall_clock_s <= 0:
            raise ValueError("max_wall_clock_s 必须 > 0")


@dataclass
class Budget:
    """任务级预算。

    用法::

        budget = Budget(limit_cny=5.0, tier_warn_tokens=32000)
        budget.charge(cost_record)          # 每次 LLM 调用后
        budget.check()                       # 每次 LLM 调用前
    """

    limit_cny: float
    tier_warn_tokens: int = 32_000
    spent_cny: float = 0.0
    llm_calls: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_reasoning_tokens: int = 0
    total_cached_tokens: int = 0
    tier_breaches: int = 0
    cost_metric_available: bool = True
    cached_metric_available: bool = False
    _started_at: float = field(default_factory=time.monotonic, repr=False)

    # ------------------------------------------------------------ 计费
    def charge(self, record: CostRecord) -> None:
        """记录一次模型调用的成本与 token。

        成本不可算时（``cost_cny=None``）标记 ``cost_metric_available=False``，
        **不静默记 0**——否则成本统计会误导性地偏低。
        """
        self.llm_calls += 1
        usage = record.usage
        self.total_prompt_tokens += usage.prompt_tokens
        self.total_completion_tokens += usage.completion_tokens
        if usage.reasoning_tokens is not None:
            self.total_reasoning_tokens += usage.reasoning_tokens
        if usage.cached_tokens is not None:
            self.total_cached_tokens += usage.cached_tokens
            self.cached_metric_available = True

        if record.cost_cny is None:
            self.cost_metric_available = False
        else:
            self.spent_cny += record.cost_cny

        # 32k 档位越界监控（D19）
        if usage.prompt_tokens > self.tier_warn_tokens:
            self.tier_breaches += 1

    # ------------------------------------------------------------ 检查
    def check(self, *, scope: str = "task") -> None:
        """检查是否超预算。超限抛 :class:`BudgetExceededError`。

        **每次 LLM 调用前必须调用**——这是防止超支的唯一时机。
        """
        if self.spent_cny >= self.limit_cny:
            raise BudgetExceededError(
                f"成本预算耗尽：已用 ¥{self.spent_cny:.4f} / 上限 ¥{self.limit_cny:.2f}",
                spent_cny=self.spent_cny,
                limit_cny=self.limit_cny,
                scope=scope,
            )

    def remaining(self) -> float:
        """剩余预算。"""
        return max(0.0, self.limit_cny - self.spent_cny)

    def usage_ratio(self) -> float:
        """预算使用率（0.0-1.0+）。"""
        return self.spent_cny / self.limit_cny if self.limit_cny > 0 else 0.0

    @property
    def elapsed_s(self) -> float:
        """已耗时（秒）。"""
        return time.monotonic() - self._started_at

    def cache_hit_ratio(self) -> float | None:
        """缓存命中率。

        供应商未返回 ``cached_tokens`` 时返回 ``None``——**不能返回 0**，
        否则「缓存数据不可得」会被误读成「缓存完全没命中」。
        """
        if not self.cached_metric_available or self.total_prompt_tokens == 0:
            return None
        return self.total_cached_tokens / self.total_prompt_tokens

    def tier_breach_ratio(self) -> float:
        """32k 档越界率。目标 ≤ 10%。"""
        return self.tier_breaches / self.llm_calls if self.llm_calls > 0 else 0.0

    def snapshot(self) -> dict[str, float | int | bool | None]:
        """当前状态快照（写入事件）。"""
        return {
            "spent_cny": round(self.spent_cny, 6),
            "limit_cny": self.limit_cny,
            "remaining_cny": round(self.remaining(), 6),
            "llm_calls": self.llm_calls,
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_reasoning_tokens": self.total_reasoning_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "cache_hit_ratio": self.cache_hit_ratio(),
            "tier_breaches": self.tier_breaches,
            "tier_breach_ratio": round(self.tier_breach_ratio(), 4),
            "cost_metric_available": self.cost_metric_available,
            "cached_metric_available": self.cached_metric_available,
            "elapsed_s": round(self.elapsed_s, 2),
        }


class StepCounter:
    """阶段级步数与墙钟计数。

    与 :class:`Budget` 分离：预算跨阶段累计，步数按阶段重置。
    """

    def __init__(self, limits: PhaseLimits) -> None:
        self.limits = limits
        self.steps = 0
        self._started_at = time.monotonic()

    def tick(self) -> int:
        """步数 +1 并返回当前值。"""
        self.steps += 1
        return self.steps

    def check(self, *, phase: str = "") -> StopReason | None:
        """检查是否达到上限。达到则返回停止原因，否则 None。

        **不抛异常**：停止原因由 Agent 循环转成事件与结果，
        这样「达到上限」是正常的流程分支而非错误。
        """
        if self.steps >= self.limits.max_steps:
            return StopReason.MAX_STEPS
        if self.elapsed_s >= self.limits.max_wall_clock_s:
            return StopReason.WALL_CLOCK_TIMEOUT
        return None

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self._started_at

    def remaining_steps(self) -> int:
        return max(0, self.limits.max_steps - self.steps)

    def snapshot(self, phase: str = "") -> dict[str, float | int | str]:
        return {
            "phase": phase,
            "steps": self.steps,
            "max_steps": self.limits.max_steps,
            "remaining_steps": self.remaining_steps(),
            "elapsed_s": round(self.elapsed_s, 2),
            "max_wall_clock_s": self.limits.max_wall_clock_s,
        }

    def raise_if_exceeded(self, phase: str) -> None:
        """超限时抛异常版本（供需要异常语义的调用点使用）。"""
        reason = self.check(phase=phase)
        if reason == StopReason.MAX_STEPS:
            raise PhaseLimitExceededError(
                f"阶段 {phase} 步数耗尽",
                limit_name="max_steps",
                limit_value=self.limits.max_steps,
                current_value=self.steps,
                details={"phase": phase},
            )
        if reason == StopReason.WALL_CLOCK_TIMEOUT:
            raise PhaseLimitExceededError(
                f"阶段 {phase} 墙钟超时",
                limit_name="max_wall_clock_s",
                limit_value=self.limits.max_wall_clock_s,
                current_value=self.elapsed_s,
                details={"phase": phase},
            )
