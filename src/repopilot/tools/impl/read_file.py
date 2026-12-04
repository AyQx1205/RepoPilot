"""read_file 工具：读取文件内容（带行号、支持行范围）。"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["ReadFileTool"]


class ReadFileInput(ToolInputBase):
    """read_file 输入。"""

    path: str = Field(
        min_length=1,
        max_length=500,
        description="相对仓库根的文件路径，如 'src/app.py'。必须是相对路径。",
    )
    start_line: int = Field(default=1, ge=1, description="起始行号（从 1 开始，含）")
    end_line: int | None = Field(
        default=None,
        ge=1,
        description="结束行号（含）。省略则读到本次读取上限。"
        "建议只读需要的区间，避免占用上下文预算。",
    )


class ReadFileOutput(BaseModel):
    """read_file 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    path: str
    content: str = Field(description="带行号的内容，格式为 `行号\\t内容`")
    total_lines: int = Field(ge=0, description="文件总行数")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0)
    truncated: bool = Field(description="是否因单次读取行数上限被截断")


class ReadFileTool(Tool[ReadFileInput, ReadFileOutput]):
    """读取文件内容。

    **何时用**：需要查看某个文件的实际代码实现时。
    **何时不用**：不确定内容在哪个文件时先用 ``search_code`` 定位，
    不要逐个文件试。
    """

    name: ClassVar[str] = "read_file"
    description: ClassVar[str] = (
        "读取文件内容，返回带行号的文本（格式 `行号\\t内容`）。"
        "支持 start_line / end_line 只读需要的区间。"
        "单次读取有行数上限，超出会截断并告知如何继续。"
        "不确定内容在哪个文件时，先用 search_code 定位，不要逐个文件试。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = ReadFileInput
    output_model: ClassVar[type[BaseModel]] = ReadFileOutput

    async def _execute(self, validated: ReadFileInput, ctx: ToolContext) -> ReadFileOutput:
        result = ctx.workspace.read_file(
            relative_path=validated.path,
            start_line=validated.start_line,
            end_line=validated.end_line,
        )
        return ReadFileOutput(
            path=result.path,
            content=result.content,
            total_lines=result.total_lines,
            start_line=result.start_line,
            end_line=result.end_line,
            truncated=result.truncated,
        )
