"""Tool System：Agent 改变外部世界的唯一手段。

**安全边界**：
- 模型不能绕过工具权限直接操作文件。
- 工具不向 Agent 循环抛异常（统一返回结构化 ``ToolResult``）。
- 阶段即权限边界（见 ``registry.PHASE_TOOL_ALLOWLIST``）。
"""

from repopilot.tools.base import Tool, ToolContext, ToolError, ToolInputBase, ToolResult
from repopilot.tools.registry import (
    PHASE_TOOL_ALLOWLIST,
    ToolRegistry,
    build_default_registry,
)

__all__ = [
    "PHASE_TOOL_ALLOWLIST",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolInputBase",
    "ToolRegistry",
    "ToolResult",
    "build_default_registry",
]
