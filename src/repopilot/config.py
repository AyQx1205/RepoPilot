"""配置管理：Pydantic Settings + YAML 模型配置。

设计要点：

1. **密钥只从环境变量读**，配置文件里只有 ``api_key_env``（变量名），没有值。
   配置对象序列化时密钥字段用 ``SecretStr``，避免误打印。
2. **模型信息全在 ``config/models.yaml``**，业务代码不出现模型名字面量。
   换模型只改配置，不改代码。
3. **阶梯计价必须建模成档位列表**，不能是单一单价。``qwen3.7-flash`` 按
   单次请求输入 token 数分三档，32k 是成本断崖（越档成本 3.1 倍）。
4. **启动期校验**：缺失 API Key、非法数值、档位不连续等问题在
   :func:`load_settings` 一次性暴露，而不是等第一次调用模型才报错。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from repopilot.exceptions import ConfigError

__all__ = [
    "BudgetConfig",
    "ContextAllocation",
    "ContextConfig",
    "ModelCapabilities",
    "ModelDefaults",
    "ModelPricing",
    "ModelSpec",
    "ModelsConfig",
    "PhaseOverride",
    "PricingTier",
    "ProviderSpec",
    "RetryConfig",
    "Settings",
    "get_settings",
    "load_models_config",
    "load_settings",
]


# ------------------------------------------------------------------ 定价
class PricingTier(BaseModel):
    """阶梯计价的一档。

    ``qwen3.7-flash`` 按**单次请求的输入 token 数**分档，输入与输出同档。
    越档时输入与输出单价**同时**上涨，因此档位判定必须基于输入 token 数。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    max_input_tokens: int = Field(gt=0, description="本档的输入 token 上限（含）")
    input: float = Field(ge=0, description="输入单价，元/百万 token")
    output: float = Field(ge=0, description="输出单价，元/百万 token")
    cache_hit_input: float = Field(ge=0, description="缓存命中输入单价，元/百万 token")

    @property
    def tier_name(self) -> str:
        """档位标识，写入 ``llm_calls.pricing_tier`` 用于事后归因。"""
        if self.max_input_tokens >= 1_000_000:
            return "tier_1m"
        if self.max_input_tokens >= 256_000:
            return "tier_256k"
        return f"tier_{self.max_input_tokens // 1000}k"


class ModelPricing(BaseModel):
    """模型定价：阶梯档位或扁平单价，二者必居其一。"""

    model_config = {"frozen": True, "extra": "forbid"}

    tiers: list[PricingTier] = Field(default_factory=list, description="阶梯档位，按上限升序")
    flat_input: float | None = Field(default=None, ge=0, description="无阶梯模型的输入单价")
    flat_output: float | None = Field(default=None, ge=0, description="无阶梯模型的输出单价")
    flat_cache_hit_input: float | None = Field(
        default=None, ge=0, description="无阶梯模型的缓存命中输入单价"
    )
    explicit_cache_create: float | None = Field(default=None, ge=0)
    explicit_cache_read: float | None = Field(default=None, ge=0)
    batch_discount_ratio: float | None = Field(
        default=None, gt=0, le=1, description="Batch 相对实时推理的折扣比例"
    )

    @model_validator(mode="after")
    def _validate_pricing(self) -> ModelPricing:
        has_tiers = bool(self.tiers)
        has_flat = self.flat_input is not None
        if not has_tiers and not has_flat:
            raise ValueError("必须提供 tiers 或 flat_* 单价之一")
        if has_tiers and has_flat:
            raise ValueError("tiers 与 flat_* 不能同时提供（阶梯模型与无阶梯模型互斥）")
        if has_tiers:
            # 档位必须按上限严格升序，否则档位判定会出错
            bounds = [t.max_input_tokens for t in self.tiers]
            if bounds != sorted(bounds):
                raise ValueError(f"pricing tiers 必须按 max_input_tokens 升序，实际：{bounds}")
            if len(set(bounds)) != len(bounds):
                raise ValueError(f"pricing tiers 上限不能重复：{bounds}")
        else:
            if self.flat_output is None:
                raise ValueError("提供 flat_input 时必须同时提供 flat_output")
        return self

    def resolve_tier(self, input_tokens: int) -> PricingTier:
        """按输入 token 数解析命中的档位。

        超出最大档位时返回最后一档（供应商会拒绝请求，但成本估算仍需一个值）。
        """
        if not self.tiers:
            return PricingTier(
                max_input_tokens=1_000_000,
                input=self.flat_input or 0.0,
                output=self.flat_output or 0.0,
                cache_hit_input=self.flat_cache_hit_input or 0.0,
            )
        for tier in self.tiers:
            if input_tokens <= tier.max_input_tokens:
                return tier
        return self.tiers[-1]

    def estimate_cost(
        self,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
    ) -> tuple[float, str]:
        """估算本次调用成本，返回 ``(成本, 命中档位名)``。

        Args:
            input_tokens: 输入 token 总数（**含**缓存命中部分，用于档位判定）。
            output_tokens: 输出 token 总数（**含**思维链 token）。
            cached_tokens: 其中缓存命中的输入 token 数。

        Returns:
            ``(cost_cny, tier_name)``。``tier_name`` 必须落库，否则事后无法
            区分「成本低是因为省」与「成本高是因为越档」。

        Raises:
            ValueError: ``cached_tokens`` 超过 ``input_tokens``（数据不一致）。
        """
        if cached_tokens > input_tokens:
            raise ValueError(
                f"cached_tokens({cached_tokens}) 不能超过 input_tokens({input_tokens})"
            )
        tier = self.resolve_tier(input_tokens)
        miss = input_tokens - cached_tokens
        cost = (
            miss / 1_000_000 * tier.input
            + cached_tokens / 1_000_000 * tier.cache_hit_input
            + output_tokens / 1_000_000 * tier.output
        )
        return cost, tier.tier_name


# ------------------------------------------------------------------ 模型规格
class ModelDefaults(BaseModel):
    """模型默认采样参数。**代码里不要再另设默认值**，以配置为准。"""

    model_config = {"frozen": True, "extra": "forbid"}

    enable_thinking: bool = True
    preserve_thinking: bool = True
    temperature_thinking: float = Field(default=1.0, ge=0, le=2)
    top_p_thinking: float = Field(default=0.95, gt=0, le=1)
    temperature: float = Field(default=0.7, ge=0, le=2)
    top_p: float = Field(default=0.8, gt=0, le=1)


class ModelCapabilities(BaseModel):
    """模型能力。工具层按此决定是否启用并行工具调用等特性。

    ``extra="allow"``：模型能力清单随供应商文档演进（如 ``vision_input``），
    硬拒绝会让配置文件比代码更难更新。
    """

    model_config = {"frozen": True, "extra": "allow"}

    function_calling: bool = True
    parallel_tool_calls: bool = True
    structured_output: bool = True
    context_cache: bool = True
    batch: bool = False
    streaming: bool = True


class ModelSpec(BaseModel):
    """一个模型的完整规格。

    ``extra="allow"``：允许 YAML 携带本类未显式建模的字段（如
    ``max_input_thinking`` / ``limits`` / ``vision_input``）。理由是
    模型规格会随供应商文档演进，硬拒绝会让配置文件比代码更难更新；
    关键字段仍由下面的 validator 强制校验。
    """

    model_config = {"frozen": True, "extra": "allow"}

    name: str = Field(description="配置中的键名，如 qwen3.7-flash")
    provider: str
    model_id: str = Field(description="传给 API 的模型标识")
    snapshot_id: str | None = Field(default=None, description="快照 ID，评测等需可复现的场景使用")
    context_window: int = Field(gt=0)
    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    max_thinking_tokens: int | None = Field(default=None, gt=0)
    pricing: ModelPricing
    defaults: ModelDefaults = Field(default_factory=ModelDefaults)
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    note: str = ""

    @field_validator("model_id")
    @classmethod
    def _model_id_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("model_id 不能为空")
        return v.strip()


class ProviderSpec(BaseModel):
    """供应商接入信息。**不含密钥**，只有环境变量名。"""

    model_config = {"frozen": True, "extra": "forbid"}

    protocol: Literal["openai_compatible"] = "openai_compatible"
    base_url: str
    api_key_env: str = Field(description="存放密钥的环境变量名（不是密钥本身）")
    timeout_connect_s: float = Field(default=10.0, gt=0)
    timeout_read_s: float = Field(default=120.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError(f"base_url 必须使用 https（防止明文传输密钥），实际：{v}")
        return v.rstrip("/")


class PhaseOverride(BaseModel):
    """阶段级参数覆盖。"""

    model_config = {"frozen": True, "extra": "forbid"}

    enable_thinking: bool | None = None
    model: str | None = Field(
        default=None, description="阶段级模型路由（D20）：该阶段使用另一个模型"
    )


class BudgetConfig(BaseModel):
    """三级成本护栏。"""

    model_config = {"frozen": True, "extra": "forbid"}

    task_default_cny: float = Field(gt=0)
    task_hard_limit_cny: float = Field(gt=0)
    daily_limit_cny: float = Field(gt=0)
    max_concurrent_tasks: int = Field(ge=1)
    tier_breach_warn_input_tokens: int = Field(gt=0, description="输入超过此值记录越档告警事件")

    @model_validator(mode="after")
    def _validate(self) -> BudgetConfig:
        if self.task_default_cny > self.task_hard_limit_cny:
            raise ValueError("task_default_cny 不能超过 task_hard_limit_cny")
        return self


class RetryConfig(BaseModel):
    """重试策略。只重试幂等的临时性失败。

    ``retry_on`` / ``never_retry_on`` 接受 int（HTTP 状态码）或 str
    （``timeout`` / ``connection_error`` 等符号名），内部统一转成 str
    便于与异常分类比对。YAML 里写 ``429`` 会被解析成 int，这是常见坑。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    max_attempts: int = Field(ge=1)
    backoff_initial_s: float = Field(gt=0)
    backoff_max_s: float = Field(gt=0)
    jitter: bool = True
    retry_on: list[str] = Field(default_factory=list)
    never_retry_on: list[str] = Field(default_factory=list)

    @field_validator("retry_on", "never_retry_on", mode="before")
    @classmethod
    def _coerce_to_str(cls, v: Any) -> Any:
        """把 YAML 中的 int 状态码统一转成 str。"""
        if isinstance(v, list):
            return [str(item) for item in v]
        return v

    def should_retry(self, code: str | int) -> bool:
        """判断某错误码是否应重试。``never_retry_on`` 优先级更高。"""
        key = str(code)
        if key in self.never_retry_on:
            return False
        return key in self.retry_on


class ContextAllocation(BaseModel):
    """32k 档内的 token 预算分配。"""

    model_config = {"frozen": True, "extra": "forbid"}

    fixed_prefix_tokens: int = Field(ge=0)
    repo_summary_tokens: int = Field(ge=0)
    history_tokens: int = Field(ge=0)
    dynamic_tokens: int = Field(ge=0)
    safety_margin_tokens: int = Field(ge=0)

    @property
    def total(self) -> int:
        return (
            self.fixed_prefix_tokens
            + self.repo_summary_tokens
            + self.history_tokens
            + self.dynamic_tokens
            + self.safety_margin_tokens
        )


class ContextConfig(BaseModel):
    """上下文预算。目标不是「避免超 1M」，而是「死守 32k 输入档」。"""

    model_config = {"frozen": True, "extra": "forbid"}

    input_soft_limit_tokens: int = Field(gt=0)
    trim_trigger_tokens: int = Field(gt=0)
    allocation: ContextAllocation
    tool_output_max_chars: int = Field(gt=0)
    keep_last_observations: int = Field(ge=1)
    read_file_max_lines: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate(self) -> ContextConfig:
        if self.trim_trigger_tokens > self.input_soft_limit_tokens:
            raise ValueError("trim_trigger_tokens 必须 ≤ input_soft_limit_tokens（先裁剪再发送）")
        if self.allocation.total > self.input_soft_limit_tokens:
            raise ValueError(
                f"allocation.total({self.allocation.total}) 超过 "
                f"input_soft_limit_tokens({self.input_soft_limit_tokens})"
            )
        return self


class ModelsConfig(BaseModel):
    """``config/models.yaml`` 的完整结构。"""

    model_config = {"frozen": True, "extra": "forbid"}

    providers: dict[str, ProviderSpec]
    models: dict[str, ModelSpec] = Field(description="目标模型（可选模型）")
    alternative_models: dict[str, ModelSpec] = Field(
        default_factory=dict,
        description="备选模型。也可被 default_model / phase_overrides 引用",
    )
    default_model: str
    phase_overrides: dict[str, PhaseOverride] = Field(default_factory=dict)
    budget: BudgetConfig
    retry: RetryConfig
    context: ContextConfig

    @model_validator(mode="after")
    def _validate(self) -> ModelsConfig:
        all_models = {**self.models, **self.alternative_models}
        if self.default_model not in all_models:
            raise ValueError(
                f"default_model={self.default_model!r} 不在已定义模型中：{list(all_models)}"
            )
        for name, spec in all_models.items():
            if spec.provider not in self.providers:
                raise ValueError(f"模型 {name!r} 的 provider={spec.provider!r} 不在 providers 中")
        # 阶段级模型路由引用的模型必须存在
        for phase, override in self.phase_overrides.items():
            if override.model is not None and override.model not in all_models:
                raise ValueError(
                    f"phase_overrides[{phase!r}].model={override.model!r} 不在已定义模型中"
                )
        return self

    def _all_models(self) -> dict[str, ModelSpec]:
        return {**self.models, **self.alternative_models}

    def get_model(self, name: str | None = None) -> ModelSpec:
        """取模型规格，不传则取默认模型。

        Raises:
            ConfigError: 模型名未定义。
        """
        key = name or self.default_model
        all_models = self._all_models()
        try:
            return all_models[key]
        except KeyError as exc:
            raise ConfigError(
                f"未知模型 {key!r}",
                code="unknown_model",
                details={"available": sorted(all_models)},
            ) from exc

    def get_provider(self, model_name: str | None = None) -> ProviderSpec:
        return self.providers[self.get_model(model_name).provider]

    def resolve_phase(
        self, phase: str, base_model: str | None = None
    ) -> tuple[ModelSpec, PhaseOverride]:
        """解析某阶段实际使用的模型与参数覆盖。

        支持 D20 阶段级模型路由：``phase_overrides[phase].model`` 优先于
        ``base_model``，再优先于 ``default_model``。
        """
        override = self.phase_overrides.get(phase, PhaseOverride())
        model_name = override.model or base_model or self.default_model
        return self.get_model(model_name), override


# ------------------------------------------------------------------ 运行时设置
class Settings(BaseSettings):
    """运行时设置。密钥从环境变量读，不从 YAML 读。"""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    dashscope_api_key: SecretStr | None = Field(
        default=None, alias="DASHSCOPE_API_KEY", description="百炼 API Key"
    )
    llm_base_url: str | None = Field(default=None, alias="LLM_BASE_URL")
    repopilot_model: str | None = Field(default=None, alias="REPOPILOT_MODEL")

    workspace_root: Path = Field(
        default=Path(".repopilot/workspaces"), alias="REPOPILOT_WORKSPACE_ROOT"
    )
    task_budget_cny: float | None = Field(default=None, alias="REPOPILOT_TASK_BUDGET_CNY")
    daily_budget_cny: float | None = Field(default=None, alias="REPOPILOT_DAILY_BUDGET_CNY")

    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="info", alias="REPOPILOT_LOG_LEVEL"
    )
    log_format: Literal["text", "json"] = Field(default="json", alias="REPOPILOT_LOG_FORMAT")

    test_args_allowlist: str = Field(
        default="-q,--tb=short,-x,--maxfail=3,-k", alias="REPOPILOT_TEST_ARGS_ALLOWLIST"
    )
    test_timeout_s: float = Field(default=300.0, gt=0, alias="REPOPILOT_TEST_TIMEOUT_S")

    # Phase 2：执行后端。默认 docker（安全），可用环境变量降级到 local。
    execution_backend: Literal["local", "docker"] = Field(
        default="docker", alias="REPOPILOT_EXECUTION_BACKEND"
    )
    executor_image: str = Field(
        default="repopilot-executor:1.0.0", alias="REPOPILOT_EXECUTOR_IMAGE"
    )
    container_memory_mb: int = Field(default=1024, gt=0, alias="REPOPILOT_CONTAINER_MEMORY_MB")
    container_cpus: float = Field(default=1.0, gt=0, alias="REPOPILOT_CONTAINER_CPUS")

    # Phase 3：权威数据源（PostgreSQL）与队列唤醒（Redis）。
    # 默认值对应 docker-compose.yml，仅用于本地开发；生产必须通过环境变量覆盖。
    database_url: str = Field(
        default="postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot",
        alias="REPOPILOT_DATABASE_URL",
    )
    redis_url: str = Field(default="redis://localhost:6380/0", alias="REPOPILOT_REDIS_URL")

    models_config_path: Path = Field(
        default=Path("config/models.yaml"), alias="REPOPILOT_MODELS_CONFIG"
    )

    @property
    def allowed_test_args(self) -> list[str]:
        return [a.strip() for a in self.test_args_allowlist.split(",") if a.strip()]


def _default_models_config_path() -> Path:
    """定位 ``config/models.yaml``：环境变量 > 当前目录 > 仓库根（相对本文件）。"""
    env = os.environ.get("REPOPILOT_MODELS_CONFIG")
    if env:
        return Path(env)
    cwd_candidate = Path.cwd() / "config" / "models.yaml"
    if cwd_candidate.exists():
        return cwd_candidate
    # 从 src/repopilot/config.py 向上找到仓库根
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / "config" / "models.yaml"


def load_models_config(path: Path | None = None) -> ModelsConfig:
    """加载并校验模型配置。

    Raises:
        ConfigError: 文件不存在、YAML 语法错误或结构校验失败。
    """
    target = path or _default_models_config_path()
    if not target.exists():
        raise ConfigError(
            f"模型配置文件不存在：{target}",
            code="models_config_not_found",
            details={"path": str(target)},
            hint="确认 REPOPILOT_MODELS_CONFIG 或在仓库根目录运行",
        )
    try:
        raw: Any = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"模型配置 YAML 解析失败：{target}",
            code="models_config_invalid_yaml",
            details={"path": str(target), "error": str(exc)},
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigError(
            "模型配置根节点必须是映射",
            code="models_config_invalid_root",
            details={"path": str(target), "type": type(raw).__name__},
        )

    # YAML 中的扁平字段映射到 ModelSpec 的嵌套结构
    def _normalize(raw_models: Any, section: str) -> dict[str, Any]:
        if raw_models is None:
            return {}
        if not isinstance(raw_models, dict):
            raise ConfigError(f"{section} 必须是映射", code="models_config_invalid_models")
        normalized: dict[str, Any] = {}
        for name, spec in raw_models.items():
            if not isinstance(spec, dict):
                raise ConfigError(
                    f"{section}[{name!r}] 必须是映射",
                    code="models_config_invalid_model",
                )
            item = dict(spec)
            item["name"] = name
            # 定价：pricing_tiers / pricing_flat → pricing
            if "pricing_tiers" in item:
                item["pricing"] = {"tiers": item.pop("pricing_tiers")}
            elif "pricing_flat" in item:
                flat = item.pop("pricing_flat")
                item["pricing"] = {
                    "flat_input": flat.get("input"),
                    "flat_output": flat.get("output"),
                    "flat_cache_hit_input": flat.get("cache_hit_input"),
                }
            # 显式缓存：explicit_cache → pricing 内字段
            if "explicit_cache" in item:
                ec = item.pop("explicit_cache")
                pricing = item.setdefault("pricing", {})
                pricing["explicit_cache_create"] = ec.get("create")
                pricing["explicit_cache_read"] = ec.get("read")
            if "batch_discount_ratio" in item:
                item.setdefault("pricing", {})["batch_discount_ratio"] = item.pop(
                    "batch_discount_ratio"
                )
            normalized[name] = item
        return normalized

    raw["models"] = _normalize(raw.get("models"), "models")
    if "alternative_models" in raw:
        raw["alternative_models"] = _normalize(raw.get("alternative_models"), "alternative_models")

    try:
        return ModelsConfig.model_validate(raw)
    except Exception as exc:  # pydantic.ValidationError
        raise ConfigError(
            f"模型配置校验失败：{target}",
            code="models_config_validation_failed",
            details={"path": str(target), "error": str(exc)},
        ) from exc


def load_settings(
    models_config_path: Path | None = None,
    *,
    require_api_key: bool = True,
) -> tuple[Settings, ModelsConfig]:
    """加载运行时设置与模型配置，并做启动期校验。

    Args:
        models_config_path: 覆盖模型配置路径。
        require_api_key: 是否强制要求 API Key 存在。单元测试可设为 False。

    Returns:
        ``(settings, models_config)``。

    Raises:
        ConfigError: API Key 缺失、配置非法、模型名不存在等。
    """
    settings = Settings()
    models_config = load_models_config(models_config_path or settings.models_config_path)

    if require_api_key and (
        settings.dashscope_api_key is None or not settings.dashscope_api_key.get_secret_value()
    ):
        raise ConfigError(
            "缺少 DASHSCOPE_API_KEY 环境变量",
            code="api_key_missing",
            details={"env_var": "DASHSCOPE_API_KEY"},
            hint="复制 .env.example 为 .env 并填入百炼 API Key；"
            "Key 必须与 base_url 同地域，否则 401",
        )

    if settings.repopilot_model is not None:
        # 提前校验模型名，避免第一次调用才报错
        models_config.get_model(settings.repopilot_model)

    if (
        settings.task_budget_cny is not None
        and settings.task_budget_cny > models_config.budget.task_hard_limit_cny
    ):
        raise ConfigError(
            f"REPOPILOT_TASK_BUDGET_CNY={settings.task_budget_cny} "
            f"超过硬上限 {models_config.budget.task_hard_limit_cny}",
            code="budget_exceeds_hard_limit",
        )

    return settings, models_config


@lru_cache(maxsize=1)
def get_settings() -> tuple[Settings, ModelsConfig]:
    """进程级单例。测试中用 ``get_settings.cache_clear()`` 重置。"""
    return load_settings()
