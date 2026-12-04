"""LLM Client 协议与消息类型。

**业务代码只依赖本模块的 :class:`LLMClient` 协议**，不依赖具体 SDK。
换供应商只需新增一个实现类，业务代码零改动。

为什么需要协议抽象（而不直接用 OpenAI SDK）：

1. **测试可替换**：单元测试用假实现，不需要真实 API Key 与网络。
2. **供应商可切换**：百炼 / OpenAI / 其他兼容端点，参数差异封装在实现里。
3. **横切关注点集中**：超时、重试、成本统计、思考模式开关、prompt 版本
   记录都收在实现层，不会散落到每个调用点。
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from repopilot.domain.types import CostRecord

__all__ = [
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "Message",
    "Role",
    "ToolCall",
    "ToolSchema",
]

Role = Literal["system", "user", "assistant", "tool"]


class ToolCall(BaseModel):
    """模型请求调用一个工具。

    ``id`` 必须原样回传给对应的 tool 消息，否则模型无法关联结果。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    id: str = Field(description="工具调用 ID，回传 tool 消息时必须一致")
    name: str = Field(description="工具名")
    arguments: dict[str, Any] = Field(default_factory=dict, description="已解析的参数（JSON 对象）")


class Message(BaseModel):
    """一条对话消息。

    **固定前缀约束（D17 + D19）**：``system`` 消息与工具 schema 必须放在
    消息数组最前且逐轮字节不变，否则缓存命中率归零，且 32k 档预算被侵蚀。
    """

    model_config = {"extra": "forbid"}

    role: Role
    content: str = ""
    # assistant 消息的思维链内容。preserve_thinking=true 时必须完整回传，
    # 不能拼进 content，否则模型会把自己的推理当成回答。
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    # tool 消息必须指明它回答的是哪个调用
    tool_call_id: str | None = None
    name: str | None = Field(default=None, description="tool 消息的工具名")

    def to_api_dict(self) -> dict[str, Any]:
        """转为 OpenAI 兼容 API 的消息字典（只包含该角色需要的字段）。"""
        data: dict[str, Any] = {"role": self.role}
        if self.role == "tool":
            data["content"] = self.content
            data["tool_call_id"] = self.tool_call_id or ""
            if self.name:
                data["name"] = self.name
            return data
        if self.role == "assistant":
            if self.tool_calls:
                data["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            # API 要求 arguments 是 JSON **字符串**
                            "arguments": _json_dumps(tc.arguments),
                        },
                    }
                    for tc in self.tool_calls
                ]
                # 有 tool_calls 时 content 可为空字符串，但不能省略字段
                data["content"] = self.content or ""
            else:
                data["content"] = self.content
            if self.reasoning_content:
                data["reasoning_content"] = self.reasoning_content
            return data
        data["content"] = self.content
        return data


def _json_dumps(obj: Any) -> str:
    """紧凑 JSON 序列化（ensure_ascii=False 保留中文，避免 token 浪费）。"""
    import json

    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class ToolSchema(BaseModel):
    """工具的 JSON Schema 描述，发给模型做 function calling。

    ``parameters`` 由工具的输入 Pydantic 模型自动生成，保证「给模型看的
    描述」与「实际校验的规则」永远一致——手写两份必然漂移。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str
    description: str = Field(description="何时用这个工具，而非它做什么")
    parameters: dict[str, Any] = Field(description="JSON Schema")

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class LLMRequest(BaseModel):
    """一次模型调用请求。"""

    model_config = {"extra": "forbid"}

    messages: list[Message]
    tools: list[ToolSchema] = Field(default_factory=list)
    phase: str = Field(default="", description="当前阶段，用于参数覆盖与归因")
    prompt_version: str = Field(default="", description="prompt 模板版本，必埋")
    model_override: str | None = Field(default=None, description="显式指定模型（默认按阶段解析）")
    max_output_tokens: int | None = None
    tool_choice: Literal["auto", "none", "required"] = "auto"


class LLMResponse(BaseModel):
    """一次模型调用响应。"""

    model_config = {"frozen": True, "extra": "forbid"}

    content: str = ""
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    cost: CostRecord
    model: str

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


@runtime_checkable
class LLMClient(Protocol):
    """模型客户端协议。

    实现类必须保证：

    1. **不向调用方抛裸 SDK 异常**——统一转成 :class:`ModelError`，
       并正确设置 ``retryable``。
    2. **每次调用返回 :class:`CostRecord`**，即使供应商未返回 usage 也要
       记录（``cost_cny=None`` 而非静默 0）。
    3. **重试逻辑在实现内部**，调用方不需要自己重试。
    """

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """执行一次补全调用（含内部重试）。"""
        ...

    async def aclose(self) -> None:
        """释放底层连接资源。"""
        ...
