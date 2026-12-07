"""重试决策单元测试：只依赖异常分类，不依赖 DB。"""

from __future__ import annotations

from repopilot.exceptions import (
    BusinessError,
    InfraError,
    ModelError,
    RepoPilotError,
)
from repopilot.worker.retry import decide_retry


class TestDecideRetry:
    def test_retryable_infra_retries(self) -> None:
        decision = decide_retry(InfraError("timeout", retryable=True), attempt=1, max_retries=2)
        assert decision.should_retry
        assert decision.error_class == "infra"

    def test_non_retryable_business_does_not_retry(self) -> None:
        decision = decide_retry(BusinessError("anchor not found"), attempt=1, max_retries=2)
        assert not decision.should_retry
        assert "不可重试" in decision.reason

    def test_unexpected_exception_does_not_retry(self) -> None:
        decision = decide_retry(RuntimeError("bug"), attempt=1, max_retries=3)
        assert not decision.should_retry
        assert decision.error_class == "fatal"

    def test_exceeded_max_retries_stops(self) -> None:
        decision = decide_retry(InfraError("timeout", retryable=True), attempt=3, max_retries=2)
        assert not decision.should_retry
        assert "最大重试次数" in decision.reason

    def test_cancelled_never_retries(self) -> None:
        decision = decide_retry(
            InfraError("timeout", retryable=True),
            attempt=1,
            max_retries=5,
            cancelled=True,
        )
        assert not decision.should_retry
        assert decision.error_class == "cancelled"

    def test_success_does_not_retry(self) -> None:
        decision = decide_retry(None, attempt=1, max_retries=3)
        assert not decision.should_retry

    def test_model_rate_limit_is_retryable(self) -> None:
        error = ModelError("429", code="rate_limited", retryable=True)
        assert decide_retry(error, attempt=1, max_retries=3).should_retry

    def test_instance_level_override_wins(self) -> None:
        """同一异常类不同场景可有不同重试策略。"""
        base = BusinessError("bad input")
        assert not decide_retry(base, attempt=1, max_retries=3).should_retry
        overridden = BusinessError("temporary", retryable=True)
        assert decide_retry(overridden, attempt=1, max_retries=3).should_retry

    def test_base_error_default_not_retryable(self) -> None:
        error = RepoPilotError("unknown")
        assert not decide_retry(error, attempt=1, max_retries=3).should_retry
