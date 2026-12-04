"""迭代控制与测试反馈测试。

覆盖步骤 1.7 验证要求：迭代上限生效、无进展提前退出、成本预算停止。
"""

from __future__ import annotations

import pytest

from repopilot.domain.types import StopReason
from repopilot.orchestrator.iteration import IterationController, build_test_feedback
from repopilot.orchestrator.phases import VerifyResult
from repopilot.runtime.budget import Budget
from repopilot.runtime.guard import ProgressGuard


def make_controller(
    *,
    max_iterations: int = 3,
    patience: int = 2,
    limit_cny: float = 5.0,
) -> IterationController:
    return IterationController(
        max_iterations=max_iterations,
        budget=Budget(limit_cny=limit_cny),
        patience=patience,
    )


class TestConfig:
    def test_max_iterations_below_one_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_iterations"):
            make_controller(max_iterations=0)

    def test_progress_guard_created(self) -> None:
        controller = make_controller(patience=3)
        assert isinstance(controller.progress_guard, ProgressGuard)


class TestCheckBeforeIteration:
    def test_first_iteration_allowed(self) -> None:
        assert make_controller(max_iterations=3).check_before_iteration(1) is None

    def test_within_limit_allowed(self) -> None:
        assert make_controller(max_iterations=3).check_before_iteration(3) is None

    def test_beyond_limit_stops(self) -> None:
        assert make_controller(max_iterations=3).check_before_iteration(4) == StopReason.MAX_STEPS

    def test_budget_exhausted_stops(self) -> None:
        controller = make_controller(limit_cny=0.0)
        assert controller.check_before_iteration(1) == StopReason.BUDGET_EXCEEDED

    def test_budget_ok_allows(self) -> None:
        controller = make_controller(limit_cny=5.0)
        assert controller.check_before_iteration(1) is None


class TestCheckAfterIteration:
    def test_tests_passed_completes(self) -> None:
        controller = make_controller()
        result = controller.check_after_iteration(
            index=1,
            tests_passed=True,
            tests_passed_count=2,
            tests_failed_count=0,
            patch_applied=True,
            tests_ran=True,
        )
        assert result == StopReason.COMPLETED

    def test_tests_not_run_stops_with_error(self) -> None:
        """测试没跑起来就继续迭代没有意义——只会重复同样的失败。"""
        controller = make_controller()
        result = controller.check_after_iteration(
            index=1,
            tests_passed=False,
            tests_passed_count=None,
            tests_failed_count=None,
            patch_applied=True,
            tests_ran=False,
        )
        assert result == StopReason.ERROR

    def test_no_progress_after_patience(self) -> None:
        controller = make_controller(max_iterations=10, patience=2)
        # 第 1 轮：基线
        assert (
            controller.check_after_iteration(
                index=1,
                tests_passed=False,
                tests_passed_count=0,
                tests_failed_count=2,
                patch_applied=True,
                tests_ran=True,
            )
            is None
        )
        # 第 2 轮：无改善
        assert (
            controller.check_after_iteration(
                index=2,
                tests_passed=False,
                tests_passed_count=0,
                tests_failed_count=2,
                patch_applied=True,
                tests_ran=True,
            )
            is None
        )
        # 第 3 轮：连续 2 轮无进展
        assert (
            controller.check_after_iteration(
                index=3,
                tests_passed=False,
                tests_passed_count=0,
                tests_failed_count=2,
                patch_applied=True,
                tests_ran=True,
            )
            == StopReason.NO_PROGRESS
        )

    def test_progress_resets_patience(self) -> None:
        controller = make_controller(max_iterations=10, patience=2)
        controller.check_after_iteration(
            index=1,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=False,
            tests_ran=True,
        )
        controller.check_after_iteration(
            index=2,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=False,
            tests_ran=True,
        )
        # 第 3 轮有改善（失败数减少）
        assert (
            controller.check_after_iteration(
                index=3,
                tests_passed=False,
                tests_passed_count=1,
                tests_failed_count=1,
                patch_applied=True,
                tests_ran=True,
            )
            is None
        )

    def test_max_iterations_reached(self) -> None:
        controller = make_controller(max_iterations=2, patience=10)
        controller.check_after_iteration(
            index=1,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=True,
            tests_ran=True,
        )
        result = controller.check_after_iteration(
            index=2,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=True,
            tests_ran=True,
        )
        assert result == StopReason.MAX_STEPS

    def test_budget_exhausted_after_iteration(self) -> None:
        controller = make_controller(max_iterations=10, patience=10, limit_cny=0.0005)
        controller.budget.spent_cny = 1.0
        result = controller.check_after_iteration(
            index=1,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=True,
            tests_ran=True,
        )
        assert result == StopReason.BUDGET_EXCEEDED

    def test_hint_available(self) -> None:
        controller = make_controller(patience=1)
        controller.check_after_iteration(
            index=1,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=False,
            tests_ran=True,
        )
        controller.check_after_iteration(
            index=2,
            tests_passed=False,
            tests_passed_count=0,
            tests_failed_count=2,
            patch_applied=False,
            tests_ran=True,
        )
        assert "无进展" in controller.hint()


class TestBuildTestFeedback:
    def test_contains_stats_and_failures(self) -> None:
        verify = VerifyResult(
            passed=False,
            exit_code=1,
            tests_total=2,
            tests_passed=1,
            tests_failed=1,
            failures=[{"test_id": "tests/test_calc.py::test_add", "message": "assert 1 == 3"}],
            output="E   assert -1 == 3",
        )
        feedback = build_test_feedback(verify, iteration=1)

        assert "第 1 轮测试未通过" in feedback
        assert "退出码 1" in feedback
        assert "共 2 个用例" in feedback
        assert "test_add" in feedback
        assert "assert 1 == 3" in feedback

    def test_requires_rereading_files(self) -> None:
        """必须明确要求重新读文件——模型最容易凭记忆重试同一个补丁。"""
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=1)
        feedback = build_test_feedback(verify, iteration=2)
        assert "read_file" in feedback
        assert "不要凭记忆假设" in feedback

    def test_warns_against_repeating_same_patch(self) -> None:
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=1)
        feedback = build_test_feedback(verify, iteration=1)
        assert "不要重复提交与上一轮相同的 old_content" in feedback

    def test_tool_error_branch(self) -> None:
        verify = VerifyResult(passed=False, exit_code=-1, error="pytest 未安装")
        feedback = build_test_feedback(verify, iteration=1)
        assert "测试工具执行失败" in feedback
        assert "pytest 未安装" in feedback

    def test_failures_capped(self) -> None:
        failures = [{"test_id": f"t{i}", "message": "boom"} for i in range(30)]
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=30, failures=failures)
        feedback = build_test_feedback(verify, iteration=1)
        assert "另有 20 个失败未列出" in feedback

    def test_output_tail_included(self) -> None:
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=1, output="x" * 5000)
        feedback = build_test_feedback(verify, iteration=1)
        assert "测试输出尾部" in feedback
        assert len(feedback) < 6000

    def test_no_output_no_block(self) -> None:
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=1, output="")
        feedback = build_test_feedback(verify, iteration=1)
        assert "测试输出尾部" not in feedback

    def test_feedback_is_deterministic(self) -> None:
        verify = VerifyResult(passed=False, exit_code=1, tests_failed=1, output="boom")
        assert build_test_feedback(verify, iteration=1) == build_test_feedback(verify, iteration=1)
