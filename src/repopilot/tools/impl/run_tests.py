"""run_tests 工具：运行测试。

**安全设计（关键）**：模型**不能**提供任意命令。只能：

1. 选择一个预定义的**命令模板**（如 ``pytest``）。
2. 填写**受控参数**（必须在白名单内）。

这是「禁止默认在宿主机执行模型生成的任意 Shell 命令」要求的落地实现。
工具层根本没有 ``command`` 自由字符串参数——模型即使想注入
``pytest; rm -rf /`` 也无处可填。

**执行方式**：``subprocess.run`` 列表形式（**不用 shell**），无状态——
不保持 shell session，Phase 2 换成 ``docker exec`` 是自然延伸
（mini-swe-agent 的做法）。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sys
import threading
from pathlib import Path
from typing import Any, ClassVar, cast

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.exceptions import BusinessError, InfraError
from repopilot.logging import get_logger
from repopilot.tools.base import Tool, ToolContext, ToolInputBase
from repopilot.workspace.execution import Executor, LocalExecutor

__all__ = ["RunTestsTool"]

logger = get_logger(__name__)

# 命令模板白名单。**模型只能选模板名，不能自定义命令。**
#
# 解释器用逻辑名 ``python`` 而非 ``sys.executable``：
# ``sys.executable`` 是**宿主机**绝对路径（Windows 上是 C:\...\python.exe），
# 传给容器必然 exit 127。由执行器在 ``prepare_argv`` 里解析成各自环境的解释器。
COMMAND_TEMPLATES: dict[str, list[str]] = {
    # pytest：覆盖绝大多数 Python 项目
    "pytest": ["python", "-m", "pytest"],
    # unittest：无 pytest 的项目
    "unittest": ["python", "-m", "unittest", "discover"],
    # 语法检查：无需依赖，快速验证补丁没破坏语法
    "compileall": ["python", "-m", "compileall", "-q"],
}

# pytest 允许的参数（模型可填）。**任何不在此列表的参数都会被拒绝。**
_PYTEST_ALLOWED_ARGS = frozenset(
    {
        "-q",
        "-v",
        "-x",
        "--tb=short",
        "--tb=line",
        "--tb=no",
        "--maxfail=1",
        "--maxfail=3",
        "--maxfail=5",
        "-k",  # 需要跟值，特殊处理
        "-p",
        "no:cacheprovider",
    }
)

# 测试路径参数允许的字符（防止注入）
_SAFE_PATH_PATTERN = re.compile(r"^[A-Za-z0-9_./*\-]+$")


class RunTestsInput(ToolInputBase):
    """run_tests 输入。

    **没有自由命令参数**——这是安全设计，不是遗漏。
    """

    template: str = Field(
        default="pytest",
        description="命令模板名。可选：pytest（默认）、unittest、compileall。不能自定义命令。",
    )
    paths: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="要测试的路径或文件（相对仓库根）。空列表表示运行全部测试。",
    )
    keyword: str | None = Field(
        default=None,
        max_length=100,
        description="只运行名称匹配的测试（pytest -k）。如 'test_login'。",
    )
    fail_fast: bool = Field(default=True, description="首个失败后停止（-x）")
    max_output_chars: int = Field(default=6000, ge=500, le=20_000, description="返回的输出字符上限")


class TestFailure(BaseModel):
    """单个失败用例。"""

    model_config = {"frozen": True, "extra": "forbid"}

    test_id: str = Field(description="失败用例标识，如 tests/test_app.py::test_login")
    message: str = Field(default="", description="错误摘要（截断）")


class RunTestsOutput(BaseModel):
    """run_tests 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    passed: bool = Field(description="命令是否成功退出（exit code 0）")
    exit_code: int
    command: str = Field(description="实际执行的命令（展示用）")
    duration_s: float = Field(ge=0)
    stdout: str
    stderr: str
    truncated: bool = Field(description="输出是否被截断")
    # 结构化测试结果（解析 pytest 输出）
    tests_total: int | None = None
    tests_passed: int | None = None
    tests_failed: int | None = None
    failures: list[TestFailure] = Field(default_factory=list)
    timed_out: bool = False


def _accepts_cancel_event(executor: Executor) -> bool:
    """判断执行器是否接受 ``cancel_event`` 关键字。

    工具层允许注入「只实现 run」的鸭子类型执行器（测试替身、自定义后端）。
    直接传新关键字会让它们 TypeError，这里做一次签名检查保持兼容。
    """
    try:
        params = inspect.signature(executor.run).parameters
    except (TypeError, ValueError):
        return False
    return "cancel_event" in params


class RunTestsTool(Tool[RunTestsInput, RunTestsOutput]):
    """运行测试。

    **何时用**：修改代码后验证修复是否生效（仅 ``verify`` 阶段可用）。
    **何时不用**：还没改代码时不要跑（浪费预算）。
    """

    name: ClassVar[str] = "run_tests"
    description: ClassVar[str] = (
        "运行项目测试。只能选择预定义模板（pytest / unittest / compileall）"
        "并填写受控参数，**不能自定义命令**。"
        "返回退出码、结构化测试结果（通过/失败数）与失败用例摘要。"
        "修改代码后用它验证修复是否生效。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = RunTestsInput
    output_model: ClassVar[type[BaseModel]] = RunTestsOutput

    async def _execute(self, validated: RunTestsInput, ctx: ToolContext) -> RunTestsOutput:
        # ---- 1. 模板校验 ----
        if validated.template not in COMMAND_TEMPLATES:
            raise BusinessError(
                f"未知命令模板：{validated.template}",
                code="unknown_template",
                details={
                    "requested": validated.template,
                    "available": sorted(COMMAND_TEMPLATES),
                },
                hint=f"只能用这些模板：{', '.join(sorted(COMMAND_TEMPLATES))}",
            )

        # ---- 2. 路径参数校验（防注入）----
        for path in validated.paths:
            if not _SAFE_PATH_PATTERN.match(path):
                raise BusinessError(
                    f"测试路径包含非法字符：{path}",
                    code="unsafe_test_path",
                    details={"path": path},
                    hint="路径只能包含字母、数字、下划线、点、斜杠、星号与连字符。"
                    "不得包含空格、分号、管道等特殊字符。",
                )
            if ".." in path:
                raise BusinessError(
                    f"测试路径不得包含 ..：{path}",
                    code="parent_traversal_rejected",
                    details={"path": path},
                    hint="使用相对仓库根的路径",
                )

        if validated.keyword and not re.match(r"^[A-Za-z0-9_.\- ]+$", validated.keyword):
            raise BusinessError(
                f"keyword 包含非法字符：{validated.keyword}",
                code="unsafe_keyword",
                details={"keyword": validated.keyword},
                hint="keyword 只能包含字母、数字、下划线、点、连字符与空格",
            )

        # ---- 3. 组装命令（列表形式，不用 shell）----
        argv = list(COMMAND_TEMPLATES[validated.template])
        if validated.template == "pytest":
            if validated.fail_fast:
                argv.append("-x")
            argv.append("--tb=short")
            argv.append("-q")
            if validated.keyword:
                argv.extend(["-k", validated.keyword])
        argv.extend(validated.paths)

        # ---- 4. 执行（可插拔执行器）----
        # **执行层是唯一需要隔离的地方**：pytest 会 import 仓库里的 conftest.py，
        # 那是来自公开仓库的任意代码。ctx.extra["executor"] 由编排层注入
        # （Docker 模式）或默认 LocalExecutor（Phase 1 行为）。
        # 用 asyncio.to_thread 包装阻塞执行，避免阻塞事件循环。
        root = Path(ctx.workspace.root)
        timeout_s = float(ctx.extra.get("test_timeout_s", 300.0))
        injected = ctx.extra.get("executor")
        # 鸭子类型：只要求 run 方法。自定义执行器可以不实现 prepare_argv
        # （下方用 getattr 兜底），不强迫它们适配完整 Protocol。
        executor = cast(
            Executor,
            injected if callable(getattr(injected, "run", None)) else LocalExecutor(),
        )

        # 逻辑解释器名 → 各执行环境可用的实际路径。
        # getattr 兜底：外部注入的自定义执行器可能只实现 run（鸭子类型兼容）。
        prepare = getattr(executor, "prepare_argv", None)
        if prepare is not None:
            argv = prepare(argv)
        elif argv and argv[0] == "python":
            argv = [sys.executable, *argv[1:]]

        logger.info(
            "run_tests_start",
            template=validated.template,
            paths=validated.paths,
            executor=type(executor).__name__,
        )
        # 取消信号：Worker 注入 threading.Event，由执行器在跑命令期间轮询。
        # 这解决了「取消只在每步开头检查」的缺口——单次 run_tests 默认
        # 超时 300s，不轮询的话用户点取消后最坏要等 5 分钟。
        cancel_event = ctx.extra.get("cancel_event")
        if not isinstance(cancel_event, threading.Event):
            cancel_event = None
        run_kwargs: dict[str, Any] = {"cwd": root, "timeout_s": timeout_s}
        if cancel_event is not None and _accepts_cancel_event(executor):
            run_kwargs["cancel_event"] = cancel_event
        try:
            result = await asyncio.to_thread(executor.run, argv, **run_kwargs)
        except InfraError:
            raise
        except FileNotFoundError as exc:
            raise InfraError(
                f"找不到 Python 解释器或测试框架：{exc}",
                code="test_runner_not_found",
                details={"argv": argv[:3]},
                hint="确认目标仓库的测试依赖已安装",
                retryable=False,
            ) from exc
        except OSError as exc:
            raise InfraError(
                f"执行测试失败：{exc}",
                code="test_exec_failed",
                details={"error": str(exc)[:300]},
            ) from exc

        if result.cancelled:
            # 与「测试失败」严格区分：否则模型会把「用户取消」当成自己代码
            # 有 bug，继续改错方向。
            logger.warning("run_tests_cancelled", template=validated.template)
            raise InfraError(
                "任务已取消，正在执行的测试已被终止",
                code="cancelled",
                retryable=False,
            )

        stdout = result.stdout
        stderr = result.stderr
        exit_code = result.exit_code
        timed_out = result.timed_out
        duration = result.duration_s
        if timed_out:
            logger.warning("run_tests_timeout", timeout_s=timeout_s)

        # ---- 5. 解析结构化结果 ----
        total, passed, failed, failures = self._parse_pytest_output(stdout + "\n" + stderr)

        # ---- 6. 截断输出 ----
        combined_len = len(stdout) + len(stderr)
        truncated = combined_len > validated.max_output_chars
        if truncated:
            # 优先保留尾部（pytest 的汇总在最后）
            half = validated.max_output_chars // 2
            stdout = stdout[:half] + "\n... [stdout 已截断] ...\n" + stdout[-half:]
            stderr = stderr[:half] + "\n... [stderr 已截断] ...\n" + stderr[-half:]

        logger.info(
            "run_tests_done",
            passed=exit_code == 0,
            exit_code=exit_code,
            duration_s=round(duration, 2),
            tests_failed=failed,
        )
        return RunTestsOutput(
            passed=exit_code == 0 and not timed_out,
            exit_code=exit_code,
            command=" ".join(argv),
            duration_s=round(duration, 3),
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            tests_total=total,
            tests_passed=passed,
            tests_failed=failed,
            failures=failures,
            timed_out=timed_out,
        )

    @staticmethod
    def _parse_pytest_output(
        output: str,
    ) -> tuple[int | None, int | None, int | None, list[TestFailure]]:
        """解析 pytest 输出，提取结构化结果。

        典型汇总行：``5 passed, 2 failed, 1 error in 0.42s``
        """
        total = passed = failed = None
        failures: list[TestFailure] = []

        # 汇总行
        summary = re.search(
            r"(?:(\d+) failed)?(?:,\s*)?(?:(\d+) passed)?(?:,\s*)?(?:(\d+) error)?",
            output[-2000:],
        )
        passed_m = re.search(r"(\d+) passed", output)
        failed_m = re.search(r"(\d+) failed", output)
        error_m = re.search(r"(\d+) error", output)
        if passed_m or failed_m or error_m:
            passed = int(passed_m.group(1)) if passed_m else 0
            failed = int(failed_m.group(1)) if failed_m else 0
            errors = int(error_m.group(1)) if error_m else 0
            failed += errors
            total = passed + failed
        _ = summary

        # 失败用例：pytest 短格式 `FAILED tests/test_x.py::test_y - AssertionError: ...`
        for match in re.finditer(r"^FAILED\s+(\S+)\s*(?:-\s*(.*))?$", output, re.MULTILINE):
            failures.append(
                TestFailure(
                    test_id=match.group(1),
                    message=(match.group(2) or "")[:300],
                )
            )
            if len(failures) >= 20:
                break

        # 另一种格式：`_____ test_login _____`（详细模式）
        if not failures:
            for match in re.finditer(r"^_+ (\S+) _+$", output, re.MULTILINE):
                failures.append(TestFailure(test_id=match.group(1)))
                if len(failures) >= 20:
                    break

        return total, passed, failed, failures
