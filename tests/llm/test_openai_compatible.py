"""LLM Client 测试。

重点覆盖（每项都对应一个真实故障场景）：

1. **错误分类与重试决策**：429/5xx 重试、401/403 立即终止、400 不重试、
   上下文超长不重试。
2. **32k 档预算守卫**：估算输入超软上限时**拒绝发送**，而不是发出去越档。
3. **阶梯成本计算与 tier 记录**。
4. **思考模式经 extra_body 传递** + 阶段覆盖。
5. **工具调用参数解析失败不崩溃**，而是回传结构化错误让模型自修。
6. **usage 不可得时成本为 None**，不静默记 0。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
)

from repopilot.config import ModelsConfig, load_models_config
from repopilot.exceptions import ModelError
from repopilot.llm.base import LLMRequest, Message, ToolSchema
from repopilot.llm.openai_compatible import (
    OpenAICompatibleClient,
    estimate_request_input_tokens,
    estimate_tokens,
)


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def cfg(models_config_path: Path) -> ModelsConfig:
    return load_models_config(models_config_path)


@pytest.fixture
def client(cfg: ModelsConfig) -> OpenAICompatibleClient:
    return OpenAICompatibleClient(cfg, api_key="test-key-not-real")


def _make_response(
    content: str = "ok",
    tool_calls: list[Any] | None = None,
    prompt_tokens: int = 1000,
    completion_tokens: int = 100,
    reasoning_tokens: int | None = None,
    cached_tokens: int | None = None,
    finish_reason: str = "stop",
    with_usage: bool = True,
) -> Any:
    """构造一个仿 OpenAI SDK 的响应对象。"""
    message = SimpleNamespace(
        content=content,
        reasoning_content=None,
        tool_calls=tool_calls,
    )
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    usage = None
    if with_usage:
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            completion_tokens_details=(
                SimpleNamespace(reasoning_tokens=reasoning_tokens)
                if reasoning_tokens is not None
                else None
            ),
            prompt_tokens_details=(
                SimpleNamespace(cached_tokens=cached_tokens) if cached_tokens is not None else None
            ),
        )
    return SimpleNamespace(choices=[choice], usage=usage)


def _make_tool_call(call_id: str, name: str, arguments: str) -> Any:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _http_response(status: int) -> httpx.Response:
    return httpx.Response(
        status_code=status,
        request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
        json={"error": {"message": "boom"}},
    )


class _FakeCompletions:
    """可控的假 completions 端点。"""

    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self._outcomes.pop(0) if self._outcomes else _make_response()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _patch_client(client: OpenAICompatibleClient, outcomes: list[Any]) -> _FakeCompletions:
    """把客户端的 completions 换成假实现。"""
    fake = _FakeCompletions(outcomes)
    client._clients = {}

    class _FakeClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=fake)

    # 让 _get_client 返回假客户端
    original = client._get_client

    def _get_fake(_provider: Any) -> Any:
        return _FakeClient()

    client._get_client = _get_fake  # type: ignore[method-assign]
    _ = original
    return fake


# ------------------------------------------------------------------ token 估算
class TestTokenEstimation:
    def test_empty_string(self) -> None:
        assert estimate_tokens("") == 0

    def test_ascii_roughly_quarter(self) -> None:
        # 400 个 ASCII 字符 ≈ 100 token + 1
        assert 95 <= estimate_tokens("a" * 400) <= 110

    def test_cjk_roughly_one_per_char(self) -> None:
        assert 45 <= estimate_tokens("中" * 50) <= 60

    def test_mixed(self) -> None:
        est = estimate_tokens("hello 世界 " * 20)
        assert est > 0

    def test_estimate_is_conservative_high(self) -> None:
        """估算应偏高：宁可提前裁剪，也不要越档。"""
        text = "x" * 1000
        assert estimate_tokens(text) >= 250

    def test_request_estimate_includes_tools(self) -> None:
        """工具 schema 必须计入——8 个工具可能占 3-5k token。"""
        base = LLMRequest(messages=[Message(role="user", content="hi")])
        with_tools = LLMRequest(
            messages=[Message(role="user", content="hi")],
            tools=[
                ToolSchema(
                    name="read_file",
                    description="读取文件内容",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                )
            ],
        )
        assert estimate_request_input_tokens(with_tools) > estimate_request_input_tokens(base)

    def test_request_estimate_includes_reasoning_content(self) -> None:
        """preserve_thinking 回传的思维链也占输入 token。"""
        without = LLMRequest(messages=[Message(role="assistant", content="x")])
        with_reasoning = LLMRequest(
            messages=[Message(role="assistant", content="x", reasoning_content="y" * 400)]
        )
        assert estimate_request_input_tokens(with_reasoning) > estimate_request_input_tokens(
            without
        )


# ------------------------------------------------------------------ 32k 预算守卫
class TestInputBudgetGuard:
    @pytest.mark.asyncio
    async def test_over_soft_limit_rejected_before_sending(
        self, client: OpenAICompatibleClient
    ) -> None:
        """超软上限必须**拒绝发送**——发出去就是 3 倍成本。"""
        fake = _patch_client(client, [_make_response()])
        huge = "x" * 200_000  # 约 50k token，超过 30k 软上限
        request = LLMRequest(messages=[Message(role="user", content=huge)], phase="explore")
        with pytest.raises(ModelError) as exc:
            await client.complete(request)
        assert exc.value.code == "input_over_soft_limit"
        assert exc.value.retryable is False
        # 关键：一次都没发出去
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_within_limit_sends(self, client: OpenAICompatibleClient) -> None:
        fake = _patch_client(client, [_make_response()])
        request = LLMRequest(messages=[Message(role="user", content="hi")], phase="explore")
        await client.complete(request)
        assert len(fake.calls) == 1

    @pytest.mark.asyncio
    async def test_error_details_include_estimate(self, client: OpenAICompatibleClient) -> None:
        """错误必须带估算值，否则上层不知道该裁多少。"""
        _patch_client(client, [_make_response()])
        request = LLMRequest(messages=[Message(role="user", content="x" * 200_000)])
        with pytest.raises(ModelError) as exc:
            await client.complete(request)
        assert exc.value.details["estimated_input_tokens"] > 30_000
        assert exc.value.details["soft_limit"] == 30_000


# ------------------------------------------------------------------ 错误分类
class TestErrorClassification:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc_factory", "expected_code", "expected_retryable"),
        [
            (
                lambda: RateLimitError("rl", response=_http_response(429), body=None),
                "rate_limited",
                True,
            ),
            (
                lambda: InternalServerError("ise", response=_http_response(500), body=None),
                "server_error",
                True,
            ),
            (lambda: APITimeoutError("timeout"), "timeout", True),
            (
                lambda: APIConnectionError(request=httpx.Request("POST", "https://x.com")),
                "connection_error",
                True,
            ),
            (
                lambda: AuthenticationError("auth", response=_http_response(401), body=None),
                "auth_failed",
                False,
            ),
            (
                lambda: PermissionDeniedError("denied", response=_http_response(403), body=None),
                "auth_failed",
                False,
            ),
        ],
    )
    async def test_classification(
        self,
        client: OpenAICompatibleClient,
        monkeypatch: pytest.MonkeyPatch,
        exc_factory: Any,
        expected_code: str,
        expected_retryable: bool,
    ) -> None:
        """分类正确性：可重试的耗尽 attempts 后抛错，不可重试的立即抛错。"""
        monkeypatch.setattr("asyncio.sleep", _no_sleep)
        # 给足 max_attempts 个异常，确保可重试错误走到耗尽分支
        _patch_client(client, [exc_factory() for _ in range(5)])
        request = LLMRequest(messages=[Message(role="user", content="hi")])
        with pytest.raises(ModelError) as err:
            await client.complete(request)
        assert err.value.code == expected_code
        assert err.value.retryable is expected_retryable

    @pytest.mark.asyncio
    async def test_auth_failure_not_retried(self, client: OpenAICompatibleClient) -> None:
        """401 立即终止：重试只是浪费配额与时间。"""
        fake = _patch_client(
            client, [AuthenticationError("auth", response=_http_response(401), body=None)]
        )
        with pytest.raises(ModelError):
            await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert len(fake.calls) == 1  # 只调用一次

    @pytest.mark.asyncio
    async def test_rate_limit_retried_then_succeeds(
        self, client: OpenAICompatibleClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """429 重试后成功：只调用 2 次。"""
        monkeypatch.setattr("asyncio.sleep", _no_sleep)
        fake = _patch_client(
            client,
            [RateLimitError("rl", response=_http_response(429), body=None), _make_response()],
        )
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert len(fake.calls) == 2
        assert response.cost.retry_count == 1

    @pytest.mark.asyncio
    async def test_rate_limit_exhausts_attempts(
        self, client: OpenAICompatibleClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """重试次数耗尽后抛错（配置 max_attempts=3）。"""
        monkeypatch.setattr("asyncio.sleep", _no_sleep)
        exc = RateLimitError("rl", response=_http_response(429), body=None)
        fake = _patch_client(client, [exc, exc, exc])
        with pytest.raises(ModelError) as err:
            await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert err.value.code == "rate_limited"
        assert len(fake.calls) == 3

    @pytest.mark.asyncio
    async def test_context_length_exceeded_not_retried(
        self, client: OpenAICompatibleClient
    ) -> None:
        """上下文超长不重试：重试只会再次超长，必须先裁剪。"""
        exc = BadRequestError(
            "This model's maximum context length is exceeded",
            response=_http_response(400),
            body=None,
        )
        fake = _patch_client(client, [exc])
        with pytest.raises(ModelError) as err:
            await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert err.value.code == "context_length_exceeded"
        assert err.value.retryable is False
        assert len(fake.calls) == 1

    @pytest.mark.asyncio
    async def test_generic_bad_request_not_retried(self, client: OpenAICompatibleClient) -> None:
        exc = BadRequestError("invalid param", response=_http_response(400), body=None)
        fake = _patch_client(client, [exc])
        with pytest.raises(ModelError) as err:
            await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert err.value.code == "bad_request"
        assert len(fake.calls) == 1


async def _no_sleep(_delay: float) -> None:
    """测试中跳过退避等待。"""
    return None


# ------------------------------------------------------------------ 成本计算
class TestCostCalculation:
    @pytest.mark.asyncio
    async def test_first_tier_cost_and_tier_recorded(self, client: OpenAICompatibleClient) -> None:
        """in=20k out=1.2k → ¥0.00496，档位 tier_32k 必须落库。"""
        _patch_client(client, [_make_response(prompt_tokens=20_000, completion_tokens=1_200)])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.cost_cny == pytest.approx(0.00496)
        assert response.cost.pricing_tier == "tier_32k"

    @pytest.mark.asyncio
    async def test_tier_breach_recorded(self, client: OpenAICompatibleClient) -> None:
        """越档时 tier 必须是 tier_256k，否则无法事后归因。"""
        _patch_client(client, [_make_response(prompt_tokens=40_000, completion_tokens=2_000)])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.pricing_tier == "tier_256k"
        assert response.cost.cost_cny == pytest.approx(0.0288)

    @pytest.mark.asyncio
    async def test_cached_tokens_reduce_cost(self, client: OpenAICompatibleClient) -> None:
        """缓存命中 18k：2k*0.2 + 18k*0.04 + 1.2k*0.8。"""
        _patch_client(
            client,
            [_make_response(prompt_tokens=20_000, completion_tokens=1_200, cached_tokens=18_000)],
        )
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.cost_cny == pytest.approx(0.00208)
        assert response.cost.usage.cached_tokens == 18_000

    @pytest.mark.asyncio
    async def test_reasoning_tokens_recorded(self, client: OpenAICompatibleClient) -> None:
        """思维链 token 必须单独记账（用于定位成本异常原因）。"""
        _patch_client(
            client,
            [_make_response(prompt_tokens=1_000, completion_tokens=3_980, reasoning_tokens=2_292)],
        )
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.usage.reasoning_tokens == 2_292

    @pytest.mark.asyncio
    async def test_missing_usage_gives_none_cost_not_zero(
        self, client: OpenAICompatibleClient
    ) -> None:
        """无 usage 时成本必须为 None，不能静默记 0。"""
        _patch_client(client, [_make_response(with_usage=False)])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.cost_cny is None
        assert response.cost.pricing_tier is None

    @pytest.mark.asyncio
    async def test_missing_detail_fields_are_none(self, client: OpenAICompatibleClient) -> None:
        """供应商不返回 details 时字段为 None，不填 0。"""
        _patch_client(client, [_make_response(prompt_tokens=100, completion_tokens=10)])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.cost.usage.reasoning_tokens is None
        assert response.cost.usage.cached_tokens is None


# ------------------------------------------------------------------ 载荷构造
class TestPayloadConstruction:
    @pytest.mark.asyncio
    async def test_enable_thinking_via_extra_body(self, client: OpenAICompatibleClient) -> None:
        """enable_thinking 是非标准参数，必须走 extra_body。"""
        fake = _patch_client(client, [_make_response()])
        await client.complete(
            LLMRequest(messages=[Message(role="user", content="hi")], phase="plan")
        )
        assert fake.calls[0]["extra_body"]["enable_thinking"] is True

    @pytest.mark.asyncio
    async def test_phase_override_disables_thinking(self, client: OpenAICompatibleClient) -> None:
        """explore 阶段关思考。"""
        fake = _patch_client(client, [_make_response()])
        await client.complete(
            LLMRequest(messages=[Message(role="user", content="hi")], phase="explore")
        )
        assert fake.calls[0]["extra_body"]["enable_thinking"] is False

    @pytest.mark.asyncio
    async def test_sampling_params_follow_thinking_mode(
        self, client: OpenAICompatibleClient
    ) -> None:
        """思考模式 temperature=1.0/top_p=0.95；非思考 0.7/0.8。"""
        fake = _patch_client(client, [_make_response(), _make_response()])
        await client.complete(
            LLMRequest(messages=[Message(role="user", content="x")], phase="plan")
        )
        await client.complete(
            LLMRequest(messages=[Message(role="user", content="x")], phase="explore")
        )
        assert fake.calls[0]["temperature"] == pytest.approx(1.0)
        assert fake.calls[0]["top_p"] == pytest.approx(0.95)
        assert fake.calls[1]["temperature"] == pytest.approx(0.7)
        assert fake.calls[1]["top_p"] == pytest.approx(0.8)

    @pytest.mark.asyncio
    async def test_tools_passed_with_parallel_calls(self, client: OpenAICompatibleClient) -> None:
        fake = _patch_client(client, [_make_response()])
        tool = ToolSchema(name="read_file", description="读取文件", parameters={"type": "object"})
        await client.complete(
            LLMRequest(messages=[Message(role="user", content="hi")], tools=[tool])
        )
        assert fake.calls[0]["tools"][0]["function"]["name"] == "read_file"
        assert fake.calls[0]["parallel_tool_calls"] is True
        assert fake.calls[0]["tool_choice"] == "auto"

    @pytest.mark.asyncio
    async def test_model_override(self, client: OpenAICompatibleClient) -> None:
        """显式指定模型（D20 阶段级路由的基础）。"""
        fake = _patch_client(client, [_make_response()])
        await client.complete(
            LLMRequest(
                messages=[Message(role="user", content="hi")],
                model_override="qwen4-max",
            )
        )
        assert fake.calls[0]["model"] == "qwen4-max"

    @pytest.mark.asyncio
    async def test_messages_order_preserved(self, client: OpenAICompatibleClient) -> None:
        """固定前缀约束：不得重排消息。"""
        fake = _patch_client(client, [_make_response()])
        msgs = [
            Message(role="system", content="SYSTEM"),
            Message(role="user", content="U1"),
            Message(role="assistant", content="A1"),
            Message(role="user", content="U2"),
        ]
        await client.complete(LLMRequest(messages=msgs))
        sent = fake.calls[0]["messages"]
        assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
        assert sent[0]["content"] == "SYSTEM"


# ------------------------------------------------------------------ 工具调用解析
class TestToolCallParsing:
    @pytest.mark.asyncio
    async def test_valid_tool_call(self, client: OpenAICompatibleClient) -> None:
        tc = _make_tool_call("call_1", "read_file", json.dumps({"path": "a.py", "start": 1}))
        _patch_client(client, [_make_response(tool_calls=[tc])])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.has_tool_calls
        assert response.tool_calls[0].name == "read_file"
        assert response.tool_calls[0].arguments == {"path": "a.py", "start": 1}

    @pytest.mark.asyncio
    async def test_invalid_json_does_not_crash(self, client: OpenAICompatibleClient) -> None:
        """解析失败必须回传结构化错误让模型自修，不能崩溃。"""
        tc = _make_tool_call("call_1", "read_file", "{not valid json")
        _patch_client(client, [_make_response(tool_calls=[tc])])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.has_tool_calls
        assert "__json_decode_error__" in response.tool_calls[0].arguments
        assert "__raw__" in response.tool_calls[0].arguments

    @pytest.mark.asyncio
    async def test_non_object_json_flagged(self, client: OpenAICompatibleClient) -> None:
        """模型返回数组而非对象时必须标记。"""
        tc = _make_tool_call("call_1", "read_file", '["a", "b"]')
        _patch_client(client, [_make_response(tool_calls=[tc])])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert "__invalid_json_type__" in response.tool_calls[0].arguments

    @pytest.mark.asyncio
    async def test_parallel_tool_calls(self, client: OpenAICompatibleClient) -> None:
        """并行工具调用：一次返回多个。"""
        tcs = [
            _make_tool_call("c1", "read_file", '{"path":"a.py"}'),
            _make_tool_call("c2", "search_code", '{"query":"foo"}'),
        ]
        _patch_client(client, [_make_response(tool_calls=tcs)])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert len(response.tool_calls) == 2

    @pytest.mark.asyncio
    async def test_empty_arguments(self, client: OpenAICompatibleClient) -> None:
        tc = _make_tool_call("c1", "git_status", "")
        _patch_client(client, [_make_response(tool_calls=[tc])])
        response = await client.complete(LLMRequest(messages=[Message(role="user", content="hi")]))
        assert response.tool_calls[0].arguments == {}


# ------------------------------------------------------------------ 消息序列化
class TestMessageSerialization:
    def test_tool_message_requires_call_id(self) -> None:
        msg = Message(role="tool", content="result", tool_call_id="c1", name="read_file")
        data = msg.to_api_dict()
        assert data["tool_call_id"] == "c1"
        assert data["name"] == "read_file"

    def test_assistant_tool_calls_arguments_are_json_string(self) -> None:
        """API 要求 arguments 是 JSON 字符串，不是对象。"""
        from repopilot.llm.base import ToolCall

        msg = Message(
            role="assistant",
            tool_calls=[ToolCall(id="c1", name="f", arguments={"a": 1})],
        )
        data = msg.to_api_dict()
        assert isinstance(data["tool_calls"][0]["function"]["arguments"], str)
        assert json.loads(data["tool_calls"][0]["function"]["arguments"]) == {"a": 1}

    def test_assistant_with_tool_calls_has_content_field(self) -> None:
        """有 tool_calls 时 content 字段不能省略（API 要求）。"""
        from repopilot.llm.base import ToolCall

        msg = Message(role="assistant", tool_calls=[ToolCall(id="c1", name="f")])
        data = msg.to_api_dict()
        assert "content" in data

    def test_reasoning_content_preserved_separately(self) -> None:
        """思维链不能拼进 content，否则模型会把自己的推理当成回答。"""
        msg = Message(role="assistant", content="answer", reasoning_content="thinking")
        data = msg.to_api_dict()
        assert data["content"] == "answer"
        assert data["reasoning_content"] == "thinking"

    def test_chinese_not_escaped(self) -> None:
        """中文不转义：避免 token 浪费。"""
        from repopilot.llm.base import ToolCall

        msg = Message(
            role="assistant",
            tool_calls=[ToolCall(id="c1", name="f", arguments={"问题": "登录失败"})],
        )
        raw = msg.to_api_dict()["tool_calls"][0]["function"]["arguments"]
        assert "登录失败" in raw
        assert "\\u" not in raw
