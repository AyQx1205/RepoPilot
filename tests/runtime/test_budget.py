"""预算与步数上限测试。

重点：
- 成本不可算时**不静默记 0**（``cost_metric_available=False``）
- 缓存指标不可得时返回 ``None`` 而非 0
- 32k 档越界率统计（D19）
- ``StepCounter`` 达到上限返回停止原因而非抛异常
"""

from __future__ import annotations

import time

import pytest

from repopilot.domain.types import CostRecord, StopReason, TokenUsage
from repopilot.exceptions import BudgetExceededError, PhaseLimitExceededError
from repopilot.runtime.budget import Budget, PhaseLimits, StepCounter


def make_cost(
    *,
    prompt_tokens: int = 1000,
    completion_tokens: int = 200,
    cost_cny: float | None = 0.01,
    reasoning_tokens: int | None = None,
    cached_tokens: int | None = None,
    pricing_tier: str | None = "tier_32k",
) -> CostRecord:
    return CostRecord(
        model="qwen3.7-flash",
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
        ),
        cost_cny=cost_cny,
        pricing_tier=pricing_tier,
        latency_ms=120,
    )


# ------------------------------------------------------------------ PhaseLimits
class TestPhaseLimits:
    def test_valid_defaults(self) -> None:
        limits = PhaseLimits()
        assert limits.max_steps == 30
        assert limits.max_wall_clock_s == 600.0
        assert limits.max_cost_cny is None

    def test_zero_steps_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_steps"):
            PhaseLimits(max_steps=0)

    def test_non_positive_wall_clock_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_wall_clock_s"):
            PhaseLimits(max_wall_clock_s=0.0)

    def test_negative_wall_clock_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_wall_clock_s"):
            PhaseLimits(max_wall_clock_s=-1.0)


# ------------------------------------------------------------------ Budget 计费
class TestBudgetCharge:
    def test_accumulates_tokens_and_cost(self) -> None:
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(prompt_tokens=1000, completion_tokens=100, cost_cny=0.02))
        budget.charge(make_cost(prompt_tokens=2000, completion_tokens=300, cost_cny=0.03))

        assert budget.llm_calls == 2
        assert budget.total_prompt_tokens == 3000
        assert budget.total_completion_tokens == 400
        assert budget.spent_cny == pytest.approx(0.05)

    def test_none_cost_not_recorded_as_zero(self) -> None:
        """成本不可算时标记不可用，**不静默记 0**。

        否则成本统计会误导性地偏低——这正是项目禁止的做法。
        """
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(cost_cny=None))

        assert budget.spent_cny == 0.0
        assert budget.cost_metric_available is False

    def test_mixed_cost_keeps_metric_unavailable(self) -> None:
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(cost_cny=0.02))
        budget.charge(make_cost(cost_cny=None))

        assert budget.spent_cny == pytest.approx(0.02)
        assert budget.cost_metric_available is False

    def test_reasoning_and_cached_tokens_only_when_present(self) -> None:
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(reasoning_tokens=None, cached_tokens=None))

        assert budget.total_reasoning_tokens == 0
        assert budget.total_cached_tokens == 0
        assert budget.cached_metric_available is False

    def test_reasoning_and_cached_tokens_accumulated(self) -> None:
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(reasoning_tokens=50, cached_tokens=400))
        budget.charge(make_cost(reasoning_tokens=70, cached_tokens=600))

        assert budget.total_reasoning_tokens == 120
        assert budget.total_cached_tokens == 1000
        assert budget.cached_metric_available is True

    def test_tier_breach_counted_above_warn_line(self) -> None:
        """越过 32k 档的请求被计数（D19 越档率监控）。"""
        budget = Budget(limit_cny=5.0, tier_warn_tokens=32_000)
        budget.charge(make_cost(prompt_tokens=30_000))
        budget.charge(make_cost(prompt_tokens=32_001))
        budget.charge(make_cost(prompt_tokens=40_000))

        assert budget.tier_breaches == 2
        assert budget.tier_breach_ratio() == pytest.approx(2 / 3)

    def test_tier_breach_ratio_zero_without_calls(self) -> None:
        budget = Budget(limit_cny=5.0)
        assert budget.tier_breach_ratio() == 0.0


# ------------------------------------------------------------------ Budget 检查
class TestBudgetCheck:
    def test_passes_when_under_limit(self) -> None:
        budget = Budget(limit_cny=1.0)
        budget.charge(make_cost(cost_cny=0.5))
        budget.check()  # 不抛异常

    def test_raises_when_limit_reached(self) -> None:
        budget = Budget(limit_cny=1.0)
        budget.charge(make_cost(cost_cny=1.0))

        with pytest.raises(BudgetExceededError) as exc_info:
            budget.check(scope="explore")

        err = exc_info.value
        assert err.retryable is False
        assert err.spent_cny == pytest.approx(1.0)
        assert err.limit_cny == 1.0
        assert err.scope == "explore"
        assert err.details["scope"] == "explore"

    def test_raises_when_over_limit(self) -> None:
        budget = Budget(limit_cny=1.0)
        budget.charge(make_cost(cost_cny=1.5))
        with pytest.raises(BudgetExceededError):
            budget.check()

    def test_remaining_never_negative(self) -> None:
        budget = Budget(limit_cny=1.0)
        budget.charge(make_cost(cost_cny=1.5))
        assert budget.remaining() == 0.0

    def test_usage_ratio(self) -> None:
        budget = Budget(limit_cny=2.0)
        budget.charge(make_cost(cost_cny=0.5))
        assert budget.usage_ratio() == pytest.approx(0.25)

    def test_usage_ratio_zero_when_limit_is_zero(self) -> None:
        budget = Budget(limit_cny=0.0)
        assert budget.usage_ratio() == 0.0


# ------------------------------------------------------------------ 派生指标
class TestBudgetDerivedMetrics:
    def test_cache_hit_ratio_none_when_metric_unavailable(self) -> None:
        """供应商没给 cached_tokens 时必须返回 None，不能返回 0。"""
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(prompt_tokens=1000, cached_tokens=None))
        assert budget.cache_hit_ratio() is None

    def test_cache_hit_ratio_none_without_calls(self) -> None:
        budget = Budget(limit_cny=5.0)
        assert budget.cache_hit_ratio() is None

    def test_cache_hit_ratio_computed(self) -> None:
        budget = Budget(limit_cny=5.0)
        budget.charge(make_cost(prompt_tokens=1000, cached_tokens=250))
        budget.charge(make_cost(prompt_tokens=1000, cached_tokens=750))
        assert budget.cache_hit_ratio() == pytest.approx(0.5)

    def test_snapshot_contains_all_fields(self) -> None:
        budget = Budget(limit_cny=5.0, tier_warn_tokens=32_000)
        budget.charge(make_cost(prompt_tokens=33_000, cached_tokens=1000, cost_cny=0.3))

        snap = budget.snapshot()
        for key in (
            "spent_cny",
            "limit_cny",
            "remaining_cny",
            "llm_calls",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_reasoning_tokens",
            "total_cached_tokens",
            "cache_hit_ratio",
            "tier_breaches",
            "tier_breach_ratio",
            "cost_metric_available",
            "cached_metric_available",
            "elapsed_s",
        ):
            assert key in snap, f"snapshot 缺少字段 {key}"

        assert snap["llm_calls"] == 1
        assert snap["tier_breaches"] == 1
        assert snap["cost_metric_available"] is True
        assert snap["cached_metric_available"] is True

    def test_elapsed_s_increases(self) -> None:
        budget = Budget(limit_cny=5.0)
        first = budget.elapsed_s
        time.sleep(0.01)
        assert budget.elapsed_s > first


# ------------------------------------------------------------------ StepCounter
class TestStepCounter:
    def test_tick_increments(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=3))
        assert counter.tick() == 1
        assert counter.tick() == 2
        assert counter.steps == 2

    def test_check_returns_none_when_under_limit(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=3))
        counter.tick()
        assert counter.check() is None

    def test_check_returns_max_steps_when_exhausted(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=2))
        counter.tick()
        counter.tick()
        assert counter.check() == StopReason.MAX_STEPS

    def test_check_returns_wall_clock_timeout(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=100, max_wall_clock_s=0.001))
        time.sleep(0.01)
        assert counter.check() == StopReason.WALL_CLOCK_TIMEOUT

    def test_wall_clock_takes_priority_when_both_hit(self) -> None:
        """两者同时到达时先报步数（顺序固定，便于测试与排查）。"""
        counter = StepCounter(PhaseLimits(max_steps=1, max_wall_clock_s=0.001))
        counter.tick()
        time.sleep(0.01)
        assert counter.check() == StopReason.MAX_STEPS

    def test_remaining_steps(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=5))
        counter.tick()
        assert counter.remaining_steps() == 4

    def test_remaining_steps_never_negative(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=1))
        counter.tick()
        counter.tick()
        assert counter.remaining_steps() == 0

    def test_snapshot(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=5, max_wall_clock_s=60.0))
        counter.tick()
        snap = counter.snapshot(phase="explore")
        assert snap["phase"] == "explore"
        assert snap["steps"] == 1
        assert snap["max_steps"] == 5
        assert snap["remaining_steps"] == 4
        assert snap["max_wall_clock_s"] == 60.0

    def test_raise_if_exceeded_raises_for_steps(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=1))
        counter.tick()
        with pytest.raises(PhaseLimitExceededError) as exc_info:
            counter.raise_if_exceeded("explore")
        err = exc_info.value
        assert err.limit_name == "max_steps"
        assert err.retryable is False
        assert err.details["phase"] == "explore"

    def test_raise_if_exceeded_raises_for_wall_clock(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=100, max_wall_clock_s=0.001))
        time.sleep(0.01)
        with pytest.raises(PhaseLimitExceededError) as exc_info:
            counter.raise_if_exceeded("fix")
        assert exc_info.value.limit_name == "max_wall_clock_s"

    def test_raise_if_exceeded_silent_when_ok(self) -> None:
        counter = StepCounter(PhaseLimits(max_steps=10))
        counter.tick()
        counter.raise_if_exceeded("explore")  # 不抛异常
