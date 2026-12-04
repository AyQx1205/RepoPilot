"""git_diff 工具：查看代码变更。"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["GitDiffTool"]


class GitDiffInput(ToolInputBase):
    """git_diff 输入。"""

    path: str | None = Field(
        default=None,
        max_length=500,
        description="只看某个文件的 diff。省略则看全部改动。",
    )
    against_base: bool = Field(
        default=True,
        description="true 表示对比任务起始 commit（看到本任务全部改动）；"
        "false 表示只看未暂存的工作区改动。",
    )


class GitDiffOutput(BaseModel):
    """git_diff 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    diff: str = Field(description="unified diff 文本")
    lines: int = Field(ge=0, description="diff 行数")
    truncated: bool = Field(description="是否因长度上限被截断")
    has_changes: bool


class GitDiffTool(Tool[GitDiffInput, GitDiffOutput]):
    """查看代码变更。

    **何时用**：想确认某个补丁实际改了什么、或任务结束时汇总全部改动时。
    **何时不用**：只想知道哪些文件被改了时用 ``git_status``（更省上下文）。
    """

    name: ClassVar[str] = "git_diff"
    description: ClassVar[str] = (
        "查看代码变更（unified diff 格式）。默认对比任务起始 commit，"
        "能看到本任务的全部改动；也可用 path 只看某个文件。"
        "只想知道哪些文件被改了时用 git_status（更省上下文）。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = GitDiffInput
    output_model: ClassVar[type[BaseModel]] = GitDiffOutput

    # diff 输出上限（字符）。diff 可能很长，截断并明确告知。
    _MAX_DIFF_CHARS: ClassVar[int] = 8000

    async def _execute(self, validated: GitDiffInput, ctx: ToolContext) -> GitDiffOutput:
        if validated.against_base:
            diff = ctx.workspace.git_diff_against_base(validated.path)
        else:
            diff = ctx.workspace.git_diff(validated.path)

        truncated = len(diff) > self._MAX_DIFF_CHARS
        if truncated:
            diff = (
                diff[: self._MAX_DIFF_CHARS] + f"\n... [diff 过长已截断，共 {len(diff)} 字符。"
                "用 path 参数分文件查看]"
            )

        return GitDiffOutput(
            diff=diff,
            lines=diff.count("\n") + 1 if diff else 0,
            truncated=truncated,
            has_changes=bool(diff.strip()),
        )
