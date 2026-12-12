"""评测指标与量化判定。

**为什么必须量化**（Phase 0 风险 R20）：``qwen3.7-flash`` 官方明确标注
「不适合超高难度推理、大型软件工程、长周期复杂 Agent 任务」，而本项目正是
此类任务。靠感觉判断「好像能修」会掩盖核心假设不成立的事实。

**判定标准与决策树**来自 ``docs/DEVELOPMENT_PLAN.md`` 步骤 1.9，
本模块把它变成可执行代码——文档里的表如果不落到代码，迟早会漂移。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from repopilot.eval.fixtures import FixtureSpec

__all__ = [
    "DECISION_TABLE",
    "THRESHOLDS",
    "EvalReport",
    "TaskMetrics",
    "apply_decision_tree",
    "judge_first_patch_success",
    "judge_localization",
]

# 达标线（与 docs/DEVELOPMENT_PLAN.md 步骤 1.9 一致）
THRESHOLDS: dict[str, float] = {
    "localization_rate": 0.70,
    "first_patch_rate": 0.60,
    "e2e_rate": 0.60,
    "tier_breach_rate": 0.10,
    "max_task_cost_cny": 5.0,
}

# 决策树：观察 → 动作
DECISION_TABLE: tuple[tuple[str, str], ...] = (
    ("全部达标", "保持当前模型，进入下一阶段（不要为了「更稳」换更大模型：成本翻倍而收益未知）"),
    (
        "定位正确率 50%–70%",
        "改 plan / fix 阶段用 qwen4-max，其余用 flash（D20 阶段级模型路由），复测同一批 fixture",
    ),
    (
        "定位正确率 < 50% 或补丁一次成功率 < 40%",
        "全局切 qwen4-max 复测；若仍不达标 → 回到 Phase 0 重新评估范围，不要靠堆功能掩盖",
    ),
    ("越档率 > 10%", "先修上下文裁剪（这是工程问题，不是模型问题），再复测"),
)


@dataclass(frozen=True)
class TaskMetrics:
    """单个 fixture 的评测结果。"""

    fixture_id: str
    difficulty: str
    localization_correct: bool
    first_patch_success: bool
    e2e_success: bool
    iterations: int
    llm_calls: int
    cost_cny: float
    tier_breach_ratio: float
    duration_s: float
    stop_reason: str
    error: str | None = None

    def as_row(self) -> dict[str, Any]:
        """转成表格行（用于报告与 JSON 导出）。"""
        return {
            "fixture": self.fixture_id,
            "难度": self.difficulty,
            "定位": "✓" if self.localization_correct else "✗",
            "补丁一次成功": "✓" if self.first_patch_success else "✗",
            "端到端": "✓" if self.e2e_success else "✗",
            "迭代": self.iterations,
            "LLM 调用": self.llm_calls,
            "成本(¥)": round(self.cost_cny, 4),
            "越档率": round(self.tier_breach_ratio, 4),
            "耗时(s)": round(self.duration_s, 1),
            "停止原因": self.stop_reason,
        }


@dataclass(frozen=True)
class EvalReport:
    """一批 fixture 的评测报告。"""

    metrics: tuple[TaskMetrics, ...] = field(default_factory=tuple)
    model: str = ""
    notes: str = ""

    def __len__(self) -> int:
        return len(self.metrics)

    @property
    def localization_rate(self) -> float:
        return _rate(self.metrics, lambda m: m.localization_correct)

    @property
    def first_patch_rate(self) -> float:
        return _rate(self.metrics, lambda m: m.first_patch_success)

    @property
    def e2e_rate(self) -> float:
        return _rate(self.metrics, lambda m: m.e2e_success)

    @property
    def tier_breach_rate(self) -> float:
        """全局越档率 = 越档调用数 / 总调用数（按调用加权，不是按任务平均）。"""
        total_calls = sum(m.llm_calls for m in self.metrics)
        if total_calls == 0:
            return 0.0
        breaches = sum(m.tier_breach_ratio * m.llm_calls for m in self.metrics)
        return breaches / total_calls

    @property
    def total_cost_cny(self) -> float:
        return sum(m.cost_cny for m in self.metrics)

    @property
    def max_cost_cny(self) -> float:
        return max((m.cost_cny for m in self.metrics), default=0.0)

    def passed(self) -> bool:
        """是否全部达标。"""
        return (
            self.localization_rate >= THRESHOLDS["localization_rate"]
            and self.first_patch_rate >= THRESHOLDS["first_patch_rate"]
            and self.e2e_rate >= THRESHOLDS["e2e_rate"]
            and self.tier_breach_rate <= THRESHOLDS["tier_breach_rate"]
            and self.max_cost_cny <= THRESHOLDS["max_task_cost_cny"]
        )

    def render(self) -> str:
        """渲染 Markdown 报告。"""
        lines: list[str] = ["# Phase 1 端到端评测报告", ""]
        if self.model:
            lines.append(f"- 模型：`{self.model}`")
        lines.append(f"- fixture 数：{len(self.metrics)}")
        lines.append(f"- 总成本：¥{self.total_cost_cny:.4f}")
        if self.notes:
            lines.append(f"- 说明：{self.notes}")
        lines.append("")

        lines.extend(["## 逐题结果", "", "| " + " | ".join(_HEADERS) + " |"])
        lines.append("|" + "---|" * len(_HEADERS))
        for metric in self.metrics:
            row = metric.as_row()
            lines.append("| " + " | ".join(str(row[h]) for h in _HEADERS) + " |")
        lines.append("")

        lines.extend(
            ["## 指标与达标线", "", "| 指标 | 实测 | 达标线 | 结果 |", "|---|---|---|---|"]
        )
        for label, actual, threshold, comparator in (
            ("定位正确率", self.localization_rate, THRESHOLDS["localization_rate"], ">="),
            ("补丁一次成功率", self.first_patch_rate, THRESHOLDS["first_patch_rate"], ">="),
            ("端到端成功率", self.e2e_rate, THRESHOLDS["e2e_rate"], ">="),
            ("32k 越档率", self.tier_breach_rate, THRESHOLDS["tier_breach_rate"], "<="),
            ("单任务最高成本", self.max_cost_cny, THRESHOLDS["max_task_cost_cny"], "<="),
        ):
            ok = actual >= threshold if comparator == ">=" else actual <= threshold
            lines.append(
                f"| {label} | {actual:.2%} | {comparator} {threshold:.2%} | "
                f"{'✅' if ok else '❌'} |"
                if label != "单任务最高成本"
                else f"| {label} | ¥{actual:.4f} | {comparator} ¥{threshold:.2f} | "
                f"{'✅' if ok else '❌'} |"
            )
        lines.append("")

        lines.extend(["## 判定", "", f"**{'全部达标' if self.passed() else '未达标'}**", ""])
        lines.append(apply_decision_tree(self))
        lines.append("")
        return "\n".join(lines)


_HEADERS = (
    "fixture",
    "难度",
    "定位",
    "补丁一次成功",
    "端到端",
    "迭代",
    "LLM 调用",
    "成本(¥)",
    "越档率",
    "耗时(s)",
    "停止原因",
)


def _rate(metrics: tuple[TaskMetrics, ...], predicate: Any) -> float:
    if not metrics:
        return 0.0
    return sum(1 for m in metrics if predicate(m)) / len(metrics)


# ------------------------------------------------------------------ 判据
def judge_localization(conclusion: str, spec: FixtureSpec) -> bool:
    """定位是否正确。

    判据：探索结论里**同时**出现目标文件与目标符号。

    **为什么是字符串包含而不是 AST 比对**：探索结论是自由文本，
    没有结构化输出（Phase 1 不做结构化输出）。这是一个**保守且明确**的
    判据——宁可判错，也不要靠「看起来对」放过。
    """
    if not conclusion:
        return False
    text = conclusion.lower()
    file_name = spec.target_file.lower()
    symbol = spec.target_symbol.lower()
    return file_name in text and symbol in text


def judge_first_patch_success(iterations: list[Any]) -> bool:
    """补丁一次成功率：第 1 轮就「补丁成功应用 + 测试通过」。"""
    if not iterations:
        return False
    first = iterations[0]
    return bool(first.fix.patches_applied > 0 and first.verify.passed)


# ------------------------------------------------------------------ 决策树
def apply_decision_tree(report: EvalReport) -> str:
    """按观察给出下一步动作。"""
    if report.passed():
        return f"**动作**：{DECISION_TABLE[0][1]}"

    lines: list[str] = []

    if report.tier_breach_rate > THRESHOLDS["tier_breach_rate"]:
        lines.append(
            f"- 越档率 {report.tier_breach_rate:.2%} > "
            f"{THRESHOLDS['tier_breach_rate']:.0%}：{DECISION_TABLE[3][1]}"
        )

    if report.localization_rate < 0.50 or report.first_patch_rate < 0.40:
        lines.append(
            f"- 定位正确率 {report.localization_rate:.2%} / "
            f"补丁一次成功率 {report.first_patch_rate:.2%}：{DECISION_TABLE[2][1]}"
        )
    elif report.localization_rate < THRESHOLDS["localization_rate"]:
        lines.append(
            f"- 定位正确率 {report.localization_rate:.2%} 落在 50%–70% 区间：{DECISION_TABLE[1][1]}"
        )
    elif report.first_patch_rate < THRESHOLDS["first_patch_rate"]:
        lines.append(
            f"- 补丁一次成功率 {report.first_patch_rate:.2%} 低于 "
            f"{THRESHOLDS['first_patch_rate']:.0%}：建议先加强失败反馈与补丁锚点提示，"
            "再考虑 D20 模型路由"
        )

    if report.max_cost_cny > THRESHOLDS["max_task_cost_cny"]:
        lines.append(f"- 单任务最高成本 ¥{report.max_cost_cny:.4f} 超预算：先查越档与步数上限")

    if not lines:
        lines.append("- 存在未达标项，请逐项排查后再复测同一批 fixture")

    return "\n".join(lines)
