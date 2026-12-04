"""list_files 工具：查看项目文件。"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["ListFilesTool"]


class ListFilesInput(ToolInputBase):
    """list_files 输入。"""

    directory: str = Field(
        default=".",
        max_length=500,
        description="相对仓库根的目录路径。'.' 表示仓库根。",
    )
    pattern: str = Field(
        default="*",
        max_length=100,
        description="glob 模式，如 '*.py'、'**/test_*.py'。默认 '*' 匹配所有文件。",
    )
    max_results: int = Field(default=100, ge=1, le=500, description="最多返回的文件数。上限 500。")


class ListFilesOutput(BaseModel):
    """list_files 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    files: list[str] = Field(description="相对仓库根的 POSIX 路径")
    count: int = Field(ge=0)
    truncated: bool = Field(description="是否因 max_results 被截断")
    directory: str
    pattern: str


class ListFilesTool(Tool[ListFilesInput, ListFilesOutput]):
    """列出仓库文件。

    **何时用**：需要了解项目结构、确认某个文件是否存在、
    或找出某类文件的分布时使用。
    **何时不用**：已知确切路径要读内容时用 ``read_file``；
    要找特定代码内容时用 ``search_code``（不要靠列文件再逐个读）。
    """

    name: ClassVar[str] = "list_files"
    description: ClassVar[str] = (
        "列出仓库中的文件。用于了解项目结构、确认文件是否存在、"
        "或查看某类文件的分布。默认跳过 .git、node_modules、__pycache__ 等噪声目录。"
        "已知确切路径要读内容时用 read_file；要找特定代码用 search_code。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = ListFilesInput
    output_model: ClassVar[type[BaseModel]] = ListFilesOutput

    async def _execute(self, validated: ListFilesInput, ctx: ToolContext) -> ListFilesOutput:
        files = ctx.workspace.list_files(
            relative_dir=validated.directory,
            pattern=validated.pattern,
            max_results=validated.max_results,
        )
        # list_files 内部按 max_results 截断但不知道是否命中上限
        truncated = len(files) >= validated.max_results
        return ListFilesOutput(
            files=files,
            count=len(files),
            truncated=truncated,
            directory=validated.directory,
            pattern=validated.pattern,
        )
