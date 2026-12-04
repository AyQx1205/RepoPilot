"""工具注册表：按阶段白名单控制模型可用的工具。

**阶段即权限边界**：`explore` 阶段拿不到 `apply_patch`——这是防止
「没看清问题就动手」的结构性保障，不依赖 prompt 说「请先别改」。

注册表在两个层面校验权限：

1. **注册时**：工具名重复直接报错（不静默覆盖）。
2. **调用时**：模型请求的工具不在当前阶段白名单内 → 结构化错误 +
   告知当前阶段可用的工具列表（让模型改用正确的工具，而不是卡死）。
"""

from __future__ import annotations

from typing import Any

from repopilot.domain.types import Phase, ToolPermission
from repopilot.exceptions import ConfigError
from repopilot.llm.base import ToolSchema
from repopilot.logging import get_logger
from repopilot.tools.base import Tool, ToolContext, ToolResult

__all__ = ["PHASE_TOOL_ALLOWLIST", "ToolRegistry"]

logger = get_logger(__name__)

# 阶段工具白名单。**这是安全边界的核心配置**，修改需谨慎。
#
# 设计依据：
# - explore 只能读：定位问题阶段不需要也不应该改代码。
# - plan 只能读：制定计划不等于动手。
# - fix 才能写：改代码是唯一需要 L1 权限的阶段。
# - verify 只能读 + 跑测试：验证阶段不应再改代码。
# - prepare / report 是固定流程，不调模型决策（白名单为空）。
PHASE_TOOL_ALLOWLIST: dict[Phase, frozenset[str]] = {
    Phase.PREPARE: frozenset(),
    Phase.EXPLORE: frozenset(
        {"list_files", "search_code", "read_file", "inspect_symbol", "git_status", "git_diff"}
    ),
    Phase.PLAN: frozenset(
        {"list_files", "search_code", "read_file", "inspect_symbol", "git_status", "git_diff"}
    ),
    Phase.FIX: frozenset(
        {
            "list_files",
            "search_code",
            "read_file",
            "inspect_symbol",
            "apply_patch",
            "git_status",
            "git_diff",
        }
    ),
    Phase.VERIFY: frozenset({"run_tests", "git_diff", "git_status", "read_file"}),
    Phase.REPORT: frozenset({"git_diff", "git_status"}),
}

# L2 工具（不可逆写）在任何阶段都不可用。Phase 1 不注册任何 L2 工具；
# 这条断言防止未来误加。
_FORBIDDEN_PERMISSION = ToolPermission.L2_IRREVERSIBLE_WRITE


class ToolRegistry:
    """工具注册表。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool[Any, Any]] = {}

    def register(self, tool: Tool[Any, Any]) -> None:
        """注册工具。

        Raises:
            ConfigError: 工具名重复，或试图注册 L2 工具。
        """
        if tool.name in self._tools:
            raise ConfigError(
                f"工具名重复：{tool.name}",
                code="duplicate_tool_name",
                details={"tool": tool.name},
            )
        if tool.permission == _FORBIDDEN_PERMISSION:
            raise ConfigError(
                f"禁止注册 L2（不可逆写）工具：{tool.name}",
                code="l2_tool_forbidden",
                details={"tool": tool.name, "permission": str(tool.permission)},
                hint="L2 工具（删除文件、push、任意 shell）需显式评审后才能引入",
            )
        self._tools[tool.name] = tool
        logger.debug("tool_registered", tool=tool.name, permission=str(tool.permission))

    def get(self, name: str) -> Tool[Any, Any] | None:
        """取工具实例，未注册返回 None。"""
        return self._tools.get(name)

    def names(self) -> list[str]:
        """全部已注册工具名（排序）。"""
        return sorted(self._tools)

    def allowed_for_phase(self, phase: Phase) -> list[str]:
        """某阶段允许使用的工具名（排序）。"""
        allowlist = PHASE_TOOL_ALLOWLIST.get(phase, frozenset())
        return sorted(name for name in self._tools if name in allowlist)

    def schemas_for_phase(self, phase: Phase) -> list[ToolSchema]:
        """生成某阶段给模型的工具 schema 列表。

        **顺序必须稳定**（按名称排序）——D17 固定前缀约束要求工具 schema
        逐轮字节不变，否则缓存命中率归零。
        """
        schemas: list[ToolSchema] = []
        for name in self.allowed_for_phase(phase):
            tool = self._tools[name]
            schemas.append(
                ToolSchema(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.json_schema(),
                )
            )
        return schemas

    async def invoke(
        self,
        name: str,
        raw_input: dict[str, Any],
        ctx: ToolContext,
        phase: Phase,
    ) -> ToolResult[Any]:
        """调用工具（含权限校验）。

        **不抛异常**：所有失败都返回 ``ok=False`` 的结构化结果。
        """
        # ---- 1. 工具是否存在 ----
        tool = self._tools.get(name)
        if tool is None:
            available = self.names()
            return ToolResult.failure(
                code="unknown_tool",
                message=f"未知工具：{name}",
                hint=f"可用工具：{', '.join(available) if available else '无'}。请使用其中之一。",
                retryable=True,
                details={"requested": name, "available": available},
            )

        # ---- 2. 阶段权限校验（核心安全边界）----
        allowlist = PHASE_TOOL_ALLOWLIST.get(phase, frozenset())
        if name not in allowlist:
            allowed = self.allowed_for_phase(phase)
            return ToolResult.failure(
                code="tool_not_allowed_in_phase",
                message=f"当前阶段 `{phase}` 不允许使用工具 `{name}`",
                hint=(
                    f"阶段 `{phase}` 可用工具：{', '.join(allowed) if allowed else '无'}。"
                    f"{self._phase_advice(phase, name)}"
                ),
                retryable=False,
                details={"tool": name, "phase": str(phase), "allowed": allowed},
            )

        # ---- 3. 执行 ----
        return await tool.execute(raw_input, ctx)

    @staticmethod
    def _phase_advice(phase: Phase, tool_name: str) -> str:
        """针对「越权调用」给模型的建议。"""
        if tool_name == "apply_patch":
            if phase in (Phase.EXPLORE, Phase.PLAN):
                return "修改代码只能在 `fix` 阶段进行。请先完成定位与计划。"
            return "当前阶段不应修改代码。"
        if tool_name == "run_tests":
            return "运行测试只能在 `verify` 阶段进行。"
        return "请使用当前阶段允许的工具。"

    def validate_phase_config(self) -> None:
        """启动期校验：白名单引用的工具都已注册。

        避免运行时才发现「某个阶段声明的工具不存在」。
        """
        missing: dict[str, list[str]] = {}
        for phase, allowlist in PHASE_TOOL_ALLOWLIST.items():
            unknown = sorted(name for name in allowlist if name not in self._tools)
            if unknown:
                missing[str(phase)] = unknown
        if missing:
            raise ConfigError(
                "阶段白名单引用了未注册的工具",
                code="phase_allowlist_unknown_tools",
                details={"missing": missing, "registered": self.names()},
            )

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools


def build_default_registry() -> ToolRegistry:
    """构建含 8 个初始工具的默认注册表。

    Raises:
        ConfigError: 工具注册冲突或 L2 工具。
    """
    # 延迟 import 避免循环依赖
    from repopilot.tools.impl.apply_patch import ApplyPatchTool
    from repopilot.tools.impl.git_diff import GitDiffTool
    from repopilot.tools.impl.git_status import GitStatusTool
    from repopilot.tools.impl.inspect_symbol import InspectSymbolTool
    from repopilot.tools.impl.list_files import ListFilesTool
    from repopilot.tools.impl.read_file import ReadFileTool
    from repopilot.tools.impl.run_tests import RunTestsTool
    from repopilot.tools.impl.search_code import SearchCodeTool

    registry = ToolRegistry()
    for tool_cls in (
        ListFilesTool,
        SearchCodeTool,
        ReadFileTool,
        InspectSymbolTool,
        ApplyPatchTool,
        RunTestsTool,
        GitDiffTool,
        GitStatusTool,
    ):
        registry.register(tool_cls())
    registry.validate_phase_config()
    return registry
