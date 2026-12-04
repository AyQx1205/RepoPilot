"""结构化日志与 trace_id 测试。

重点：密钥脱敏必须在日志层统一生效，不能依赖调用点自觉。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
import structlog

from repopilot.logging import (
    bind_trace_id,
    clear_trace_id,
    configure_logging,
    get_logger,
    get_trace_id,
    redact_secrets,
)


@pytest.fixture(autouse=True)
def _reset_logging() -> Any:
    """每个测试后重置 trace_id 与 structlog 配置。"""
    clear_trace_id()
    yield
    clear_trace_id()
    structlog.reset_defaults()


class TestTraceId:
    def test_bind_and_get(self) -> None:
        bind_trace_id("trace-abc")
        assert get_trace_id() == "trace-abc"

    def test_default_none(self) -> None:
        clear_trace_id()
        assert get_trace_id() is None

    def test_clear(self) -> None:
        bind_trace_id("x")
        clear_trace_id()
        assert get_trace_id() is None

    @pytest.mark.asyncio
    async def test_isolated_between_concurrent_tasks(self) -> None:
        """并发任务间 trace_id 不串号——否则事后无法归因。"""

        async def worker(tid: str) -> str | None:
            bind_trace_id(tid)
            await asyncio.sleep(0.01)
            return get_trace_id()

        results = await asyncio.gather(worker("a"), worker("b"), worker("c"))
        assert results == ["a", "b", "c"]


class TestRedaction:
    def _redact(self, event_dict: dict[str, Any]) -> dict[str, Any]:
        return redact_secrets(None, "info", event_dict)

    def test_openai_style_key(self) -> None:
        out = self._redact({"event": "using sk-abcdefghijklmnop12345"})
        assert "sk-abcdefghijklmnop12345" not in out["event"]
        assert "sk-***" in out["event"]

    def test_bearer_token(self) -> None:
        out = self._redact({"event": "Bearer eyJhbGciOiJIUzI1NiJ9.payload"})
        assert "eyJhbGciOiJIUzI1NiJ9" not in out["event"]

    def test_key_value_pair(self) -> None:
        out = self._redact({"event": "api_key=supersecretvalue123"})
        assert "supersecretvalue123" not in out["event"]

    def test_url_embedded_credentials(self) -> None:
        out = self._redact({"event": "clone https://user:token123@github.com/a/b"})
        assert "token123" not in out["event"]
        assert "github.com/a/b" in out["event"]

    def test_alibaba_access_key(self) -> None:
        out = self._redact({"event": "LTAI5tABCDEFGHIJKLMN"})
        assert "LTAI5tABCDEFGHIJKLMN" not in out["event"]

    def test_sensitive_key_name_masked_entirely(self) -> None:
        """键名命中敏感词时整体替换，不管值长什么样。"""
        out = self._redact({"api_key": "anything", "dashscope_api_key": "x"})
        assert out["api_key"] == "***"
        assert out["dashscope_api_key"] == "***"

    def test_nested_dict(self) -> None:
        out = self._redact({"payload": {"token": "secret123", "safe": "ok"}})
        assert out["payload"]["token"] == "***"
        assert out["payload"]["safe"] == "ok"

    def test_nested_list(self) -> None:
        out = self._redact({"items": ["sk-abcdefghijklmnop12345", "clean"]})
        assert "sk-abcdefghijklmnop12345" not in out["items"][0]
        assert out["items"][1] == "clean"

    def test_non_string_values_untouched(self) -> None:
        out = self._redact({"count": 42, "flag": True})
        assert out["count"] == 42
        assert out["flag"] is True

    def test_normal_text_untouched(self) -> None:
        out = self._redact({"event": "读取文件 src/app.py 第 42 行"})
        assert out["event"] == "读取文件 src/app.py 第 42 行"


class TestJsonOutput:
    def test_json_render_includes_trace_id(self, capsys: pytest.CaptureFixture[str]) -> None:
        """JSON 输出必须带 trace_id，否则日志无法按任务聚合。"""
        configure_logging(level="info", fmt="json")
        bind_trace_id("trace-xyz")
        log = get_logger("test")
        log.info("hello", task_id="t1")
        captured = capsys.readouterr()
        record = json.loads(captured.err.strip().splitlines()[-1])
        assert record["trace_id"] == "trace-xyz"
        assert record["event"] == "hello"
        assert record["task_id"] == "t1"
        assert record["level"] == "info"

    def test_secrets_redacted_in_rendered_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="info", fmt="json")
        log = get_logger("test")
        log.info("calling with sk-abcdefghijklmnop12345")
        captured = capsys.readouterr()
        assert "sk-abcdefghijklmnop12345" not in captured.err
        assert "sk-***" in captured.err

    def test_text_format_works(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="info", fmt="text")
        get_logger("test").info("plain message")
        assert "plain message" in capsys.readouterr().err

    def test_level_filtering(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="warning", fmt="json")
        log = get_logger("test")
        log.debug("should not appear")
        log.warning("should appear")
        err = capsys.readouterr().err
        assert "should not appear" not in err
        assert "should appear" in err

    def test_configure_is_idempotent(self) -> None:
        configure_logging(fmt="json")
        configure_logging(fmt="text")
        configure_logging(fmt="json")
        assert get_logger("x") is not None
