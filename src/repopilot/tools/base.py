"""工具系统基类：统一接口、权限分级与结构化结果。

**核心设计原则**：

1. **工具不向 Agent 循环抛异常**。所有失败（包括参数校验、路径越界、
   内部异常）都转成 ``ok=False`` 的 :class:`ToolResult`。
   理由：Agent 循环需要「失败也是给模型的信息」——抛异常会中断循环，
   而结构化错误能让模型自我修正（SWE-agent 的 ``FormatError`` 回灌机制）。

2. **错误必须带 ``hint``**。只告诉模型「失败了」没用，要告诉它「下次怎么改」。
   这直接对应 SWE-agent 论文的发现：编辑失败一次后成功率从 90.5% 掉到 57.2%，
   清晰的失败反馈是防 cascading edits 的关键。

3. **输入输出都是 Pydantic 模型**。给模型看的 JSON Schema 由输入模型自动生成，
   保证「描述」与「实际校验」永远一致——手写两份必然漂移。

4. **权限分级**（L0 只读 / L1 可撤销写 / L2 不可逆写）。Phase 1 不提供任何
   L2 工具；新增 L2 必须经过显式评审。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from repopilot.domain.types import ToolPermission
from repopilot.exceptions import RepoPilotError
from repopilot.logging import get_logger

__all__ = ["Tool", "ToolContext", "ToolError", "ToolResult"]

logger = get_logger(__name__)


class ToolError(BaseModel):
    """结构化错误。

    Attributes:
        code: 稳定的机器可读错误码。
        message: 人类可读描述。
        hint: **给模型的修正建议**。这是让模型自我修正的关键。
        retryable: 是否值得原样重试。
        details: 结构化上下文（会进事件，不得含密钥）。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    code: str
    message: str
    hint: str | None = None
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class ToolResult[TOutput: BaseModel](BaseModel):
    """统一的工具返回结构。

    成功：``{"ok": true, "data": {...}}``
    失败：``{"ok": false, "error": {...}}``

    **给模型看的时候序列化成 JSON**（见 :meth:`to_model_view`）。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    ok: bool
    data: TOutput | None = None
    error: ToolError | None = None
    # 告诉模型输出被截断了（ACI 原则：明确告知而非静默截断）
    truncated: bool = False
    # 提示模型下一步可以做什么（可选）
    next_step_hint: str | None = None

    @classmethod
    def success(
        cls,
        data: TOutput,
        *,
        truncated: bool = False,
        next_step_hint: str | None = None,
    ) -> ToolResult[TOutput]:
        return cls(ok=True, data=data, truncated=truncated, next_step_hint=next_step_hint)

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> ToolResult[TOutput]:
        return cls(
            ok=False,
            error=ToolError(
                code=code,
                message=message,
                hint=hint,
                retryable=retryable,
                details=details or {},
            ),
        )

    def to_model_view(self) -> dict[str, Any]:
        """序列化为给模型看的 JSON 结构。

        失败时把 ``hint`` 提升到顶层——模型更容易注意到。
        """
        if self.ok and self.data is not None:
            view: dict[str, Any] = {"ok": True, "data": self.data.model_dump(mode="json")}
            if self.truncated:
                view["truncated"] = True
                view["truncation_note"] = "输出已截断，请用更精确的参数获取所需部分"
            if self.next_step_hint:
                view["next_step_hint"] = self.next_step_hint
            return view
        err = self.error
        view = {
            "ok": False,
            "error": {
                "code": err.code if err else "unknown",
                "message": err.message if err else "未知错误",
                "retryable": err.retryable if err else False,
            },
        }
        if err and err.hint:
            # hint 提升到顶层，提高模型注意到修正建议的概率
            view["error"]["hint"] = err.hint
        if err and err.details:
            view["error"]["details"] = err.details
        return view


class ToolContext(BaseModel):
    """工具执行上下文。

    **阶段即权限边界**：``allowed_tools`` 由编排层按阶段注入，
    工具注册表在调用前校验。模型无法跨阶段调工具。
    """

    model_config = {"arbitrary_types_allowed": True, "extra": "forbid"}

    task_id: str
    trace_id: str | None = None
    phase: str = ""
    iteration: int = 0
    # 注入 workspace（Phase 2 可换 DockerWorkspace，工具代码不变）
    workspace: Any = Field(description="Workspace 实例")
    # 额外上下文（如上下文预算配置）
    extra: dict[str, Any] = Field(default_factory=dict)


class Tool[TInput: BaseModel, TOutput: BaseModel](ABC):
    """工具基类。

    子类必须定义：

    - ``name``：工具名（模型看到的标识）。
    - ``description``：**何时用**这个工具（不是它做什么）。
    - ``input_model`` / ``output_model``：Pydantic 模型。
    - ``permission``：权限级别。
    - ``_execute``：实际逻辑。

    ``execute`` 模板方法负责：参数校验 → 异常捕获 → 结果包装，
    子类只需专注业务逻辑。
    """

    name: ClassVar[str]
    description: ClassVar[str]
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]]
    output_model: ClassVar[type[BaseModel]]

    def json_schema(self) -> dict[str, Any]:
        """生成给模型的 JSON Schema。

        强制 ``additionalProperties: false``——防止模型传入未定义的参数
        被静默忽略（模型会以为自己传了有效参数）。
        """
        schema = self.input_model.model_json_schema()
        schema["additionalProperties"] = False
        return schema

    def validate_input(self, raw: dict[str, Any]) -> TInput:
        """校验模型给的参数。

        Raises:
            pydantic.ValidationError: 参数不合法。
        """
        return self.input_model.model_validate(raw)  # type: ignore[return-value]

    async def execute(self, raw_input: dict[str, Any], ctx: ToolContext) -> ToolResult[Any]:
        """执行工具（模板方法）。

        **永不抛异常**——所有失败都转成 ``ok=False``。
        """
        # ---- 1. 参数校验 ----
        try:
            validated = self.validate_input(raw_input)
        except ValidationError as exc:
            return ToolResult.failure(
                code="invalid_arguments",
                message=f"工具 {self.name} 的参数校验失败",
                hint=self._format_validation_hint(exc),
                retryable=True,  # 模型改参数后重试是有意义的
                details={
                    "tool": self.name,
                    "errors": _summarize_validation_errors(exc),
                },
            )

        # ---- 2. 执行业务逻辑 ----
        try:
            output = await self._execute(validated, ctx)
        except RepoPilotError as exc:
            # 业务/模型/基础设施异常：保留 code 与 hint
            logger.info(
                "tool_failed",
                tool=self.name,
                error_code=exc.code,
                category=str(exc.category),
                retryable=exc.retryable,
            )
            return ToolResult.failure(
                code=exc.code,
                message=exc.message,
                hint=exc.hint,
                retryable=exc.retryable,
                details={**exc.details, "tool": self.name},
            )
        except Exception as exc:
            # 未预期异常：记录完整堆栈，但给模型的信息保持简洁
            logger.exception("tool_unexpected_error", tool=self.name)
            return ToolResult.failure(
                code="tool_internal_error",
                message=f"工具 {self.name} 内部错误：{type(exc).__name__}",
                hint="这是工具实现问题，不是你的参数问题。尝试换个方式或报告此问题。",
                retryable=False,
                details={"tool": self.name, "exc_type": type(exc).__name__},
            )

        # ---- 3. 包装成功结果 ----
        return ToolResult.success(output)

    @abstractmethod
    async def _execute(self, validated: TInput, ctx: ToolContext) -> TOutput:
        """实际业务逻辑。子类实现。

        可以抛 :class:`RepoPilotError`（会被转成结构化失败），
        但不应让其他异常逃逸。
        """
        ...

    @staticmethod
    def _format_validation_hint(exc: ValidationError) -> str:
        """把 Pydantic 校验错误转成给模型的修正建议。"""
        errors = exc.errors()
        if not errors:
            return "请检查参数格式"
        parts: list[str] = []
        for err in errors[:3]:  # 最多列 3 条，避免信息过载
            loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
            parts.append(f"字段 `{loc}`：{err.get('msg', '无效')}")
        suffix = f"（另有 {len(errors) - 3} 处错误）" if len(errors) > 3 else ""
        return "修正以下参数后重试 —— " + "；".join(parts) + suffix


def _summarize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """把校验错误压成简洁结构（给模型看，不倾倒完整 pydantic 内部信息）。"""
    summary: list[dict[str, Any]] = []
    for err in exc.errors()[:5]:
        summary.append(
            {
                "field": ".".join(str(x) for x in err.get("loc", ())),
                "type": err.get("type", ""),
                "message": err.get("msg", ""),
            }
        )
    return summary


class ToolInputBase(BaseModel):
    """工具输入模型基类。

    统一禁止额外字段——模型传了未定义的参数应该报错，
    而不是被静默忽略（否则模型会误以为参数生效了）。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
