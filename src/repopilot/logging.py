"""结构化日志：structlog + trace_id 贯穿。

设计要点：

1. **trace_id 贯穿全流程**。一次任务的所有日志、事件、模型调用都带同一个
   ``trace_id``，否则事后无法把「模型返回了什么」和「工具做了什么」串起来。
   用 ``contextvars`` 绑定，异步并发下不会串号（每个 asyncio Task 有独立上下文）。

2. **密钥脱敏在日志层统一做**，不依赖每个调用点自觉。过滤器拦截疑似
   API Key、Bearer token、URL 内嵌凭据。

3. **结构化输出**（JSON）便于后续接入可观测平台；开发时可用 ``text`` 格式。
"""

from __future__ import annotations

import logging
import re
import sys
from contextvars import ContextVar
from typing import Any

import structlog

__all__ = [
    "bind_trace_id",
    "clear_trace_id",
    "configure_logging",
    "get_logger",
    "get_trace_id",
    "redact_secrets",
]

_trace_id_var: ContextVar[str | None] = ContextVar("repopilot_trace_id", default=None)

# ------------------------------------------------------------------ 脱敏
# 覆盖：sk-xxx / Bearer xxx / api_key=xxx / URL 内嵌 user:pass@ / 阿里云 AK
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._-]{8,}"), r"\1 ***"),
    (
        re.compile(r"(?i)\b(api[_-]?key|token|secret|password|passwd)([\"'\s:=]+)([^\s\"',]{6,})"),
        r"\1\2***",
    ),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***:***@"),
    (re.compile(r"\bLTAI[A-Za-z0-9]{12,}"), "LTAI***"),
]

_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "dashscope_api_key",
        "authorization",
        "token",
        "secret",
        "password",
        "passwd",
        "private_key",
    }
)


def _redact_value(value: Any) -> Any:
    """递归脱敏：键名命中敏感词则整体替换，字符串值走正则。"""
    if isinstance(value, str):
        out = value
        for pattern, repl in _SECRET_PATTERNS:
            out = pattern.sub(repl, out)
        return out
    if isinstance(value, dict):
        return {
            k: ("***" if str(k).lower() in _SENSITIVE_KEYS else _redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact_value(v) for v in value]
    return value


def redact_secrets(_logger: Any, _method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor：统一脱敏。

    必须把**整个 event_dict** 交给 :func:`_redact_value` 处理，而不是只对
    每个值单独处理——否则顶层敏感键名（``api_key`` 等）会被漏掉。
    """
    redacted = _redact_value(event_dict)
    # _redact_value 对 dict 输入必然返回 dict；显式收窄类型而非加 type: ignore
    if not isinstance(redacted, dict):  # pragma: no cover - 防御性分支
        raise TypeError(f"redact_secrets 期望 dict，实际得到 {type(redacted).__name__}")
    return redacted


def _inject_trace_id(_logger: Any, _method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor：自动注入当前 trace_id。"""
    trace_id = _trace_id_var.get()
    if trace_id is not None and "trace_id" not in event_dict:
        event_dict["trace_id"] = trace_id
    return event_dict


# ------------------------------------------------------------------ trace_id
def bind_trace_id(trace_id: str) -> None:
    """绑定 trace_id 到当前上下文（asyncio Task 隔离）。"""
    _trace_id_var.set(trace_id)


def get_trace_id() -> str | None:
    """取当前 trace_id，未绑定返回 None。"""
    return _trace_id_var.get()


def clear_trace_id() -> None:
    """清除 trace_id。任务结束时调用，避免上下文残留。"""
    _trace_id_var.set(None)


# ------------------------------------------------------------------ 配置
_configured = False


def configure_logging(
    level: str = "info",
    fmt: str = "json",
) -> None:
    """配置 structlog 与 stdlib logging。幂等，可重复调用。

    Args:
        level: ``debug`` / ``info`` / ``warning`` / ``error``。
        fmt: ``json``（生产）或 ``text``（开发）。
    """
    global _configured

    log_level = getattr(logging, level.upper(), logging.INFO)

    # 第三方库（httpx/openai/git）走 stdlib，降到 WARNING 避免噪声
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stderr,
        level=log_level,
        force=True,
    )
    for noisy in ("httpx", "httpcore", "openai", "urllib3", "git"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        # 注意：不使用 structlog.stdlib.add_logger_name —— 它要求 logger 有
        # `.name` 属性，而 PrintLogger 没有。logger 名由 get_logger(name) 通过
        # bind 注入，见下方 get_logger。
        _inject_trace_id,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
        redact_secrets,
    ]

    if fmt == "json":
        renderer: Any = structlog.processors.JSONRenderer(ensure_ascii=False)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )
    _configured = True


def get_logger(name: str | None = None) -> Any:
    """取结构化 logger。未配置时自动用默认参数初始化。

    ``name`` 通过 bind 注入（而不是依赖 stdlib processor），这样与
    ``PrintLogger`` 兼容，且在 JSON 输出中表现为 ``logger`` 字段。
    """
    if not _configured:
        configure_logging()
    logger = structlog.get_logger()
    if name:
        logger = logger.bind(logger=name)
    return logger
