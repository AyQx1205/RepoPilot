"""Context 层：为 Agent 构建有效上下文。

**职责边界**：
- ``repo_map.py``：仓库摘要（目录结构 / 语言分布 / 测试框架 / 入口文件）。
- ``search.py``：代码搜索引擎（ripgrep 优先，Python 降级）——工具层复用它。
- ``assembler.py``：固定前缀构建、初始消息组装、历史裁剪（死守 32k 档）。

**不做向量库 RAG**（Phase 0 决策）：精确性优先 + 可解释 + 零运维。
"""

from repopilot.context.assembler import (
    BudgetReport,
    ContextAssembler,
    split_rounds,
    validate_tool_pairing,
)
from repopilot.context.repo_map import FileTypeStat, RepoMap, build_repo_map
from repopilot.context.search import (
    SearchHit,
    SearchOutcome,
    SearchParams,
    find_ripgrep,
    search_code,
    search_code_sync,
)

__all__ = [
    "BudgetReport",
    "ContextAssembler",
    "FileTypeStat",
    "RepoMap",
    "SearchHit",
    "SearchOutcome",
    "SearchParams",
    "build_repo_map",
    "find_ripgrep",
    "search_code",
    "search_code_sync",
    "split_rounds",
    "validate_tool_pairing",
]
