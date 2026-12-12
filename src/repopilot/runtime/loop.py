"""Agent 执行循环：可控、可观测、可恢复的执行引擎。

**核心设计**：

1. **有界循环**——``for step in range(max_steps)``，**禁止无上限 ``while True``**。
   这是 C5「有界自主」的代码级落实。

2. **循环体只做四件事**：调模型 → 解析 → 执行工具 → 记录事件。
   业务逻辑不写在循环里（项目要求「不允许将所有业务逻辑放入一个 Agent 类」）。

3. **模型响应解析失败不崩溃**：非法 JSON、未知工具名、参数校验失败
   都结构化回传模型，让它自我修正（SWE-agent 的 ``FormatError`` 回灌机制）。

4. **每轮都落事件**：模型请求/响应、工具调用/结果全部记录。
   事件是权威数据源。

5. **停止原因明确**：每个退出路径都有对应的 :class:`StopReason`，
   且都有测试覆盖。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from repopilot.domain.types import EventType, Phase, StopReason
from repopilot.exceptions import BudgetExceededError, ModelError
from repopilot.llm.base import LLMClient, LLMRequest, LLMResponse, Message
from repopilot.logging import get_logger
from repopilot.runtime.budget import Budget, PhaseLimits, StepCounter
from repopilot.runtime.events import EventRecorder
from repopilot.runtime.guard import ActionGuard
from repopilot.tools.base import ToolContext, ToolResult
from repopilot.tools.registry import ToolRegistry

__all__ = [
    "AgentLoop",
    "AgentLoopConfig",
    "AgentLoopResult",
    "CancelCheck",
    "ContextTrimmer",
    "ToolCallRecord",
]

logger = get_logger(__name__)

# 上下文裁剪回调签名：``(messages, step) -> (裁剪后的 messages, 是否发生裁剪)``。
#
# **为什么在循环里留这个扩展点**：单阶段多步循环每轮都会追加 assistant + tool
# 消息，30 步下来很容易越过 32k 档（D19：越档成本涨 3.08x）。裁剪逻辑属于
# Context Assembler（步骤 1.6），但**调用时机必须由循环掌控**——每轮发请求前。
# 循环通过这个回调注入，既保持自身职责单一，又不会漏掉裁剪时机。
ContextTrimmer = Callable[[list[Message], int], tuple[list[Message], bool]]

# 会改变工作区的工具。成功调用后递增工作区版本号，参与重复动作指纹。
#
# **为什么是硬编码集合而不是查工具元数据**：工具元数据里有 ``risk_level``
# （L0/L1/L2），但那描述的是**风险**而非「是否改变工作区」——未来若出现
# "可逆但会写"的工具，两者会分叉。这里保持显式，新增写工具时必须同步登记，
# 漏登记的后果是"改完再读"被误判为重复（可观测，不会静默错）。
_MUTATING_TOOLS = frozenset({"apply_patch"})

# 协作式取消回调：每步开头 await 一次，返回 True 则立即停止。
# 用回调而非直接依赖 infra 的 CancelFlag——runtime 不依赖上层模块。
CancelCheck = Callable[[], Awaitable[bool]]


@dataclass
class AgentLoopConfig:
    """Agent 循环配置。"""

    max_steps: int = 30
    max_wall_clock_s: float = 600.0
    prompt_version: str = "v1.0.0"
    # 是否在模型无工具调用时视为完成（fix 阶段需要模型明确声明完成）
    finish_on_no_tool_calls: bool = True
    # 重复动作检测阈值
    repeat_threshold: int = 2
    # 重复动作**硬停**阈值：达此值终止阶段。必须 > repeat_threshold，
    # 否则「干预」与「终止」同时发生，干预提示永远送不到模型（旧实现的缺陷）。
    repeat_hard_stop_threshold: int = 3
    # 上下文裁剪回调；None 表示不裁剪（仅用于单元测试与极短任务）
    context_trimmer: ContextTrimmer | None = None
    # 协作式取消回调；None 表示不检查（单元测试与离线评测）。
    cancel_check: CancelCheck | None = None
    # 模型请求进行中轮询取消的间隔（秒）。LLM 读超时默认 120s，只在每步
    # 开头检查会让取消延迟最长 120s，违反「30 秒内生效」；这里改为请求
    # 期间也轮询，取消延迟 ≈ 本值。
    cancel_poll_s: float = 1.0


@dataclass
class ToolCallRecord:
    """一次工具调用记录（供上层汇总）。"""

    step: int
    tool_name: str
    arguments: dict[str, Any]
    ok: bool
    error_code: str | None = None
    result_summary: str = ""


@dataclass
class AgentLoopResult:
    """Agent 循环结果。"""

    stop_reason: StopReason
    steps_taken: int
    messages: list[Message] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    final_content: str = ""
    # 停止时的说明（给开发者看）
    stop_explanation: str = ""
    # 未完成时的说明（项目要求：达到上限时返回已有结果 + 未完成说明）
    incomplete_note: str = ""
    budget_snapshot: dict[str, Any] = field(default_factory=dict)


class AgentLoop:
    """单阶段 Agent 执行循环。

    **一个阶段一个实例**：阶段即权限边界，工具白名单由 ``phase`` 决定。

    用法::

        loop = AgentLoop(llm, registry, recorder, budget, config)
        result = await loop.run(
            phase=Phase.EXPLORE,
            system_prompt="...",
            initial_messages=[...],
            ctx=tool_ctx,
        )
    """

    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        recorder: EventRecorder,
        budget: Budget,
        config: AgentLoopConfig | None = None,
    ) -> None:
        self._llm = llm
        self._registry = registry
        self._recorder = recorder
        self._budget = budget
        self._config = config or AgentLoopConfig()
        self._action_guard = ActionGuard(
            repeat_threshold=self._config.repeat_threshold,
            hard_stop_threshold=self._config.repeat_hard_stop_threshold,
        )
        # 工作区版本号：只在写操作成功后递增，参与动作指纹。
        # 让「改动之后再读同一文件」不再被误判为卡死。
        self._state_version = 0

    async def run(
        self,
        *,
        phase: Phase,
        system_prompt: str,
        initial_messages: list[Message],
        ctx: ToolContext,
        model_override: str | None = None,
    ) -> AgentLoopResult:
        """运行有界循环直到停止条件触发。

        Args:
            phase: 当前阶段（决定工具白名单）。
            system_prompt: **必须逐轮字节不变**（D17 缓存 + D19 预算）。
            initial_messages: 初始历史（不含 system）。
            ctx: 工具执行上下文。
            model_override: 显式指定模型（D20 阶段级路由）。

        Returns:
            :class:`AgentLoopResult`，含停止原因、消息历史、工具调用记录。
        """
        counter = StepCounter(_make_limits(self._config))
        tools = self._registry.schemas_for_phase(phase)

        # 消息数组：system 严格在最前且不变
        messages: list[Message] = [Message(role="system", content=system_prompt)]
        messages.extend(initial_messages)

        tool_records: list[ToolCallRecord] = []
        final_content = ""
        stop_reason = StopReason.ERROR
        stop_explanation = ""

        self._recorder.record(
            EventType.PHASE_STARTED,
            phase=phase,
            payload={
                "allowed_tools": [t.name for t in tools],
                "max_steps": self._config.max_steps,
                "prompt_version": self._config.prompt_version,
            },
        )

        # ============================================================
        # 有界循环：for + range，禁止 while True
        # ============================================================
        for step in range(1, self._config.max_steps + 1):
            # ---- 协作式取消（每步开头检查）----
            # 必须在预算检查前：已收到取消信号时不应再发任何模型请求，
            # 否则用户点了取消还在烧钱。回调异常不掀翻循环——记录后继续。
            if self._config.cancel_check is not None:
                try:
                    if await self._config.cancel_check():
                        stop_reason = StopReason.CANCELLED
                        stop_explanation = "用户取消：执行循环在下一步开始前中断"
                        break
                except Exception as exc:
                    logger.warning("cancel_check_failed", error=str(exc)[:200], phase=str(phase))

            # ---- 停止条件：预算 / 步数 / 墙钟 ----
            # 注意：预算检查是**事前**的，只能防「连续超支」，防不了「单次调用
            # 就超支」。单次成本的上界由 LLMClient 的 32k 输入预算守卫保证
            # （超软上限时一次请求都不发），两道防线配合才完整。
            try:
                self._budget.check(scope=str(phase))
            except BudgetExceededError as exc:
                stop_reason = StopReason.BUDGET_EXCEEDED
                stop_explanation = exc.message
                break

            limit_reason = counter.check(phase=str(phase))
            if limit_reason is not None:
                stop_reason = limit_reason
                stop_explanation = _explain_limit(limit_reason, counter, phase)
                break

            # ---- 上下文裁剪（D19 死守 32k 档）----
            trim_error = self._apply_trimmer(messages, step, phase, system_prompt)
            if trim_error is not None:
                stop_reason = StopReason.ERROR
                stop_explanation = trim_error
                break

            counter.tick()

            # ---- 调模型 ----
            request = LLMRequest(
                messages=messages,
                tools=tools,
                phase=str(phase),
                prompt_version=self._config.prompt_version,
                model_override=model_override,
            )
            self._recorder.record(
                EventType.LLM_REQUEST,
                phase=phase,
                payload={
                    "step": step,
                    "message_count": len(messages),
                    "tool_count": len(tools),
                    "prompt_version": self._config.prompt_version,
                },
            )

            try:
                response = await self._complete_cancellable(request)
            except ModelError as exc:
                # 模型错误：记录并停止（重试已在 LLMClient 内部完成）
                self._recorder.record(
                    EventType.ERROR,
                    phase=phase,
                    payload={"step": step, "error_code": exc.code, "message": exc.message},
                )
                stop_reason = StopReason.ERROR
                stop_explanation = f"模型调用失败：{exc.message}"
                break

            if response is None:
                # 请求进行中被取消：不记账、不推进，直接收尾。
                stop_reason = StopReason.CANCELLED
                stop_explanation = "用户取消：进行中的模型请求已被中止"
                break

            self._budget.charge(response.cost)
            self._recorder.record(
                EventType.LLM_RESPONSE,
                phase=phase,
                payload={
                    "step": step,
                    "content": response.content[:2000],
                    "tool_calls": [
                        {"name": tc.name, "arguments": tc.arguments} for tc in response.tool_calls
                    ],
                    "finish_reason": response.finish_reason,
                    "cost_cny": response.cost.cost_cny,
                    "pricing_tier": response.cost.pricing_tier,
                    "prompt_tokens": response.cost.usage.prompt_tokens,
                    "completion_tokens": response.cost.usage.completion_tokens,
                    "reasoning_tokens": response.cost.usage.reasoning_tokens,
                    "cached_tokens": response.cost.usage.cached_tokens,
                },
            )

            # 32k 档越界告警（D19）
            if response.cost.usage.prompt_tokens > self._budget.tier_warn_tokens:
                self._recorder.record(
                    EventType.TIER_BREACH,
                    phase=phase,
                    payload={
                        "step": step,
                        "prompt_tokens": response.cost.usage.prompt_tokens,
                        "tier": response.cost.pricing_tier,
                        "warn_line": self._budget.tier_warn_tokens,
                    },
                )

            # ---- 把 assistant 消息加入历史 ----
            assistant_msg = Message(
                role="assistant",
                content=response.content,
                reasoning_content=response.reasoning_content,
                tool_calls=response.tool_calls,
            )
            messages.append(assistant_msg)
            if response.content:
                final_content = response.content

            # ---- 无工具调用 → 阶段完成 ----
            if not response.has_tool_calls:
                if self._config.finish_on_no_tool_calls:
                    stop_reason = StopReason.COMPLETED
                    stop_explanation = "模型未请求工具调用，视为阶段完成"
                else:
                    # 要求模型明确声明完成时，提示它一次
                    messages.append(
                        Message(
                            role="user",
                            content=(
                                "你还没有调用任何工具。如果任务已完成，"
                                "请直接说明结论；如果还需要操作，请调用相应工具。"
                            ),
                        )
                    )
                    continue
                break

            # ---- 执行工具调用 ----
            step_stop: StopReason | None = None
            for tool_call in response.tool_calls:
                record, hard_stop = await self._execute_tool_call(
                    tool_call.id,
                    tool_call.name,
                    tool_call.arguments,
                    step,
                    phase,
                    ctx,
                    messages,
                )
                tool_records.append(record)
                if record.error_code == "cancelled":
                    # 工具在执行中被取消：立刻收尾，不要再发模型请求。
                    step_stop = StopReason.CANCELLED
                    break
                if hard_stop is not None:
                    # 已达硬阈值：干预提示已进 messages，但重复本身就是卡死信号，
                    # 再发请求只会再拿一个相同动作。
                    step_stop = hard_stop
                    break

            if step_stop is not None:
                stop_reason = step_stop
                stop_explanation = (
                    "用户取消：进行中的工具执行已被终止"
                    if step_stop is StopReason.CANCELLED
                    else self._action_guard.intervention_hint(
                        tool_records[-1].tool_name,
                        tool_records[-1].arguments,
                        state_version=self._state_version,
                    )
                )
                break
        else:
            # for 循环正常结束 = 步数耗尽
            stop_reason = StopReason.MAX_STEPS
            stop_explanation = (
                f"达到最大步数 {self._config.max_steps}，强制退出。已执行 {counter.steps} 步。"
            )

        incomplete = "" if stop_reason == StopReason.COMPLETED else stop_explanation

        self._recorder.record(
            EventType.PHASE_FINISHED,
            phase=phase,
            payload={
                "stop_reason": str(stop_reason),
                "steps": counter.steps,
                "tool_calls": len(tool_records),
                "explanation": stop_explanation[:500],
                "budget": self._budget.snapshot(),
            },
        )
        self._recorder.record(
            EventType.STOP,
            phase=phase,
            payload={"stop_reason": str(stop_reason), "explanation": stop_explanation[:500]},
        )

        logger.info(
            "agent_loop_finished",
            phase=str(phase),
            stop_reason=str(stop_reason),
            steps=counter.steps,
            tool_calls=len(tool_records),
        )
        return AgentLoopResult(
            stop_reason=stop_reason,
            steps_taken=counter.steps,
            messages=messages,
            tool_calls=tool_records,
            final_content=final_content,
            stop_explanation=stop_explanation,
            incomplete_note=incomplete,
            budget_snapshot=self._budget.snapshot(),
        )

    # ------------------------------------------------------------ 可取消模型调用
    async def _complete_cancellable(self, request: LLMRequest) -> LLMResponse | None:
        """发起模型请求，并在请求进行中响应取消信号。

        返回 ``None`` 表示「请求被取消」——调用方据此以 CANCELLED 收尾。

        **为什么不能只靠每步检查**：LLM 读超时默认 120s。若用户在一次长
        请求中途点取消，只检查步首意味着要等这次请求跑完才生效，最坏 120s，
        违反「取消 30 秒内生效」。这里把请求放进独立 task，用 ``asyncio.wait``
        以 ``cancel_poll_s`` 为粒度轮询取消标志，命中即取消 task（OpenAI SDK
        的异步调用随之关闭连接）。

        取消回调抛异常时只记录并继续等待——Redis 抖动不该让任务失败。
        """
        checker = self._config.cancel_check
        if checker is None:
            return await self._llm.complete(request)

        task: asyncio.Task[LLMResponse] = asyncio.create_task(self._llm.complete(request))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self._config.cancel_poll_s)
                if task in done:
                    return task.result()
                try:
                    if await checker():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
                        return None
                except Exception as exc:
                    logger.warning("cancel_check_failed", error=str(exc)[:200], phase=request.phase)
        finally:
            # 外层被取消时（如 API 进程关闭）别把请求任务留在后台。
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

    # ------------------------------------------------------------ 工具执行
    async def _execute_tool_call(
        self,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        step: int,
        phase: Phase,
        ctx: ToolContext,
        messages: list[Message],
    ) -> tuple[ToolCallRecord, StopReason | None]:
        """执行一次工具调用并把结果加入消息历史。

        Returns:
            ``(调用记录, 硬停原因或 None)``。**只有硬停才返回停止原因**：
            单次重复只注入干预提示并让阶段继续（见 :class:`ActionGuard`）。
        """
        self._recorder.record(
            EventType.TOOL_CALL,
            phase=phase,
            payload={"step": step, "tool": tool_name, "arguments": arguments},
        )

        result = await self._registry.invoke(tool_name, arguments, ctx, phase)

        # 写操作成功后递增工作区版本：之后的「同一读动作」是新动作
        if result.ok and tool_name in _MUTATING_TOOLS:
            self._state_version += 1

        # 重复动作检测（工具执行后判断，这样第一次调用能看到结果）
        signal = self._action_guard.observe(tool_name, arguments, state_version=self._state_version)

        error_code = result.error.code if result.error else None
        summary = _summarize_result(result)

        self._recorder.record(
            EventType.TOOL_RESULT if result.ok else EventType.ERROR,
            phase=phase,
            payload={
                "step": step,
                "tool": tool_name,
                "ok": result.ok,
                "error_code": error_code,
                "summary": summary[:1000],
                "truncated": result.truncated,
            },
        )

        # 结果回灌给模型（tool 消息必须带 tool_call_id）
        messages.append(
            Message(
                role="tool",
                content=_serialize_for_model(result),
                tool_call_id=call_id,
                name=tool_name,
            )
        )

        record = ToolCallRecord(
            step=step,
            tool_name=tool_name,
            arguments=arguments,
            ok=result.ok,
            error_code=error_code,
            result_summary=summary[:300],
        )

        # 重复动作：先记事件（Phase 5 前端要能解释"为什么被叫停"），再决定
        # 是只干预还是终止阶段。
        if signal is not None:
            self._recorder.record(
                EventType.TOOL_REPEAT,
                phase=phase,
                payload={
                    "step": step,
                    "tool": tool_name,
                    "count": signal.count,
                    "hard_stop": signal.hard_stop,
                    "state_version": self._state_version,
                },
            )
            messages.append(
                Message(
                    role="user",
                    content=self._action_guard.intervention_hint(
                        tool_name, arguments, count=signal.count
                    ),
                )
            )

        return record, (StopReason.REPEATED_ACTION if signal and signal.hard_stop else None)

    # ------------------------------------------------------------ 上下文裁剪
    def _apply_trimmer(
        self,
        messages: list[Message],
        step: int,
        phase: Phase,
        system_prompt: str,
    ) -> str | None:
        """在发请求前执行上下文裁剪。

        **原地替换**（``messages[:] = ...``）：调用方持有的引用不变，
        后续 ``append`` 仍然作用在同一个列表上。

        Returns:
            裁剪器违反固定前缀约束时的错误说明；正常返回 None。
        """
        trimmer = self._config.context_trimmer
        if trimmer is None:
            return None

        before = len(messages)
        try:
            trimmed, did_trim = trimmer(messages, step)
        except Exception as exc:
            # 裁剪器是注入代码，不能让它掀翻整个任务
            logger.exception("context_trimmer_failed", phase=str(phase), step=step)
            self._recorder.record(
                EventType.ERROR,
                phase=phase,
                payload={"step": step, "error_code": "context_trimmer_failed", "message": str(exc)},
            )
            return f"上下文裁剪器异常：{type(exc).__name__}"

        if not did_trim:
            return None

        # D17 固定前缀是硬约束：system 必须仍在最前且字节不变。
        # 裁剪器破坏了它就等于让缓存命中率归零 + 侵蚀 32k 预算，必须拦下。
        if not trimmed or trimmed[0].role != "system" or trimmed[0].content != system_prompt:
            self._recorder.record(
                EventType.ERROR,
                phase=phase,
                payload={
                    "step": step,
                    "error_code": "context_prefix_broken",
                    "message": "裁剪器破坏了固定前缀（system 消息必须保持在最前且字节不变）",
                },
            )
            return "上下文裁剪器破坏了固定前缀约束，已中止以保护缓存与预算"

        messages[:] = trimmed
        self._recorder.record(
            EventType.CONTEXT_TRIMMED,
            phase=phase,
            payload={
                "step": step,
                "before": before,
                "after": len(messages),
                # 有符号差值：裁剪器把消息变多也是需要被看见的异常信号
                "delta": len(messages) - before,
            },
        )
        return None


# ---------------------------------------------------------------- 辅助
def _make_limits(config: AgentLoopConfig) -> PhaseLimits:
    """从循环配置构造阶段上限。"""
    return PhaseLimits(
        max_steps=config.max_steps,
        max_wall_clock_s=config.max_wall_clock_s,
    )


def _explain_limit(reason: StopReason, counter: StepCounter, phase: Phase) -> str:
    """生成停止原因说明。"""
    if reason == StopReason.MAX_STEPS:
        return f"阶段 {phase} 步数耗尽（{counter.steps}/{counter.limits.max_steps}）"
    if reason == StopReason.WALL_CLOCK_TIMEOUT:
        return (
            f"阶段 {phase} 墙钟超时（{counter.elapsed_s:.1f}s/{counter.limits.max_wall_clock_s}s）"
        )
    return f"阶段 {phase} 达到上限：{reason}"


def _summarize_result(result: ToolResult[Any]) -> str:
    """生成工具结果的简短摘要（写事件用）。"""
    if result.ok and result.data is not None:
        return str(result.data.model_dump(mode="json"))[:500]
    if result.error is not None:
        return f"{result.error.code}: {result.error.message}"[:500]
    return ""


def _serialize_for_model(result: ToolResult[Any]) -> str:
    """把工具结果序列化成给模型看的 JSON 字符串。"""
    try:
        return json.dumps(result.to_model_view(), ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        return json.dumps(
            {"ok": False, "error": {"code": "serialize_failed", "message": str(exc)}},
            ensure_ascii=False,
        )
