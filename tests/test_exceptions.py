"""异常体系测试。

重点：``retryable`` 是重试决策的唯一依据，必须按场景正确设置。
"""

from __future__ import annotations

import pytest

from repopilot.exceptions import (
    BudgetExceededError,
    BusinessError,
    ConfigError,
    ErrorCategory,
    InfraError,
    ModelError,
    PhaseLimitExceededError,
    RepoPilotError,
)


class TestHierarchy:
    def test_all_inherit_from_base(self) -> None:
        for cls in (BusinessError, ModelError, InfraError, ConfigError):
            assert issubclass(cls, RepoPilotError)

    def test_categories(self) -> None:
        assert BusinessError("x").category == ErrorCategory.BUSINESS
        assert ModelError("x").category == ErrorCategory.MODEL
        assert InfraError("x").category == ErrorCategory.INFRA
        assert ConfigError("x").category == ErrorCategory.CONFIG


class TestRetryableDefaults:
    def test_business_not_retryable(self) -> None:
        """业务规则违反：同样的输入必然再次失败，重试无意义。"""
        assert BusinessError("锚点未命中").retryable is False

    def test_model_not_retryable_by_default(self) -> None:
        """模型异常默认不重试，需按场景显式开启。"""
        assert ModelError("响应无法解析").retryable is False

    def test_infra_retryable_by_default(self) -> None:
        assert InfraError("git clone 失败").retryable is True

    def test_config_not_retryable(self) -> None:
        assert ConfigError("缺少 API Key").retryable is False

    def test_instance_override(self) -> None:
        """同一类异常的不同场景重试策略不同。"""
        assert ModelError("429", retryable=True).retryable is True
        assert ModelError("401", retryable=False).retryable is False


class TestStructuredFields:
    def test_code_details_hint(self) -> None:
        err = BusinessError(
            "锚点未命中",
            code="anchor_not_found",
            details={"file": "a.py", "occurrences": 0},
            hint="请提供更长的唯一上下文",
        )
        assert err.code == "anchor_not_found"
        assert err.details["occurrences"] == 0
        assert err.hint is not None

    def test_to_dict_is_serializable(self) -> None:
        err = ModelError("限流", code="rate_limited", retryable=True)
        d = err.to_dict()
        assert d["error_code"] == "rate_limited"
        assert d["category"] == "model"
        assert d["retryable"] is True
        assert isinstance(d["details"], dict)

    def test_repr_shows_code_and_retryable(self) -> None:
        err = InfraError("超时", code="timeout")
        assert "timeout" in repr(err)
        assert "retryable=True" in repr(err)

    def test_str_is_message(self) -> None:
        assert str(BusinessError("路径越界")) == "路径越界"


class TestBudgetExceeded:
    def test_carries_amounts(self) -> None:
        err = BudgetExceededError("预算耗尽", spent_cny=5.2, limit_cny=5.0)
        assert err.spent_cny == pytest.approx(5.2)
        assert err.limit_cny == pytest.approx(5.0)
        assert err.code == "budget_exceeded"
        assert err.retryable is False

    def test_details_include_amounts(self) -> None:
        """金额必须进 details，否则日志里看不到超了多少。"""
        err = BudgetExceededError("x", spent_cny=1.0, limit_cny=0.5, scope="daily")
        assert err.details["spent_cny"] == pytest.approx(1.0)
        assert err.details["scope"] == "daily"


class TestPhaseLimit:
    def test_carries_limit_info(self) -> None:
        err = PhaseLimitExceededError(
            "步数耗尽", limit_name="max_steps", limit_value=30, current_value=30
        )
        assert err.limit_name == "max_steps"
        assert err.details["current_value"] == 30
        assert err.retryable is False


class TestCatchability:
    def test_catch_by_category_base(self) -> None:
        """统一捕获业务异常做回传模型处理。"""
        with pytest.raises(BusinessError):
            raise BusinessError("锚点未命中")

    def test_raising_with_cause(self) -> None:
        """保留原始异常链，便于定位根因。"""
        try:
            try:
                raise ValueError("原始错误")
            except ValueError as exc:
                raise InfraError("包装后", code="wrapped") from exc
        except InfraError as err:
            assert isinstance(err.__cause__, ValueError)
