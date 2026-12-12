"""评测基础设施测试。

**核心断言**：每个 fixture 必须满足「修复前测试真的失败、修复后真的通过」。
这是评测有效性的底线——如果 fixture 本身是坏的，评测结论毫无意义。

dry-run（oracle）必须满分：oracle 已知正确答案，拿不到满分说明
评测器或 fixture 有 bug，而不是模型能力不足。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from conftest import make_context_config
from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import StopReason
from repopilot.eval.fixtures import FIXTURES, FixtureSpec, all_fixtures, get_fixture, materialize
from repopilot.eval.metrics import (
    THRESHOLDS,
    EvalReport,
    TaskMetrics,
    apply_decision_tree,
    judge_first_patch_success,
    judge_localization,
)
from repopilot.eval.runner import EvalRunner, OracleLLM, build_oracle_llm
from repopilot.orchestrator.phases import FixResult, VerifyResult
from repopilot.tools.base import ToolContext
from repopilot.tools.impl.apply_patch import ApplyPatchTool
from repopilot.tools.impl.run_tests import RunTestsTool
from repopilot.tools.registry import build_default_registry
from repopilot.workspace.local import LocalWorkspace


@pytest.fixture
def assembler() -> ContextAssembler:
    return ContextAssembler(make_context_config())


def _open(repo_root: Path) -> LocalWorkspace:
    return LocalWorkspace.open_existing(repo_root)


class _FixtureTestRunner:
    """极简测试执行器（直接调 run_tests 工具）。

    **命名不能以 ``Test`` 开头**：pytest 会把 ``Test*`` 类当测试类尝试收集，
    而本类有 ``__init__``，只会产生一条 ``PytestCollectionWarning`` 噪音。
    """

    def __init__(self, workspace: LocalWorkspace) -> None:
        self._ws = workspace

    def run(self, test_paths: list[str]) -> object:
        result = asyncio.run(
            RunTestsTool().execute(
                {"template": "pytest", "paths": test_paths, "fail_fast": False},
                ToolContext(task_id="fixture-check", workspace=self._ws),
            )
        )
        assert result.ok, result.error
        return result.data


# ------------------------------------------------------------------ fixture 定义
class TestFixtureDefinitions:
    def test_five_fixtures(self) -> None:
        assert len(FIXTURES) == 5

    def test_difficulty_tiers_cover_range(self) -> None:
        tiers = [spec.difficulty for spec in FIXTURES]
        assert tiers == ["L1", "L2", "L3", "L4", "L5"]

    def test_ids_are_unique(self) -> None:
        ids = [spec.id for spec in FIXTURES]
        assert len(set(ids)) == len(ids)

    def test_each_has_tests_and_conftest(self) -> None:
        for spec in FIXTURES:
            assert any(p.startswith("tests/") for p in spec.files), spec.id
            assert "conftest.py" in spec.files, spec.id

    def test_target_file_exists_in_fixture(self) -> None:
        for spec in FIXTURES:
            assert spec.target_file in spec.files, spec.id

    def test_oracle_fix_path_matches_target(self) -> None:
        for spec in FIXTURES:
            assert spec.oracle_fix.path in spec.files, spec.id

    def test_issue_is_substantive(self) -> None:
        for spec in FIXTURES:
            assert len(spec.issue) >= 30, spec.id

    def test_get_fixture(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert spec.difficulty == "L1"

    def test_get_unknown_fixture_raises(self) -> None:
        with pytest.raises(KeyError):
            get_fixture("不存在")

    def test_all_fixtures_returns_tuple(self) -> None:
        assert isinstance(all_fixtures(), tuple)
        assert len(all_fixtures()) == 5


# ------------------------------------------------------------------ fixture 有效性
class TestFixtureValidity:
    """每个 fixture 必须「修复前失败、修复后通过」。"""

    @pytest.mark.parametrize("spec", FIXTURES, ids=lambda s: s.id)
    def test_tests_fail_before_fix(self, spec: FixtureSpec, tmp_path: Path) -> None:
        root = materialize(spec, tmp_path)
        ws = _open(root)
        result = _FixtureTestRunner(ws).run(spec.test_paths)

        assert result.exit_code != 0, f"{spec.id} 修复前测试应当失败，实际通过"
        ws.cleanup()

    @pytest.mark.parametrize("spec", FIXTURES, ids=lambda s: s.id)
    def test_tests_pass_after_oracle_fix(self, spec: FixtureSpec, tmp_path: Path) -> None:
        root = materialize(spec, tmp_path)
        ws = _open(root)
        fix = spec.oracle_fix
        patch = ApplyPatchTool().validate_input(
            {"path": fix.path, "old_content": fix.old_content, "new_content": fix.new_content}
        )
        assert patch.path == fix.path

        # 锚点必须唯一——否则 apply_patch 会以 anchor_not_unique 拒绝
        original = (root / fix.path).read_text(encoding="utf-8")
        assert original.count(fix.old_content) == 1, f"{spec.id} oracle 锚点不唯一"

        ws.write_file(fix.path, original.replace(fix.old_content, fix.new_content, 1))
        result = _FixtureTestRunner(ws).run(spec.test_paths)

        assert result.exit_code == 0, f"{spec.id} 修复后测试应当通过"
        ws.cleanup()

    @pytest.mark.parametrize("spec", FIXTURES, ids=lambda s: s.id)
    def test_oracle_fix_changes_behaviour(self, spec: FixtureSpec, tmp_path: Path) -> None:
        """oracle 补丁不能是空操作。"""
        fix = spec.oracle_fix
        assert fix.old_content != fix.new_content
        assert fix.old_content.strip()


# ------------------------------------------------------------------ materialize
class TestMaterialize:
    def test_creates_git_repo(self, tmp_path: Path) -> None:
        spec = get_fixture("L1_single_file_logic")
        root = materialize(spec, tmp_path)

        assert (root / ".git").exists()
        assert (root / "calc.py").exists()
        assert (root / "tests" / "test_calc.py").exists()

    def test_has_initial_commit(self, tmp_path: Path) -> None:
        spec = get_fixture("L1_single_file_logic")
        root = materialize(spec, tmp_path)
        ws = _open(root)
        assert ws.base_commit()
        assert len(ws.base_commit()) == 40

    def test_refuses_to_overwrite(self, tmp_path: Path) -> None:
        spec = get_fixture("L1_single_file_logic")
        materialize(spec, tmp_path)
        with pytest.raises(FileExistsError):
            materialize(spec, tmp_path)

    def test_files_written_with_lf(self, tmp_path: Path) -> None:
        """必须用 LF 写入——否则 CRLF 会让锚点匹配失败。"""
        spec = get_fixture("L1_single_file_logic")
        root = materialize(spec, tmp_path)
        raw = (root / "calc.py").read_bytes()
        assert b"\r\n" not in raw


# ------------------------------------------------------------------ 判据
class TestJudgeLocalization:
    def test_correct_when_file_and_symbol_present(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert judge_localization("根因在 calc.py 的 add 函数", spec) is True

    def test_missing_symbol(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert judge_localization("根因在 calc.py 里", spec) is False

    def test_missing_file(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert judge_localization("根因在 add 函数", spec) is False

    def test_empty_conclusion(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert judge_localization("", spec) is False

    def test_case_insensitive(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        assert judge_localization("根因在 CALC.PY 的 ADD", spec) is True

    def test_wrong_file_rejected(self) -> None:
        spec = get_fixture("L3_cross_file_call")
        assert judge_localization("根因在 repo.py 的 fetch_user", spec) is False


class TestJudgeFirstPatchSuccess:
    def test_no_iterations(self) -> None:
        assert judge_first_patch_success([]) is False

    def test_patch_applied_and_tests_pass(self) -> None:
        from repopilot.orchestrator.pipeline import IterationRecord

        record = IterationRecord(
            index=1,
            fix=FixResult(
                summary="",
                patches_applied=1,
                patches_rejected=0,
                changed_files=["a.py"],
                stop_reason=StopReason.COMPLETED,
                steps=1,
            ),
            verify=VerifyResult(passed=True, exit_code=0),
        )
        assert judge_first_patch_success([record]) is True

    def test_patch_applied_but_tests_fail(self) -> None:
        from repopilot.orchestrator.pipeline import IterationRecord

        record = IterationRecord(
            index=1,
            fix=FixResult(
                summary="",
                patches_applied=1,
                patches_rejected=0,
                changed_files=["a.py"],
                stop_reason=StopReason.COMPLETED,
                steps=1,
            ),
            verify=VerifyResult(passed=False, exit_code=1),
        )
        assert judge_first_patch_success([record]) is False

    def test_no_patch_applied(self) -> None:
        from repopilot.orchestrator.pipeline import IterationRecord

        record = IterationRecord(
            index=1,
            fix=FixResult(
                summary="",
                patches_applied=0,
                patches_rejected=0,
                changed_files=[],
                stop_reason=StopReason.COMPLETED,
                steps=1,
            ),
            verify=VerifyResult(passed=True, exit_code=0),
        )
        assert judge_first_patch_success([record]) is False


# ------------------------------------------------------------------ 报告
def make_metrics(
    *,
    localization: bool = True,
    first_patch: bool = True,
    e2e: bool = True,
    cost: float = 0.1,
    tier_breach: float = 0.0,
    llm_calls: int = 10,
) -> TaskMetrics:
    return TaskMetrics(
        fixture_id="x",
        difficulty="L1",
        localization_correct=localization,
        first_patch_success=first_patch,
        e2e_success=e2e,
        iterations=1,
        llm_calls=llm_calls,
        cost_cny=cost,
        tier_breach_ratio=tier_breach,
        duration_s=1.0,
        stop_reason="completed",
    )


class TestEvalReport:
    def test_empty_report(self) -> None:
        report = EvalReport()
        assert len(report) == 0
        assert report.localization_rate == 0.0
        assert report.passed() is False

    def test_all_pass(self) -> None:
        report = EvalReport(metrics=tuple(make_metrics() for _ in range(5)))
        assert report.localization_rate == 1.0
        assert report.first_patch_rate == 1.0
        assert report.e2e_rate == 1.0
        assert report.passed() is True

    def test_localization_below_threshold(self) -> None:
        metrics = [make_metrics(localization=i < 3) for i in range(5)]
        report = EvalReport(metrics=tuple(metrics))
        assert report.localization_rate == pytest.approx(0.6)
        assert report.passed() is False

    def test_tier_breach_weighted_by_calls(self) -> None:
        """越档率按调用数加权，不是按任务平均。"""
        metrics = [
            make_metrics(tier_breach=1.0, llm_calls=10),
            make_metrics(tier_breach=0.0, llm_calls=90),
        ]
        report = EvalReport(metrics=tuple(metrics))
        assert report.tier_breach_rate == pytest.approx(0.1)

    def test_tier_breach_over_threshold_fails(self) -> None:
        report = EvalReport(metrics=tuple(make_metrics(tier_breach=0.5) for _ in range(3)))
        assert report.passed() is False

    def test_cost_over_threshold_fails(self) -> None:
        report = EvalReport(metrics=(make_metrics(cost=10.0),))
        assert report.passed() is False

    def test_max_and_total_cost(self) -> None:
        report = EvalReport(
            metrics=(make_metrics(cost=0.1), make_metrics(cost=0.3)),
        )
        assert report.max_cost_cny == pytest.approx(0.3)
        assert report.total_cost_cny == pytest.approx(0.4)

    def test_render_contains_sections(self) -> None:
        report = EvalReport(metrics=(make_metrics(),), model="qwen3.7-flash")
        markdown = report.render()
        assert "Phase 1 端到端评测报告" in markdown
        assert "逐题结果" in markdown
        assert "指标与达标线" in markdown
        assert "判定" in markdown
        assert "qwen3.7-flash" in markdown

    def test_as_row_has_all_headers(self) -> None:
        row = make_metrics().as_row()
        for key in ("fixture", "难度", "定位", "补丁一次成功", "端到端", "迭代", "成本(¥)"):
            assert key in row


class TestDecisionTree:
    def test_all_pass_keeps_current_model(self) -> None:
        """全部达标时的动作是「保持当前模型」，**不是**建议换更大模型。

        这条文案承载决策意图：达标后换 qwen4-max 会让成本翻倍而收益未知，
        属于典型的"指标好看但工程上亏本"。
        """
        report = EvalReport(metrics=tuple(make_metrics() for _ in range(5)))
        action = apply_decision_tree(report)
        assert "保持当前模型" in action
        assert "qwen4-max" not in action

    def test_mid_localization_recommends_stage_routing(self) -> None:
        metrics = [make_metrics(localization=i < 3) for i in range(5)]
        report = EvalReport(metrics=tuple(metrics))
        action = apply_decision_tree(report)
        assert "qwen4-max" in action
        assert "plan" in action

    def test_low_localization_recommends_global_switch(self) -> None:
        metrics = [make_metrics(localization=i < 2) for i in range(5)]
        report = EvalReport(metrics=tuple(metrics))
        action = apply_decision_tree(report)
        assert "全局切" in action
        assert "Phase 0" in action

    def test_tier_breach_recommends_fixing_trimming(self) -> None:
        report = EvalReport(metrics=tuple(make_metrics(tier_breach=0.5) for _ in range(3)))
        action = apply_decision_tree(report)
        assert "裁剪" in action

    def test_low_first_patch_rate_mentions_feedback(self) -> None:
        metrics = [make_metrics(first_patch=i < 2) for i in range(5)]
        report = EvalReport(metrics=tuple(metrics))
        action = apply_decision_tree(report)
        assert "补丁一次成功率" in action

    def test_thresholds_match_plan(self) -> None:
        """阈值必须与 docs/DEVELOPMENT_PLAN.md 步骤 1.9 一致。"""
        assert THRESHOLDS["localization_rate"] == 0.70
        assert THRESHOLDS["first_patch_rate"] == 0.60
        assert THRESHOLDS["e2e_rate"] == 0.60
        assert THRESHOLDS["tier_breach_rate"] == 0.10
        assert THRESHOLDS["max_task_cost_cny"] == 5.0


# ------------------------------------------------------------------ Oracle 与 runner
class TestOracleLLM:
    def test_script_covers_four_calls(self) -> None:
        llm = OracleLLM(get_fixture("L1_single_file_logic"))
        assert len(llm._script) == 4

    def test_patch_uses_oracle_fix(self) -> None:
        spec = get_fixture("L1_single_file_logic")
        llm = OracleLLM(spec)
        patch_response = llm._script[2]
        assert patch_response.tool_calls
        call = patch_response.tool_calls[0]
        assert call.name == "apply_patch"
        assert call.arguments["path"] == spec.oracle_fix.path
        assert call.arguments["old_content"] == spec.oracle_fix.old_content

    def test_conclusion_mentions_target(self) -> None:
        spec = get_fixture("L3_cross_file_call")
        llm = OracleLLM(spec)
        conclusion = llm._script[0].content
        assert judge_localization(conclusion, spec) is True

    def test_build_oracle_llm(self) -> None:
        assert isinstance(build_oracle_llm(get_fixture("L1_single_file_logic")), OracleLLM)


class TestEvalRunnerDryRun:
    async def test_single_fixture_full_marks(
        self, tmp_path: Path, assembler: ContextAssembler
    ) -> None:
        spec = get_fixture("L1_single_file_logic")
        runner = EvalRunner(
            llm_factory=build_oracle_llm,
            assembler=assembler,
            workdir=tmp_path / "repos",
        )

        metrics = await runner.run_fixture(spec)

        assert metrics.localization_correct is True
        assert metrics.first_patch_success is True
        assert metrics.e2e_success is True
        assert metrics.iterations == 1
        assert metrics.stop_reason == str(StopReason.COMPLETED)
        assert metrics.tier_breach_ratio == 0.0

    async def test_all_fixtures_pass_dry_run(
        self, tmp_path: Path, assembler: ContextAssembler
    ) -> None:
        """oracle 必须满分——否则是评测器或 fixture 的 bug。"""
        runner = EvalRunner(
            llm_factory=build_oracle_llm,
            assembler=assembler,
            workdir=tmp_path / "repos",
        )

        report = await runner.run_all(model="oracle", notes="dry-run")

        assert len(report) == 5
        assert report.passed() is True
        assert report.localization_rate == 1.0
        assert report.first_patch_rate == 1.0
        assert report.e2e_rate == 1.0

    async def test_workspace_cleaned_up(self, tmp_path: Path, assembler: ContextAssembler) -> None:
        """评测不得留下僵尸仓库（owns_directory=False，目录由 tmp_path 托管）。"""
        spec = get_fixture("L2_boundary_condition")
        runner = EvalRunner(
            llm_factory=build_oracle_llm,
            assembler=assembler,
            workdir=tmp_path / "repos",
        )
        await runner.run_fixture(spec)
        assert (tmp_path / "repos" / spec.id).exists()

    async def test_registry_default_built(
        self, tmp_path: Path, assembler: ContextAssembler
    ) -> None:
        runner = EvalRunner(
            llm_factory=build_oracle_llm,
            assembler=assembler,
            workdir=tmp_path / "repos",
        )
        assert runner.registry is not None
        assert len(runner.registry) == len(build_default_registry())
