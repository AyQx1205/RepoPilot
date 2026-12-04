"""search_code 工具：搜索代码。

**本模块只负责「工具契约」**（参数校验、结果结构化、给模型的描述），
实际搜索引擎在 ``repopilot.context.search``——它同时被 Context Builder 复用，
放在下层避免重复实现（工具层在 context 层之上）。

**ACI 设计要点**见 ``context/search.py`` 的模块文档。
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.context.search import SearchParams, search_code
from repopilot.domain.types import ToolPermission
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["SearchCodeTool"]

# 重新导出，保持既有调用点兼容（测试与外部代码曾从本模块导入）
from repopilot.context.search import find_ripgrep as find_ripgrep


class SearchCodeInput(ToolInputBase):
    """search_code 输入。"""

    query: str = Field(
        min_length=1,
        max_length=200,
        description="搜索内容。正则表达式（支持 ripgrep 语法）。搜索字面量时用简单字符串即可。",
    )
    file_pattern: str | None = Field(
        default=None,
        max_length=100,
        description="限定文件类型，如 '*.py'、'*.{ts,tsx}'。省略则搜索所有文本文件。",
    )
    case_sensitive: bool = Field(default=False, description="是否区分大小写")
    max_results: int = Field(default=30, ge=1, le=100, description="最多返回的命中数。上限 100。")
    context_lines: int = Field(
        default=1, ge=0, le=3, description="每个命中前后显示的上下文行数。上限 3。"
    )


class SearchMatch(BaseModel):
    """单个命中。"""

    model_config = {"frozen": True, "extra": "forbid"}

    file: str = Field(description="相对仓库根的路径")
    line: int = Field(ge=1, description="命中行号")
    text: str = Field(description="命中行内容（已截断）")
    context_before: list[str] = Field(default_factory=list)
    context_after: list[str] = Field(default_factory=list)


class SearchCodeOutput(BaseModel):
    """search_code 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    matches: list[SearchMatch]
    count: int = Field(ge=0)
    total_found: int = Field(ge=0, description="实际命中总数（可能超过返回数）")
    truncated: bool = Field(description="是否因 max_results 被截断")
    backend: str = Field(description="使用的搜索引擎：ripgrep 或 python")
    query: str


class SearchCodeTool(Tool[SearchCodeInput, SearchCodeOutput]):
    """搜索代码。

    **何时用**：需要定位某个函数、变量、错误信息或字符串出现在哪里时。
    **何时不用**：已知文件路径要读内容时用 ``read_file``（更快更准）。
    """

    name: ClassVar[str] = "search_code"
    description: ClassVar[str] = (
        "在仓库中搜索代码内容（支持正则）。返回命中的文件、行号与少量上下文，"
        "不会倾倒整个文件。若结果被截断，说明命中太多——请用更具体的 query "
        "或 file_pattern 缩小范围，不要重复同样的搜索。"
        "已知文件路径时用 read_file。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = SearchCodeInput
    output_model: ClassVar[type[BaseModel]] = SearchCodeOutput

    async def _execute(self, validated: SearchCodeInput, ctx: ToolContext) -> SearchCodeOutput:
        outcome = await search_code(
            Path(ctx.workspace.root),
            SearchParams(
                query=validated.query,
                file_pattern=validated.file_pattern,
                case_sensitive=validated.case_sensitive,
                max_results=validated.max_results,
                context_lines=validated.context_lines,
            ),
        )

        matches = [
            SearchMatch(
                file=hit.file,
                line=hit.line,
                text=hit.text,
                context_before=list(hit.context_before),
                context_after=list(hit.context_after),
            )
            for hit in outcome.hits
        ]
        return SearchCodeOutput(
            matches=matches,
            count=len(matches),
            total_found=outcome.total_found,
            truncated=outcome.total_found > len(matches),
            backend=outcome.backend,
            query=validated.query,
        )
