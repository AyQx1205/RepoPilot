"""LLM 层：统一的模型调用抽象。

业务代码只依赖 :class:`~repopilot.llm.base.LLMClient` 协议，
不出现任何模型名字面量，也不直接 import OpenAI SDK。
"""

from repopilot.llm.base import (
    LLMClient,
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolSchema,
)
from repopilot.llm.openai_compatible import (
    OpenAICompatibleClient,
    build_messages,
    estimate_request_input_tokens,
)
from repopilot.llm.tokens import estimate_tokens

__all__ = [
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "Message",
    "OpenAICompatibleClient",
    "Role",
    "ToolCall",
    "ToolSchema",
    "build_messages",
    "estimate_request_input_tokens",
    "estimate_tokens",
]
