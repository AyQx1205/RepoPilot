#!/usr/bin/env python
"""单条 fixture 诊断：把一次真实运行的中间产物摊开。

**为什么需要它**：评测报告只给汇总指标。遇到「定位 ✗ 但端到端 ✓」这种
自相矛盾的结果，靠看报告无法定性——可能是模型没把目标文件/符号说清楚
（模型问题），也可能是判据口径太窄（指标问题）。两者的修复方向完全相反：
前者要加强提示，后者要改判据。只有把 conclusion 原文和各阶段的
stop_reason 摊开才能区分。

**用法**：

    # 诊断定位判据（L3 曾出现「定位 ✗ / 端到端 ✓」）
    python scripts/diag_fixture.py --fixture L3_cross_file_call --docker

    # 只看结论不跑容器（不改文件语义时更快，但隔离性不同）
    python scripts/diag_fixture.py --fixture L1_single_file_logic

**成本**：约 ¥0.004/次（含 ~10 次模型调用），比重新跑全量便宜一个数量级。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path
from typing import Any

# 允许直接从仓库根运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from repopilot.config import ModelsConfig, load_settings
from repopilot.context.assembler import ContextAssembler
from repopilot.eval.fixtures import FixtureSpec, get_fixture, materialize
from repopilot.eval.metrics import judge_localization
from repopilot.llm.openai_compatible import OpenAICompatibleClient
from repopilot.logging import configure_logging
from repopilot.orchestrator.pipeline import PipelineConfig, TaskPipeline, TaskResult
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import InMemoryEventRecorder
from repopilot.tools.registry import build_default_registry
from repopilot.workspace.local import LocalWorkspace


def _build_llm(models_config: ModelsConfig, api_key: str, base_url: str | None) -> Any:
    """构造真实客户端。"""
    return OpenAICompatibleClient(models_config, api_key=api_key, base_url_override=base_url)


async def _run(args: argparse.Namespace, spec: FixtureSpec) -> TaskResult:
    """跑一条 fixture，返回完整 TaskResult（不做指标聚合）。"""
    settings, models_config = load_settings(require_api_key=True)
    api_key = settings.dashscope_api_key
    assert api_key is not None

    tool_extra: dict[str, Any] = {}
    container_manager: Any | None = None
    container_handle: Any | None = None

    with tempfile.TemporaryDirectory(prefix="repopilot-diag-") as tmp:
        repo_root = materialize(spec, Path(tmp) / "repos")
        workspace = LocalWorkspace.open_existing(repo_root)

        if args.docker:
            from repopilot.workspace.docker import ContainerManager, DockerExecutor
            from repopilot.workspace.execution import ExecutionBackend

            manager = ContainerManager(
                ExecutionBackend(backend="docker", image=settings.executor_image)
            )
            handle = manager.create(f"diag-{spec.id.replace('_', '-')}", repo_root)
            container_manager, container_handle = manager, handle
            tool_extra["executor"] = DockerExecutor(handle)

        pipeline = TaskPipeline(
            llm=_build_llm(models_config, api_key.get_secret_value(), settings.llm_base_url),
            registry=build_default_registry(),
            recorder=InMemoryEventRecorder(),
            budget=Budget(limit_cny=args.budget_cny),
            assembler=ContextAssembler(models_config.context),
            config=PipelineConfig(max_iterations=args.max_iterations),
        )
        try:
            return await pipeline.run(
                task_id=f"diag-{spec.id}",
                issue=spec.issue,
                workspace=workspace,
                tool_extra=tool_extra,
            )
        finally:
            # 顺序：先删容器再删工作目录（容器挂载着工作目录）
            if container_handle is not None and container_manager is not None:
                container_manager.remove(container_handle)
            workspace.cleanup()


def _dump(spec: FixtureSpec, result: TaskResult) -> None:
    """把定位判据与各阶段产物打印出来。"""
    conclusion = result.explore.conclusion if result.explore else ""
    text = conclusion.lower()
    has_file = spec.target_file.lower() in text
    has_symbol = spec.target_symbol.lower() in text

    print("=" * 72)
    print(f"fixture: {spec.id}  ({spec.difficulty})  {spec.title}")
    print("=" * 72)
    print(f"任务状态: {result.status}   停止原因: {result.stop_reason}")
    if result.error:
        print(f"错误: {result.error}")

    print("\n--- 定位判据拆解 ---")
    print(f"target_file   期望包含 {spec.target_file!r}     实际: {'✓' if has_file else '✗'}")
    print(f"target_symbol 期望包含 {spec.target_symbol!r}   实际: {'✓' if has_symbol else '✗'}")
    print(f"判据结论(judge_localization): {judge_localization(conclusion, spec)}")

    print("\n--- explore 结论原文 ---")
    print(conclusion if conclusion else "(空)")

    print("\n--- 各阶段停止原因 ---")
    if result.explore:
        print(
            f"explore: stop={result.explore.stop_reason} "
            f"steps={result.explore.steps} tools={result.explore.tool_calls}"
        )
    if result.plan:
        print(f"plan:    stop={result.plan.stop_reason} steps={result.plan.steps}")

    print("\n--- 迭代明细 ---")
    if not result.iterations:
        print("(无迭代记录)")
    for it in result.iterations:
        print(
            f"#{it.index}: fix stop={it.fix.stop_reason} steps={it.fix.steps} "
            f"applied={it.fix.patches_applied} rejected={it.fix.patches_rejected} "
            f"files={it.fix.changed_files} | verify passed={it.verify.passed} "
            f"exit={it.verify.exit_code} failed={it.verify.tests_failed}"
        )

    print("\n--- 未完成说明 ---")
    print(result.incomplete_note or "(无)")


async def main_async(args: argparse.Namespace) -> int:
    configure_logging(level=args.log_level, fmt="text")
    spec = get_fixture(args.fixture)
    result = await _run(args, spec)
    _dump(spec, result)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="单条 fixture 诊断")
    parser.add_argument("--fixture", required=True, help="fixture ID，如 L3_cross_file_call")
    parser.add_argument("--docker", action="store_true", help="在容器内执行测试")
    parser.add_argument("--budget-cny", type=float, default=5.0, help="单任务成本上限")
    parser.add_argument("--max-iterations", type=int, default=3, help="fix/verify 最大迭代轮数")
    parser.add_argument("--log-level", default="warning", help="日志级别（诊断默认只看结果）")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
