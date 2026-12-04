"""阶段执行器与 prompt 预算测试。

覆盖：
- prompt 预算合规（role prompt + 工具 schema ≤ fixed_prefix_tokens）
- prompt 不含动态信息（D17）
- prepare 的测试框架 → 命令模板映射
- verify / report 是固定流程（不调模型）
"""

from __future__ import annotations

import json

import pytest

from conftest import make_context_config
from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import Phase
from repopilot.llm.tokens import estimate_tokens
from repopilot.orchestrator.phases import (
    PhaseContext,
    resolve_test_template,
    run_prepare,
    run_report,
    run_verify,
)
from repopilot.orchestrator.prompts import (
    EXPLORE_PROMPT,
    FIX_PROMPT,
    PLAN_PROMPT,
    PROMPT_VERSION,
)
from repopilot.runtime.budget import Budget
from repopilot.tools.registry import ToolRegistry
from repopilot.workspace.local import LocalWorkspace


# ------------------------------------------------------------------ prompt
class TestPromptBudget:
    """D19：role prompt + 工具 schema 必须 ≤ fixed_prefix_tokens。"""

    @pytest.mark.parametrize(
        ("phase", "prompt"),
        [
            (Phase.EXPLORE, EXPLORE_PROMPT),
            (Phase.PLAN, PLAN_PROMPT),
            (Phase.FIX, FIX_PROMPT),
        ],
    )
    def test_prefix_within_budget(self, phase: Phase, prompt: str, registry: ToolRegistry) -> None:
        config = make_context_config()
        schema_tokens = sum(
            estimate_tokens(t.name)
            + estimate_tokens(t.description)
            + estimate_tokens(json.dumps(t.parameters, ensure_ascii=False))
            for t in registry.schemas_for_phase(phase)
        )
        prompt_tokens = estimate_tokens(prompt)
        total = prompt_tokens + schema_tokens

        assert total <= config.allocation.fixed_prefix_tokens, (
            f"{phase} 固定前缀 {total} token 超过预算 {config.allocation.fixed_prefix_tokens}"
        )

    def test_prompts_are_not_empty(self) -> None:
        for prompt in (EXPLORE_PROMPT, PLAN_PROMPT, FIX_PROMPT):
            assert prompt.strip()

    def test_prompt_version_is_set(self) -> None:
        assert PROMPT_VERSION
        assert PROMPT_VERSION.startswith("v")


class TestPromptNoDynamicInfo:
    """D17：prompt 里不得有会逐轮变化的内容。"""

    @pytest.mark.parametrize("prompt", [EXPLORE_PROMPT, PLAN_PROMPT, FIX_PROMPT])
    def test_no_step_or_budget_placeholders(self, prompt: str) -> None:
        for forbidden in ("{max_steps}", "{step}", "{budget}", "{time}", "{date}"):
            assert forbidden not in prompt

    def test_explore_prompt_forbids_writing(self) -> None:
        assert "不要修改任何文件" in EXPLORE_PROMPT

    def test_plan_prompt_forbids_writing(self) -> None:
        assert "不要修改任何文件" in PLAN_PROMPT

    def test_plan_prompt_forbids_cheating_tests(self) -> None:
        """不得靠改测试让测试通过——那是掩盖问题。"""
        assert "不要计划修改测试文件" in PLAN_PROMPT

    def test_fix_prompt_requires_reread_on_failure(self) -> None:
        assert "先 read_file 确认当前内容" in FIX_PROMPT

    def test_fix_prompt_forbids_test_files(self) -> None:
        assert "不得修改测试文件" in FIX_PROMPT


# ------------------------------------------------------------------ 模板映射
class TestResolveTestTemplate:
    @pytest.mark.parametrize(
        ("framework", "expected"),
        [
            ("pytest", "pytest"),
            ("pytest（推测：未找到 pytest 配置）", "pytest"),
            ("unittest", "unittest"),
            ("vitest", "compileall"),
            ("jest", "compileall"),
            ("go test", "compileall"),
            ("cargo test", "compileall"),
            (None, "compileall"),
            ("", "compileall"),
        ],
    )
    def test_mapping(self, framework: str | None, expected: str) -> None:
        assert resolve_test_template(framework) == expected

    def test_unknown_framework_falls_back_to_syntax_check(self) -> None:
        """无法识别时退到语法检查——宁可少验证，也不要放弃验证。"""
        assert resolve_test_template("某个未知框架") == "compileall"


# ------------------------------------------------------------------ prepare
class TestRunPrepare:
    def test_scans_repo_and_detects_pytest(
        self,
        buggy_repo: LocalWorkspace,
        assembler: ContextAssembler,
        recorder: object,
    ) -> None:
        result = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        assert result.repo_name == "calcproj"
        assert result.test_template == "pytest"
        assert "tests" in result.test_paths
        assert result.base_commit
        assert result.repo_map.total_files >= 3

    def test_repo_map_within_budget(
        self,
        buggy_repo: LocalWorkspace,
        assembler: ContextAssembler,
        recorder: object,
    ) -> None:
        result = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)
        budget = assembler.config.allocation.repo_summary_tokens
        assert result.repo_map.token_estimate() <= budget

    def test_records_events(
        self,
        buggy_repo: LocalWorkspace,
        assembler: ContextAssembler,
        recorder: object,
    ) -> None:
        from repopilot.domain.types import EventType

        run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)
        started = recorder.events_by_type(EventType.PHASE_STARTED)
        assert any(e.phase == Phase.PREPARE for e in started)


# ------------------------------------------------------------------ verify
def make_ctx(
    *,
    buggy_repo: LocalWorkspace,
    registry: ToolRegistry,
    recorder: object,
    assembler: ContextAssembler,
) -> PhaseContext:
    prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)
    return PhaseContext(
        task_id="t1",
        workspace=buggy_repo,
        registry=registry,
        llm=None,  # verify / report 是固定流程，不需要模型
        recorder=recorder,
        budget=Budget(limit_cny=5.0),
        assembler=assembler,
        repo_map=prepare.repo_map,
    )


class TestRunVerify:
    async def test_detects_failing_tests(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        result = await run_verify(ctx, prepare=prepare)

        assert result.ran is True
        assert result.passed is False
        assert result.tests_failed == 1
        assert any("test_add" in f["test_id"] for f in result.failures)

    async def test_passes_after_fix(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        buggy_repo.write_file(
            "calc.py",
            "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
        )
        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        result = await run_verify(ctx, prepare=prepare)

        assert result.passed is True
        assert result.exit_code == 0
        assert result.tests_failed == 0

    async def test_records_test_finished_event(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        from repopilot.domain.types import EventType

        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)
        await run_verify(ctx, prepare=prepare)

        events = recorder.events_by_type(EventType.TEST_FINISHED)
        assert len(events) == 1
        assert events[0].payload["template"] == "pytest"

    async def test_unknown_template_returns_error(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)
        prepare.test_template = "不存在的模板"

        result = await run_verify(ctx, prepare=prepare)

        assert result.ran is False
        assert result.error is not None
        assert result.passed is False


# ------------------------------------------------------------------ report
class TestRunReport:
    async def test_generates_markdown_with_diff(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        from repopilot.domain.types import StopReason, TaskStatus

        buggy_repo.write_file(
            "calc.py",
            "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
        )
        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        result = await run_report(
            ctx,
            prepare=prepare,
            status=TaskStatus.REVIEWING,
            stop_reason=StopReason.COMPLETED,
            iterations=[],
            incomplete_note="",
        )

        assert "修复报告" in result.markdown
        assert "calc.py" in result.diff
        assert "return a + b" in result.diff
        assert result.markdown.count("```") >= 4

    async def test_empty_diff_when_no_changes(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        from repopilot.domain.types import StopReason, TaskStatus

        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        result = await run_report(
            ctx,
            prepare=prepare,
            status=TaskStatus.FAILED,
            stop_reason=StopReason.MAX_STEPS,
            iterations=[],
            incomplete_note="达到上限",
        )

        assert result.diff == ""
        assert "无变更" in result.markdown
        assert "达到上限" in result.markdown

    async def test_iterations_rendered(
        self,
        buggy_repo: LocalWorkspace,
        registry: ToolRegistry,
        recorder: object,
        assembler: ContextAssembler,
    ) -> None:
        from repopilot.domain.types import StopReason, TaskStatus

        ctx = make_ctx(
            buggy_repo=buggy_repo,
            registry=registry,
            recorder=recorder,
            assembler=assembler,
        )
        prepare = run_prepare(workspace=buggy_repo, assembler=assembler, recorder=recorder)

        result = await run_report(
            ctx,
            prepare=prepare,
            status=TaskStatus.FAILED,
            stop_reason=StopReason.MAX_STEPS,
            iterations=[
                {
                    "index": 1,
                    "patches_applied": 1,
                    "patches_rejected": 2,
                    "tests_passed": False,
                    "exit_code": 1,
                }
            ],
            incomplete_note="",
        )

        assert "第 1 轮" in result.markdown
        assert "补丁成功 1" in result.markdown
        assert "失败 2" in result.markdown
