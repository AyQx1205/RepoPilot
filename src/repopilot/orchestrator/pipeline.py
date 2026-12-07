"""任务流水线：把六个阶段串成完整流程。

**流程形状**（Phase 0 决策 C3「固定外层流程 + 局部有界自主循环」）::

    prepare（固定）
        ↓
    explore（有界自主，只读）
        ↓
    plan  （有界自主，只读）
        ↓
    ┌─ fix（有界自主，唯一可写）
    │     ↓
    │   verify（固定，直接跑测试）
    │     ↓
    └─ 失败则提炼结构化反馈 → 下一轮 fix
        ↓
    report（固定）

**关键性质**：
- 唯一的循环是 ``for index in range(1, max_iterations + 1)``——有界（C5）。
- ``explore`` / ``plan`` 拿不到 ``apply_patch``：阶段即权限边界。
- ``verify`` 不经模型：模型无法选择「不跑测试然后声称修好了」。
- 任何阶段达到上限都**保留已有产物**并写明未完成原因，不静默丢弃工作。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import EventType, Phase, StopReason, TaskStatus
from repopilot.exceptions import RepoPilotError
from repopilot.llm.base import LLMClient
from repopilot.logging import get_logger
from repopilot.orchestrator.iteration import IterationController, build_test_feedback
from repopilot.orchestrator.phases import (
    ExploreResult,
    FixResult,
    PhaseContext,
    PlanResult,
    PrepareResult,
    ReportResult,
    VerifyResult,
    run_explore,
    run_fix,
    run_plan,
    run_prepare,
    run_report,
    run_verify,
)
from repopilot.orchestrator.prompts import PROMPT_VERSION
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import EventRecorder
from repopilot.runtime.loop import CancelCheck
from repopilot.tools.registry import ToolRegistry

__all__ = ["IterationRecord", "PipelineConfig", "TaskPipeline", "TaskResult"]

logger = get_logger(__name__)


@dataclass
class PipelineConfig:
    """流水线配置。"""

    max_iterations: int = 3
    explore_max_steps: int = 20
    plan_max_steps: int = 10
    fix_max_steps: int = 20
    max_wall_clock_s: float = 1800.0
    progress_patience: int = 2
    prompt_version: str = PROMPT_VERSION
    # D20 阶段级模型路由：显式覆盖模型（None 表示按配置解析）
    model_override: str | None = None

    def __post_init__(self) -> None:
        if self.max_iterations < 1:
            raise ValueError("max_iterations 必须 ≥ 1")


@dataclass
class IterationRecord:
    """一轮迭代的完整产物（每轮都可查）。"""

    index: int
    fix: FixResult
    verify: VerifyResult
    diff: str = ""


@dataclass
class TaskResult:
    """任务最终结果。

    **所有阶段产物都保留**——即使中途失败，已投入的工作不能白费。
    """

    task_id: str
    status: TaskStatus
    stop_reason: StopReason
    prepare: PrepareResult | None = None
    explore: ExploreResult | None = None
    plan: PlanResult | None = None
    iterations: list[IterationRecord] = field(default_factory=list)
    report: ReportResult | None = None
    budget_snapshot: dict[str, Any] = field(default_factory=dict)
    # 未完成说明（达到上限 / 提前退出时必须写）
    incomplete_note: str = ""
    error: str | None = None


class TaskPipeline:
    """任务流水线。

    用法::

        pipeline = TaskPipeline(
            llm=client, registry=registry, recorder=recorder,
            budget=budget, assembler=assembler,
        )
        result = await pipeline.run(task_id="t1", issue="登录失败", workspace=ws)
    """

    def __init__(
        self,
        *,
        llm: LLMClient,
        registry: ToolRegistry,
        recorder: EventRecorder,
        budget: Budget,
        assembler: ContextAssembler,
        config: PipelineConfig | None = None,
    ) -> None:
        self._llm = llm
        self._registry = registry
        self._recorder = recorder
        self._budget = budget
        self._assembler = assembler
        self._config = config or PipelineConfig()

    @property
    def config(self) -> PipelineConfig:
        return self._config

    async def run(
        self,
        *,
        task_id: str,
        issue: str,
        workspace: Any,
        trace_id: str | None = None,
        tool_extra: dict[str, Any] | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> TaskResult:
        """执行完整流程。

        Args:
            task_id: 任务 ID（贯穿事件与日志）。
            issue: 问题描述。
            workspace: **已打开的**工作空间（克隆由调用方负责，便于测试与复用）。
            trace_id: 链路追踪 ID。
            tool_extra: 注入到每个 ``ToolContext.extra`` 的值（如 Docker executor）。
                用参数而非全局变量，保证并发任务互不影响。
            cancel_check: 协作式取消回调，Agent 循环每步开头检查。

        Returns:
            :class:`TaskResult`。任何阶段失败都返回已有产物 + 未完成说明，
            **不抛异常**——编排层的失败也是可报告的结果，不是崩溃。
        """
        result = TaskResult(
            task_id=task_id,
            status=TaskStatus.RUNNING,
            stop_reason=StopReason.ERROR,
        )

        self._recorder.record(
            EventType.TASK_CREATED,
            payload={"task_id": task_id, "issue": issue[:2000]},
        )

        # ---------------- prepare（固定流程）----------------
        try:
            prepare = run_prepare(
                workspace=workspace,
                assembler=self._assembler,
                recorder=self._recorder,
            )
        except RepoPilotError as exc:
            result.status = TaskStatus.FAILED
            result.stop_reason = StopReason.ERROR
            result.error = exc.message
            result.incomplete_note = f"prepare 阶段失败：{exc.message}"
            result.budget_snapshot = self._budget.snapshot()
            self._record_stop(result)
            return result

        result.prepare = prepare

        ctx = PhaseContext(
            task_id=task_id,
            workspace=workspace,
            registry=self._registry,
            llm=self._llm,
            recorder=self._recorder,
            budget=self._budget,
            assembler=self._assembler,
            repo_map=prepare.repo_map,
            trace_id=trace_id,
            prompt_version=self._config.prompt_version,
            model_override=self._config.model_override,
            explore_max_steps=self._config.explore_max_steps,
            plan_max_steps=self._config.plan_max_steps,
            fix_max_steps=self._config.fix_max_steps,
            max_wall_clock_s=self._config.max_wall_clock_s,
            tool_extra=dict(tool_extra or {}),
            cancel_check=cancel_check,
        )

        # ---------------- explore / plan（有界自主）----------------
        try:
            explore = await run_explore(ctx, issue=issue)
            result.explore = explore
            if explore.stop_reason not in (StopReason.COMPLETED,):
                result.stop_reason = explore.stop_reason
                result.incomplete_note = _phase_note("explore", explore.stop_reason)
                result.status = _status_for(explore.stop_reason)
                await self._finish(ctx, result, prepare)
                return result

            plan = await run_plan(ctx, issue=issue, explore=explore)
            result.plan = plan
            if plan.stop_reason not in (StopReason.COMPLETED,):
                result.stop_reason = plan.stop_reason
                result.incomplete_note = _phase_note("plan", plan.stop_reason)
                result.status = _status_for(plan.stop_reason)
                await self._finish(ctx, result, prepare)
                return result
        except RepoPilotError as exc:
            result.status = TaskStatus.FAILED
            result.stop_reason = StopReason.ERROR
            result.error = exc.message
            result.incomplete_note = f"定位/计划阶段失败：{exc.message}"
            await self._finish(ctx, result, prepare)
            return result

        # ---------------- fix / verify 迭代（有界）----------------
        controller = IterationController(
            max_iterations=self._config.max_iterations,
            budget=self._budget,
            patience=self._config.progress_patience,
        )
        feedback = ""
        stop_reason = StopReason.MAX_STEPS

        for index in range(1, self._config.max_iterations + 1):
            pre_stop = controller.check_before_iteration(index)
            if pre_stop is not None:
                stop_reason = pre_stop
                break

            self._recorder.record(
                EventType.ITERATION_STARTED,
                phase=Phase.FIX,
                iteration=index,
                payload={"max_iterations": self._config.max_iterations},
            )

            try:
                fix = await run_fix(
                    ctx,
                    issue=issue,
                    plan=plan,
                    feedback=feedback,
                    iteration=index,
                )
                verify = await run_verify(ctx, prepare=prepare, iteration=index)
            except RepoPilotError as exc:
                result.status = TaskStatus.FAILED
                result.stop_reason = StopReason.ERROR
                result.error = exc.message
                result.incomplete_note = f"第 {index} 轮迭代失败：{exc.message}"
                await self._finish(ctx, result, prepare)
                return result

            diff = await self._current_diff(ctx)
            result.iterations.append(
                IterationRecord(index=index, fix=fix, verify=verify, diff=diff)
            )

            self._recorder.record(
                EventType.ITERATION_FINISHED,
                phase=Phase.FIX,
                iteration=index,
                payload={
                    "patches_applied": fix.patches_applied,
                    "patches_rejected": fix.patches_rejected,
                    "tests_passed": verify.passed,
                    "exit_code": verify.exit_code,
                    "tests_failed": verify.tests_failed,
                },
            )

            post_stop = controller.check_after_iteration(
                index=index,
                tests_passed=verify.passed,
                tests_passed_count=verify.tests_passed,
                tests_failed_count=verify.tests_failed,
                patch_applied=fix.patches_applied > 0,
                tests_ran=verify.ran,
            )
            if post_stop is not None:
                stop_reason = post_stop
                if post_stop == StopReason.NO_PROGRESS:
                    result.incomplete_note = controller.hint()
                break

            feedback = build_test_feedback(verify, iteration=index)

        result.stop_reason = stop_reason
        result.status = _status_for(stop_reason)
        if not result.incomplete_note:
            result.incomplete_note = _stop_note(stop_reason, len(result.iterations))

        await self._finish(ctx, result, prepare)
        return result

    # ------------------------------------------------------------ 收尾
    async def _current_diff(self, ctx: PhaseContext) -> str:
        """取当前相对基线的 diff（迭代记录用，失败不影响主流程）。"""
        result = await self._registry.invoke(
            "git_diff",
            {"against_base": True},
            ctx.tool_ctx(Phase.REPORT),
            Phase.REPORT,
        )
        if result.ok and result.data is not None:
            return str(result.data.diff)
        return ""

    async def _finish(
        self,
        ctx: PhaseContext,
        result: TaskResult,
        prepare: PrepareResult,
    ) -> None:
        """生成报告并落最终事件。"""
        try:
            result.report = await run_report(
                ctx,
                prepare=prepare,
                status=result.status,
                stop_reason=result.stop_reason,
                iterations=[
                    {
                        "index": item.index,
                        "patches_applied": item.fix.patches_applied,
                        "patches_rejected": item.fix.patches_rejected,
                        "tests_passed": item.verify.passed,
                        "exit_code": item.verify.exit_code,
                    }
                    for item in result.iterations
                ],
                incomplete_note=result.incomplete_note,
            )
        except RepoPilotError as exc:
            logger.warning("report_failed", error_code=exc.code, message=exc.message)
            result.error = result.error or exc.message

        result.budget_snapshot = self._budget.snapshot()
        self._record_stop(result)

    def _record_stop(self, result: TaskResult) -> None:
        self._recorder.record(
            EventType.TASK_STATUS_CHANGED,
            payload={"status": str(result.status)},
        )
        self._recorder.record(
            EventType.STOP,
            payload={
                "stop_reason": str(result.stop_reason),
                "status": str(result.status),
                "iterations": len(result.iterations),
                "explanation": result.incomplete_note[:500],
                "budget": result.budget_snapshot,
            },
        )
        logger.info(
            "task_finished",
            task_id=result.task_id,
            status=str(result.status),
            stop_reason=str(result.stop_reason),
            iterations=len(result.iterations),
        )


# ------------------------------------------------------------------ 辅助
def _status_for(stop_reason: StopReason) -> TaskStatus:
    """停止原因 → 任务状态。

    只有测试真正通过才进 ``reviewing``（等人工确认）；
    ``COMPLETED`` 但没跑成测试的情况由 ``verify`` 的 ``tests_ran`` 拦在前面。
    """
    if stop_reason == StopReason.COMPLETED:
        return TaskStatus.REVIEWING
    if stop_reason in (StopReason.CANCELLED, StopReason.NEEDS_HUMAN):
        return TaskStatus.CANCELLED
    return TaskStatus.FAILED


def _phase_note(phase: str, stop_reason: StopReason) -> str:
    """阶段未完成说明。"""
    return f"{phase} 阶段未完成即停止（原因：{stop_reason}）。已有产物已保留，但修复流程未走完。"


def _stop_note(stop_reason: StopReason, iterations: int) -> str:
    """迭代结束说明。"""
    if stop_reason == StopReason.COMPLETED:
        return ""
    if stop_reason == StopReason.MAX_STEPS:
        return f"已达最大迭代轮数 {iterations}，测试仍未通过。已有修改已保留，请人工复核。"
    if stop_reason == StopReason.BUDGET_EXCEEDED:
        return f"成本预算耗尽（已迭代 {iterations} 轮），测试仍未通过。已有修改已保留。"
    if stop_reason == StopReason.NO_PROGRESS:
        return f"连续多轮无进展（已迭代 {iterations} 轮），提前退出以避免浪费预算。"
    if stop_reason == StopReason.ERROR:
        return f"执行出错（已迭代 {iterations} 轮）。已有修改已保留。"
    return f"任务停止（原因：{stop_reason}，已迭代 {iterations} 轮）。"


def build_workspace(
    *,
    repo_url: str | None,
    local_path: Path | None,
    workspace_root: Path,
    task_id: str,
) -> Any:
    """准备工作空间（克隆公开仓库或打开本地仓库）。

    放在编排层而不是流水线内部：流水线只关心「已打开的工作空间」，
    这样测试可以注入临时仓库，也便于 Phase 2 换成 DockerWorkspace。
    """
    from repopilot.workspace.local import LocalWorkspace

    if local_path is not None:
        return LocalWorkspace.open_existing(local_path)
    if repo_url is None:
        raise ValueError("必须提供 repo_url 或 local_path")
    return LocalWorkspace.create_from_url(repo_url, workspace_root, task_id=task_id)
