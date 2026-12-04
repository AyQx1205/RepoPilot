"""端到端评测：验证核心假设——LLM 能否可靠定位并修复真实仓库的问题。

**这是 Phase 1 最重要的一步**：它验证项目是否值得继续投入，
以及所选模型是否够用（风险 R20）。
"""

from repopilot.eval.fixtures import (
    FIXTURES,
    FixtureSpec,
    OracleFix,
    all_fixtures,
    get_fixture,
    materialize,
)
from repopilot.eval.metrics import (
    DECISION_TABLE,
    THRESHOLDS,
    EvalReport,
    TaskMetrics,
    apply_decision_tree,
    judge_first_patch_success,
    judge_localization,
)
from repopilot.eval.runner import EvalRunner, OracleLLM, build_oracle_llm

__all__ = [
    "DECISION_TABLE",
    "FIXTURES",
    "THRESHOLDS",
    "EvalReport",
    "EvalRunner",
    "FixtureSpec",
    "OracleFix",
    "OracleLLM",
    "TaskMetrics",
    "all_fixtures",
    "apply_decision_tree",
    "build_oracle_llm",
    "get_fixture",
    "judge_first_patch_success",
    "judge_localization",
    "materialize",
]
