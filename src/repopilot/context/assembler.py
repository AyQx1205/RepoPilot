"""上下文组装与裁剪：死守 32k 输入档（D19）。

**三个职责**：

1. **固定前缀**（D17 + D19）：system prompt + 仓库摘要 + 工具清单必须
   逐轮**字节不变**且放在消息数组最前。它同时服务两件事——
   缓存命中（成本降 80%）与 32k 预算（越档成本涨 3.08x）。
   违反方式：在前缀注入时间戳 / 步数 / 预算等动态信息、重排工具顺序。

2. **初始消息**：问题描述与动态信息一律**追加在末尾**，绝不插进前缀。

3. **历史裁剪**：Agent 循环每轮发请求前调用（通过
   :class:`~repopilot.runtime.loop.ContextTrimmer` 注入）。

**裁剪的两个硬约束**（违反其一都会让请求直接失败或缓存归零）：

- **system 前缀不可动**——动了缓存命中率归零。
- **按「轮」裁剪，不按「条」裁剪**——OpenAI 兼容接口要求每个 ``tool``
  消息的 ``tool_call_id`` 都能在前面的 ``assistant.tool_calls`` 中找到。
  逐条删除会留下孤儿 tool 消息，接口直接返回 400。
  一轮 = 一条 assistant 消息 + 紧随其后的 tool / user 消息。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from repopilot.config import ContextConfig
from repopilot.context.repo_map import RepoMap
from repopilot.llm.base import Message
from repopilot.llm.tokens import estimate_tokens
from repopilot.logging import get_logger

__all__ = [
    "BudgetReport",
    "ContextAssembler",
    "split_rounds",
    "validate_tool_pairing",
]

logger = get_logger(__name__)

# 每条消息的固定开销（role 字段、分隔符等），按 4 token 估
_PER_MESSAGE_OVERHEAD_TOKENS = 4


@dataclass(frozen=True)
class BudgetReport:
    """上下文预算使用情况。"""

    total_tokens: int
    fixed_prefix_tokens: int
    history_tokens: int
    soft_limit_tokens: int
    trim_trigger_tokens: int

    @property
    def over_trigger(self) -> bool:
        """是否已到强制裁剪线。"""
        return self.total_tokens > self.trim_trigger_tokens

    @property
    def over_soft_limit(self) -> bool:
        """是否已超软上限（LLMClient 会拒绝发送）。"""
        return self.total_tokens > self.soft_limit_tokens


def split_rounds(messages: list[Message]) -> list[list[Message]]:
    """把消息切成「轮」。

    第一轮是 prelude（system + 任务描述等，直到第一条 assistant 之前），
    之后每轮以一条 assistant 消息开头。

    **为什么必须按轮切**：见模块文档——逐条删除会留下孤儿 tool 消息，
    接口直接 400。
    """
    rounds: list[list[Message]] = []
    current: list[Message] = []
    for msg in messages:
        if msg.role == "assistant" and current:
            rounds.append(current)
            current = []
        current.append(msg)
    if current:
        rounds.append(current)
    return rounds


def validate_tool_pairing(messages: list[Message]) -> list[str]:
    """校验 tool_call 配对完整性，返回问题描述列表（空表示合法）。

    这是裁剪正确性的**可验证判据**：裁剪后必须仍然通过这个校验。
    """
    problems: list[str] = []
    announced: set[str] = set()
    answered: set[str] = set()

    for msg in messages:
        if msg.role == "assistant":
            for call in msg.tool_calls:
                announced.add(call.id)
        elif msg.role == "tool":
            call_id = msg.tool_call_id or ""
            if call_id not in announced:
                problems.append(
                    f"孤儿 tool 消息：tool_call_id={call_id!r} 没有对应的 assistant.tool_calls"
                )
            answered.add(call_id)

    for call_id in sorted(announced - answered):
        problems.append(f"未回复的工具调用：tool_call_id={call_id!r} 缺少 tool 消息")

    return problems


class ContextAssembler:
    """上下文组装器。

    用法::

        assembler = ContextAssembler(config.context)
        prefix = assembler.build_fixed_prefix(
            role_prompt=EXPLORE_PROMPT, repo_map=repo_map, tool_names=registry.allowed_for_phase(...)
        )
        trimmer = assembler.make_trimmer()   # 注入 AgentLoop
    """

    def __init__(self, config: ContextConfig) -> None:
        self._config = config

    @property
    def config(self) -> ContextConfig:
        return self._config

    # ------------------------------------------------------------ 固定前缀
    def build_fixed_prefix(
        self,
        *,
        role_prompt: str,
        repo_map: RepoMap,
        tool_names: list[str] | None = None,
    ) -> str:
        """构建固定前缀（system 消息内容）。

        **必须逐轮字节不变**：调用方不得把步数、预算、已尝试方案等动态信息
        拼进来——那些一律走 :meth:`build_task_message` 追加到末尾。
        """
        parts: list[str] = [role_prompt.strip(), "", repo_map.render()]
        if tool_names:
            parts.extend(["", "## 本阶段可用工具", "", ", ".join(sorted(tool_names))])
        return "\n".join(parts)

    def build_task_message(self, *, issue: str, extra: str = "") -> Message:
        """构建任务描述消息（追加在历史末尾，不进前缀）。"""
        content = f"## 待解决问题\n\n{issue.strip()}"
        if extra.strip():
            content += f"\n\n## 补充信息\n\n{extra.strip()}"
        return Message(role="user", content=content)

    def build_dynamic_note(
        self, *, step: int, remaining_steps: int, remaining_cny: float
    ) -> Message:
        """构建动态状态提示（每轮可变的部分，**必须追加在末尾**）。"""
        return Message(
            role="user",
            content=(
                f"[状态] 第 {step} 步，剩余 {remaining_steps} 步，剩余预算 ¥{remaining_cny:.4f}。"
            ),
        )

    # ------------------------------------------------------------ 估算
    def estimate(self, messages: list[Message]) -> int:
        """估算消息数组的输入 token 数（不含工具 schema）。"""
        total = 0
        for msg in messages:
            total += estimate_tokens(msg.content)
            if msg.reasoning_content:
                total += estimate_tokens(msg.reasoning_content)
            for call in msg.tool_calls:
                total += estimate_tokens(call.name)
                total += estimate_tokens(json.dumps(call.arguments, ensure_ascii=False))
            total += _PER_MESSAGE_OVERHEAD_TOKENS
        return total

    def report(self, messages: list[Message], *, fixed_prefix: str = "") -> BudgetReport:
        """生成预算使用报告。"""
        total = self.estimate(messages)
        prefix_tokens = estimate_tokens(fixed_prefix) if fixed_prefix else 0
        return BudgetReport(
            total_tokens=total,
            fixed_prefix_tokens=prefix_tokens,
            history_tokens=max(0, total - prefix_tokens),
            soft_limit_tokens=self._config.input_soft_limit_tokens,
            trim_trigger_tokens=self._config.trim_trigger_tokens,
        )

    # ------------------------------------------------------------ 裁剪
    def make_trimmer(self) -> Any:
        """生成注入 AgentLoop 的裁剪回调。

        返回值签名与 ``runtime.loop.ContextTrimmer`` 一致：
        ``(messages, step) -> (new_messages, trimmed)``。
        """
        return self.trim

    def trim(self, messages: list[Message], step: int = 0) -> tuple[list[Message], bool]:
        """裁剪历史消息。

        Args:
            messages: 完整消息数组（``messages[0]`` 必须是 system）。
            step: 当前步数（仅用于日志）。

        Returns:
            ``(裁剪后的消息, 是否发生裁剪)``。未超裁剪线时原样返回。
        """
        current_tokens = self.estimate(messages)
        if current_tokens <= self._config.trim_trigger_tokens:
            return messages, False

        rounds = split_rounds(messages)
        keep_last = self._config.keep_last_observations
        if len(rounds) <= 1 + keep_last:
            # 没有可裁的轮次——prelude 本身就已经超线，只能告警
            logger.warning(
                "context_trim_noop",
                step=step,
                tokens=current_tokens,
                trigger=self._config.trim_trigger_tokens,
                rounds=len(rounds),
            )
            return messages, False

        prelude = rounds[0]
        steps = rounds[1:]
        candidate = messages
        # 逐级收紧：先按配置保留，still 超线则继续砍到只留 1 轮
        for keep in (keep_last, max(1, keep_last // 2), 1):
            if keep >= len(steps):
                continue
            kept = steps[-keep:]
            dropped = steps[:-keep]
            candidate = [*prelude, _fold_note(dropped)]
            for round_msgs in kept:
                candidate.extend(round_msgs)
            if self.estimate(candidate) <= self._config.trim_trigger_tokens:
                break

        if candidate is messages:
            return messages, False

        problems = validate_tool_pairing(candidate)
        if problems:
            # 理论上不会发生（按轮裁剪保证配对完整），但宁可退回不裁剪，
            # 也不能发出一个必然 400 的请求。
            logger.error("context_trim_broke_pairing", step=step, problems=problems[:3])
            return messages, False

        logger.info(
            "context_trimmed",
            step=step,
            before_tokens=current_tokens,
            after_tokens=self.estimate(candidate),
            before_messages=len(messages),
            after_messages=len(candidate),
        )
        return candidate, True


def _fold_note(dropped: list[list[Message]]) -> Message:
    """把被裁掉的轮次折叠成一条说明。

    **必须明确告知模型内容被省略**（ACI 原则：显式告知而非静默截断），
    否则模型会凭记忆假设那些工具输出里的内容。
    """
    message_count = sum(len(r) for r in dropped)
    tool_names: list[str] = []
    for round_msgs in dropped:
        for msg in round_msgs:
            if msg.role == "tool" and msg.name and msg.name not in tool_names:
                tool_names.append(msg.name)

    tools_text = f"涉及工具：{', '.join(sorted(tool_names))}。" if tool_names else ""
    return Message(
        role="user",
        content=(
            f"[上下文裁剪] 为守住输入 token 预算，已省略 {len(dropped)} 轮早期交互"
            f"（共 {message_count} 条消息）。{tools_text}"
            "省略的是工具调用与其输出——需要这些信息时，请重新调用工具获取，"
            "不要凭记忆假设文件内容。"
        ),
    )
