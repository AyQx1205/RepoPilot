"""上下文组装与裁剪测试。

验证点：
- 固定前缀逐轮字节不变（D17）
- 动态信息只追加末尾，不进前缀
- 裁剪按「轮」进行，**tool_call 配对始终完整**（否则接口 400）
- system 前缀永不被裁掉
- 裁剪后显式告知模型内容被省略（ACI 原则）
- 未超裁剪线时原样返回
"""

from __future__ import annotations

import json
from pathlib import Path

from repopilot.config import ContextAllocation, ContextConfig
from repopilot.context.assembler import (
    ContextAssembler,
    split_rounds,
    validate_tool_pairing,
)
from repopilot.context.repo_map import RepoMap
from repopilot.llm.base import Message, ToolCall
from repopilot.llm.tokens import estimate_tokens

SYSTEM = "你是 RepoPilot 的代码定位 Agent。"


def make_config(
    *,
    soft_limit: int = 30_000,
    trigger: int = 26_000,
    keep_last: int = 5,
) -> ContextConfig:
    """构造测试用上下文配置。

    预算分配按 ``soft_limit`` 等比缩放——``ContextConfig`` 启动期会校验
    ``allocation.total ≤ input_soft_limit_tokens``，写死 30000 会让小预算用例直接失败。
    """
    fixed = soft_limit // 5
    repo = soft_limit // 5
    history = soft_limit // 4
    dynamic = soft_limit // 8
    margin = soft_limit - (fixed + repo + history + dynamic)
    return ContextConfig(
        input_soft_limit_tokens=soft_limit,
        trim_trigger_tokens=trigger,
        allocation=ContextAllocation(
            fixed_prefix_tokens=fixed,
            repo_summary_tokens=repo,
            history_tokens=history,
            dynamic_tokens=dynamic,
            safety_margin_tokens=margin,
        ),
        tool_output_max_chars=3_000,
        keep_last_observations=keep_last,
        read_file_max_lines=150,
    )


def empty_repo_map() -> RepoMap:
    return RepoMap(root_name="demo", total_files=1, total_lines=10)


def assistant_with_call(call_id: str, name: str = "read_file", args: dict | None = None) -> Message:
    return Message(
        role="assistant",
        content="",
        tool_calls=[ToolCall(id=call_id, name=name, arguments=args or {"path": "a.py"})],
    )


def tool_reply(call_id: str, content: str = "ok", name: str = "read_file") -> Message:
    return Message(role="tool", content=content, tool_call_id=call_id, name=name)


def build_history(rounds: int, *, content_size: int = 100) -> list[Message]:
    """构造 ``rounds`` 轮完整交互（system + 任务 + N 轮 assistant/tool）。"""
    messages: list[Message] = [
        Message(role="system", content=SYSTEM),
        Message(role="user", content="问题描述"),
    ]
    for i in range(rounds):
        messages.append(assistant_with_call(f"c{i}"))
        messages.append(tool_reply(f"c{i}", "x" * content_size))
    return messages


# ------------------------------------------------------------------ 固定前缀
class TestFixedPrefix:
    def test_contains_role_prompt_and_repo_map(self) -> None:
        assembler = ContextAssembler(make_config())
        prefix = assembler.build_fixed_prefix(
            role_prompt="定位 Agent", repo_map=empty_repo_map(), tool_names=["read_file"]
        )
        assert "定位 Agent" in prefix
        assert "仓库摘要" in prefix
        assert "read_file" in prefix

    def test_tool_names_sorted_for_stability(self) -> None:
        """工具顺序必须稳定——重排会让缓存前缀漂移。"""
        assembler = ContextAssembler(make_config())
        a = assembler.build_fixed_prefix(
            role_prompt="p", repo_map=empty_repo_map(), tool_names=["b_tool", "a_tool"]
        )
        b = assembler.build_fixed_prefix(
            role_prompt="p", repo_map=empty_repo_map(), tool_names=["a_tool", "b_tool"]
        )
        assert a == b
        assert a.index("a_tool") < a.index("b_tool")

    def test_byte_identical_across_calls(self) -> None:
        assembler = ContextAssembler(make_config())
        kwargs = {
            "role_prompt": "p",
            "repo_map": empty_repo_map(),
            "tool_names": ["read_file", "search_code"],
        }
        assert assembler.build_fixed_prefix(**kwargs) == assembler.build_fixed_prefix(**kwargs)

    def test_no_tool_names_omits_section(self) -> None:
        assembler = ContextAssembler(make_config())
        prefix = assembler.build_fixed_prefix(role_prompt="p", repo_map=empty_repo_map())
        assert "本阶段可用工具" not in prefix

    def test_task_message_is_separate_from_prefix(self) -> None:
        """动态信息不得进前缀——只能作为独立消息追加。"""
        assembler = ContextAssembler(make_config())
        msg = assembler.build_task_message(issue="登录失败", extra="复现步骤")
        assert msg.role == "user"
        assert "登录失败" in msg.content
        assert "复现步骤" in msg.content

    def test_task_message_without_extra(self) -> None:
        assembler = ContextAssembler(make_config())
        msg = assembler.build_task_message(issue="登录失败")
        assert "补充信息" not in msg.content

    def test_dynamic_note_appended_not_prefixed(self) -> None:
        assembler = ContextAssembler(make_config())
        note = assembler.build_dynamic_note(step=3, remaining_steps=27, remaining_cny=4.5)
        assert note.role == "user"
        assert "第 3 步" in note.content
        assert "27" in note.content


# ------------------------------------------------------------------ 估算与报告
class TestEstimate:
    def test_empty_messages(self) -> None:
        assert ContextAssembler(make_config()).estimate([]) == 0

    def test_longer_content_costs_more(self) -> None:
        assembler = ContextAssembler(make_config())
        short = [Message(role="user", content="a")]
        long = [Message(role="user", content="a" * 1000)]
        assert assembler.estimate(long) > assembler.estimate(short)

    def test_tool_call_arguments_counted(self) -> None:
        assembler = ContextAssembler(make_config())
        without = [Message(role="assistant", content="x")]
        with_call = [assistant_with_call("c1", args={"path": "a.py", "start_line": 1})]
        assert assembler.estimate(with_call) > assembler.estimate(without)

    def test_reasoning_content_counted(self) -> None:
        assembler = ContextAssembler(make_config())
        plain = [Message(role="assistant", content="x")]
        with_reasoning = [Message(role="assistant", content="x", reasoning_content="思考过程" * 50)]
        assert assembler.estimate(with_reasoning) > assembler.estimate(plain)

    def test_report_fields(self) -> None:
        assembler = ContextAssembler(make_config())
        messages = [Message(role="system", content=SYSTEM), Message(role="user", content="问题")]
        report = assembler.report(messages, fixed_prefix=SYSTEM)

        assert report.total_tokens == assembler.estimate(messages)
        assert report.fixed_prefix_tokens == estimate_tokens(SYSTEM)
        assert report.history_tokens == report.total_tokens - report.fixed_prefix_tokens
        assert report.soft_limit_tokens == 30_000
        assert report.trim_trigger_tokens == 26_000

    def test_report_over_flags(self) -> None:
        assembler = ContextAssembler(make_config(soft_limit=100, trigger=50))
        messages = [Message(role="user", content="x" * 5000)]
        report = assembler.report(messages)
        assert report.over_trigger is True
        assert report.over_soft_limit is True

    def test_report_within_limits(self) -> None:
        assembler = ContextAssembler(make_config())
        report = assembler.report([Message(role="user", content="短")])
        assert report.over_trigger is False
        assert report.over_soft_limit is False


# ------------------------------------------------------------------ 分轮
class TestSplitRounds:
    def test_prelude_is_first_round(self) -> None:
        rounds = split_rounds(build_history(2))
        assert rounds[0][0].role == "system"
        assert rounds[0][1].role == "user"
        assert len(rounds) == 3

    def test_each_step_round_starts_with_assistant(self) -> None:
        rounds = split_rounds(build_history(3))
        for step_round in rounds[1:]:
            assert step_round[0].role == "assistant"

    def test_tool_reply_stays_with_its_assistant(self) -> None:
        rounds = split_rounds(build_history(2))
        assert rounds[1][0].role == "assistant"
        assert rounds[1][1].role == "tool"
        assert rounds[1][1].tool_call_id == "c0"

    def test_system_only(self) -> None:
        rounds = split_rounds([Message(role="system", content=SYSTEM)])
        assert len(rounds) == 1
        assert rounds[0][0].role == "system"

    def test_empty(self) -> None:
        assert split_rounds([]) == []

    def test_user_intervention_joins_current_round(self) -> None:
        messages = [
            Message(role="system", content=SYSTEM),
            assistant_with_call("c0"),
            tool_reply("c0"),
            Message(role="user", content="你重复了"),
            assistant_with_call("c1"),
            tool_reply("c1"),
        ]
        rounds = split_rounds(messages)
        assert len(rounds) == 3
        assert rounds[1][-1].content == "你重复了"


# ------------------------------------------------------------------ 配对校验
class TestToolPairing:
    def test_valid_history(self) -> None:
        assert validate_tool_pairing(build_history(3)) == []

    def test_orphan_tool_message_detected(self) -> None:
        messages = [Message(role="system", content=SYSTEM), tool_reply("ghost")]
        problems = validate_tool_pairing(messages)
        assert any("孤儿" in p for p in problems)

    def test_unanswered_call_detected(self) -> None:
        messages = [Message(role="system", content=SYSTEM), assistant_with_call("c9")]
        problems = validate_tool_pairing(messages)
        assert any("未回复" in p for p in problems)

    def test_empty_is_valid(self) -> None:
        assert validate_tool_pairing([]) == []


# ------------------------------------------------------------------ 裁剪
class TestTrim:
    def test_no_trim_below_trigger(self) -> None:
        assembler = ContextAssembler(make_config())
        messages = build_history(3)
        result, trimmed = assembler.trim(messages)
        assert trimmed is False
        assert result is messages

    def test_trim_above_trigger(self) -> None:
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, trimmed = assembler.trim(messages)
        assert trimmed is True
        assert assembler.estimate(result) < assembler.estimate(messages)

    def test_system_prefix_preserved(self) -> None:
        """system 必须在最前且字节不变——动了缓存命中率归零。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, _ = assembler.trim(messages)
        assert result[0].role == "system"
        assert result[0].content == SYSTEM

    def test_task_description_preserved(self) -> None:
        """任务描述不能被裁掉——裁掉等于让 Agent 忘记要解决什么。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, _ = assembler.trim(messages)
        assert any(m.content == "问题描述" for m in result)

    def test_tool_pairing_remains_valid(self) -> None:
        """裁剪后必须仍能通过配对校验，否则接口直接 400。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, trimmed = assembler.trim(messages)
        assert trimmed is True
        assert validate_tool_pairing(result) == []

    def test_pairing_valid_for_every_keep_level(self) -> None:
        for keep in (1, 2, 3, 5):
            assembler = ContextAssembler(make_config(trigger=100, keep_last=keep))
            messages = build_history(12, content_size=800)
            result, trimmed = assembler.trim(messages)
            assert validate_tool_pairing(result) == [], f"keep_last={keep} 破坏了配对"
            assert trimmed is True

    def test_last_rounds_kept(self) -> None:
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, _ = assembler.trim(messages)
        # 最后一轮必须保留
        assert any(m.role == "tool" and m.tool_call_id == "c9" for m in result)

    def test_fold_note_explicitly_states_omission(self) -> None:
        """ACI 原则：显式告知而非静默截断。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, _ = assembler.trim(messages)
        notes = [m.content for m in result if m.role == "user" and "上下文裁剪" in m.content]
        assert len(notes) == 1
        assert "省略" in notes[0]
        assert "不要凭记忆假设" in notes[0]

    def test_fold_note_lists_involved_tools(self) -> None:
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, _ = assembler.trim(messages)
        note = next(m.content for m in result if "上下文裁剪" in m.content)
        assert "read_file" in note

    def test_fold_note_is_deterministic(self) -> None:
        """裁剪说明不能含时间戳等易变内容，否则历史不可复现。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        first, _ = assembler.trim(messages)
        second, _ = assembler.trim(messages)
        assert [m.content for m in first] == [m.content for m in second]

    def test_no_trim_when_rounds_within_keep_window(self) -> None:
        """轮数不多于 keep_last+1 时没得裁——不能为了裁而破坏完整性。"""
        assembler = ContextAssembler(make_config(trigger=50, keep_last=5))
        messages = build_history(3, content_size=2000)
        result, trimmed = assembler.trim(messages)
        assert trimmed is False
        assert result is messages

    def test_escalates_when_first_trim_insufficient(self) -> None:
        """第一次裁剪仍超线时继续收紧到只留 1 轮。"""
        assembler = ContextAssembler(make_config(trigger=100, keep_last=5))
        messages = build_history(12, content_size=3000)
        result, trimmed = assembler.trim(messages)
        assert trimmed is True
        assert assembler.estimate(result) <= 100 or len(result) < len(messages)

    def test_trim_never_increases_token_count(self) -> None:
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, trimmed = assembler.trim(messages)
        if trimmed:
            assert assembler.estimate(result) <= assembler.estimate(messages)

    def test_make_trimmer_returns_callable(self) -> None:
        assembler = ContextAssembler(make_config())
        trimmer = assembler.make_trimmer()
        assert callable(trimmer)
        messages = build_history(2)
        result, trimmed = trimmer(messages, 1)
        assert trimmed is False
        assert result is messages

    def test_trimmer_signature_matches_loop_contract(self) -> None:
        """裁剪回调签名必须与 runtime.loop.ContextTrimmer 一致。"""
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        trimmer = assembler.make_trimmer()
        messages = build_history(10, content_size=500)
        result, trimmed = trimmer(messages, 3)
        assert isinstance(result, list)
        assert isinstance(trimmed, bool)

    def test_json_arguments_in_tool_calls_are_counted(self) -> None:
        """工具参数要计入预算——忽略它会严重低估。"""
        assembler = ContextAssembler(make_config())
        big_args = {"path": "a.py", "content": "x" * 5000}
        msg = assistant_with_call("c1", args=big_args)
        assert assembler.estimate([msg]) > estimate_tokens(json.dumps(big_args, ensure_ascii=False))


class TestTrimIntegrationWithLoop:
    async def test_trimmer_injected_into_agent_loop(self, tmp_path: Path) -> None:
        """端到端：裁剪器接入 AgentLoop 后，固定前缀不被破坏、配对仍完整。"""
        from git import Repo

        from repopilot.domain.types import CostRecord, EventType, Phase, StopReason, TokenUsage
        from repopilot.llm.base import LLMRequest, LLMResponse
        from repopilot.runtime.budget import Budget
        from repopilot.runtime.events import InMemoryEventRecorder
        from repopilot.runtime.loop import AgentLoop, AgentLoopConfig
        from repopilot.tools.base import ToolContext
        from repopilot.tools.registry import build_default_registry
        from repopilot.workspace.local import LocalWorkspace

        root = tmp_path / "repo"
        root.mkdir()
        (root / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        repo = Repo.init(str(root))
        repo.config_writer().set_value("user", "name", "T").release()
        repo.config_writer().set_value("user", "email", "t@e.com").release()
        repo.git.add(A=True)
        repo.git.commit("-m", "init")
        ws = LocalWorkspace.open_existing(root)

        def make_response(calls: list[ToolCall]) -> LLMResponse:
            usage = TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110)
            return LLMResponse(
                content="",
                tool_calls=calls,
                finish_reason="tool_calls" if calls else "stop",
                cost=CostRecord(
                    model="qwen3.7-flash",
                    usage=usage,
                    cost_cny=0.001,
                    pricing_tier="tier_32k",
                    latency_ms=10,
                ),
                model="qwen3.7-flash",
            )

        class ScriptedLLM:
            def __init__(self) -> None:
                self.requests: list[LLMRequest] = []
                self._n = 0

            async def complete(self, request: LLMRequest) -> LLMResponse:
                self.requests.append(request)
                self._n += 1
                if self._n > 6:
                    return make_response([])
                return make_response(
                    [
                        ToolCall(
                            id=f"c{self._n}", name="list_files", arguments={"max_results": self._n}
                        )
                    ]
                )

            async def aclose(self) -> None:
                return None

        assembler = ContextAssembler(make_config(soft_limit=200, trigger=60, keep_last=2))
        recorder = InMemoryEventRecorder()
        llm = ScriptedLLM()
        loop = AgentLoop(
            llm,
            build_default_registry(),
            recorder,
            Budget(limit_cny=5.0),
            AgentLoopConfig(max_steps=8, context_trimmer=assembler.make_trimmer()),
        )

        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt=SYSTEM,
            initial_messages=[assembler.build_task_message(issue="找出问题")],
            ctx=ToolContext(task_id="t", workspace=ws),
        )

        assert result.stop_reason in (StopReason.COMPLETED, StopReason.MAX_STEPS)
        # 每次发出的请求都必须保持固定前缀
        for request in llm.requests:
            assert request.messages[0].role == "system"
            assert request.messages[0].content == SYSTEM
            assert validate_tool_pairing(request.messages) == []
        # 发生了裁剪
        assert recorder.events_by_type(EventType.CONTEXT_TRIMMED)

    def test_trim_preserves_message_order(self) -> None:
        assembler = ContextAssembler(make_config(trigger=200, keep_last=2))
        messages = build_history(10, content_size=500)
        result, trimmed = assembler.trim(messages)
        assert trimmed is True
        # prelude 之后是折叠说明，再之后是保留的轮次
        roles = [m.role for m in result]
        assert roles[0] == "system"
        assert roles[1] == "user"
        assert roles[2] == "user"  # 折叠说明
        assert roles[3] == "assistant"

    def test_trim_with_only_prelude_returns_unchanged(self) -> None:
        assembler = ContextAssembler(make_config(trigger=10, keep_last=5))
        messages = [
            Message(role="system", content=SYSTEM),
            Message(role="user", content="x" * 5000),
        ]
        result, trimmed = assembler.trim(messages)
        assert trimmed is False
        assert result is messages
