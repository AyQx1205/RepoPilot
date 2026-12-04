"""评测执行器：把 fixture 跑过完整流水线并采集指标。

**dry-run 模式的意义**：用 oracle 补丁（已知正确答案）跑一遍，
验证的是**评测器本身**是否正确——如果 oracle 都拿不到满分，
说明评测链路有问题，而不是模型不行。这是区分「评测器 bug」与
「模型能力不足」的关键手段。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import CostRecord, TokenUsage
from repopilot.eval.fixtures import FixtureSpec, all_fixtures, materialize
from repopilot.eval.metrics import (
    EvalReport,
    TaskMetrics,
    judge_first_patch_success,
    judge_localization,
)
from repopilot.llm.base import LLMRequest, LLMResponse, ToolCall
from repopilot.logging import get_logger
from repopilot.orchestrator.pipeline import PipelineConfig, TaskPipeline
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import InMemoryEventRecorder
from repopilot.tools.registry import ToolRegistry, build_default_registry
from repopilot.workspace.local import LocalWorkspace

__all__ = ["EvalRunner", "OracleLLM", "build_oracle_llm"]

logger = get_logger(__name__)


class OracleLLM:
    """已知正确答案的假模型（dry-run 用）。

    **只用于验证评测器**，绝不能用来产出评测结论——
    它的定位结论是硬编码的，补丁是 oracle 补丁。
    """

    def __init__(self, spec: FixtureSpec) -> None:
        self._spec = spec
        self._script: list[LLMResponse] = [
            self._text(f"根因在 {spec.target_file} 的 {spec.target_symbol}。"),
            self._text(f"计划：修改 {spec.target_file} 的 {spec.target_symbol}。"),
            self._patch(),
            self._text("已按计划修改。"),
        ]
        self.closed = False

    @staticmethod
    def _text(content: str) -> LLMResponse:
        return _response(content=content)

    def _patch(self) -> LLMResponse:
        fix = self._spec.oracle_fix
        return _response(
            tool_calls=[
                ToolCall(
                    id="oracle-1",
                    name="apply_patch",
                    arguments={
                        "path": fix.path,
                        "old_content": fix.old_content,
                        "new_content": fix.new_content,
                    },
                )
            ]
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if not self._script:
            raise AssertionError("OracleLLM 脚本耗尽——流程与预期不符")
        return self._script.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def _response(*, content: str = "", tool_calls: list[ToolCall] | None = None) -> LLMResponse:
    calls = tool_calls or []
    usage = TokenUsage(prompt_tokens=4_000, completion_tokens=200, total_tokens=4_200)
    return LLMResponse(
        content=content,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        cost=CostRecord(
            model="qwen3.7-flash",
            usage=usage,
            cost_cny=0.002,
            pricing_tier="tier_32k",
            latency_ms=100,
        ),
        model="qwen3.7-flash",
    )


def build_oracle_llm(spec: FixtureSpec) -> OracleLLM:
    """构造某 fixture 的 oracle 客户端。"""
    return OracleLLM(spec)


@dataclass
class EvalRunner:
    """评测执行器。

    用法::

        runner = EvalRunner(
            llm_factory=lambda spec: build_oracle_llm(spec),
            assembler=ContextAssembler(models_config.context),
            workdir=Path("./.repopilot/eval"),
        )
        report = await runner.run_all()
    """

    llm_factory: Callable[[FixtureSpec], Any]
    assembler: ContextAssembler
    workdir: Path
    budget_cny: float = 5.0
    max_iterations: int = 3
    tier_warn_tokens: int = 32_000
    registry: ToolRegistry | None = None

    def __post_init__(self) -> None:
        if self.registry is None:
            self.registry = build_default_registry()

    async def run_fixture(self, spec: FixtureSpec) -> TaskMetrics:
        """跑单个 fixture 并采集指标。"""
        self.workdir.mkdir(parents=True, exist_ok=True)
        repo_root = materialize(spec, self.workdir)
        workspace = LocalWorkspace.open_existing(repo_root)

        recorder = InMemoryEventRecorder()
        budget = Budget(limit_cny=self.budget_cny, tier_warn_tokens=self.tier_warn_tokens)
        pipeline = TaskPipeline(
            llm=self.llm_factory(spec),
            registry=self.registry or build_default_registry(),
            recorder=recorder,
            budget=budget,
            assembler=self.assembler,
            config=PipelineConfig(max_iterations=self.max_iterations),
        )

        started = time.monotonic()
        try:
            result = await pipeline.run(
                task_id=f"eval-{spec.id}",
                issue=spec.issue,
                workspace=workspace,
            )
        finally:
            duration = time.monotonic() - started
            try:
                workspace.cleanup()
            except Exception:
                logger.warning("eval_workspace_cleanup_failed", fixture=spec.id)

        conclusion = result.explore.conclusion if result.explore else ""
        return TaskMetrics(
            fixture_id=spec.id,
            difficulty=spec.difficulty,
            localization_correct=judge_localization(conclusion, spec),
            first_patch_success=judge_first_patch_success(result.iterations),
            e2e_success=any(item.verify.passed for item in result.iterations),
            iterations=len(result.iterations),
            llm_calls=budget.llm_calls,
            cost_cny=budget.spent_cny,
            tier_breach_ratio=budget.tier_breach_ratio(),
            duration_s=duration,
            stop_reason=str(result.stop_reason),
            error=result.error,
        )

    async def run_all(
        self,
        specs: tuple[FixtureSpec, ...] | None = None,
        *,
        model: str = "",
        notes: str = "",
    ) -> EvalReport:
        """跑全部 fixture。"""
        targets = specs or all_fixtures()
        metrics: list[TaskMetrics] = []
        for spec in targets:
            logger.info("eval_fixture_start", fixture=spec.id, difficulty=spec.difficulty)
            metrics.append(await self.run_fixture(spec))
        return EvalReport(metrics=tuple(metrics), model=model, notes=notes)
