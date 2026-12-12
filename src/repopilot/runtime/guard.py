"""停止条件守卫：重复动作检测与无进展检测。

**为什么需要**（SWE-agent 论文的失败模式数据）：

- 论文用 GPT-4o 标注 248 条未解决轨迹，发现「反复试错同一片段」是主要
  失败模式之一。
- 失败轨迹均值 $2.52 / 21 步，成功轨迹中位 $1.21 / 12 步——**失败轨迹
  成本是成功的 2 倍**。论文推断「加大预算不是解法，早失败早退出才是」。

因此本模块的目标是**尽早发现卡死并退出**，而不是让 Agent 烧完预算。
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass
from typing import Any

from repopilot.domain.types import StopReason

__all__ = ["ActionGuard", "ProgressGuard", "RepeatSignal"]


def _action_fingerprint(tool_name: str, arguments: dict[str, Any], state_version: int = 0) -> str:
    """生成动作指纹。

    参数规范化后哈希——同样的工具 + 同样的参数 = 同一个动作。

    ``state_version`` 是**工作区版本号**，由调用方在写操作成功后递增。
    它把"同样读一次"与"改动之后再读一次"区分开：后者是正确行为
    （改完复查），不是卡死。真实评测里模型恰好因此被杀过——见
    ``docs/PHASE4_PLAN.md`` 缺陷 1。
    """
    try:
        normalized = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        normalized = str(arguments)
    payload = f"{tool_name}\x00{normalized}\x00{state_version}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]


@dataclass(frozen=True)
class RepeatSignal:
    """一次重复动作判定结果。

    ``hard_stop=False``：只是干预——把提示回灌给模型，让它换思路，**阶段继续**。
    ``hard_stop=True``：已达硬阈值，阶段必须退出，否则就是在烧预算。

    **为什么必须分两级**：旧实现一触发就终止阶段，导致写进 messages 的
    干预提示随阶段结束被丢弃（提示是死代码），模型从未获得纠正机会。
    """

    count: int
    hard_stop: bool


class ActionGuard:
    """重复动作检测。

    **策略（两级）**：

    1. 同一动作累计达 ``repeat_threshold``（默认 2）→ **干预**：注入提示，阶段继续
    2. 同一动作累计达 ``hard_stop_threshold``（默认 3）→ **终止阶段**

    为什么不是「完全禁止重复」：有些动作天然需要重复（如分页读文件时
    ``read_file`` 参数不同；``run_tests`` 在多轮迭代中参数相同但上下文已变）。
    因此只检测**参数完全相同**的重复，且指纹含工作区版本号。

    **为什么干预阈值是 2**：论文数据显示失败一次后成功率从 90.5%
    掉到 57.2%。第二次相同动作就该提醒。

    **为什么硬阈值是 3 而不是 2**：从"提醒"到"强制退出"留一次纠正机会。
    实测中"读文件 → 改文件 → 再读同一文件确认"是正确行为，旧实现把它
    判成卡死并立即终止，模型可用步数被砍到 3 步。
    """

    def __init__(
        self,
        *,
        repeat_threshold: int = 2,
        hard_stop_threshold: int | None = None,
        window_size: int = 20,
    ) -> None:
        """初始化。

        Args:
            repeat_threshold: 同一动作重复多少次**干预**（≥ 2）。
            hard_stop_threshold: 同一动作重复多少次**终止阶段**。
                省略时自动取 ``repeat_threshold + 1``（始终留一次纠正机会）。
            window_size: 滑动窗口大小（只看最近 N 个动作）。

        Raises:
            ValueError: 干预阈值 < 2，或硬阈值不大于干预阈值。
        """
        if repeat_threshold < 2:
            raise ValueError("repeat_threshold 必须 ≥ 2")
        hard_stop = repeat_threshold + 1 if hard_stop_threshold is None else hard_stop_threshold
        if hard_stop <= repeat_threshold:
            raise ValueError("hard_stop_threshold 必须 > repeat_threshold（否则干预没有意义）")
        self._threshold = repeat_threshold
        self._hard_stop = hard_stop
        self._window: deque[str] = deque(maxlen=window_size)
        self._counts: dict[str, int] = {}
        self._interventions = 0

    def observe(
        self, tool_name: str, arguments: dict[str, Any], *, state_version: int = 0
    ) -> RepeatSignal | None:
        """观察一次工具调用。

        Args:
            tool_name: 工具名。
            arguments: 调用参数。
            state_version: 当前工作区版本号（写操作成功后由调用方递增）。

        Returns:
            触发干预或硬停时返回 :class:`RepeatSignal`，否则 None。
        """
        fp = _action_fingerprint(tool_name, arguments, state_version)
        self._window.append(fp)
        self._counts[fp] = self._counts.get(fp, 0) + 1
        count = self._counts[fp]

        if count >= self._hard_stop:
            self._interventions += 1
            return RepeatSignal(count=count, hard_stop=True)
        if count >= self._threshold:
            self._interventions += 1
            return RepeatSignal(count=count, hard_stop=False)
        return None

    def count_for(
        self, tool_name: str, arguments: dict[str, Any], *, state_version: int = 0
    ) -> int:
        """某动作已被调用多少次（用于生成干预提示）。"""
        return self._counts.get(_action_fingerprint(tool_name, arguments, state_version), 0)

    def intervention_hint(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        count: int | None = None,
        state_version: int = 0,
    ) -> str:
        """生成给模型的干预提示。

        明确告知「你已经重复过这个动作」，并给出替代方向。

        Args:
            count: 已知的重复次数（观察结果直接带过来，避免二次计算口径不一致）。
            state_version: 未传 ``count`` 时用于重算计数。
        """
        actual = (
            count
            if count is not None
            else self.count_for(tool_name, arguments, state_version=state_version)
        )
        return (
            f"你已用完全相同的参数调用 `{tool_name}` {actual} 次，结果不会改变。\n"
            "请换一个做法：\n"
            "- 如果是搜索无结果 → 换关键词、换文件范围，或用 list_files 了解结构\n"
            "- 如果是读文件没找到内容 → 确认路径是否正确，或用 search_code 定位\n"
            "- 如果是补丁锚点未命中 → 用 read_file 确认当前内容后再提交\n"
            "- 如果确实无法推进 → 直接说明卡在哪里，不要继续尝试"
        )

    @property
    def interventions(self) -> int:
        return self._interventions

    def reset(self) -> None:
        self._window.clear()
        self._counts.clear()


class ProgressGuard:
    """无进展检测。

    **策略**：连续 N 轮迭代的「进展指标」没有改善时提前退出，
    不烧完 ``max_iterations``。

    **进展指标**（从高到低优先级）：

    1. 测试通过数增加 → 有进展
    2. 测试失败数减少 → 有进展
    3. 补丁成功应用（此前失败）→ 有进展

    只要任一指标改善就算有进展；全部无改善则计入无进展计数。
    """

    def __init__(self, *, patience: int = 2) -> None:
        """初始化。

        Args:
            patience: 连续多少轮无进展后退出（≥ 1）。
        """
        if patience < 1:
            raise ValueError("patience 必须 ≥ 1")
        self._patience = patience
        self._best: tuple[int, int, int] | None = None
        self._no_progress_rounds = 0
        self._history: list[dict[str, Any]] = []

    def observe(
        self,
        *,
        tests_passed: int | None,
        tests_failed: int | None,
        patch_applied: bool,
        iteration: int,
    ) -> StopReason | None:
        """观察一轮迭代的结果。

        Returns:
            连续无进展达到 patience 时返回 :attr:`StopReason.NO_PROGRESS`。
        """
        current = (
            tests_passed if tests_passed is not None else -1,
            tests_failed if tests_failed is not None else 10**6,
            1 if patch_applied else 0,
        )
        self._history.append(
            {
                "iteration": iteration,
                "tests_passed": tests_passed,
                "tests_failed": tests_failed,
                "patch_applied": patch_applied,
                "improved": False,
            }
        )

        if self._best is None:
            self._best = current
            return None

        # 任一指标改善即算有进展
        improved = (
            current[0] > self._best[0]  # 通过数增加
            or current[1] < self._best[1]  # 失败数减少
            or (current[2] > self._best[2])  # 补丁从失败变成功
        )

        if improved:
            self._best = current
            self._no_progress_rounds = 0
            self._history[-1]["improved"] = True
            return None

        self._no_progress_rounds += 1
        if self._no_progress_rounds >= self._patience:
            return StopReason.NO_PROGRESS
        return None

    @property
    def no_progress_rounds(self) -> int:
        return self._no_progress_rounds

    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    def hint(self) -> str:
        """给模型/开发者的无进展说明。"""
        last = self._history[-1] if self._history else {}
        return (
            f"连续 {self._no_progress_rounds} 轮无进展"
            f"（最近一轮：通过 {last.get('tests_passed')} / "
            f"失败 {last.get('tests_failed')} / "
            f"补丁{'成功' if last.get('patch_applied') else '失败'}）。\n"
            "继续尝试相同思路不会成功。请重新审视根因假设，"
            "或说明卡在哪里交由人工处理。"
        )

    def reset(self) -> None:
        self._best = None
        self._no_progress_rounds = 0
        self._history.clear()
