"""git_status 工具：查看 Git 状态。"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["GitStatusTool"]


class GitStatusInput(ToolInputBase):
    """git_status 无参数。"""


class GitStatusOutput(BaseModel):
    """git_status 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    branch: str
    commit: str
    is_dirty: bool
    modified: list[str]
    untracked: list[str]
    staged: list[str]
    deleted: list[str]
    summary: str = Field(default="", description="人类可读摘要")


class GitStatusTool(Tool[GitStatusInput, GitStatusOutput]):
    """查看 Git 状态。

    **何时用**：想确认当前有哪些文件被修改、新增或删除时。
    **何时不用**：想看具体改了什么内容时用 ``git_diff``。
    """

    name: ClassVar[str] = "git_status"
    description: ClassVar[str] = (
        "查看当前 Git 工作区状态：分支、commit、已修改/未跟踪/已暂存/已删除的文件列表。"
        "想看具体改动内容时用 git_diff。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = GitStatusInput
    output_model: ClassVar[type[BaseModel]] = GitStatusOutput

    async def _execute(self, validated: GitStatusInput, ctx: ToolContext) -> GitStatusOutput:
        status = ctx.workspace.git_status()
        parts: list[str] = []
        if status.modified:
            parts.append(f"{len(status.modified)} 个已修改")
        if status.untracked:
            parts.append(f"{len(status.untracked)} 个未跟踪")
        if status.deleted:
            parts.append(f"{len(status.deleted)} 个已删除")
        if status.staged:
            parts.append(f"{len(status.staged)} 个已暂存")
        summary = "、".join(parts) if parts else "工作区干净，无改动"

        return GitStatusOutput(
            branch=status.branch,
            commit=status.commit,
            is_dirty=status.is_dirty,
            modified=status.modified,
            untracked=status.untracked,
            staged=status.staged,
            deleted=status.deleted,
            summary=summary,
        )
