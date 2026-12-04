"""异常体系：业务 / 模型 / 基础设施三类。

设计理由（为什么必须先定这个）：

1. **重试决策需要统一依据**。如果异常不带 ``retryable``，每个调用点都要自己判断
   「这个错误该不该重试」，判断逻辑会散落各处且不一致。集中到异常类上，
   重试装饰器就能用一个统一条件处理。

2. **三类异常对应三种处置策略**：

   - :class:`BusinessError` —— 业务规则被违反（路径越界、锚点未命中、测试文件拦截）。
     重试无用（同样的输入必然再次失败），但**应该回传给模型让它自我修正**。
   - :class:`ModelError` —— 模型侧问题（限流、上下文超长、非法响应）。
     部分可重试（429/5xx），部分不可（401 地域不匹配、上下文超长）。
   - :class:`InfraError` —— 基础设施问题（Git 失败、磁盘满、子进程超时）。
     多数可重试，但需要记录运维告警。

3. **禁止用裸 ``Exception`` 表达可预期的失败**。可预期的失败必须是这三类之一，
   这样 ``except`` 分支才有意义。

与工具层的关系：工具**不向 Agent 循环抛异常**（见 ``tools.base.ToolResult``），
而是在内部捕获这三类异常并转成 ``ok=False`` 的结构化结果。
本模块的异常主要在**工具内部**与**编排层**使用。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

__all__ = [
    "BudgetExceededError",
    "BusinessError",
    "ConfigError",
    "ErrorCategory",
    "InfraError",
    "ModelError",
    "PhaseLimitExceededError",
    "RepoPilotError",
]


class ErrorCategory(StrEnum):
    """异常类别。用于日志聚合、指标维度与处置策略分流。"""

    BUSINESS = "business"
    MODEL = "model"
    INFRA = "infra"
    CONFIG = "config"


class RepoPilotError(Exception):
    """所有 RepoPilot 异常的基类。

    Attributes:
        message: 人类可读的错误描述。
        code: 稳定的机器可读错误码（用于 API 响应与事件记录，不要随意改）。
        category: 异常类别。
        retryable: 是否值得重试。**这是重试决策的唯一依据**。
        details: 结构化上下文（会进日志与事件，但**不得包含密钥**）。
        hint: 给模型的修正提示。工具层会把它放进 ``ToolResult.hint``，
            让模型知道「下次该怎么改」而不是只看到「失败了」。
    """

    category: ErrorCategory = ErrorCategory.INFRA
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str = "unknown_error",
        details: dict[str, Any] | None = None,
        hint: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or {}
        self.hint = hint
        # 允许实例级覆盖类级默认值（同一类异常的不同场景重试策略可能不同）
        if retryable is not None:
            self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        """转为结构化字典，用于日志与事件记录。"""
        return {
            "error_code": self.code,
            "category": str(self.category),
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
            "hint": self.hint,
        }

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(code={self.code!r}, "
            f"retryable={self.retryable}, message={self.message!r})"
        )


class BusinessError(RepoPilotError):
    """业务规则被违反。

    典型场景：路径越出工作目录、补丁锚点未命中或多重命中、试图修改测试文件、
    工具参数非法、阶段不允许调用该工具。

    **默认不可重试**：同样的输入必然再次失败。但**必须把 ``hint`` 回传给模型**——
    这类失败的正确处置是让模型换个做法，而不是原地重试。
    """

    category = ErrorCategory.BUSINESS
    retryable = False


class ModelError(RepoPilotError):
    """模型侧问题。

    典型场景：限流（429）、服务端错误（5xx）、网络超时、上下文超长、
    响应无法解析、工具调用参数非法、认证失败（401/403）。

    ``retryable`` 需按场景显式指定：

    - 429 / 5xx / 网络超时 → ``retryable=True``
    - 401 / 403（地域或 Key 不匹配）→ ``retryable=False``，**立即终止**
    - 上下文超长 → ``retryable=False``（重试只会再次超长，必须先裁剪）
    - 响应无法解析 → ``retryable=False``，但应把错误回传模型自我修正
    """

    category = ErrorCategory.MODEL
    retryable = False


class InfraError(RepoPilotError):
    """基础设施问题。

    典型场景：Git 操作失败、文件读写失败、磁盘满、子进程超时、
    工作空间创建失败、依赖缺失（如 ripgrep 未安装但已降级）。
    """

    category = ErrorCategory.INFRA
    retryable = True


class ConfigError(RepoPilotError):
    """配置错误。启动期校验失败应直接终止进程，不重试。"""

    category = ErrorCategory.CONFIG
    retryable = False


class BudgetExceededError(RepoPilotError):
    """成本预算耗尽。

    不可重试。处置：**立即停止 LLM 调用**，返回已有最佳结果 + 未完成说明
    （不能让已投入的工作白费）。
    """

    category = ErrorCategory.BUSINESS
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        spent_cny: float,
        limit_cny: float,
        scope: str = "task",
        **kwargs: Any,
    ) -> None:
        super().__init__(message, code=kwargs.pop("code", "budget_exceeded"), **kwargs)
        self.spent_cny = spent_cny
        self.limit_cny = limit_cny
        self.scope = scope
        self.details.setdefault("spent_cny", spent_cny)
        self.details.setdefault("limit_cny", limit_cny)
        self.details.setdefault("scope", scope)


class PhaseLimitExceededError(RepoPilotError):
    """阶段执行上限耗尽（步数 / 墙钟 / token）。

    不可重试。处置：退出当前阶段，保留已有产物，标记未完成原因。
    """

    category = ErrorCategory.BUSINESS
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        limit_name: str,
        limit_value: float,
        current_value: float,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, code=kwargs.pop("code", "phase_limit_exceeded"), **kwargs)
        self.limit_name = limit_name
        self.limit_value = limit_value
        self.current_value = current_value
        self.details.setdefault("limit_name", limit_name)
        self.details.setdefault("limit_value", limit_value)
        self.details.setdefault("current_value", current_value)
