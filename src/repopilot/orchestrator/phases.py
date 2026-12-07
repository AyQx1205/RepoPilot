"""阶段执行器：每个阶段一个函数，不塞进一个大 Agent 类。

**职责划分**（Phase 0 决策 C3）：

- ``prepare`` / ``verify`` / ``report`` 是**固定流程**——编排层直接执行，
  不调模型决策。好处：确定性、零成本、模型无法跳过验证。
- ``explore`` / ``plan`` / ``fix`` 是**有界自主阶段**——由 ``AgentLoop`` 驱动。

**为什么 verify 不交给模型**：如果「要不要跑测试」由模型决定，它可以在
测试会失败时选择不跑，然后声称修好了。固定流程从结构上排除这种可能。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repopilot.context.assembler import ContextAssembler
from repopilot.context.repo_map import RepoMap, build_repo_map
from repopilot.domain.types import EventType, Phase, StopReason, TaskStatus
from repopilot.llm.base import LLMClient, Message
from repopilot.logging import get_logger
from repopilot.orchestrator.prompts import (
    EXPLORE_PROMPT,
    FIX_PROMPT,
    PLAN_PROMPT,
    PROMPT_VERSION,
)
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import EventRecorder
from repopilot.runtime.loop import AgentLoop, AgentLoopConfig, CancelCheck
from repopilot.tools.base import ToolContext
from repopilot.tools.registry import ToolRegistry

__all__ = [
    "ExploreResult",
    "FixResult",
    "PhaseContext",
    "PlanResult",
    "PrepareResult",
    "ReportResult",
    "VerifyResult",
    "run_explore",
    "run_fix",
    "run_plan",
    "run_prepare",
    "run_report",
    "run_verify",
]

logger = get_logger(__name__)


# ------------------------------------------------------------------ 阶段产物
@dataclass
class PrepareResult:
    """prepare 阶段产物。"""

    repo_name: str
    workspace_root: str
    base_commit: str
    repo_map: RepoMap
    # run_tests 的命令模板名（pytest / unittest / compileall）
    test_template: str
    test_paths: list[str]


@dataclass
class ExploreResult:
    """explore 阶段产物。"""

    conclusion: str
    stop_reason: StopReason
    steps: int
    tool_calls: int
    messages: list[Message] = field(default_factory=list)


@dataclass
class PlanResult:
    """plan 阶段产物。"""

    plan: str
    stop_reason: StopReason
    steps: int


@dataclass
class FixResult:
    """fix 阶段产物。"""

    summary: str
    patches_applied: int
    patches_rejected: int
    changed_files: list[str]
    stop_reason: StopReason
    steps: int


@dataclass
class VerifyResult:
    """verify 阶段产物（固定流程，直接调 run_tests）。"""

    passed: bool
    exit_code: int
    tests_total: int | None = None
    tests_passed: int | None = None
    tests_failed: int | None = None
    failures: list[dict[str, str]] = field(default_factory=list)
    output: str = ""
    timed_out: bool = False
    error: str | None = None

    @property
    def ran(self) -> bool:
        """测试是否真的执行了（工具失败时为 False）。"""
        return self.error is None


@dataclass
class ReportResult:
    """report 阶段产物（固定流程，直接调 git_diff / git_status）。"""

    diff: str
    status_summary: str
    changed_files: list[str]
    markdown: str


# ------------------------------------------------------------------ 阶段上下文
@dataclass
class PhaseContext:
    """阶段执行所需的全部依赖（显式注入，不用全局变量）。"""

    task_id: str
    workspace: Any
    registry: ToolRegistry
    llm: LLMClient
    recorder: EventRecorder
    budget: Budget
    assembler: ContextAssembler
    repo_map: RepoMap
    trace_id: str | None = None
    prompt_version: str = PROMPT_VERSION
    model_override: str | None = None
    # 各阶段步数上限
    explore_max_steps: int = 20
    plan_max_steps: int = 10
    fix_max_steps: int = 20
    max_wall_clock_s: float = 1800.0
    # 工具级注入（Phase 2）：executor / test_timeout_s 等。
    # 显式字段而非全局变量——避免并发任务互相污染执行器。
    tool_extra: dict[str, Any] = field(default_factory=dict)
    # 协作式取消回调（Phase 3）：每步开头检查，贯穿整条流水线。
    cancel_check: CancelCheck | None = None

    def tool_ctx(self, phase: Phase, *, iteration: int = 0) -> ToolContext:
        """构造工具执行上下文。"""
        return ToolContext(
            task_id=self.task_id,
            trace_id=self.trace_id,
            phase=str(phase),
            iteration=iteration,
            workspace=self.workspace,
            extra=dict(self.tool_extra),
        )

    def agent_loop(self, *, max_steps: int) -> AgentLoop:
        """构造 Agent 循环（裁剪器与 prompt 版本统一注入）。"""
        return AgentLoop(
            self.llm,
            self.registry,
            self.recorder,
            self.budget,
            AgentLoopConfig(
                max_steps=max_steps,
                max_wall_clock_s=self.max_wall_clock_s,
                prompt_version=self.prompt_version,
                context_trimmer=self.assembler.make_trimmer(),
                cancel_check=self.cancel_check,
            ),
        )

    def system_prompt(self, phase: Phase, role_prompt: str) -> str:
        """构建固定前缀（role prompt + 仓库摘要 + 工具清单）。"""
        return self.assembler.build_fixed_prefix(
            role_prompt=role_prompt,
            repo_map=self.repo_map,
            tool_names=self.registry.allowed_for_phase(phase),
        )


# ------------------------------------------------------------------ prepare
# 测试框架 → run_tests 命令模板。无法识别时退到 compileall（只做语法检查）：
# 宁可只验证「补丁没破坏语法」，也不要因为跑不了测试就放弃验证。
_TEMPLATE_BY_FRAMEWORK: dict[str, str] = {
    "pytest": "pytest",
    "unittest": "unittest",
}


def resolve_test_template(test_framework: str | None) -> str:
    """把仓库摘要识别出的测试框架映射到 run_tests 模板。"""
    if not test_framework:
        return "compileall"
    lowered = test_framework.lower()
    for key, template in _TEMPLATE_BY_FRAMEWORK.items():
        if key in lowered:
            return template
    # vitest / jest / go test / cargo test 在 Phase 1 没有对应模板
    return "compileall"


def run_prepare(
    *,
    workspace: Any,
    assembler: ContextAssembler,
    recorder: EventRecorder,
) -> PrepareResult:
    """prepare 阶段：固定流程，扫描仓库建立全局认知。

    **不调模型**——这一步的输出是确定性的，交给模型只会增加成本与不确定性。
    """
    root = Path(workspace.root)
    repo_map = build_repo_map(root, max_tokens=assembler.config.allocation.repo_summary_tokens)
    template = resolve_test_template(repo_map.test_framework)

    result = PrepareResult(
        repo_name=workspace.repo_name,
        workspace_root=str(root),
        base_commit=workspace.base_commit(),
        repo_map=repo_map,
        test_template=template,
        test_paths=list(repo_map.test_paths),
    )

    recorder.record(
        EventType.PHASE_STARTED,
        phase=Phase.PREPARE,
        payload={
            "repo_name": result.repo_name,
            "base_commit": result.base_commit,
            "total_files": repo_map.total_files,
            "test_framework": repo_map.test_framework,
            "test_template": template,
            "repo_map_tokens": repo_map.token_estimate(),
        },
    )
    recorder.record(
        EventType.PHASE_FINISHED,
        phase=Phase.PREPARE,
        payload={"test_template": template, "test_paths": result.test_paths},
    )
    logger.info(
        "prepare_finished",
        repo=result.repo_name,
        files=repo_map.total_files,
        test_template=template,
    )
    return result


# ------------------------------------------------------------------ explore
async def run_explore(ctx: PhaseContext, *, issue: str) -> ExploreResult:
    """explore 阶段：有界自主，只读工具。"""
    loop = ctx.agent_loop(max_steps=ctx.explore_max_steps)
    result = await loop.run(
        phase=Phase.EXPLORE,
        system_prompt=ctx.system_prompt(Phase.EXPLORE, EXPLORE_PROMPT),
        initial_messages=[ctx.assembler.build_task_message(issue=issue)],
        ctx=ctx.tool_ctx(Phase.EXPLORE),
        model_override=ctx.model_override,
    )
    return ExploreResult(
        conclusion=result.final_content,
        stop_reason=result.stop_reason,
        steps=result.steps_taken,
        tool_calls=len(result.tool_calls),
        messages=result.messages,
    )


# ------------------------------------------------------------------ plan
async def run_plan(ctx: PhaseContext, *, issue: str, explore: ExploreResult) -> PlanResult:
    """plan 阶段：有界自主，只读工具。

    定位结论作为**追加消息**传入，不进固定前缀（D17）。
    """
    loop = ctx.agent_loop(max_steps=ctx.plan_max_steps)
    initial = [
        ctx.assembler.build_task_message(issue=issue),
        Message(role="user", content=f"## 定位结论\n\n{explore.conclusion.strip()}"),
    ]
    result = await loop.run(
        phase=Phase.PLAN,
        system_prompt=ctx.system_prompt(Phase.PLAN, PLAN_PROMPT),
        initial_messages=initial,
        ctx=ctx.tool_ctx(Phase.PLAN),
        model_override=ctx.model_override,
    )
    return PlanResult(
        plan=result.final_content,
        stop_reason=result.stop_reason,
        steps=result.steps_taken,
    )


# ------------------------------------------------------------------ fix
async def run_fix(
    ctx: PhaseContext,
    *,
    issue: str,
    plan: PlanResult,
    feedback: str = "",
    iteration: int = 1,
) -> FixResult:
    """fix 阶段：有界自主，唯一能写代码的阶段。

    Args:
        feedback: 上一轮测试失败的结构化反馈（首轮为空）。
        iteration: 当前迭代序号（写入事件与工具上下文）。
    """
    loop = ctx.agent_loop(max_steps=ctx.fix_max_steps)
    initial = [
        ctx.assembler.build_task_message(issue=issue),
        Message(role="user", content=f"## 修复计划\n\n{plan.plan.strip()}"),
    ]
    if feedback.strip():
        initial.append(Message(role="user", content=feedback))

    result = await loop.run(
        phase=Phase.FIX,
        system_prompt=ctx.system_prompt(Phase.FIX, FIX_PROMPT),
        initial_messages=initial,
        ctx=ctx.tool_ctx(Phase.FIX, iteration=iteration),
        model_override=ctx.model_override,
    )

    applied = 0
    rejected = 0
    changed: list[str] = []
    for record in result.tool_calls:
        if record.tool_name != "apply_patch":
            continue
        if record.ok:
            applied += 1
            path = record.arguments.get("path")
            if isinstance(path, str) and path not in changed:
                changed.append(path)
        else:
            rejected += 1

    return FixResult(
        summary=result.final_content,
        patches_applied=applied,
        patches_rejected=rejected,
        changed_files=changed,
        stop_reason=result.stop_reason,
        steps=result.steps_taken,
    )


# ------------------------------------------------------------------ verify
async def run_verify(
    ctx: PhaseContext,
    *,
    prepare: PrepareResult,
    iteration: int = 1,
) -> VerifyResult:
    """verify 阶段：**固定流程**，编排层直接调 run_tests，不调模型。

    为什么不交给模型：模型若能决定「要不要跑测试」，它可以在测试会失败时
    选择不跑，然后声称修好了。固定流程从结构上排除这种可能。
    """
    args: dict[str, Any] = {
        "template": prepare.test_template,
        "paths": list(prepare.test_paths),
        # 迭代场景下要看全部失败，不要首个失败就停
        "fail_fast": False,
    }
    result = await ctx.registry.invoke(
        "run_tests", args, ctx.tool_ctx(Phase.VERIFY, iteration=iteration), Phase.VERIFY
    )

    ctx.recorder.record(
        EventType.TEST_FINISHED,
        phase=Phase.VERIFY,
        iteration=iteration,
        payload={
            "template": prepare.test_template,
            "paths": prepare.test_paths,
            "ok": result.ok,
            "error_code": result.error.code if result.error else None,
        },
    )

    if not result.ok or result.data is None:
        message = result.error.message if result.error else "未知错误"
        return VerifyResult(passed=False, exit_code=-1, error=message)

    data = result.data
    return VerifyResult(
        passed=bool(data.passed),
        exit_code=int(data.exit_code),
        tests_total=data.tests_total,
        tests_passed=data.tests_passed,
        tests_failed=data.tests_failed,
        failures=[{"test_id": str(f.test_id), "message": str(f.message)} for f in data.failures],
        output=str(data.stdout)[:4000],
        timed_out=bool(data.timed_out),
    )


# ------------------------------------------------------------------ report
async def run_report(
    ctx: PhaseContext,
    *,
    prepare: PrepareResult,
    status: TaskStatus,
    stop_reason: StopReason,
    iterations: list[dict[str, Any]],
    incomplete_note: str,
) -> ReportResult:
    """report 阶段：**固定流程**，直接调 git_diff / git_status 生成可读报告。"""
    tool_ctx = ctx.tool_ctx(Phase.REPORT)

    diff_result = await ctx.registry.invoke(
        "git_diff", {"against_base": True}, tool_ctx, Phase.REPORT
    )
    diff = ""
    if diff_result.ok and diff_result.data is not None:
        diff = str(diff_result.data.diff)
    elif diff_result.error is not None:
        logger.warning("report_diff_failed", error_code=diff_result.error.code)

    status_result = await ctx.registry.invoke("git_status", {}, tool_ctx, Phase.REPORT)
    status_summary = ""
    if status_result.ok and status_result.data is not None:
        status_summary = str(status_result.data.summary)
    elif status_result.error is not None:
        logger.warning("report_status_failed", error_code=status_result.error.code)

    # 变更文件从 diff 头解析，而不是从 git status 的人类可读摘要里猜——
    # 摘要格式是给模型看的，不保证结构稳定。
    changed_files = _changed_files_from_diff(diff)

    markdown = _render_report(
        prepare=prepare,
        status=status,
        stop_reason=stop_reason,
        iterations=iterations,
        diff=diff,
        status_summary=status_summary,
        incomplete_note=incomplete_note,
    )
    return ReportResult(
        diff=diff,
        status_summary=status_summary,
        changed_files=changed_files,
        markdown=markdown,
    )


def _changed_files_from_diff(diff: str) -> list[str]:
    """从 unified diff 的 ``diff --git a/x b/x`` 头解析变更文件。

    **为什么不用 git status 摘要**：摘要格式是给模型看的人类可读文本，
    不保证结构稳定；diff 头是机器可解析的。
    """
    files: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("diff --git "):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        target = parts[3]
        path = target[2:] if target.startswith("b/") else target
        if path and path not in files:
            files.append(path)
    return files


def _render_report(
    *,
    prepare: PrepareResult,
    status: TaskStatus,
    stop_reason: StopReason,
    iterations: list[dict[str, Any]],
    diff: str,
    status_summary: str,
    incomplete_note: str,
) -> str:
    """渲染 Markdown 报告。"""
    lines: list[str] = [
        f"# RepoPilot 修复报告：{prepare.repo_name}",
        "",
        f"- 任务状态：`{status}`",
        f"- 停止原因：`{stop_reason}`",
        f"- 基线 commit：`{prepare.base_commit[:12]}`",
        f"- 迭代轮数：{len(iterations)}",
        "",
    ]

    if incomplete_note:
        lines.extend(["## 未完成说明", "", incomplete_note, ""])

    if iterations:
        lines.extend(["## 迭代记录", ""])
        for item in iterations:
            lines.append(
                f"- 第 {item['index']} 轮：补丁成功 {item['patches_applied']} / "
                f"失败 {item['patches_rejected']}；测试 "
                f"{'通过' if item['tests_passed'] else '未通过'}"
                f"（exit={item['exit_code']}）"
            )
        lines.append("")

    lines.extend(["## 变更状态", "", "```", status_summary or "（无变更）", "```", ""])
    lines.extend(["## Diff", "", "```diff", diff or "（无变更）", "```", ""])
    return "\n".join(lines)
