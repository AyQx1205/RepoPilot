"""真实端点冒烟测试。

**需要真实 ``DASHSCOPE_API_KEY``**，默认跳过。运行方式::

    DASHSCOPE_API_KEY=sk-xxx uv run pytest -m integration tests/llm/test_smoke.py -v

验证三件必须实测的事（文档中标注为 ``[待核实]``）：

1. ``reasoning_tokens`` / ``cached_tokens`` 是否出现在 ``usage`` 中，字段名是什么。
2. **阶梯档位判定口径**：多轮历史与工具结果是否计入输入 token（决定 D19 裁剪逻辑）。
3. 思考模式开关是否生效（``extra_body`` 是否被百炼接受）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from repopilot.config import load_models_config
from repopilot.llm.base import LLMRequest, Message, ToolSchema
from repopilot.llm.openai_compatible import OpenAICompatibleClient, estimate_request_input_tokens

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("DASHSCOPE_API_KEY") == "test-key-not-real",
        reason="需要真实 DASHSCOPE_API_KEY",
    ),
]


@pytest.fixture
def real_client(models_config_path: Path) -> OpenAICompatibleClient:
    cfg = load_models_config(models_config_path)
    client = OpenAICompatibleClient(cfg, api_key=os.environ["DASHSCOPE_API_KEY"])
    return client


class TestRealEndpoint:
    @pytest.mark.asyncio
    async def test_basic_call_and_usage_fields(self, real_client: OpenAICompatibleClient) -> None:
        """验证 usage 中是否含 reasoning_tokens / cached_tokens。"""
        try:
            response = await real_client.complete(
                LLMRequest(
                    messages=[Message(role="user", content="只回答 OK 两个字母，不要解释。")],
                    phase="explore",  # 关思考
                    max_output_tokens=32,
                )
            )
        finally:
            await real_client.aclose()

        print("\n=== usage 字段实测 ===")
        print(f"  prompt_tokens     = {response.cost.usage.prompt_tokens}")
        print(f"  completion_tokens = {response.cost.usage.completion_tokens}")
        print(f"  reasoning_tokens  = {response.cost.usage.reasoning_tokens}")
        print(f"  cached_tokens     = {response.cost.usage.cached_tokens}")
        print(f"  cost_cny          = {response.cost.cost_cny}")
        print(f"  pricing_tier      = {response.cost.pricing_tier}")
        print(f"  content           = {response.content!r}")

        assert response.content
        assert response.cost.usage.prompt_tokens > 0
        assert response.cost.cost_cny is not None
        assert response.cost.pricing_tier is not None

    @pytest.mark.asyncio
    async def test_thinking_mode_toggle(self, real_client: OpenAICompatibleClient) -> None:
        """验证 extra_body.enable_thinking 是否被接受，以及是否产生 reasoning_content。"""
        try:
            thinking_on = await real_client.complete(
                LLMRequest(
                    messages=[Message(role="user", content="1+1 等于几？只回答数字。")],
                    phase="plan",  # 开思考
                    max_output_tokens=256,
                )
            )
            thinking_off = await real_client.complete(
                LLMRequest(
                    messages=[Message(role="user", content="1+1 等于几？只回答数字。")],
                    phase="explore",  # 关思考
                    max_output_tokens=64,
                )
            )
        finally:
            await real_client.aclose()

        print("\n=== 思考模式实测 ===")
        print(
            f"  开思考: reasoning_content={thinking_on.reasoning_content is not None} "
            f"completion={thinking_on.cost.usage.completion_tokens} "
            f"reasoning={thinking_on.cost.usage.reasoning_tokens}"
        )
        print(
            f"  关思考: reasoning_content={thinking_off.reasoning_content is not None} "
            f"completion={thinking_off.cost.usage.completion_tokens}"
        )

        assert thinking_on.cost.enable_thinking is True
        assert thinking_off.cost.enable_thinking is False

    @pytest.mark.asyncio
    async def test_tool_calling(self, real_client: OpenAICompatibleClient) -> None:
        """验证 function calling 与参数解析。"""
        tool = ToolSchema(
            name="read_file",
            description="读取仓库中某个文件的内容。当需要查看代码实现时使用。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对仓库根的文件路径"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        )
        try:
            response = await real_client.complete(
                LLMRequest(
                    messages=[
                        Message(
                            role="user",
                            content="请读取 src/app.py 文件的内容。必须调用 read_file 工具。",
                        )
                    ],
                    tools=[tool],
                    tool_choice="required",
                    phase="explore",
                    max_output_tokens=256,
                )
            )
        finally:
            await real_client.aclose()

        print("\n=== 工具调用实测 ===")
        print(f"  finish_reason = {response.finish_reason}")
        print(f"  tool_calls    = {[(tc.name, tc.arguments) for tc in response.tool_calls]}")

        assert response.has_tool_calls
        assert response.tool_calls[0].name == "read_file"
        assert "path" in response.tool_calls[0].arguments

    @pytest.mark.asyncio
    async def test_tier_boundary_probe(self, real_client: OpenAICompatibleClient) -> None:
        """探测输入 token 的估算口径：守卫估算与真实 prompt_tokens 的关系。

        这是 D19 的关键：必须确认「输入 token」是否包含多轮历史与工具结果，
        以及**估算是否偏低**——偏低会漏放 >32k 的请求，付 3 倍价。

        **为什么探不到 32k 边界**：客户端在发请求前有 D19 前置检查
        （``input_soft_limit_tokens=30000``），估算超过即拒绝发送。真实调用
        永远落在 tier_32k 内，32k 越档行为只能由定价单测覆盖。

        **为什么不用 "4 字符 ≈ 1 token" 推长度**：实测 108,000 个重复 ``x``
        只有 13,522 token（约 8:1），重复串会被 BPE 高度合并。"4 字符/token"
        只对普通代码文本近似成立，对重复串偏差可达 2 倍。
        """
        # 108,000 字符 ≈ 13.5k token（实测）；比这更大的填充会先被 D19 拦下
        filler = "x" * 108_000
        request = LLMRequest(
            messages=[Message(role="user", content=f"以下是填充文本：\n{filler}\n\n只回答 OK。")],
            phase="explore",
            max_output_tokens=16,
        )
        estimated = estimate_request_input_tokens(request)
        try:
            response = await real_client.complete(request)
        finally:
            await real_client.aclose()

        usage = response.cost.usage
        print("\n=== 输入 token 口径实测 ===")
        print(f"  填充 {len(filler):,} 字符 → 估算 {estimated:,} / 实际 {usage.prompt_tokens:,}")
        print(f"  字符/token = {len(filler) / max(usage.prompt_tokens, 1):.2f}")
        print(f"  命中档位 = {response.cost.pricing_tier}")
        print(f"  成本 = ¥{response.cost.cost_cny}")

        # 前提校验：确认这次真的发了大载荷（否则下面的性质断言无意义）
        assert usage.prompt_tokens > 10_000
        # 安全性质：估算不得低于真实值。估低了会让 >32k 的请求通过前置检查，
        # 从而在供应商侧越档计费（Qwen 越档单价涨 3.1 倍）。
        assert estimated >= usage.prompt_tokens
        # 档位必须与实际 prompt_tokens 一致
        expected_tier = "tier_32k" if usage.prompt_tokens <= 32_000 else "tier_256k"
        assert response.cost.pricing_tier == expected_tier
