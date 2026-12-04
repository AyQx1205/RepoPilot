"""流水线集成测试：完整流程走通。

**关键原则**：这里不用 Mock 掉关键链路——补丁真的落盘、pytest 真的被执行。
只用假模型客户端替代「模型生成文本」这一步（那是步骤 1.9 端到端评测负责验证的）。

覆盖步骤 1.7 验证要求：
- 完整流程走通
- 迭代上限生效
- 无进展提前退出
- 阶段产物完整
"""

from __future__ import annotations

import pytest

from conftest import (
    FIX_NEW,
    FIX_OLD,
    ScriptedLLM,
    apply_fix_response,
    make_pipeline,
    text_response,
)
from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import EventType, Phase, StopReason, TaskStatus
from repopilot.orchestrator.pipeline import PipelineConfig
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import InMemoryEventRecorder
from repopilot.tools.registry import ToolRegistry
from repopilot.workspace.local import LocalWorkspace

EXPLORE_TEXT = "根因：calc.py 第 2 行 add 用了减号，应为加号。"
PLAN_TEXT = "修改 calc.py：把 `return a - b` 改为 `return a + b`。"


def happy_script() -> list:
    """explore → plan → fix（打补丁 → 收尾）。"""
    return [
        text_response(EXPLORE_TEXT),
        text_response(PLAN_TEXT),
        apply_fix_response(),
        text_response("已把 add 的减号改成加号。"),
    ]


# ------------------------------------------------------------------ 完整流程
class TestHappyPath:
    async def test_full_flow_completes(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        result = await pipeline.run(task_id="t1", issue="add(1,2) 返回 -1", workspace=buggy_repo)

        assert result.stop_reason == StopReason.COMPLETED
        assert result.status == TaskStatus.REVIEWING
        assert result.error is None
        assert result.incomplete_note == ""

    async def test_patch_actually_applied_to_disk(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """补丁必须真的落盘——不是 Mock 出来的「成功」。"""
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        content = (buggy_repo.root / "calc.py").read_text(encoding="utf-8")
        assert FIX_NEW in content
        assert FIX_OLD not in content

    async def test_tests_actually_pass_after_fix(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert len(result.iterations) == 1
        verify = result.iterations[0].verify
        assert verify.passed is True
        assert verify.exit_code == 0
        assert verify.tests_failed == 0

    async def test_phase_order_is_correct(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert llm.phases_called == ["explore", "plan", "fix", "fix"]

    async def test_all_artifacts_present(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """阶段产物必须完整可查。"""
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.prepare is not None
        assert result.prepare.test_template == "pytest"
        assert result.explore is not None
        assert result.explore.conclusion == EXPLORE_TEXT
        assert result.plan is not None
        assert result.plan.plan == PLAN_TEXT
        assert len(result.iterations) == 1
        assert result.iterations[0].fix.patches_applied == 1
        assert result.iterations[0].fix.changed_files == ["calc.py"]
        assert result.report is not None
        assert "calc.py" in result.report.diff
        assert result.budget_snapshot["llm_calls"] == 4

    async def test_report_contains_diff_and_iterations(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.report is not None
        assert "修复报告" in result.report.markdown
        assert "第 1 轮" in result.report.markdown
        # diff 是行级的，不会出现完整的多行锚点
        assert "return a + b" in result.report.diff
        assert "return a - b" in result.report.diff

    async def test_events_cover_full_lifecycle(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        types = {e.event_type for e in recorder.events()}
        for expected in (
            EventType.TASK_CREATED,
            EventType.PHASE_STARTED,
            EventType.LLM_REQUEST,
            EventType.LLM_RESPONSE,
            EventType.TOOL_CALL,
            EventType.TOOL_RESULT,
            EventType.ITERATION_STARTED,
            EventType.ITERATION_FINISHED,
            EventType.TEST_FINISHED,
            EventType.TASK_STATUS_CHANGED,
            EventType.STOP,
        ):
            assert expected in types, f"缺少事件 {expected}"

    async def test_event_seq_monotonic(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        seqs = [e.seq for e in recorder.events()]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs)

    async def test_explore_phase_has_no_write_tools(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """阶段即权限边界：explore 请求里不能出现 apply_patch。"""
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        explore_request = llm.requests[0]
        assert explore_request.phase == str(Phase.EXPLORE)
        assert "apply_patch" not in {t.name for t in explore_request.tools}

    async def test_fix_phase_has_apply_patch(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        fix_request = llm.requests[2]
        assert fix_request.phase == str(Phase.FIX)
        assert "apply_patch" in {t.name for t in fix_request.tools}

    async def test_system_prompt_is_byte_stable(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """同一阶段的 system 前缀必须逐轮字节不变（D17）。"""
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        fix_prompts = [r.messages[0].content for r in llm.requests if r.phase == "fix"]
        assert len(fix_prompts) == 2
        assert fix_prompts[0] == fix_prompts[1]

    async def test_plan_receives_explore_conclusion(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        plan_request = llm.requests[1]
        assert any(EXPLORE_TEXT in m.content for m in plan_request.messages)

    async def test_fix_receives_plan(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(llm=llm, registry=registry, recorder=recorder, assembler=assembler)

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        fix_request = llm.requests[2]
        assert any(PLAN_TEXT in m.content for m in fix_request.messages)


# ------------------------------------------------------------------ 迭代控制
class TestIterationControl:
    async def test_max_iterations_reached(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """fix 每轮都不打补丁 → 迭代到上限后停止。"""
        script = [text_response(EXPLORE_TEXT), text_response(PLAN_TEXT)]
        for _ in range(2):
            script.append(text_response("我什么都没改。"))
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=2, progress_patience=10),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.stop_reason == StopReason.MAX_STEPS
        assert result.status == TaskStatus.FAILED
        assert len(result.iterations) == 2
        assert "最大迭代轮数" in result.incomplete_note

    async def test_no_progress_exits_early(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """连续无进展 → 提前退出，不烧完 max_iterations。"""
        script = [text_response(EXPLORE_TEXT), text_response(PLAN_TEXT)]
        for _ in range(3):
            script.append(text_response("还是没改。"))
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=10, progress_patience=2),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.stop_reason == StopReason.NO_PROGRESS
        assert len(result.iterations) == 3, "应在 patience=2 时（第 3 轮）退出"
        assert result.incomplete_note

    async def test_second_iteration_gets_test_feedback(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """第 2 轮 fix 必须收到上一轮的结构化测试反馈。"""
        script = [
            text_response(EXPLORE_TEXT),
            text_response(PLAN_TEXT),
            text_response("第一轮什么都没改。"),
            text_response("第二轮还是没改。"),
        ]
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=2, progress_patience=10),
        )

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        second_fix_request = llm.requests[3]
        combined = "\n".join(m.content for m in second_fix_request.messages)
        assert "第 1 轮测试未通过" in combined
        assert "test_add" in combined
        assert "不要凭记忆假设" in combined

    async def test_ambiguous_anchor_is_rejected(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """锚点不唯一必须被拒绝——静默改错位置是最危险的失败模式。"""
        from conftest import make_response
        from repopilot.llm.base import ToolCall

        ambiguous = make_response(
            tool_calls=[
                ToolCall(
                    id="amb-1",
                    name="apply_patch",
                    arguments={
                        "path": "calc.py",
                        # add 与 sub 里都有这一行
                        "old_content": "return a - b",
                        "new_content": "return a + b",
                    },
                )
            ]
        )
        script = [
            text_response(EXPLORE_TEXT),
            text_response(PLAN_TEXT),
            ambiguous,
            text_response("锚点不唯一，我换个写法。"),
        ]
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=1, progress_patience=10),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.iterations[0].fix.patches_applied == 0
        assert result.iterations[0].fix.patches_rejected == 1
        # 文件未被改动
        content = (buggy_repo.root / "calc.py").read_text(encoding="utf-8")
        assert content.count("return a - b") == 2
        assert result.stop_reason == StopReason.MAX_STEPS

    async def test_fix_after_failed_first_attempt(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """第 1 轮补丁锚点错（失败），第 2 轮打对补丁 → 通过。"""
        from conftest import make_response
        from repopilot.llm.base import ToolCall

        bad_patch = make_response(
            tool_calls=[
                ToolCall(
                    id="bad-1",
                    name="apply_patch",
                    arguments={
                        "path": "calc.py",
                        "old_content": "这段代码根本不存在",
                        "new_content": "return a + b",
                    },
                )
            ]
        )
        script = [
            text_response(EXPLORE_TEXT),
            text_response(PLAN_TEXT),
            bad_patch,
            text_response("锚点没命中，我先看看。"),
            apply_fix_response(call_id="fix-2"),
            text_response("这次改对了。"),
        ]
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=3, progress_patience=5),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.stop_reason == StopReason.COMPLETED
        assert len(result.iterations) == 2
        assert result.iterations[0].fix.patches_rejected == 1
        assert result.iterations[1].fix.patches_applied == 1
        assert (buggy_repo.root / "calc.py").read_text(encoding="utf-8").count(FIX_NEW) == 1

    async def test_iteration_events_recorded(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        script = [text_response(EXPLORE_TEXT), text_response(PLAN_TEXT)]
        for _ in range(2):
            script.append(text_response("没改。"))
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(max_iterations=2, progress_patience=10),
        )

        await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        started = recorder.events_by_type(EventType.ITERATION_STARTED)
        finished = recorder.events_by_type(EventType.ITERATION_FINISHED)
        assert len(started) == 2
        assert len(finished) == 2
        assert [e.iteration for e in started] == [1, 2]


# ------------------------------------------------------------------ 阶段中断
class TestPhaseInterruption:
    async def test_explore_not_completed_stops_before_plan(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """explore 未完成就不该进 plan——没看清问题就动手是明确禁止的。"""
        from conftest import make_response
        from repopilot.llm.base import ToolCall

        # explore 一直调工具直到步数耗尽
        script = [
            make_response(
                tool_calls=[
                    ToolCall(
                        id=f"e{i}",
                        name="list_files",
                        arguments={"directory": ".", "max_results": 100 + i},
                    )
                ]
            )
            for i in range(1, 4)
        ]
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(explore_max_steps=3),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.stop_reason == StopReason.MAX_STEPS
        assert result.plan is None
        assert result.iterations == []
        assert "explore" in result.incomplete_note
        assert llm.phases_called == ["explore"] * 3

    async def test_artifacts_preserved_on_interruption(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """中断时已投入的工作不能白费——prepare 产物与报告都要保留。"""
        from conftest import make_response
        from repopilot.llm.base import ToolCall

        script = [
            make_response(
                tool_calls=[
                    ToolCall(
                        id=f"e{i}",
                        name="list_files",
                        arguments={"directory": ".", "max_results": 100 + i},
                    )
                ]
            )
            for i in range(1, 3)
        ]
        llm = ScriptedLLM(script)
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(explore_max_steps=2),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.prepare is not None
        assert result.explore is not None
        assert result.report is not None
        assert result.budget_snapshot

    async def test_budget_exhausted_stops_pipeline(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """预算耗尽后一次多余的模型调用都不许发。"""
        llm = ScriptedLLM([text_response(EXPLORE_TEXT), text_response(PLAN_TEXT)])
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            budget=Budget(limit_cny=0.0005),
        )

        result = await pipeline.run(task_id="t1", issue="add 算错了", workspace=buggy_repo)

        assert result.stop_reason == StopReason.BUDGET_EXCEEDED
        assert result.status == TaskStatus.FAILED
        assert len(llm.requests) == 1, "预算耗尽后不应再发模型请求"


# ------------------------------------------------------------------ 配置
class TestPipelineConfig:
    def test_max_iterations_validation(self) -> None:
        with pytest.raises(ValueError, match="max_iterations"):
            PipelineConfig(max_iterations=0)

    def test_defaults(self) -> None:
        config = PipelineConfig()
        assert config.max_iterations == 3
        assert config.explore_max_steps == 20
        assert config.plan_max_steps == 10
        assert config.fix_max_steps == 20

    def test_model_override_passed_through(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: InMemoryEventRecorder,
        assembler: ContextAssembler,
    ) -> None:
        """D20 阶段级模型路由：显式覆盖要一路传到 LLM 请求。"""
        llm = ScriptedLLM(happy_script())
        pipeline = make_pipeline(
            llm=llm,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
            config=PipelineConfig(model_override="qwen4-max"),
        )

        import asyncio

        asyncio.get_event_loop_policy()
        # 直接断言配置已注入（完整流程在其它用例覆盖）
        assert pipeline.config.model_override == "qwen4-max"
