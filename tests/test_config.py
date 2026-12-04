"""配置与阶梯计价测试。

重点覆盖：
- 阶梯档位解析与断崖（32k 边界）
- 缓存命中成本
- 非法配置拒绝（档位乱序、重复上限、tiers 与 flat 互斥）
- 预算与上下文分配的一致性约束
- API Key 缺失、未知模型
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from repopilot.config import (
    ContextConfig,
    ModelPricing,
    ModelsConfig,
    PricingTier,
    load_models_config,
    load_settings,
)
from repopilot.exceptions import ConfigError


@pytest.fixture
def cfg(models_config_path: Path) -> ModelsConfig:
    return load_models_config(models_config_path)


# ------------------------------------------------------------------ 阶梯计价
class TestTieredPricing:
    """阶梯计价是本项目成本控制的核心，必须精确。"""

    def test_three_tiers_loaded(self, cfg: ModelsConfig) -> None:
        pricing = cfg.get_model().pricing
        assert len(pricing.tiers) == 3
        assert [t.max_input_tokens for t in pricing.tiers] == [32_000, 256_000, 1_000_000]

    def test_first_tier_prices(self, cfg: ModelsConfig) -> None:
        """官方定价页核实：≤32k 输入 ¥0.2 / 输出 ¥0.8 / 缓存 ¥0.04。"""
        tier = cfg.get_model().pricing.resolve_tier(20_000)
        assert tier.input == pytest.approx(0.2)
        assert tier.output == pytest.approx(0.8)
        assert tier.cache_hit_input == pytest.approx(0.04)
        assert tier.tier_name == "tier_32k"

    def test_tier_boundary_exact_32k_stays_in_first_tier(self, cfg: ModelsConfig) -> None:
        """边界值 32,000 属于第一档（含）。"""
        assert cfg.get_model().pricing.resolve_tier(32_000).tier_name == "tier_32k"

    def test_tier_boundary_32k_plus_one_jumps(self, cfg: ModelsConfig) -> None:
        """32,001 即越档到第二档——这是成本断崖。"""
        assert cfg.get_model().pricing.resolve_tier(32_001).tier_name == "tier_256k"

    def test_cost_cliff_is_about_3x(self, cfg: ModelsConfig) -> None:
        """32k → 33k 成本涨约 3.1 倍（文档声称值）。这是 D19 存在的理由。"""
        pricing = cfg.get_model().pricing
        c32, _ = pricing.estimate_cost(32_000, 1_200)
        c33, _ = pricing.estimate_cost(33_000, 1_200)
        assert c33 / c32 == pytest.approx(3.08, abs=0.05)

    def test_output_price_also_jumps(self, cfg: ModelsConfig) -> None:
        """越档时输出单价同步上涨（0.8 → 2.4）。"""
        pricing = cfg.get_model().pricing
        assert pricing.resolve_tier(20_000).output == pytest.approx(0.8)
        assert pricing.resolve_tier(40_000).output == pytest.approx(2.4)

    def test_estimate_cost_first_tier(self, cfg: ModelsConfig) -> None:
        """in=20k out=1.2k：20k*0.2/1M + 1.2k*0.8/1M = 0.004 + 0.00096。"""
        cost, tier = cfg.get_model().pricing.estimate_cost(20_000, 1_200)
        assert cost == pytest.approx(0.00496)
        assert tier == "tier_32k"

    def test_estimate_cost_with_cache_hit(self, cfg: ModelsConfig) -> None:
        """缓存命中 18k：2k*0.2 + 18k*0.04 + 1.2k*0.8（均 /1M）。"""
        cost, _ = cfg.get_model().pricing.estimate_cost(20_000, 1_200, cached_tokens=18_000)
        assert cost == pytest.approx(0.00208)

    def test_cache_hit_does_not_change_tier(self, cfg: ModelsConfig) -> None:
        """档位按输入总量判定，缓存命中不改变档位。"""
        _, tier = cfg.get_model().pricing.estimate_cost(30_000, 1_000, cached_tokens=29_000)
        assert tier == "tier_32k"

    def test_cached_tokens_exceeding_input_raises(self, cfg: ModelsConfig) -> None:
        """数据不一致必须报错，不能静默算出负成本。"""
        with pytest.raises(ValueError, match="cached_tokens"):
            cfg.get_model().pricing.estimate_cost(1_000, 100, cached_tokens=2_000)

    def test_over_max_tier_falls_back_to_last(self, cfg: ModelsConfig) -> None:
        """超最大档返回最后一档（供应商会拒绝，但估算仍需一个值）。"""
        assert cfg.get_model().pricing.resolve_tier(2_000_000).tier_name == "tier_1m"

    def test_flat_pricing_model(self, cfg: ModelsConfig) -> None:
        """无阶梯模型：qwen4-max in=20k out=1.2k = 0.2 + 0.036。"""
        cost, _ = cfg.get_model("qwen4-max").pricing.estimate_cost(20_000, 1_200)
        assert cost == pytest.approx(0.236)

    def test_flash_is_much_cheaper_than_max(self, cfg: ModelsConfig) -> None:
        """同等用量下 flash 便宜约 48 倍。"""
        flash, _ = cfg.get_model().pricing.estimate_cost(20_000, 1_200)
        max_, _ = cfg.get_model("qwen4-max").pricing.estimate_cost(20_000, 1_200)
        assert max_ / flash == pytest.approx(47.6, abs=1.0)


# ------------------------------------------------------------------ 定价结构校验
class TestPricingValidation:
    def test_tiers_must_be_ascending(self) -> None:
        with pytest.raises(ValidationError, match="升序"):
            ModelPricing(
                tiers=[
                    PricingTier(
                        max_input_tokens=256_000, input=0.6, output=2.4, cache_hit_input=0.12
                    ),
                    PricingTier(
                        max_input_tokens=32_000, input=0.2, output=0.8, cache_hit_input=0.04
                    ),
                ]
            )

    def test_duplicate_tier_bounds_rejected(self) -> None:
        with pytest.raises(ValidationError, match="重复"):
            ModelPricing(
                tiers=[
                    PricingTier(
                        max_input_tokens=32_000, input=0.2, output=0.8, cache_hit_input=0.04
                    ),
                    PricingTier(
                        max_input_tokens=32_000, input=0.6, output=2.4, cache_hit_input=0.12
                    ),
                ]
            )

    def test_tiers_and_flat_mutually_exclusive(self) -> None:
        with pytest.raises(ValidationError, match="互斥"):
            ModelPricing(
                tiers=[
                    PricingTier(
                        max_input_tokens=32_000, input=0.2, output=0.8, cache_hit_input=0.04
                    )
                ],
                flat_input=1.0,
                flat_output=2.0,
            )

    def test_neither_tiers_nor_flat_rejected(self) -> None:
        with pytest.raises(ValidationError, match="必须提供"):
            ModelPricing()

    def test_flat_input_without_output_rejected(self) -> None:
        with pytest.raises(ValidationError, match="flat_output"):
            ModelPricing(flat_input=1.0)


# ------------------------------------------------------------------ 预算与上下文
class TestBudgetAndContext:
    def test_budget_values(self, cfg: ModelsConfig) -> None:
        """预算已按 qwen3.7-flash 修正：¥5 / ¥10 / ¥100。"""
        b = cfg.budget
        assert b.task_default_cny == pytest.approx(5.0)
        assert b.task_hard_limit_cny == pytest.approx(10.0)
        assert b.daily_limit_cny == pytest.approx(100.0)
        assert b.max_concurrent_tasks == 3

    def test_tier_breach_warn_line(self, cfg: ModelsConfig) -> None:
        assert cfg.budget.tier_breach_warn_input_tokens == 32_000

    def test_allocation_fits_within_soft_limit(self, cfg: ModelsConfig) -> None:
        """分配合计必须 ≤ 软上限，否则启动期就注定越档。"""
        c = cfg.context
        assert c.allocation.total <= c.input_soft_limit_tokens

    def test_trim_trigger_before_soft_limit(self, cfg: ModelsConfig) -> None:
        """裁剪触发线必须早于发送上限（先裁剪再发送）。"""
        c = cfg.context
        assert c.trim_trigger_tokens < c.input_soft_limit_tokens

    def test_soft_limit_below_tier_boundary(self, cfg: ModelsConfig) -> None:
        """软上限必须低于 32k 档位边界，留出缓冲。"""
        assert cfg.context.input_soft_limit_tokens < 32_000

    def test_allocation_exceeding_limit_rejected(self) -> None:
        """分配超限必须在启动期报错，而不是运行时越档。"""
        with pytest.raises(ValidationError, match="超过"):
            ContextConfig(
                input_soft_limit_tokens=10_000,
                trim_trigger_tokens=8_000,
                allocation={
                    "fixed_prefix_tokens": 5_000,
                    "repo_summary_tokens": 5_000,
                    "history_tokens": 5_000,
                    "dynamic_tokens": 2_000,
                    "safety_margin_tokens": 1_000,
                },
                tool_output_max_chars=1000,
                keep_last_observations=5,
                read_file_max_lines=100,
            )

    def test_trim_trigger_above_soft_limit_rejected(self) -> None:
        with pytest.raises(ValidationError, match="trim_trigger_tokens"):
            ContextConfig(
                input_soft_limit_tokens=10_000,
                trim_trigger_tokens=12_000,
                allocation={
                    "fixed_prefix_tokens": 2_000,
                    "repo_summary_tokens": 2_000,
                    "history_tokens": 2_000,
                    "dynamic_tokens": 2_000,
                    "safety_margin_tokens": 1_000,
                },
                tool_output_max_chars=1000,
                keep_last_observations=5,
                read_file_max_lines=100,
            )


# ------------------------------------------------------------------ 模型与阶段
class TestModelResolution:
    def test_default_model(self, cfg: ModelsConfig) -> None:
        assert cfg.default_model == "qwen3.7-flash"
        assert cfg.get_model().model_id == "qwen3.7-flash"

    def test_alternative_models_available(self, cfg: ModelsConfig) -> None:
        """备选模型必须可解析（D20 阶段级路由依赖）。"""
        assert cfg.get_model("qwen4-max").model_id == "qwen4-max"
        assert cfg.get_model("qwen3.8-flash").model_id == "qwen3.8-flash"

    def test_unknown_model_raises(self, cfg: ModelsConfig) -> None:
        with pytest.raises(ConfigError) as exc:
            cfg.get_model("does-not-exist")
        assert exc.value.code == "unknown_model"
        assert "qwen3.7-flash" in exc.value.details["available"]

    def test_phase_thinking_overrides(self, cfg: ModelsConfig) -> None:
        """plan / fix 开思考；explore / verify / report 关。"""
        assert cfg.resolve_phase("plan")[1].enable_thinking is True
        assert cfg.resolve_phase("fix")[1].enable_thinking is True
        assert cfg.resolve_phase("explore")[1].enable_thinking is False
        assert cfg.resolve_phase("verify")[1].enable_thinking is False
        assert cfg.resolve_phase("report")[1].enable_thinking is False

    def test_phase_model_routing_d20(self, cfg: ModelsConfig) -> None:
        """阶段级模型路由：override.model 优先于 base_model。"""
        spec, _ = cfg.resolve_phase("fix", base_model="qwen3.8-flash")
        assert spec.name == "qwen3.8-flash"
        # 未配置 override.model 时回落到 base_model
        spec2, _ = cfg.resolve_phase("explore", base_model="qwen4-max")
        assert spec2.name == "qwen4-max"

    def test_base_url_must_be_https(self, cfg: ModelsConfig) -> None:
        """防止明文传输 API Key。"""
        assert cfg.providers["bailian"].base_url.startswith("https://")

    def test_api_key_env_is_name_not_value(self, cfg: ModelsConfig) -> None:
        """配置里只存变量名，不存密钥。"""
        assert cfg.providers["bailian"].api_key_env == "DASHSCOPE_API_KEY"


# ------------------------------------------------------------------ 重试分类
class TestRetryClassification:
    def test_429_is_retryable(self, cfg: ModelsConfig) -> None:
        assert cfg.retry.should_retry(429) is True

    def test_5xx_is_retryable(self, cfg: ModelsConfig) -> None:
        for code in (500, 502, 503, 504):
            assert cfg.retry.should_retry(code) is True

    def test_401_not_retryable(self, cfg: ModelsConfig) -> None:
        """401 是地域/Key 不匹配，重试无意义。"""
        assert cfg.retry.should_retry(401) is False

    def test_timeout_symbol_retryable(self, cfg: ModelsConfig) -> None:
        assert cfg.retry.should_retry("timeout") is True
        assert cfg.retry.should_retry("connection_error") is True

    def test_unknown_code_not_retryable(self, cfg: ModelsConfig) -> None:
        assert cfg.retry.should_retry(418) is False


# ------------------------------------------------------------------ 加载
class TestLoading:
    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as exc:
            load_models_config(tmp_path / "nope.yaml")
        assert exc.value.code == "models_config_not_found"

    def test_invalid_yaml_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("models: [unclosed", encoding="utf-8")
        with pytest.raises(ConfigError) as exc:
            load_models_config(bad)
        assert exc.value.code == "models_config_invalid_yaml"

    def test_root_must_be_mapping(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("- just\n- a\n- list\n", encoding="utf-8")
        with pytest.raises(ConfigError) as exc:
            load_models_config(bad)
        assert exc.value.code == "models_config_invalid_root"

    def test_settings_without_api_key_ok_when_not_required(self, models_config_path: Path) -> None:
        settings, cfg = load_settings(models_config_path, require_api_key=False)
        assert settings.log_level in ("debug", "info", "warning", "error")
        assert cfg.default_model == "qwen3.7-flash"

    def test_missing_api_key_raises(
        self, models_config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
        # 阻断 .env 文件干扰
        monkeypatch.setattr(
            "repopilot.config.Settings.model_config",
            {**load_settings.__globals__["Settings"].model_config, "env_file": None},
        )
        with pytest.raises(ConfigError) as exc:
            load_settings(models_config_path, require_api_key=True)
        assert exc.value.code == "api_key_missing"

    def test_budget_over_hard_limit_rejected(
        self, models_config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REPOPILOT_TASK_BUDGET_CNY", "999")
        with pytest.raises(ConfigError) as exc:
            load_settings(models_config_path, require_api_key=False)
        assert exc.value.code == "budget_exceeds_hard_limit"

    def test_unknown_model_in_env_rejected(
        self, models_config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REPOPILOT_MODEL", "gpt-nonexistent")
        with pytest.raises(ConfigError) as exc:
            load_settings(models_config_path, require_api_key=False)
        assert exc.value.code == "unknown_model"
