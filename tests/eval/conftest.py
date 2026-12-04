"""评测测试公共 fixture。"""

from __future__ import annotations

from repopilot.config import ContextAllocation, ContextConfig


def make_context_config(
    *,
    soft_limit: int = 30_000,
    trigger: int = 26_000,
    keep_last: int = 5,
) -> ContextConfig:
    """构造测试用上下文配置（预算按 soft_limit 等比缩放）。"""
    fixed = soft_limit // 5
    repo = soft_limit // 5
    history = soft_limit // 4
    dynamic = soft_limit // 8
    margin = soft_limit - (fixed + repo + history + dynamic)
    return ContextConfig(
        input_soft_limit_tokens=soft_limit,
        trim_trigger_tokens=trigger,
        allocation=ContextAllocation(
            fixed_prefix_tokens=fixed,
            repo_summary_tokens=repo,
            history_tokens=history,
            dynamic_tokens=dynamic,
            safety_margin_tokens=margin,
        ),
        tool_output_max_chars=3_000,
        keep_last_observations=keep_last,
        read_file_max_lines=150,
    )
