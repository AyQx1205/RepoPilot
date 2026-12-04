"""OpenAI 兼容协议的模型客户端实现（阿里云百炼等）。

关键设计：

1. **错误分类精确到重试决策**（不是「所有异常都重试」）：
   - 429 / 5xx / 网络超时 → 重试（幂等的临时性失败）
   - 401 / 403 → **立即终止**（地域或 Key 不匹配，重试只是浪费时间与配额）
   - 400 / 422 → 不重试（请求本身有问题，重试必然再次失败）
   - 上下文超长 → 不重试（必须先裁剪，重试只会再次超长）

2. **32k 档预算前置检查**（D19）：发送前估算输入 token，超过软上限时
   抛 :class:`ModelError` 让上层先裁剪，而不是发出去越档付 3 倍成本。

3. **成本按阶梯档位计算并记录 ``pricing_tier``**，否则事后无法区分
   「成本低是因为省」与「成本高是因为越档」。

4. **思考模式经 ``extra_body`` 传递**（OpenAI 兼容接口的非标准参数），
   按阶段覆盖。
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
)

from repopilot.config import ModelsConfig, ModelSpec, ProviderSpec
from repopilot.domain.types import CostRecord, TokenUsage
from repopilot.exceptions import ModelError
from repopilot.llm.base import LLMRequest, LLMResponse, Message, ToolCall
from repopilot.logging import get_logger

__all__ = ["OpenAICompatibleClient", "estimate_tokens"]

logger = get_logger(__name__)

# 粗略 token 估算系数。中文约 1 字 ≈ 1 token，英文约 4 字符 ≈ 1 token。
# 这不是精确值——精确计数需要 tokenizer（引入额外依赖），
# 因此预算检查必须留安全余量（配置中 safety_margin_tokens）。
_ASCII_CHARS_PER_TOKEN = 4.0
_CJK_CHARS_PER_TOKEN = 1.0


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（保守偏高）。

    为什么需要估算而不是精确计数：
    - 精确计数需要 tiktoken / 供应商 tokenizer，增加依赖且各模型不同。
    - 我们的用途是**预算守卫**（是否接近 32k 档位边界），不需要精确。
    - 故意偏高估算：宁可提前裁剪，也不要越档付 3 倍成本。

    精度说明：实际误差约 ±20%，因此配置中 ``safety_margin_tokens=3000``
    覆盖了估算误差。
    """
    if not text:
        return 0
    ascii_chars = 0
    cjk_chars = 0
    for ch in text:
        if ord(ch) < 128:
            ascii_chars += 1
        else:
            cjk_chars += 1
    return int(ascii_chars / _ASCII_CHARS_PER_TOKEN + cjk_chars / _CJK_CHARS_PER_TOKEN) + 1


def estimate_request_input_tokens(request: LLMRequest) -> int:
    """估算一次请求的输入 token 总数（含消息与工具 schema）。

    工具 schema 也要计入——8 个工具的 schema 可能占 3-5k token，
    忽略它会导致严重低估。
    """
    import json

    total = 0
    for msg in request.messages:
        total += estimate_tokens(msg.content)
        if msg.reasoning_content:
            total += estimate_tokens(msg.reasoning_content)
        for tc in msg.tool_calls:
            total += estimate_tokens(tc.name) + estimate_tokens(json.dumps(tc.arguments))
        # 每条消息有固定开销（role / 分隔符），按 4 token 估
        total += 4
    for tool in request.tools:
        total += estimate_tokens(tool.name) + estimate_tokens(tool.description)
        total += estimate_tokens(json.dumps(tool.parameters, ensure_ascii=False))
    return total


class OpenAICompatibleClient:
    """OpenAI 兼容协议的异步客户端。

    用法::

        client = OpenAICompatibleClient(models_config, api_key="...")
        response = await client.complete(request)
        await client.aclose()
    """

    def __init__(
        self,
        models_config: ModelsConfig,
        api_key: str,
        *,
        base_url_override: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = models_config
        self._api_key = api_key
        self._base_url_override = base_url_override
        self._http_client = http_client
        self._clients: dict[str, AsyncOpenAI] = {}

    # ------------------------------------------------------------ 客户端管理
    def _get_client(self, provider: ProviderSpec) -> AsyncOpenAI:
        """按 provider 缓存 AsyncOpenAI 实例，避免每次调用新建连接池。"""
        key = provider.base_url
        if key not in self._clients:
            base_url = self._base_url_override or provider.base_url
            self._clients[key] = AsyncOpenAI(
                api_key=self._api_key,
                base_url=base_url,
                timeout=httpx.Timeout(
                    connect=provider.timeout_connect_s,
                    read=provider.timeout_read_s,
                    write=provider.timeout_read_s,
                    pool=provider.timeout_connect_s,
                ),
                max_retries=0,  # 重试由本类自己控制，避免 SDK 与我们双重重试
                http_client=self._http_client,
            )
        return self._clients[key]

    async def aclose(self) -> None:
        """关闭所有底层连接。"""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()

    # ------------------------------------------------------------ 核心调用
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """执行一次补全调用（含内部重试与成本计算）。"""
        spec, provider = self._resolve(request)
        client = self._get_client(provider)

        # ---- 32k 档预算前置检查（D19）----
        estimated_input = estimate_request_input_tokens(request)
        soft_limit = self._cfg.context.input_soft_limit_tokens
        if estimated_input > soft_limit:
            raise ModelError(
                f"估算输入 {estimated_input} tokens 超过软上限 {soft_limit}，"
                f"必须先裁剪上下文（越 32k 档成本涨 3 倍）",
                code="input_over_soft_limit",
                details={
                    "estimated_input_tokens": estimated_input,
                    "soft_limit": soft_limit,
                    "phase": request.phase,
                },
                hint="裁剪历史消息或工具输出后重试",
                retryable=False,  # 重试只会再次超长
            )

        payload = self._build_payload(request, spec)
        max_attempts = self._cfg.retry.max_attempts

        last_error: ModelError | None = None
        for attempt in range(1, max_attempts + 1):
            start = time.monotonic()
            try:
                completion = await client.chat.completions.create(**payload)
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                model_error = self._classify_error(exc, spec, elapsed_ms)
                last_error = model_error
                if not model_error.retryable or attempt >= max_attempts:
                    logger.warning(
                        "llm_call_failed",
                        model=spec.model_id,
                        phase=request.phase,
                        attempt=attempt,
                        error_code=model_error.code,
                        retryable=model_error.retryable,
                        latency_ms=elapsed_ms,
                    )
                    raise model_error from exc
                delay = self._backoff_delay(attempt)
                logger.info(
                    "llm_call_retry",
                    model=spec.model_id,
                    attempt=attempt,
                    error_code=model_error.code,
                    delay_s=delay,
                )
                import asyncio

                await asyncio.sleep(delay)
                continue

            latency_ms = int((time.monotonic() - start) * 1000)
            return self._build_response(completion, spec, request, latency_ms, attempt - 1)

        # 理论上不可达（循环内要么 return 要么 raise），防御性处理
        raise last_error or ModelError("模型调用失败且未产生具体错误", code="llm_unknown_failure")

    # ------------------------------------------------------------ 载荷构造
    def _resolve(self, request: LLMRequest) -> tuple[ModelSpec, ProviderSpec]:
        """解析本次调用的模型与供应商（支持阶段级路由 D20）。"""
        if request.model_override:
            spec = self._cfg.get_model(request.model_override)
        else:
            spec, _ = self._cfg.resolve_phase(request.phase)
        provider = self._cfg.providers[spec.provider]
        return spec, provider

    def _build_payload(self, request: LLMRequest, spec: ModelSpec) -> dict[str, Any]:
        """构造 API 请求载荷。

        **固定前缀约束**：``messages`` 与 ``tools`` 的顺序和内容在此处不做
        任何重排或改写——上层保证它们逐轮字节不变，缓存才能命中。
        """
        _, override = self._cfg.resolve_phase(request.phase)
        enable_thinking = (
            override.enable_thinking
            if override.enable_thinking is not None
            else spec.defaults.enable_thinking
        )

        # 采样参数按思考模式切换（官方默认值不同）
        if enable_thinking:
            temperature = spec.defaults.temperature_thinking
            top_p = spec.defaults.top_p_thinking
        else:
            temperature = spec.defaults.temperature
            top_p = spec.defaults.top_p

        payload: dict[str, Any] = {
            "model": spec.model_id,
            "messages": [m.to_api_dict() for m in request.messages],
            "temperature": temperature,
            "top_p": top_p,
            # enable_thinking 是非标准参数，必须走 extra_body
            "extra_body": {"enable_thinking": enable_thinking},
        }

        if request.tools and spec.capabilities.function_calling:
            payload["tools"] = [t.to_api_dict() for t in request.tools]
            payload["tool_choice"] = request.tool_choice
            # 并行工具调用：一次返回多个调用，减少往返轮次
            if spec.capabilities.parallel_tool_calls:
                payload["parallel_tool_calls"] = True

        max_tokens = request.max_output_tokens or spec.max_output_tokens
        payload["max_tokens"] = max_tokens
        return payload

    # ------------------------------------------------------------ 响应构造
    def _build_response(
        self,
        completion: Any,
        spec: ModelSpec,
        request: LLMRequest,
        latency_ms: int,
        retry_count: int,
    ) -> LLMResponse:
        """解析 API 响应并计算成本。"""
        import json

        choice = completion.choices[0]
        message = choice.message

        tool_calls: list[ToolCall] = []
        for raw_tc in getattr(message, "tool_calls", None) or []:
            args_str = raw_tc.function.arguments or "{}"
            try:
                arguments = json.loads(args_str)
                if not isinstance(arguments, dict):
                    # 模型偶尔返回非对象 JSON（数组/字符串），转成结构化错误让模型自修
                    arguments = {"__invalid_json_type__": type(arguments).__name__}
            except json.JSONDecodeError as exc:
                # 不抛异常：解析失败必须回传模型自我修正
                arguments = {"__json_decode_error__": str(exc), "__raw__": args_str[:500]}
            tool_calls.append(
                ToolCall(id=raw_tc.id, name=raw_tc.function.name, arguments=arguments)
            )

        usage = self._extract_usage(completion, spec)
        cost_cny, tier_name = self._compute_cost(usage, spec)

        _, override = self._cfg.resolve_phase(request.phase)
        enable_thinking = (
            override.enable_thinking
            if override.enable_thinking is not None
            else spec.defaults.enable_thinking
        )

        cost = CostRecord(
            model=spec.model_id,
            usage=usage,
            cost_cny=cost_cny,
            pricing_tier=tier_name,
            latency_ms=latency_ms,
            enable_thinking=enable_thinking,
            retry_count=retry_count,
            prompt_version=request.prompt_version,
        )

        response = LLMResponse(
            content=message.content or "",
            reasoning_content=getattr(message, "reasoning_content", None),
            tool_calls=tool_calls,
            finish_reason=choice.finish_reason,
            cost=cost,
            model=spec.model_id,
        )

        logger.info(
            "llm_call_ok",
            model=spec.model_id,
            phase=request.phase,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cached_tokens=usage.cached_tokens,
            cost_cny=cost_cny,
            pricing_tier=tier_name,
            tool_calls=len(tool_calls),
            latency_ms=latency_ms,
            retries=retry_count,
        )
        return response

    @staticmethod
    def _extract_usage(completion: Any, spec: ModelSpec) -> TokenUsage:
        """提取 token 用量。

        供应商可能不返回 usage，或不返回 ``reasoning_tokens`` / ``cached_tokens``。
        **不可得时必须为 None，不能静默填 0**——0 会被误读成「确实没有」。
        """
        raw = getattr(completion, "usage", None)
        if raw is None:
            # 无 usage 时用 0 占位 token 数，但成本标记为不可算
            return TokenUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)

        prompt = int(getattr(raw, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(raw, "completion_tokens", 0) or 0)
        total = int(getattr(raw, "total_tokens", 0) or 0) or (prompt + completion_tokens)

        reasoning: int | None = None
        cached: int | None = None

        # 不同供应商字段位置不同，逐个尝试
        details = getattr(raw, "completion_tokens_details", None)
        if details is not None:
            val = getattr(details, "reasoning_tokens", None)
            if val is not None:
                reasoning = int(val)
        prompt_details = getattr(raw, "prompt_tokens_details", None)
        if prompt_details is not None:
            val = getattr(prompt_details, "cached_tokens", None)
            if val is not None:
                cached = int(val)

        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion_tokens,
            total_tokens=total,
            reasoning_tokens=reasoning,
            cached_tokens=cached,
        )

    @staticmethod
    def _compute_cost(usage: TokenUsage, spec: ModelSpec) -> tuple[float | None, str | None]:
        """按阶梯档位计算成本。

        Returns:
            ``(cost_cny, tier_name)``。供应商未返回 usage 时成本为 None
            （不静默记 0）。
        """
        if usage.prompt_tokens == 0 and usage.completion_tokens == 0:
            # 无 usage 数据：成本不可算
            return None, None
        cost, tier = spec.pricing.estimate_cost(
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cached_tokens=usage.cached_tokens or 0,
        )
        return cost, tier

    # ------------------------------------------------------------ 错误分类
    @staticmethod
    def _classify_error(exc: Exception, spec: ModelSpec, latency_ms: int) -> ModelError:
        """把 SDK 异常转成带 ``retryable`` 的 :class:`ModelError`。

        **这是重试决策的唯一依据**——分类错了会导致「该重试的不重试」
        或「不该重试的浪费配额」。
        """
        details: dict[str, Any] = {
            "model": spec.model_id,
            "latency_ms": latency_ms,
            "exc_type": type(exc).__name__,
        }

        # ---- 认证 / 权限：立即终止，重试无意义 ----
        if isinstance(exc, AuthenticationError | PermissionDeniedError):
            return ModelError(
                "模型认证失败：API Key 无效，或与 Base URL 地域不匹配",
                code="auth_failed",
                details=details,
                hint="确认 DASHSCOPE_API_KEY 与 base_url 属同一地域（默认华北2·北京）",
                retryable=False,
            )

        # ---- 限流：可重试 ----
        if isinstance(exc, RateLimitError):
            return ModelError(
                "触发模型限流（RPM/TPM）",
                code="rate_limited",
                details=details,
                hint="降低并发或等待后重试",
                retryable=True,
            )

        # ---- 请求错误：区分上下文超长 ----
        if isinstance(exc, BadRequestError):
            msg = str(exc).lower()
            if "context" in msg or "length" in msg or "too long" in msg:
                return ModelError(
                    "上下文超出模型窗口",
                    code="context_length_exceeded",
                    details=details,
                    hint="裁剪历史消息或工具输出后重试",
                    retryable=False,  # 重试只会再次超长
                )
            return ModelError(
                f"模型请求被拒绝：{exc}",
                code="bad_request",
                details=details,
                retryable=False,
            )

        # ---- 服务端错误：可重试 ----
        if isinstance(exc, InternalServerError):
            return ModelError(
                "模型服务端错误",
                code="server_error",
                details=details,
                retryable=True,
            )

        # ---- 超时 / 连接：可重试 ----
        if isinstance(exc, APITimeoutError):
            return ModelError(
                "模型调用超时",
                code="timeout",
                details=details,
                retryable=True,
            )
        if isinstance(exc, APIConnectionError):
            return ModelError(
                "模型连接失败",
                code="connection_error",
                details=details,
                retryable=True,
            )

        # ---- 其他状态码：按 retry 配置判定 ----
        if isinstance(exc, APIStatusError):
            status = exc.status_code
            details["status_code"] = status
            # 5xx 可重试，4xx（除 429 已处理）不重试
            retryable = status >= 500
            return ModelError(
                f"模型返回错误状态 {status}",
                code=f"http_{status}",
                details=details,
                retryable=retryable,
            )

        # ---- 未知异常：保守不重试 ----
        return ModelError(
            f"模型调用出现未预期异常：{type(exc).__name__}: {exc}",
            code="llm_unexpected_error",
            details=details,
            retryable=False,
        )

    def _backoff_delay(self, attempt: int) -> float:
        """指数退避 + 抖动。"""
        import random

        retry = self._cfg.retry
        capped: float = min(
            retry.backoff_initial_s * (2 ** (attempt - 1)),
            retry.backoff_max_s,
        )
        if not retry.jitter:
            return capped
        # 全抖动：避免多个并发任务同时重试造成二次冲击
        return float(random.uniform(0, capped))  # noqa: S311 - 非密码学用途


def build_messages(system: str, history: list[Message], user: str | None = None) -> list[Message]:
    """组装消息数组。

    **system 必须在最前且逐轮不变**（D17 缓存 + D19 预算）。
    本函数不重排、不改写 system 内容。
    """
    messages: list[Message] = [Message(role="system", content=system)]
    messages.extend(history)
    if user:
        messages.append(Message(role="user", content=user))
    return messages
