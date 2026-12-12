"""Agent 循环测试。

步骤 1.5 的验收要求——每项一个测试：
- max_steps 耗尽退出
- 预算耗尽停止
- 墙钟超时
- 重复动作检测
- 未知工具名处理
- 参数校验失败自我修正

额外覆盖：
- 阶段即权限边界（explore 拿不到 apply_patch）
- 事件完整性（append-only 权威数据源）
- D17 固定前缀（system 逐轮字节不变）
- D19 32k 越档告警
- C5 有界自主（源码级禁止 ``while True``）
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

import pytest
from git import Repo

from repopilot.domain.types import CostRecord, EventType, Phase, StopReason, TokenUsage
from repopilot.exceptions import ModelError
from repopilot.llm.base import LLMRequest, LLMResponse, ToolCall
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import InMemoryEventRecorder
from repopilot.runtime.loop import AgentLoop, AgentLoopConfig
from repopilot.tools.base import ToolContext
from repopilot.tools.registry import ToolRegistry, build_default_registry
from repopilot.workspace.local import LocalWorkspace

SYSTEM_PROMPT = "你是 RepoPilot 的代码定位 Agent。只读，不要修改任何文件。"


# ------------------------------------------------------------------ 测试替身
class FakeLLM:
    """假模型客户端：按脚本依次返回响应。

    **为什么可以在这里用假实现**：被测对象是「循环控制逻辑」，
    不是「模型能否正确修复代码」。模型能力由步骤 1.9 的端到端评测覆盖。
    """

    def __init__(self, responses: list[Any], *, delay_s: float = 0.0) -> None:
        self._responses = list(responses)
        self._delay_s = delay_s
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        if not self._responses:
            raise AssertionError("FakeLLM 响应已耗尽，但循环仍在继续——请检查脚本")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, LLMResponse)
        return item

    async def aclose(self) -> None:
        return None


def make_response(
    *,
    content: str = "",
    tool_calls: list[ToolCall] | None = None,
    prompt_tokens: int = 1_000,
    completion_tokens: int = 100,
    cost_cny: float | None = 0.001,
    pricing_tier: str | None = "tier_32k",
) -> LLMResponse:
    calls = tool_calls or []
    usage = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    return LLMResponse(
        content=content,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        cost=CostRecord(
            model="qwen3.7-flash",
            usage=usage,
            cost_cny=cost_cny,
            pricing_tier=pricing_tier,
            latency_ms=50,
        ),
        model="qwen3.7-flash",
    )


def tc(name: str, arguments: dict[str, Any], *, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def list_files_call(index: int, *, call_id: str = "call-1") -> ToolCall:
    """参数各不相同的 list_files 调用（避免触发重复动作检测）。"""
    return tc("list_files", {"directory": ".", "max_results": 100 + index}, call_id=call_id)


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def ws(tmp_path: Path) -> LocalWorkspace:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(
        "def login(user, password):\n"
        "    if password == 'correct':\n"
        "        return {'ok': True}\n"
        "    return None\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# demo\n", encoding="utf-8")

    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return LocalWorkspace.open_existing(root)


@pytest.fixture
def registry() -> ToolRegistry:
    return build_default_registry()


@pytest.fixture
def recorder() -> InMemoryEventRecorder:
    return InMemoryEventRecorder()


@pytest.fixture
def ctx(ws: LocalWorkspace) -> ToolContext:
    return ToolContext(task_id="task-test", trace_id="trace-test", workspace=ws)


def make_loop(
    llm: FakeLLM,
    registry: ToolRegistry,
    recorder: InMemoryEventRecorder,
    budget: Budget,
    **config_kwargs: Any,
) -> AgentLoop:
    return AgentLoop(llm, registry, recorder, budget, AgentLoopConfig(**config_kwargs))


def tool_messages(result: Any) -> list[Any]:
    return [m for m in result.messages if m.role == "tool"]


# ------------------------------------------------------------------ 正常完成
class TestCompletion:
    async def test_completes_when_model_returns_no_tool_calls(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="根因：login 未处理空密码")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert result.steps_taken == 1
        assert "login" in result.final_content
        # 正常完成不应带「未完成说明」
        assert result.incomplete_note == ""
        assert len(llm.requests) == 1

    async def test_initial_messages_preserved_in_order(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        from repopilot.llm.base import Message

        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[
                Message(role="user", content="问题描述"),
                Message(role="assistant", content="上一阶段结论"),
            ],
            ctx=ctx,
        )

        assert result.messages[0].role == "system"
        assert result.messages[1].content == "问题描述"
        assert result.messages[2].content == "上一阶段结论"

    async def test_tool_result_is_fed_back_to_model(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(content="看到了 src/app.py"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].tool_name == "list_files"
        assert result.tool_calls[0].ok is True

        # 第二次请求必须能看到 tool 结果
        second_request_messages = llm.requests[1].messages
        assert any(m.role == "tool" for m in second_request_messages)

    async def test_tool_message_carries_call_id_and_name(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1, call_id="call-xyz")]),
                make_response(content="done"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        msgs = tool_messages(result)
        assert len(msgs) == 1
        assert msgs[0].tool_call_id == "call-xyz"
        assert msgs[0].name == "list_files"
        # 给模型的内容必须是合法 JSON
        parsed = json.loads(msgs[0].content)
        assert parsed["ok"] is True
        assert "files" in parsed["data"]


# ------------------------------------------------------------------ 上限退出
class TestLimits:
    async def test_max_steps_exhausted(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """max_steps 耗尽退出：每步都调工具且参数各不相同（不触发重复检测）。"""
        llm = FakeLLM([make_response(tool_calls=[list_files_call(i)]) for i in range(1, 4)])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=3)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.MAX_STEPS
        assert result.steps_taken == 3
        assert len(llm.requests) == 3
        # 达到上限时必须返回已有结果 + 未完成说明
        assert result.incomplete_note != ""
        assert len(result.tool_calls) == 3

    async def test_budget_exceeded_stops_before_next_call(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """预算耗尽停止：**一次多余的模型调用都不许发**。"""
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)], cost_cny=0.001),
                make_response(tool_calls=[list_files_call(2)], cost_cny=0.001),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=0.0005), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.BUDGET_EXCEEDED
        assert result.steps_taken == 1
        assert len(llm.requests) == 1, "预算耗尽后不应再发模型请求"
        assert "预算" in result.incomplete_note

    async def test_wall_clock_timeout(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """墙钟超时：第 1 步已发出请求，第 2 步开始前被拦下。"""
        llm = FakeLLM(
            [make_response(tool_calls=[list_files_call(i)]) for i in range(1, 6)],
            delay_s=0.1,
        )
        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=5.0),
            max_steps=10,
            max_wall_clock_s=0.05,
        )

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.WALL_CLOCK_TIMEOUT
        assert result.steps_taken == 1
        assert len(llm.requests) == 1
        assert "超时" in result.incomplete_note

    async def test_bounded_loop_has_no_while_true(self) -> None:
        """C5 有界自主的源码级保证：不允许出现 ``while True``。

        用 AST 检查而不是字符串匹配——注释里提到「禁止 while True」
        不应被误判为违规。
        """
        import ast

        source = inspect.getsource(AgentLoop.run)
        tree = ast.parse(inspect.cleandoc(source))

        unbounded = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.While)
            and isinstance(node.test, ast.Constant)
            and node.test.value is True
        ]
        assert unbounded == [], "Agent 循环中出现了无上限的 while True"

        for_loops = [node for node in ast.walk(tree) if isinstance(node, ast.For)]
        assert for_loops, "Agent 循环必须用有界 for 循环"
        assert any(
            isinstance(node.iter, ast.Call)
            and isinstance(node.iter.func, ast.Name)
            and node.iter.func.id == "range"
            for node in for_loops
        ), "Agent 循环必须用 range 限定步数"


# ------------------------------------------------------------------ 守卫
class TestGuards:
    async def test_repeated_action_intervenes_then_hard_stops(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """重复动作：第 2 次只干预并继续，第 3 次才终止。

        **为什么必须断言"继续"**：旧实现在第 2 次就终止阶段，写进 messages 的
        干预提示随阶段结束被丢弃（提示是死代码），模型从未看到过它。
        这里用 `len(llm.requests)` 证明第 3 个请求确实发出去了。
        """
        same = {"directory": ".", "pattern": "*.py"}
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("list_files", same, call_id="c1")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c2")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c3")]),
                make_response(content="永远不会走到这里"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.REPEATED_ACTION
        assert result.steps_taken == 3, "第 2 次重复应继续，第 3 次才硬停"
        assert len(llm.requests) == 3, "硬停后不应再发模型请求"
        # 干预提示必须在第 3 个请求之前真正进入消息历史
        assert any("换一个做法" in m.content for m in result.messages if m.role == "user")

    async def test_repeated_action_emits_repeat_event(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """重复动作必须落事件，否则事后无法解释"为什么被叫停"。"""
        same = {"directory": ".", "pattern": "*.py"}
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("list_files", same, call_id="c1")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c2")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c3")]),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        repeats = recorder.events_by_type(EventType.TOOL_REPEAT)
        assert [e.payload["count"] for e in repeats] == [2, 3]
        assert [e.payload["hard_stop"] for e in repeats] == [False, True]

    async def test_repeated_action_hint_names_tool(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        same = {"directory": ".", "pattern": "*.py"}
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("list_files", same, call_id="c1")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c2")]),
                make_response(tool_calls=[tc("list_files", same, call_id="c3")]),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert "list_files" in result.stop_explanation

    async def test_read_patch_read_is_not_repeat(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """读 → 改 → 再读同一文件：不是卡死，不能被终止。

        这是真实评测里实际发生的误杀：fix 阶段在第 3 步（"改完再读一眼确认"）
        就被 ``repeated_action`` 终止，模型只拿到 3 步就被强制收尾。
        修法是让指纹包含工作区版本号——写操作成功后版本 +1，旧动作不再相同。
        """
        read_args = {"path": "src/app.py"}
        patch_args = {
            "path": "src/app.py",
            "old_content": "    return None",
            "new_content": "    return {'ok': False}",
        }
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("read_file", read_args, call_id="c1")]),
                make_response(tool_calls=[tc("apply_patch", patch_args, call_id="c2")]),
                make_response(tool_calls=[tc("read_file", read_args, call_id="c3")]),
                make_response(content="修改完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.FIX,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert result.steps_taken == 4, "改完复查不应被当成重复动作"
        assert recorder.events_by_type(EventType.TOOL_REPEAT) == []

    async def test_same_read_without_write_is_still_repeat(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """工作区没变时反复读同一文件，仍必须检出（版本机制不能拆掉护栏）。"""
        read_args = {"path": "src/app.py"}
        same_patch = {
            "path": "src/app.py",
            "old_content": "    return None",
            "new_content": "    return {'ok': False}",
        }
        llm = FakeLLM(
            [
                # 先有一次真实写操作，把 state_version 抬到 1
                make_response(tool_calls=[tc("apply_patch", same_patch, call_id="c0")]),
                make_response(tool_calls=[tc("read_file", read_args, call_id="c1")]),
                make_response(tool_calls=[tc("read_file", read_args, call_id="c2")]),
                make_response(tool_calls=[tc("read_file", read_args, call_id="c3")]),
                make_response(content="不会走到这里"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.FIX,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.REPEATED_ACTION

    async def test_different_arguments_do_not_trigger_repeat(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1, call_id="c1")]),
                make_response(tool_calls=[list_files_call(2, call_id="c2")]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED


# ------------------------------------------------------------------ 错误回灌
class TestErrorFeedback:
    async def test_unknown_tool_name_returns_structured_error(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """未知工具名：结构化错误回传，循环**不崩溃**、模型可自我修正。"""
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("grep_code", {"query": "login"})]),
                make_response(content="改用 search_code 后完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert result.tool_calls[0].ok is False
        assert result.tool_calls[0].error_code == "unknown_tool"

        payload = json.loads(tool_messages(result)[0].content)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "unknown_tool"
        assert payload["error"]["retryable"] is True
        # hint 必须列出可用工具，否则模型只能瞎猜
        assert "search_code" in payload["error"]["hint"]

    async def test_invalid_arguments_returns_structured_error(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """参数校验失败：回传字段级修正建议，模型可自我修正。"""
        llm = FakeLLM(
            [
                # 缺 path，且 start_line 违反 ge=1
                make_response(tool_calls=[tc("read_file", {"start_line": 0})]),
                make_response(content="补上 path 后完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert result.tool_calls[0].ok is False
        assert result.tool_calls[0].error_code == "invalid_arguments"

        payload = json.loads(tool_messages(result)[0].content)
        assert payload["error"]["retryable"] is True
        assert "path" in payload["error"]["hint"]

    async def test_tool_not_allowed_in_phase(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """阶段即权限边界：explore 阶段调 apply_patch 被结构性拒绝。"""
        llm = FakeLLM(
            [
                make_response(
                    tool_calls=[
                        tc(
                            "apply_patch",
                            {
                                "path": "src/app.py",
                                "old_content": "return None",
                                "new_content": "return {}",
                            },
                        )
                    ]
                ),
                make_response(content="明白了，explore 阶段不能改代码"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        assert result.tool_calls[0].error_code == "tool_not_allowed_in_phase"

        payload = json.loads(tool_messages(result)[0].content)
        assert payload["error"]["retryable"] is False
        assert "fix" in payload["error"]["hint"]
        # 文件不能被改动
        assert (ctx.workspace.root / "src" / "app.py").read_text(encoding="utf-8").count(
            "return None"
        ) == 1

    async def test_model_error_stops_loop(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """模型错误（重试已在 LLMClient 内部用尽）：记录事件并停止。"""
        llm = FakeLLM([ModelError("限流重试耗尽", code="rate_limited", retryable=True)])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.ERROR
        assert "限流" in result.stop_explanation
        assert result.incomplete_note != ""
        assert recorder.events_by_type(EventType.ERROR)

    async def test_finish_on_no_tool_calls_false_prompts_model(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """fix 阶段要求模型明确声明完成：没调工具时提示一次，而不是直接结束。"""
        llm = FakeLLM(
            [
                make_response(content="我先想想"),
                make_response(content="我还是没调工具"),
            ]
        )
        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=5.0),
            max_steps=2,
            finish_on_no_tool_calls=False,
        )

        result = await loop.run(
            phase=Phase.FIX,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.MAX_STEPS
        prompts = [m.content for m in result.messages if m.role == "user"]
        assert any("还没有调用任何工具" in p for p in prompts)


# ------------------------------------------------------------------ 阶段权限
class TestPhaseScoping:
    async def test_explore_phase_tools_exclude_write_tools(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        names = {t.name for t in llm.requests[0].tools}
        assert "apply_patch" not in names
        assert "run_tests" not in names
        assert {"list_files", "read_file", "search_code", "inspect_symbol"} <= names

    async def test_verify_phase_tools_include_run_tests_only_for_reading(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.VERIFY,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        names = {t.name for t in llm.requests[0].tools}
        assert "run_tests" in names
        assert "apply_patch" not in names

    async def test_fix_phase_has_apply_patch(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.FIX,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        names = {t.name for t in llm.requests[0].tools}
        assert "apply_patch" in names
        assert "run_tests" not in names, "fix 阶段不应能跑测试（由 verify 负责）"


# ------------------------------------------------------------------ 固定前缀与预算
class TestPrefixAndBudget:
    async def test_system_prompt_is_first_and_byte_identical(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """D17 固定前缀：system 消息逐轮字节不变，否则缓存命中率归零。"""
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(tool_calls=[list_files_call(2)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert len(llm.requests) == 3
        for request in llm.requests:
            assert request.messages[0].role == "system"
            assert request.messages[0].content == SYSTEM_PROMPT

    async def test_tool_schemas_are_stable_across_steps(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """工具 schema 顺序与内容逐轮不变（按名称排序）。"""
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        first = [t.name for t in llm.requests[0].tools]
        second = [t.name for t in llm.requests[1].tools]
        assert first == second == sorted(first)

    async def test_budget_charged_per_call(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        budget = Budget(limit_cny=5.0)
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)], cost_cny=0.01),
                make_response(content="完成", cost_cny=0.02),
            ]
        )
        loop = make_loop(llm, registry, recorder, budget, max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert budget.llm_calls == 2
        assert budget.spent_cny == pytest.approx(0.03)
        assert result.budget_snapshot["llm_calls"] == 2
        assert result.budget_snapshot["spent_cny"] == pytest.approx(0.03)

    async def test_cost_none_marks_metric_unavailable(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """成本不可算时不静默记 0。"""
        budget = Budget(limit_cny=5.0)
        llm = FakeLLM([make_response(content="完成", cost_cny=None)])
        loop = make_loop(llm, registry, recorder, budget, max_steps=10)

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.budget_snapshot["cost_metric_available"] is False
        assert result.budget_snapshot["spent_cny"] == 0.0

    async def test_tier_breach_event_emitted(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """D19：越过 32k 档必须发告警事件。"""
        budget = Budget(limit_cny=5.0, tier_warn_tokens=32_000)
        llm = FakeLLM([make_response(content="完成", prompt_tokens=40_000)])
        loop = make_loop(llm, registry, recorder, budget, max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        breaches = recorder.events_by_type(EventType.TIER_BREACH)
        assert len(breaches) == 1
        assert breaches[0].payload["prompt_tokens"] == 40_000
        assert breaches[0].payload["warn_line"] == 32_000
        assert budget.tier_breaches == 1

    async def test_no_tier_breach_event_below_warn_line(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        budget = Budget(limit_cny=5.0, tier_warn_tokens=32_000)
        llm = FakeLLM([make_response(content="完成", prompt_tokens=30_000)])
        loop = make_loop(llm, registry, recorder, budget, max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert recorder.events_by_type(EventType.TIER_BREACH) == []


# ------------------------------------------------------------------ 事件完整性
class TestEvents:
    async def test_full_cycle_events_recorded(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        types = [e.event_type for e in recorder.events()]
        for expected in (
            EventType.PHASE_STARTED,
            EventType.LLM_REQUEST,
            EventType.LLM_RESPONSE,
            EventType.TOOL_CALL,
            EventType.TOOL_RESULT,
            EventType.PHASE_FINISHED,
            EventType.STOP,
        ):
            assert expected in types, f"缺少事件 {expected}"

    async def test_event_seq_is_monotonic(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        seqs = [e.seq for e in recorder.events()]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs), "seq 必须唯一"

    async def test_phase_started_records_allowed_tools(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        started = recorder.events_by_type(EventType.PHASE_STARTED)[0]
        assert started.phase == Phase.EXPLORE
        assert "apply_patch" not in started.payload["allowed_tools"]
        assert started.payload["prompt_version"] == "v1.0.0"

    async def test_stop_event_carries_reason(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(tool_calls=[list_files_call(i)]) for i in range(1, 4)])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=2)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        stop_events = recorder.events_by_type(EventType.STOP)
        assert len(stop_events) == 1
        assert stop_events[0].payload["stop_reason"] == str(StopReason.MAX_STEPS)

    async def test_failed_tool_records_error_event(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[tc("nonexistent", {})]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        errors = recorder.events_by_type(EventType.ERROR)
        assert any(e.payload.get("error_code") == "unknown_tool" for e in errors)

    async def test_llm_response_event_carries_cost_and_tier(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """事件是权威数据源：成本与档位必须落事件，否则事后无法归因。"""
        llm = FakeLLM([make_response(content="完成", cost_cny=0.012, pricing_tier="tier_32k")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10)

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        response_event = recorder.events_by_type(EventType.LLM_RESPONSE)[0]
        assert response_event.payload["cost_cny"] == pytest.approx(0.012)
        assert response_event.payload["pricing_tier"] == "tier_32k"
        assert response_event.payload["prompt_tokens"] == 1_000

    async def test_prompt_version_recorded_in_every_request(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """prompt 版本必埋：否则无法归因「换 prompt 后变好/变差」。"""
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=5.0),
            prompt_version="v1.2.3",
        )

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert llm.requests[0].prompt_version == "v1.2.3"
        assert llm.requests[0].phase == str(Phase.EXPLORE)
        started = recorder.events_by_type(EventType.PHASE_STARTED)[0]
        assert started.payload["prompt_version"] == "v1.2.3"


# ------------------------------------------------------------------ 上下文裁剪
class TestContextTrimmer:
    """D19 死守 32k 档：循环必须在每轮发请求前给裁剪器机会。"""

    async def test_trimmer_not_called_when_unset(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert recorder.events_by_type(EventType.CONTEXT_TRIMMED) == []

    async def test_trimmer_called_before_every_request(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        seen_steps: list[int] = []

        def trimmer(messages: list[Any], step: int) -> tuple[list[Any], bool]:
            seen_steps.append(step)
            return messages, False

        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(
            llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10, context_trimmer=trimmer
        )

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert seen_steps == [1, 2]

    async def test_trimming_records_event_and_keeps_prefix(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        def trimmer(messages: list[Any], step: int) -> tuple[list[Any], bool]:
            # 只保留 system + 最后一条；消息太少时不裁剪
            if len(messages) <= 2:
                return messages, False
            return [messages[0], messages[-1]], True

        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(1)]),
                make_response(tool_calls=[list_files_call(2)]),
                make_response(content="完成"),
            ]
        )
        loop = make_loop(
            llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10, context_trimmer=trimmer
        )

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.COMPLETED
        trimmed_events = recorder.events_by_type(EventType.CONTEXT_TRIMMED)
        assert len(trimmed_events) >= 1
        first = trimmed_events[0].payload
        assert first["delta"] == first["after"] - first["before"]
        assert first["delta"] < 0, "发生了真实裁剪"
        # 裁剪后 system 仍在最前
        for request in llm.requests:
            assert request.messages[0].role == "system"
            assert request.messages[0].content == SYSTEM_PROMPT

    async def test_trimmer_breaking_prefix_stops_loop(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """裁剪器破坏固定前缀 → 必须拦下，而不是让缓存命中率归零。"""

        def bad_trimmer(messages: list[Any], step: int) -> tuple[list[Any], bool]:
            return messages[1:], True  # 丢掉了 system

        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=5.0),
            max_steps=10,
            context_trimmer=bad_trimmer,
        )

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.ERROR
        assert "固定前缀" in result.stop_explanation
        assert len(llm.requests) == 0, "前缀被破坏时不应发出请求"
        errors = recorder.events_by_type(EventType.ERROR)
        assert any(e.payload.get("error_code") == "context_prefix_broken" for e in errors)

    async def test_trimmer_exception_does_not_crash_loop(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """裁剪器是注入代码，抛异常不能掀翻整个任务。"""

        def exploding_trimmer(messages: list[Any], step: int) -> tuple[list[Any], bool]:
            raise RuntimeError("裁剪器内部错误")

        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=5.0),
            max_steps=10,
            context_trimmer=exploding_trimmer,
        )

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert result.stop_reason == StopReason.ERROR
        assert "裁剪器" in result.stop_explanation
        errors = recorder.events_by_type(EventType.ERROR)
        assert any(e.payload.get("error_code") == "context_trimmer_failed" for e in errors)

    async def test_trimmer_returning_no_change_skips_event(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        def trimmer(messages: list[Any], step: int) -> tuple[list[Any], bool]:
            return messages, False

        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(
            llm, registry, recorder, Budget(limit_cny=5.0), max_steps=10, context_trimmer=trimmer
        )

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert recorder.events_by_type(EventType.CONTEXT_TRIMMED) == []


# ------------------------------------------------------------------ 模型路由
class TestModelRouting:
    async def test_model_override_passed_to_client(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        """D20 阶段级模型路由：plan/fix 可显式指定更强的模型。"""
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.PLAN,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
            model_override="qwen4-max",
        )

        assert llm.requests[0].model_override == "qwen4-max"

    async def test_model_override_defaults_to_none(
        self,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        ctx: ToolContext,
    ) -> None:
        llm = FakeLLM([make_response(content="ok")])
        loop = make_loop(llm, registry, recorder, Budget(limit_cny=5.0))

        await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ctx,
        )

        assert llm.requests[0].model_override is None


# ------------------------------------------------------------------ 协作式取消
class TestCooperativeCancellation:
    @pytest.mark.asyncio
    async def test_cancel_before_first_step_makes_no_llm_call(
        self, ws: LocalWorkspace, registry: ToolRegistry, recorder: InMemoryEventRecorder
    ) -> None:
        """取消必须在调模型前生效——用户点取消后不该继续烧钱。"""
        llm = FakeLLM([make_response(content="should not be called")])
        budget = Budget(limit_cny=10.0)
        loop = make_loop(
            llm,
            registry,
            recorder,
            budget,
            max_steps=5,
            cancel_check=lambda: asyncio.sleep(0, result=True),
        )
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ToolContext(task_id="t1", workspace=ws),
        )
        assert result.stop_reason == StopReason.CANCELLED
        assert result.steps_taken == 0
        assert len(llm.requests) == 0

    @pytest.mark.asyncio
    async def test_cancel_after_two_steps_stops_loop(
        self, ws: LocalWorkspace, registry: ToolRegistry, recorder: InMemoryEventRecorder
    ) -> None:
        llm = FakeLLM(
            [
                make_response(tool_calls=[list_files_call(0)]),
                make_response(tool_calls=[list_files_call(1)]),
                make_response(tool_calls=[list_files_call(2)]),
            ]
        )
        budget = Budget(limit_cny=10.0)
        state = {"count": 0}

        async def check() -> bool:
            state["count"] += 1
            return state["count"] >= 3

        loop = make_loop(
            llm,
            registry,
            recorder,
            budget,
            max_steps=10,
            cancel_check=check,
        )
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ToolContext(task_id="t1", workspace=ws),
        )
        assert result.stop_reason == StopReason.CANCELLED
        assert result.steps_taken == 2
        assert len(llm.requests) == 2  # 第三次检查时取消，没有第三次请求

    @pytest.mark.asyncio
    async def test_cancel_check_exception_does_not_crash_loop(
        self, ws: LocalWorkspace, registry: ToolRegistry, recorder: InMemoryEventRecorder
    ) -> None:
        """取消回调异常不掀翻循环——Redis 抖动不该让任务失败。"""
        llm = FakeLLM([make_response(content="done")])
        budget = Budget(limit_cny=10.0)

        async def broken() -> bool:
            raise ConnectionError("redis down")

        loop = make_loop(
            llm,
            registry,
            recorder,
            budget,
            max_steps=5,
            cancel_check=broken,
        )
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ToolContext(task_id="t1", workspace=ws),
        )
        assert result.stop_reason == StopReason.COMPLETED
        assert len(llm.requests) == 1


class TestCancellationDuringInFlightWork:
    """取消必须能中断「正在进行中」的调用，而不只是下一轮开始前。

    LLM 读超时 120s、run_tests 默认超时 300s——只检查步首的话，用户点
    取消后最坏要等 5 分钟，验收要求 30 秒内生效。
    """

    @pytest.mark.asyncio
    async def test_cancel_aborts_inflight_llm_request(
        self, ws: LocalWorkspace, registry: ToolRegistry, recorder: InMemoryEventRecorder
    ) -> None:
        import time as _time

        llm = FakeLLM([make_response(content="slow")], delay_s=10.0)
        # 步首检查必须是 False（否则会在发请求前就退出，测不到「请求中取消」）；
        # 请求发出后的轮询返回 True，模拟用户此时点了取消。
        state = {"checks": 0}

        async def cancel_after_request_started() -> bool:
            state["checks"] += 1
            return state["checks"] > 1

        loop = make_loop(
            llm,
            registry,
            recorder,
            Budget(limit_cny=10.0),
            max_steps=5,
            cancel_check=cancel_after_request_started,
            cancel_poll_s=0.1,
        )

        start = _time.monotonic()
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ToolContext(task_id="t1", workspace=ws),
        )
        elapsed = _time.monotonic() - start

        assert result.stop_reason == StopReason.CANCELLED
        assert elapsed < 3.0, f"取消耗时 {elapsed:.1f}s，远超轮询粒度"
        # 请求已发出但被中止：不会再有第二次请求
        assert len(llm.requests) == 1

    @pytest.mark.asyncio
    async def test_timeout_is_not_reported_as_cancellation(
        self, ws: LocalWorkspace, registry: ToolRegistry, recorder: InMemoryEventRecorder
    ) -> None:
        """取消与超时是两种语义，不能互相冒充。"""
        llm = FakeLLM([make_response(content="fast")])
        loop = make_loop(
            llm, registry, recorder, Budget(limit_cny=10.0), max_steps=5, cancel_poll_s=0.1
        )
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM_PROMPT,
            initial_messages=[],
            ctx=ToolContext(task_id="t1", workspace=ws),
        )
        assert result.stop_reason == StopReason.COMPLETED
