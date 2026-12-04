"""Orchestrator 测试公共 fixture。

关键 fixture：``buggy_repo``——一个**测试真的会失败**的小仓库，
并且预置了能让它变绿的唯一补丁。这样才能验证「fix → verify → 通过」
这条真实链路，而不是用 Mock 假装测试通过（项目要求：不允许用无意义
Mock 替代关键集成测试）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from git import Repo

from repopilot.config import ContextAllocation, ContextConfig
from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import CostRecord, TokenUsage
from repopilot.llm.base import LLMRequest, LLMResponse, ToolCall
from repopilot.orchestrator.pipeline import PipelineConfig, TaskPipeline
from repopilot.runtime.budget import Budget
from repopilot.runtime.events import InMemoryEventRecorder
from repopilot.tools.registry import ToolRegistry, build_default_registry
from repopilot.workspace.local import LocalWorkspace

# 让 calc.py 变绿的唯一补丁。
# **锚点必须唯一**：`return a - b` 在 add 与 sub 里都出现，只写这一行会被
# apply_patch 以 anchor_not_unique 拒绝（这是工具的正确行为）。
FIX_OLD = "def add(a, b):\n    return a - b"
FIX_NEW = "def add(a, b):\n    return a + b"


@pytest.fixture
def buggy_repo(tmp_path: Path) -> LocalWorkspace:
    """一个 add 用了减号的仓库，``tests/test_calc.py`` 会失败。"""
    root = tmp_path / "calcproj"
    (root / "tests").mkdir(parents=True)
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_calc.py").write_text(
        "from calc import add, sub\n"
        "\n\n"
        "def test_add():\n"
        "    assert add(1, 2) == 3\n"
        "\n\n"
        "def test_sub():\n"
        "    assert sub(3, 1) == 2\n",
        encoding="utf-8",
    )
    (root / "conftest.py").write_text("", encoding="utf-8")
    (root / "README.md").write_text("# calcproj\n", encoding="utf-8")

    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return LocalWorkspace.open_existing(root)


def make_context_config(
    *,
    soft_limit: int = 30_000,
    trigger: int = 26_000,
    keep_last: int = 5,
) -> ContextConfig:
    fixed = soft_limit // 5
    repo = soft_limit // 5
    history = soft_limit // 4
    dynamic = soft_limit // 8
    margin = soft_limit - (fixed + repo + history + dynamic)
    return ContextConfig(
        input_soft_limit_tokens=soft_limit,
        trim_trigger_tokens=trigger,
        allocation=ContextAllocation(
            fixed_prefix_tokens=fixed,
            repo_summary_tokens=repo,
            history_tokens=history,
            dynamic_tokens=dynamic,
            safety_margin_tokens=margin,
        ),
        tool_output_max_chars=3_000,
        keep_last_observations=keep_last,
        read_file_max_lines=150,
    )


@pytest.fixture
def assembler() -> ContextAssembler:
    return ContextAssembler(make_context_config())


@pytest.fixture
def registry() -> ToolRegistry:
    return build_default_registry()


@pytest.fixture
def recorder() -> InMemoryEventRecorder:
    return InMemoryEventRecorder()


def make_response(
    *,
    content: str = "",
    tool_calls: list[ToolCall] | None = None,
    cost_cny: float = 0.001,
    prompt_tokens: int = 2_000,
) -> LLMResponse:
    calls = tool_calls or []
    usage = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=100,
        total_tokens=prompt_tokens + 100,
    )
    return LLMResponse(
        content=content,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        cost=CostRecord(
            model="qwen3.7-flash",
            usage=usage,
            cost_cny=cost_cny,
            pricing_tier="tier_32k",
            latency_ms=50,
        ),
        model="qwen3.7-flash",
    )


def text_response(content: str) -> LLMResponse:
    return make_response(content=content)


def apply_fix_response(*, call_id: str = "fix-1") -> LLMResponse:
    return make_response(
        tool_calls=[
            ToolCall(
                id=call_id,
                name="apply_patch",
                arguments={
                    "path": "calc.py",
                    "old_content": FIX_OLD,
                    "new_content": FIX_NEW,
                },
            )
        ]
    )


class ScriptedLLM:
    """按脚本依次返回响应的假模型客户端。

    **为什么这里可以用假实现**：被测对象是「阶段编排与迭代控制」，
    不是「模型能否写出正确补丁」。补丁内容由脚本给出，但
    **补丁真的落盘、测试真的被执行**——关键集成链路没有被 Mock 掉。
    """

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("ScriptedLLM 响应耗尽——请检查脚本与流程是否匹配")
        return self._responses.pop(0)

    async def aclose(self) -> None:
        return None

    @property
    def phases_called(self) -> list[str]:
        return [r.phase for r in self.requests]


def make_pipeline(
    *,
    llm: Any,
    registry: ToolRegistry,
    recorder: InMemoryEventRecorder,
    assembler: ContextAssembler,
    budget: Budget | None = None,
    config: PipelineConfig | None = None,
) -> TaskPipeline:
    return TaskPipeline(
        llm=llm,
        registry=registry,
        recorder=recorder,
        budget=budget or Budget(limit_cny=5.0),
        assembler=assembler,
        config=config,
    )
