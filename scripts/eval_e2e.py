#!/usr/bin/env python
"""Phase 1 端到端评测 CLI。

**用法**：

    # 干跑：用 oracle 补丁验证评测器本身（不需要 API Key）
    python scripts/eval_e2e.py --dry-run

    # 真实评测：需要 DASHSCOPE_API_KEY
    python scripts/eval_e2e.py --model qwen3.7-flash --output docs/EVAL_PHASE1.md

**dry-run 的意义**：oracle 已知正确答案，如果它都拿不到满分，
说明评测链路有问题，而不是模型不行。这是区分「评测器 bug」与
「模型能力不足」的关键手段——两者结论完全不同。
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

from repopilot.config import load_settings
from repopilot.context.assembler import ContextAssembler
from repopilot.eval.fixtures import all_fixtures, get_fixture
from repopilot.eval.runner import EvalRunner, build_oracle_llm
from repopilot.logging import configure_logging, get_logger

logger = get_logger(__name__)


def _build_real_llm_factory(model_override: str | None) -> Any:
    """构造真实百炼客户端工厂。"""
    from repopilot.llm.openai_compatible import OpenAICompatibleClient

    settings, models_config = load_settings(require_api_key=True)
    if model_override:
        models_config.get_model(model_override)  # 提前校验

    def factory(_spec: Any) -> Any:
        api_key = settings.dashscope_api_key
        assert api_key is not None
        return OpenAICompatibleClient(
            models_config,
            api_key=api_key.get_secret_value(),
            base_url_override=settings.llm_base_url,
        )

    return factory


def _write_report(output: Path, markdown: str) -> None:
    """写报告文件（同步阻塞，交给 ``asyncio.to_thread`` 调用）。

    **为什么要单独抽出来**：``mkdir`` / ``write_text`` 是阻塞 IO，
    在 ``async def`` 里直接调会卡住事件循环（ASYNC240）。
    评测本身全是 await，唯一的阻塞点就是这里，值得单独隔离。
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    logger.info("eval_report_written", path=str(output))


async def main_async(args: argparse.Namespace) -> int:
    configure_logging(level=args.log_level, fmt="json")

    _settings, models_config = load_settings(require_api_key=not args.dry_run)
    assembler = ContextAssembler(models_config.context)

    if args.dry_run:
        llm_factory = build_oracle_llm
        notes = "DRY-RUN：使用 oracle 补丁，仅验证评测器本身，不代表模型能力"
        model = "oracle"
    else:
        llm_factory = _build_real_llm_factory(args.model)
        notes = "真实模型评测"
        model = args.model or models_config.default_model

    specs = tuple(get_fixture(fid) for fid in args.fixtures) if args.fixtures else all_fixtures()

    with tempfile.TemporaryDirectory(prefix="repopilot-eval-") as tmp:
        runner = EvalRunner(
            llm_factory=llm_factory,
            assembler=assembler,
            workdir=Path(tmp) / "repos",
            budget_cny=args.budget_cny,
            max_iterations=args.max_iterations,
            tier_warn_tokens=models_config.budget.tier_breach_warn_input_tokens,
            use_docker=args.docker,
        )
        report = await runner.run_all(specs, model=model, notes=notes)

    markdown = report.render()
    print(markdown)

    if args.output:
        await asyncio.to_thread(_write_report, Path(args.output), markdown)

    if args.dry_run:
        # 干跑必须满分，否则是评测器或 fixture 的 bug
        if not report.passed():
            print("❌ DRY-RUN 未满分：评测器或 fixture 有问题，请先修再评测模型", file=sys.stderr)
            return 1
        print("✅ DRY-RUN 满分：评测器与 fixture 自检通过")
        return 0

    return 0 if report.passed() else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoPilot Phase 1 端到端评测")
    parser.add_argument("--dry-run", action="store_true", help="用 oracle 补丁验证评测器")
    parser.add_argument(
        "--docker",
        action="store_true",
        help="在 Docker 容器内执行测试（隔离环境，需先构建 repopilot-executor:1.0.0）",
    )
    parser.add_argument("--model", default=None, help="模型名（省略则用配置默认）")
    parser.add_argument("--fixtures", nargs="*", default=None, help="只跑指定 fixture ID")
    parser.add_argument("--budget-cny", type=float, default=5.0, help="单任务成本上限")
    parser.add_argument("--max-iterations", type=int, default=3, help="fix/verify 最大迭代轮数")
    parser.add_argument("--output", default=None, help="报告输出路径（Markdown）")
    parser.add_argument("--log-level", default="info", help="日志级别")
    args = parser.parse_args()

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
