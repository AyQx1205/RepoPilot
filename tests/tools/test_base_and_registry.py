"""Tool System 核心测试：基类、注册表、阶段权限边界。

**阶段权限边界是核心安全机制**：explore 阶段拿不到 apply_patch，
这是防止「没看清问题就动手」的结构性保障，不依赖 prompt。
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from repopilot.domain.types import Phase, ToolPermission
from repopilot.exceptions import BusinessError, ConfigError, InfraError
from repopilot.tools.base import Tool, ToolContext, ToolInputBase, ToolResult
from repopilot.tools.registry import PHASE_TOOL_ALLOWLIST, ToolRegistry, build_default_registry


# ------------------------------------------------------------------ 测试用工具
class _EchoInput(ToolInputBase):
    text: str
    count: int = 1


class _EchoOutput(BaseModel):
    model_config = {"frozen": True, "extra": "forbid"}

    echoed: str


class _EchoTool(Tool[_EchoInput, _EchoOutput]):
    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "回显文本"
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = _EchoInput
    output_model: ClassVar[type[BaseModel]] = _EchoOutput

    async def _execute(self, validated: _EchoInput, ctx: ToolContext) -> _EchoOutput:
        return _EchoOutput(echoed=validated.text * validated.count)


class _BusinessErrorTool(_EchoTool):
    name: ClassVar[str] = "biz_error"

    async def _execute(self, validated: _EchoInput, ctx: ToolContext) -> _EchoOutput:
        raise BusinessError(
            "业务规则违反",
            code="some_business_error",
            hint="换个做法",
            details={"detail_key": "v"},
        )


class _InfraErrorTool(_EchoTool):
    name: ClassVar[str] = "infra_error"

    async def _execute(self, validated: _EchoInput, ctx: ToolContext) -> _EchoOutput:
        raise InfraError("基础设施失败", code="some_infra_error")


class _CrashTool(_EchoTool):
    name: ClassVar[str] = "crash"

    async def _execute(self, validated: _EchoInput, ctx: ToolContext) -> _EchoOutput:
        raise RuntimeError("未预期的 bug")


class _L2Tool(_EchoTool):
    name: ClassVar[str] = "dangerous"
    permission: ClassVar[ToolPermission] = ToolPermission.L2_IRREVERSIBLE_WRITE


@pytest.fixture
def ctx(tmp_workspace: Any) -> ToolContext:
    return ToolContext(task_id="t1", phase="explore", workspace=tmp_workspace)


# ------------------------------------------------------------------ ToolResult
class TestToolResult:
    def test_success_shape(self) -> None:
        result: ToolResult[_EchoOutput] = ToolResult.success(_EchoOutput(echoed="x"))
        view = result.to_model_view()
        assert view["ok"] is True
        assert view["data"]["echoed"] == "x"

    def test_failure_shape(self) -> None:
        result: ToolResult[_EchoOutput] = ToolResult.failure(
            "some_code", "出错了", hint="这样做", retryable=True
        )
        view = result.to_model_view()
        assert view["ok"] is False
        assert view["error"]["code"] == "some_code"
        assert view["error"]["hint"] == "这样做"
        assert view["error"]["retryable"] is True

    def test_hint_included_in_model_view(self) -> None:
        """hint 必须给模型看——这是让模型自我修正的关键。"""
        result: ToolResult[_EchoOutput] = ToolResult.failure("c", "m", hint="修正建议")
        assert "hint" in result.to_model_view()["error"]

    def test_no_hint_key_when_absent(self) -> None:
        result: ToolResult[_EchoOutput] = ToolResult.failure("c", "m")
        assert "hint" not in result.to_model_view()["error"]

    def test_truncation_flagged_to_model(self) -> None:
        """截断必须明确告知模型，不能静默。"""
        result: ToolResult[_EchoOutput] = ToolResult.success(
            _EchoOutput(echoed="x"), truncated=True
        )
        view = result.to_model_view()
        assert view["truncated"] is True
        assert "truncation_note" in view


# ------------------------------------------------------------------ 工具执行
class TestToolExecution:
    @pytest.mark.asyncio
    async def test_success(self, ctx: ToolContext) -> None:
        result = await _EchoTool().execute({"text": "ab", "count": 2}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.echoed == "abab"

    @pytest.mark.asyncio
    async def test_invalid_arguments_returns_failure_not_exception(self, ctx: ToolContext) -> None:
        """参数校验失败必须返回 ok=False，不能抛异常中断循环。"""
        result = await _EchoTool().execute({"text": 123}, ctx)  # text 应为 str
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert result.error.retryable is True  # 改参数后重试有意义

    @pytest.mark.asyncio
    async def test_validation_hint_names_field(self, ctx: ToolContext) -> None:
        """校验错误必须指出具体字段，否则模型不知道怎么改。"""
        result = await _EchoTool().execute({"count": 1}, ctx)  # 缺 text
        assert result.error is not None
        assert "text" in (result.error.hint or "")

    @pytest.mark.asyncio
    async def test_extra_argument_rejected(self, ctx: ToolContext) -> None:
        """模型传未定义参数必须报错，不能静默忽略。"""
        result = await _EchoTool().execute({"text": "x", "unexpected": 1}, ctx)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"

    @pytest.mark.asyncio
    async def test_business_error_converted(self, ctx: ToolContext) -> None:
        """业务异常保留 code / hint / details。"""
        result = await _BusinessErrorTool().execute({"text": "x"}, ctx)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "some_business_error"
        assert result.error.hint == "换个做法"
        assert result.error.details["detail_key"] == "v"
        assert result.error.retryable is False

    @pytest.mark.asyncio
    async def test_infra_error_retryable_preserved(self, ctx: ToolContext) -> None:
        result = await _InfraErrorTool().execute({"text": "x"}, ctx)
        assert result.error is not None
        assert result.error.retryable is True

    @pytest.mark.asyncio
    async def test_unexpected_exception_never_escapes(self, ctx: ToolContext) -> None:
        """未预期异常也必须被捕获——工具绝不能把异常抛到 Agent 循环。"""
        result = await _CrashTool().execute({"text": "x"}, ctx)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "tool_internal_error"
        assert result.error.retryable is False

    def test_json_schema_forbids_additional_properties(self) -> None:
        """防止模型传未定义参数被静默忽略。"""
        schema = _EchoTool().json_schema()
        assert schema["additionalProperties"] is False


# ------------------------------------------------------------------ 注册表
class TestRegistry:
    def test_default_registry_has_8_tools(self) -> None:
        registry = build_default_registry()
        assert len(registry) == 8
        assert set(registry.names()) == {
            "list_files",
            "search_code",
            "read_file",
            "inspect_symbol",
            "apply_patch",
            "run_tests",
            "git_diff",
            "git_status",
        }

    def test_duplicate_name_rejected(self) -> None:
        registry = ToolRegistry()
        registry.register(_EchoTool())
        with pytest.raises(ConfigError) as exc:
            registry.register(_EchoTool())
        assert exc.value.code == "duplicate_tool_name"

    def test_l2_tool_rejected(self) -> None:
        """L2（不可逆写）工具必须被拒绝注册。"""
        registry = ToolRegistry()
        with pytest.raises(ConfigError) as exc:
            registry.register(_L2Tool())
        assert exc.value.code == "l2_tool_forbidden"

    def test_validate_phase_config(self) -> None:
        """白名单引用的工具必须都已注册。"""
        registry = ToolRegistry()
        registry.register(_EchoTool())
        with pytest.raises(ConfigError) as exc:
            registry.validate_phase_config()
        assert exc.value.code == "phase_allowlist_unknown_tools"

    def test_default_registry_passes_validation(self) -> None:
        build_default_registry().validate_phase_config()


# ------------------------------------------------------------------ 阶段权限边界
class TestPhasePermissions:
    @pytest.fixture
    def registry(self) -> ToolRegistry:
        return build_default_registry()

    def test_explore_cannot_patch(self, registry: ToolRegistry) -> None:
        """**核心安全边界**：explore 阶段拿不到 apply_patch。"""
        assert "apply_patch" not in registry.allowed_for_phase(Phase.EXPLORE)
        assert "apply_patch" not in registry.allowed_for_phase(Phase.PLAN)

    def test_fix_can_patch(self, registry: ToolRegistry) -> None:
        assert "apply_patch" in registry.allowed_for_phase(Phase.FIX)

    def test_only_verify_can_run_tests(self, registry: ToolRegistry) -> None:
        assert "run_tests" in registry.allowed_for_phase(Phase.VERIFY)
        assert "run_tests" not in registry.allowed_for_phase(Phase.EXPLORE)
        assert "run_tests" not in registry.allowed_for_phase(Phase.FIX)

    def test_prepare_and_report_have_no_decision_tools(self, registry: ToolRegistry) -> None:
        """prepare / report 是固定流程，不调模型决策。"""
        assert registry.allowed_for_phase(Phase.PREPARE) == []
        assert "apply_patch" not in registry.allowed_for_phase(Phase.REPORT)

    @pytest.mark.asyncio
    async def test_patch_blocked_in_explore(self, registry: ToolRegistry, ctx: ToolContext) -> None:
        """越权调用必须返回结构化错误 + 建议，不是抛异常。"""
        result = await registry.invoke(
            "apply_patch",
            {"path": "a.py", "old_content": "x", "new_content": "y"},
            ctx,
            Phase.EXPLORE,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "tool_not_allowed_in_phase"
        assert "fix" in (result.error.hint or "")
        assert result.error.details["phase"] == "explore"

    @pytest.mark.asyncio
    async def test_run_tests_blocked_in_fix(self, registry: ToolRegistry, ctx: ToolContext) -> None:
        result = await registry.invoke("run_tests", {}, ctx, Phase.FIX)
        assert result.error is not None
        assert result.error.code == "tool_not_allowed_in_phase"

    @pytest.mark.asyncio
    async def test_unknown_tool_lists_available(
        self, registry: ToolRegistry, ctx: ToolContext
    ) -> None:
        """未知工具必须告知可用列表，让模型改用正确的。"""
        result = await registry.invoke("nonexistent", {}, ctx, Phase.EXPLORE)
        assert result.error is not None
        assert result.error.code == "unknown_tool"
        assert "read_file" in (result.error.hint or "")

    def test_schema_order_is_stable(self, registry: ToolRegistry) -> None:
        """工具 schema 顺序必须稳定——D17 固定前缀约束要求逐轮字节不变。"""
        first = [s.name for s in registry.schemas_for_phase(Phase.EXPLORE)]
        second = [s.name for s in registry.schemas_for_phase(Phase.EXPLORE)]
        assert first == second
        assert first == sorted(first)

    def test_schema_only_contains_allowed_tools(self, registry: ToolRegistry) -> None:
        """给模型的 schema 不能包含当前阶段不允许的工具。"""
        names = {s.name for s in registry.schemas_for_phase(Phase.EXPLORE)}
        assert "apply_patch" not in names
        assert "read_file" in names

    def test_all_phases_have_allowlist_entry(self) -> None:
        for phase in Phase:
            assert phase in PHASE_TOOL_ALLOWLIST
