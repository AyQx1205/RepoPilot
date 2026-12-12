"""Token 估算（无第三方依赖）。

**为什么单独成模块**：预算守卫（D19 死守 32k 档）在两处需要它——
``llm/openai_compatible.py`` 在发送前做前置守卫，
``context/assembler.py`` 在组装上下文时做裁剪。
放在这里可以避免 ``context`` 层为了一个纯函数拖进 OpenAI SDK。

**为什么估算而不是精确计数**：
- 精确计数需要 tiktoken / 供应商 tokenizer，增加依赖且各模型不同。
- 用途是**预算守卫**（是否接近 32k 档位边界），不需要精确。
- **故意偏高估算**：宁可提前裁剪，也不要越档付 3 倍成本。

精度说明（2026-12-08 用 qwen3.7-flash 真机实测，见
``tests/llm/test_smoke.py::test_tier_boundary_probe``）：

- **重复 ASCII 串**：108,000 字符 → 实际 13,522 token（约 8:1），
  估算 27,001，**高估约 2 倍**。BPE 会把重复串大量合并。
- **普通代码文本**：约 3.5–4 字符/token，误差在 ±20% 内。
- **风险方向**：ASCII 高估是安全的（提前裁剪，浪费容量）；
  真正危险的是含大量短 token（UUID / 哈希 / base64）的工具输出，
  可能 2 字符/token，此时 4.0 系数会**低估**，导致越过 32k 档。
  因此 ``safety_margin_tokens`` 不是可选优化，而是这笔风险的对冲。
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
