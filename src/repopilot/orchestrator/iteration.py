"""迭代控制：什么时候继续修，什么时候承认失败。

**为什么需要提前退出**（SWE-agent 论文数据）：
- 失败轨迹均值 $2.52 / 21 步，成功轨迹中位 $1.21 / 12 步——
  **失败轨迹成本是成功的 2 倍**。
- 论文推断「加大预算不是解法，早失败早退出才是」。

因此本模块的目标是**尽早发现修不好并停下**，而不是烧完 ``max_iterations``。

**停止条件**（任一满足即停）：

1. 测试全通过 → ``COMPLETED``
2. 达到 ``max_iterations`` → ``MAX_STEPS``
3. 连续 ``patience`` 轮无进展 → ``NO_PROGRESS``
4. 成本预算耗尽 → ``BUDGET_EXCEEDED``
5. 测试根本没跑起来（工具失败）→ ``ERROR``（继续迭代没有意义）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from repopilot.domain.types import StopReason
from repopilot.exceptions import BudgetExceededError
from repopilot.logging import get_logger
from repopilot.runtime.budget import Budget
from repopilot.runtime.guard import ProgressGuard

__all__ = ["IterationController", "build_test_feedback"]

logger = get_logger(__name__)

# 反馈里最多列出的失败用例数（避免把上下文撑爆）
_MAX_FEEDBACK_FAILURES = 10
# 反馈里附带的测试输出尾部字符数
_MAX_FEEDBACK_OUTPUT_CHARS = 1_500


@dataclass
class IterationController:
    """迭代控制器。"""

    max_iterations: int
    budget: Budget
    patience: int = 2
    progress_guard: ProgressGuard | None = None

    def __post_init__(self) -> None:
        if self.max_iterations < 1:
            raise ValueError("max_iterations 必须 ≥ 1")
        if self.progress_guard is None:
            self.progress_guard = ProgressGuard(patience=self.patience)

    def check_before_iteration(self, index: int) -> StopReason | None:
        """迭代开始前检查：轮数上限与预算。

        Args:
            index: 即将开始的迭代序号（从 1 开始）。

        Returns:
            需要停止时返回停止原因，否则 None。
        """
        if index > self.max_iterations:
            return StopReason.MAX_STEPS
        try:
            self.budget.check(scope="iteration")
        except BudgetExceededError:
            return StopReason.BUDGET_EXCEEDED
        return None

    def check_after_iteration(
        self,
        *,
        index: int,
        tests_passed: bool,
        tests_passed_count: int | None,
        tests_failed_count: int | None,
        patch_applied: bool,
        tests_ran: bool,
    ) -> StopReason | None:
        """一轮迭代结束后检查是否继续。

        Returns:
            需要停止时返回停止原因，否则 None。
        """
        if tests_passed:
            return StopReason.COMPLETED

        if not tests_ran:
            # 测试没跑起来（工具失败 / 超时）：再迭代也只是重复同样的失败
            return StopReason.ERROR

        assert self.progress_guard is not None
        no_progress = self.progress_guard.observe(
            tests_passed=tests_passed_count,
            tests_failed=tests_failed_count,
            patch_applied=patch_applied,
            iteration=index,
        )
        if no_progress is not None:
            return no_progress

        if index >= self.max_iterations:
            return StopReason.MAX_STEPS

        try:
            self.budget.check(scope="iteration")
        except BudgetExceededError:
            return StopReason.BUDGET_EXCEEDED

        return None

    def hint(self) -> str:
        """无进展时的说明（给开发者与报告）。"""
        assert self.progress_guard is not None
        return self.progress_guard.hint()


def build_test_feedback(verify: Any, *, iteration: int) -> str:
    """把测试失败结果提炼成给下一轮 fix 的结构化反馈。

    **为什么必须结构化**（SWE-agent 论文）：编辑失败一次后成功率从 90.5%
    掉到 57.2%，清晰的失败反馈是防 cascading edits 的关键。
    只说「测试没过」模型只会重复同样的补丁。

    **必须显式要求重新读取文件**：模型最容易犯的错是凭记忆重试同一个
    old_content，而文件可能已经被上一轮改过。
    """
    parts: list[str] = [f"## 第 {iteration} 轮测试未通过", ""]

    if getattr(verify, "error", None):
        parts.extend(
            [
                f"测试工具执行失败：{verify.error}",
                "",
                "这通常是环境问题而不是补丁问题。请先确认补丁本身没有语法错误。",
            ]
        )
        return "\n".join(parts)

    total = getattr(verify, "tests_total", None)
    passed = getattr(verify, "tests_passed", None)
    failed = getattr(verify, "tests_failed", None)
    stats = f"退出码 {verify.exit_code}"
    if total is not None:
        stats += f"，共 {total} 个用例，通过 {passed}，失败 {failed}"
    parts.extend([f"结果：{stats}", ""])

    failures = getattr(verify, "failures", None) or []
    if failures:
        parts.append("失败用例：")
        for failure in failures[:_MAX_FEEDBACK_FAILURES]:
            test_id = failure.get("test_id", "?")
            message = failure.get("message", "")
            parts.append(f"- `{test_id}`：{message}" if message else f"- `{test_id}`")
        if len(failures) > _MAX_FEEDBACK_FAILURES:
            parts.append(f"- （另有 {len(failures) - _MAX_FEEDBACK_FAILURES} 个失败未列出）")
        parts.append("")

    output = getattr(verify, "output", "") or ""
    if output.strip():
        tail = output[-_MAX_FEEDBACK_OUTPUT_CHARS:]
        parts.extend(["测试输出尾部：", "```", tail.strip(), "```", ""])

    parts.extend(
        [
            "下一步要求：",
            "1. **先 read_file 重新读取相关文件的当前内容**——不要凭记忆假设。",
            "2. 根据失败信息判断是补丁没生效、补丁改错了位置，还是引入了新问题。",
            "3. 只做最小必要修改；不要重复提交与上一轮相同的 old_content。",
        ]
    )
    return "\n".join(parts)
