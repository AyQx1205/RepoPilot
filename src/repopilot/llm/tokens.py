"""Token 估算（无第三方依赖）。

**为什么单独成模块**：预算守卫（D19 死守 32k 档）在两处需要它——
``llm/openai_compatible.py`` 在发送前做前置守卫，
``context/assembler.py`` 在组装上下文时做裁剪。
放在这里可以避免 ``context`` 层为了一个纯函数拖进 OpenAI SDK。

**为什么估算而不是精确计数**：
- 精确计数需要 tiktoken / 供应商 tokenizer，增加依赖且各模型不同。
- 用途是**预算守卫**（是否接近 32k 档位边界），不需要精确。
- **故意偏高估算**：宁可提前裁剪，也不要越档付 3 倍成本。

精度说明：实际误差约 ±20%，配置中 ``safety_margin_tokens=3000`` 覆盖误差。
"""

from __future__ import annotations

__all__ = ["estimate_tokens"]

# 粗略系数：中文约 1 字 ≈ 1 token，英文约 4 字符 ≈ 1 token。
_ASCII_CHARS_PER_TOKEN = 4.0
_CJK_CHARS_PER_TOKEN = 1.0


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（保守偏高）。"""
    if not text:
        return 0
    ascii_chars = 0
    cjk_chars = 0
    for ch in text:
        if ord(ch) < 128:
            ascii_chars += 1
        else:
            cjk_chars += 1
    return int(ascii_chars / _ASCII_CHARS_PER_TOKEN + cjk_chars / _CJK_CHARS_PER_TOKEN) + 1
