"""停止条件守卫测试：重复动作检测与无进展检测。

依据 SWE-agent 论文数据：
- 「反复试错同一片段」是主要失败模式之一
- 失败轨迹成本是成功的 2 倍 → 尽早发现卡死并退出
- 失败一次后成功率 90.5% → 57.2% → 阈值取 2
"""

from __future__ import annotations

import pytest

from repopilot.domain.types import StopReason
from repopilot.runtime.guard import ActionGuard, ProgressGuard, _action_fingerprint


class TestActionFingerprint:
    def test_same_tool_same_args_same_fingerprint(self) -> None:
        a = _action_fingerprint("read_file", {"path": "a.py", "start_line": 1})
        b = _action_fingerprint("read_file", {"path": "a.py", "start_line": 1})
        assert a == b

    def test_key_order_does_not_matter(self) -> None:
        a = _action_fingerprint("read_file", {"path": "a.py", "start_line": 1})
        b = _action_fingerprint("read_file", {"start_line": 1, "path": "a.py"})
        assert a == b

    def test_different_args_different_fingerprint(self) -> None:
        a = _action_fingerprint("read_file", {"path": "a.py"})
        b = _action_fingerprint("read_file", {"path": "b.py"})
        assert a != b

    def test_different_tool_different_fingerprint(self) -> None:
        a = _action_fingerprint("read_file", {"path": "a.py"})
        b = _action_fingerprint("search_code", {"path": "a.py"})
        assert a != b

    def test_non_serializable_args_do_not_crash(self) -> None:
        """参数无法 JSON 序列化时降级为 str，不抛异常。"""

        class Weird:
            def __repr__(self) -> str:
                return "weird"

        fp = _action_fingerprint("x", {"obj": Weird()})
        assert isinstance(fp, str)
        assert len(fp) == 16

    def test_fingerprint_is_stable_length(self) -> None:
        fp = _action_fingerprint("read_file", {"path": "a.py"})
        assert len(fp) == 16


class TestActionGuard:
    def test_threshold_below_two_rejected(self) -> None:
        with pytest.raises(ValueError, match="repeat_threshold"):
            ActionGuard(repeat_threshold=1)

    def test_first_call_does_not_trigger(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        assert guard.observe("read_file", {"path": "a.py"}) is None

    def test_second_identical_call_intervenes_without_stopping(self) -> None:
        """第二次相同动作只**干预**：阶段必须继续，否则干预提示送不到模型。"""
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        signal = guard.observe("read_file", {"path": "a.py"})
        assert signal is not None
        assert signal.count == 2
        assert signal.hard_stop is False

    def test_third_identical_call_hard_stops(self) -> None:
        """第三次相同动作才终止：从"提醒"到"强制退出"留一次纠正机会。"""
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        assert guard.observe("read_file", {"path": "a.py"}).hard_stop is False
        signal = guard.observe("read_file", {"path": "a.py"})
        assert signal is not None
        assert signal.count == 3
        assert signal.hard_stop is True

    def test_hard_stop_threshold_must_exceed_repeat_threshold(self) -> None:
        with pytest.raises(ValueError, match="hard_stop_threshold"):
            ActionGuard(repeat_threshold=3, hard_stop_threshold=3)

    def test_hard_stop_defaults_to_repeat_plus_one(self) -> None:
        guard = ActionGuard(repeat_threshold=4)
        assert guard.observe("list_files", {}) is None  # count=1
        assert guard.observe("list_files", {}) is None  # count=2
        assert guard.observe("list_files", {}) is None  # count=3
        assert guard.observe("list_files", {}).hard_stop is False  # count=4 = 干预阈值
        assert guard.observe("list_files", {}).hard_stop is True  # count=5 = 硬阈值

    def test_state_version_change_resets_repeat_detection(self) -> None:
        """改动工作区之后再读同一文件，是**新动作**，不是卡死。

        真实评测里模型"读文件 → 改文件 → 再读同一文件确认"被旧实现
        判成重复并直接终止阶段（见 docs/PHASE4_PLAN.md 缺陷 1）。
        """
        guard = ActionGuard(repeat_threshold=2)
        assert guard.observe("read_file", {"path": "a.py"}, state_version=0) is None
        assert guard.observe("read_file", {"path": "a.py"}, state_version=1) is None
        assert guard.observe("read_file", {"path": "a.py"}, state_version=2) is None

    def test_same_state_version_still_detects_stuck_loop(self) -> None:
        """工作区没变时反复读同一文件，仍然要检出（不能因版本机制失效）。"""
        guard = ActionGuard(repeat_threshold=2)
        for _ in range(2):
            guard.observe("read_file", {"path": "a.py"}, state_version=3)
        signal = guard.observe("read_file", {"path": "a.py"}, state_version=3)
        assert signal is not None
        assert signal.hard_stop is True

    def test_different_args_do_not_trigger(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        assert guard.observe("read_file", {"path": "b.py"}) is None

    def test_different_tool_does_not_trigger(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        assert guard.observe("search_code", {"path": "a.py"}) is None

    def test_threshold_three_needs_four_calls_to_stop(self) -> None:
        guard = ActionGuard(repeat_threshold=3)
        assert guard.observe("list_files", {}) is None
        assert guard.observe("list_files", {}) is None
        assert guard.observe("list_files", {}).hard_stop is False  # 达干预阈值
        assert guard.observe("list_files", {}).hard_stop is True  # 达硬阈值

    def test_intervention_count_increments(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        guard.observe("read_file", {"path": "a.py"})
        assert guard.interventions == 1

    def test_count_for_tracks_occurrences(self) -> None:
        guard = ActionGuard(repeat_threshold=5)
        guard.observe("read_file", {"path": "a.py"})
        guard.observe("read_file", {"path": "a.py"})
        assert guard.count_for("read_file", {"path": "a.py"}) == 2
        assert guard.count_for("read_file", {"path": "b.py"}) == 0

    def test_intervention_hint_names_tool_and_count(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        guard.observe("read_file", {"path": "a.py"})
        hint = guard.intervention_hint("read_file", {"path": "a.py"})

        assert "read_file" in hint
        assert "2" in hint
        # 必须给出替代方向，而不只是「你重复了」
        assert "换一个做法" in hint

    def test_reset_clears_history(self) -> None:
        guard = ActionGuard(repeat_threshold=2)
        guard.observe("read_file", {"path": "a.py"})
        guard.reset()
        assert guard.count_for("read_file", {"path": "a.py"}) == 0
        assert guard.observe("read_file", {"path": "a.py"}) is None

    def test_window_size_does_not_evict_counts(self) -> None:
        """计数是累计的，刻意不随窗口回收。

        重复动作跨窗口仍然是同一个动作——如果回收计数，
        模型只要交替调用两个相同动作就能绕过检测。
        """
        guard = ActionGuard(repeat_threshold=100, window_size=2)
        for i in range(5):
            guard.observe("list_files", {"i": i})
        assert guard.count_for("list_files", {"i": 0}) == 1
        assert guard.count_for("list_files", {"i": 4}) == 1

    def test_alternating_actions_still_detected(self) -> None:
        """交替调用两个相同动作不能绕过检测。"""
        guard = ActionGuard(repeat_threshold=2)
        assert guard.observe("read_file", {"path": "a.py"}) is None
        assert guard.observe("read_file", {"path": "b.py"}) is None
        signal = guard.observe("read_file", {"path": "a.py"})
        assert signal is not None
        assert signal.count == 2
        assert signal.hard_stop is False


class TestProgressGuard:
    def test_patience_below_one_rejected(self) -> None:
        with pytest.raises(ValueError, match="patience"):
            ProgressGuard(patience=0)

    def test_first_observation_is_baseline(self) -> None:
        guard = ProgressGuard(patience=2)
        result = guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=1)
        assert result is None
        assert guard.no_progress_rounds == 0

    def test_more_passed_counts_as_progress(self) -> None:
        guard = ProgressGuard(patience=2)
        guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=1)
        result = guard.observe(tests_passed=4, tests_failed=2, patch_applied=False, iteration=2)
        assert result is None
        assert guard.no_progress_rounds == 0

    def test_fewer_failed_counts_as_progress(self) -> None:
        guard = ProgressGuard(patience=2)
        guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=1)
        result = guard.observe(tests_passed=3, tests_failed=1, patch_applied=False, iteration=2)
        assert result is None
        assert guard.no_progress_rounds == 0

    def test_patch_success_after_failure_counts_as_progress(self) -> None:
        guard = ProgressGuard(patience=2)
        guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=1)
        result = guard.observe(tests_passed=3, tests_failed=2, patch_applied=True, iteration=2)
        assert result is None
        assert guard.no_progress_rounds == 0

    def test_no_improvement_triggers_after_patience(self) -> None:
        guard = ProgressGuard(patience=2)
        guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=1)
        assert (
            guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=2) is None
        )
        result = guard.observe(tests_passed=3, tests_failed=2, patch_applied=False, iteration=3)
        assert result == StopReason.NO_PROGRESS
        assert guard.no_progress_rounds == 2

    def test_regression_counts_as_no_progress(self) -> None:
        """指标变差也算无进展——不能因为「有变化」就继续烧预算。"""
        guard = ProgressGuard(patience=1)
        guard.observe(tests_passed=5, tests_failed=0, patch_applied=True, iteration=1)
        result = guard.observe(tests_passed=4, tests_failed=1, patch_applied=False, iteration=2)
        assert result == StopReason.NO_PROGRESS

    def test_progress_resets_no_progress_counter(self) -> None:
        guard = ProgressGuard(patience=3)
        guard.observe(tests_passed=1, tests_failed=5, patch_applied=False, iteration=1)
        guard.observe(tests_passed=1, tests_failed=5, patch_applied=False, iteration=2)
        assert guard.no_progress_rounds == 1
        guard.observe(tests_passed=2, tests_failed=5, patch_applied=False, iteration=3)
        assert guard.no_progress_rounds == 0

    def test_none_metrics_treated_conservatively(self) -> None:
        """测试数据不可得（None）时不能被当成改善。"""
        guard = ProgressGuard(patience=1)
        guard.observe(tests_passed=None, tests_failed=None, patch_applied=False, iteration=1)
        result = guard.observe(
            tests_passed=None, tests_failed=None, patch_applied=False, iteration=2
        )
        assert result == StopReason.NO_PROGRESS

    def test_history_records_improved_flag(self) -> None:
        guard = ProgressGuard(patience=5)
        guard.observe(tests_passed=1, tests_failed=3, patch_applied=False, iteration=1)
        guard.observe(tests_passed=2, tests_failed=3, patch_applied=False, iteration=2)
        history = guard.history
        assert len(history) == 2
        assert history[0]["improved"] is False
        assert history[1]["improved"] is True

    def test_hint_mentions_rounds_and_metrics(self) -> None:
        guard = ProgressGuard(patience=1)
        guard.observe(tests_passed=1, tests_failed=3, patch_applied=False, iteration=1)
        guard.observe(tests_passed=1, tests_failed=3, patch_applied=False, iteration=2)
        hint = guard.hint()

        assert "无进展" in hint
        assert "通过" in hint
        assert "失败" in hint

    def test_hint_without_history(self) -> None:
        guard = ProgressGuard(patience=2)
        assert "无进展" in guard.hint()

    def test_reset_clears_state(self) -> None:
        guard = ProgressGuard(patience=1)
        guard.observe(tests_passed=1, tests_failed=3, patch_applied=False, iteration=1)
        guard.reset()
        assert guard.no_progress_rounds == 0
        assert guard.history == []
        # 重置后第一次观察重新作为基线
        assert (
            guard.observe(tests_passed=1, tests_failed=3, patch_applied=False, iteration=2) is None
        )
