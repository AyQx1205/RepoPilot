"""Orchestrator 层：阶段编排与迭代控制。

**核心设计**（Phase 0 决策 C3）：固定外层流程 + 局部有界自主循环。
``prepare`` / ``verify`` / ``report`` 是固定流程（不调模型决策），
``explore`` / ``plan`` / ``fix`` 是有界自主阶段。
"""

from repopilot.orchestrator.iteration import IterationController, build_test_feedback
from repopilot.orchestrator.phases import (
    ExploreResult,
    FixResult,
    PhaseContext,
    PlanResult,
    PrepareResult,
    ReportResult,
    VerifyResult,
    resolve_test_template,
    run_explore,
    run_fix,
    run_plan,
    run_prepare,
    run_report,
    run_verify,
)
from repopilot.orchestrator.pipeline import (
    IterationRecord,
    PipelineConfig,
    TaskPipeline,
    TaskResult,
    build_workspace,
)
from repopilot.orchestrator.prompts import (
    EXPLORE_PROMPT,
    FIX_PROMPT,
    PLAN_PROMPT,
    PROMPT_VERSION,
)

__all__ = [
    "EXPLORE_PROMPT",
    "FIX_PROMPT",
    "PLAN_PROMPT",
    "PROMPT_VERSION",
    "ExploreResult",
    "FixResult",
    "IterationController",
    "IterationRecord",
    "PhaseContext",
    "PipelineConfig",
    "PlanResult",
    "PrepareResult",
    "ReportResult",
    "TaskPipeline",
    "TaskResult",
    "VerifyResult",
    "build_test_feedback",
    "build_workspace",
    "resolve_test_template",
    "run_explore",
    "run_fix",
    "run_plan",
    "run_prepare",
    "run_report",
    "run_verify",
]
