"""命令执行层：把「在哪执行」与「执行什么」解耦。

**为什么需要这层抽象**：
Phase 1 的 ``run_tests`` 直接用 ``subprocess.run`` 在宿主机执行 pytest。
pytest 会 import 仓库里的 ``conftest.py`` —— 那是从公开仓库 clone 下来的
**任意代码**。这是整个系统里唯一真正需要 OS 级隔离的地方。

文件读写不需要进容器：``read_file`` / ``apply_patch`` 只在独立工作目录上
做文本操作，且工具层有 PathGuard 硬拦截路径逃逸。把每个 read_file 都变成
``docker exec`` 只会让代码复杂十倍、速度慢十倍，却得不到额外安全收益。

**执行顺序**（C4：每个外部调用都有显式超时）：
``LocalExecutor`` 用 ``subprocess.run(timeout=...)``；
``DockerExecutor`` 用 ``docker exec`` + 宿主机侧 asyncio 超时 + 容器内
``timeout`` 命令双保险（防止 docker CLI 先返回而进程仍在跑）。

**不用 shell**：全部 argv 列表形式。模型只能选白名单模板 + 受控参数，
这里不做任何字符串拼接后交给 shell 的事。
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field, field_validator

from repopilot.exceptions import InfraError
from repopilot.logging import get_logger

__all__ = [
    "POLL_INTERVAL_S",
    "CommandResult",
    "ExecutionBackend",
    "Executor",
    "LocalExecutor",
    "build_safe_env",
    "decode_output",
]

logger = get_logger(__name__)

# 执行期间轮询取消信号的间隔。取值权衡：太小空转耗 CPU，太大拉长取消延迟。
# 0.5s 让「取消在 30 秒内生效」有 60 倍余量。
POLL_INTERVAL_S = 0.5


class ExecutionBackend(BaseModel):
    """执行后端选择以及 Docker 资源约束。

    **默认值即安全默认值**：network=none、只读根文件系统、无 Docker Socket、
    不挂载宿主机敏感目录。想放宽必须显式配置并记录原因。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    backend: str = Field(default="local", description="local 或 docker")
    image: str = Field(
        default="repopilot-executor:1.0.0",
        description="Docker 镜像（固定 tag，不用 latest；预装 pytest，断网可跑）",
    )
    network: str = Field(default="none", description="Docker 网络模式，默认 none")
    memory_mb: int = Field(default=1024, gt=0)
    cpus: float = Field(default=1.0, gt=0)
    pids_limit: int = Field(default=128, gt=0)
    read_only: bool = Field(default=True, description="容器根文件系统只读")
    timeout_s: float = Field(default=300.0, gt=0)

    @field_validator("backend")
    @classmethod
    def _valid_backend(cls, v: str) -> str:
        if v not in ("local", "docker"):
            raise ValueError(f"backend 只能是 local 或 docker，实际：{v}")
        return v

    @field_validator("image")
    @classmethod
    def _no_latest_tag(cls, v: str) -> str:
        """禁止 ``latest``：镜像不可复现，评测结论会漂移。"""
        if v.endswith(":latest") or ":" not in v:
            raise ValueError(f"镜像必须固定 tag（不能用 latest 或省略）：{v}")
        return v


@dataclass(frozen=True)
class CommandResult:
    """一次命令执行的结果（与后端无关）。"""

    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    # 被取消信号中断——与「超时」「测试失败」是三种不同语义，
    # 混为一谈会让上层把「用户点了取消」误报成「代码有 bug」。
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled


@runtime_checkable
class Executor(Protocol):
    """命令执行器协议。

    实现类必须保证：
    1. 接受 argv 列表，**绝不接受 shell 字符串**；
    2. 显式 timeout，超时返回 ``timed_out=True`` 而非无限等待；
    3. 只访问传入的 cwd，不越界读写宿主机其他位置。
    """

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        cancel_event: threading.Event | None = None,
    ) -> CommandResult:
        """同步执行命令（调用方用 asyncio.to_thread 包装）。

        ``cancel_event`` 被置位时应尽快终止子进程并返回
        ``cancelled=True``——不允许为了等命令跑完而无视取消。
        """
        ...

    def prepare_argv(self, argv: list[str]) -> list[str]:
        """把逻辑解释器名解析成当前执行环境可用的路径。

        默认实现替换 ``python`` → ``sys.executable``（宿主机）。
        容器实现覆盖为原样返回——容器内 PATH 里有自己的 ``python``，
        塞宿主机绝对路径必然 command not found（exit 127）。
        """
        return [sys.executable if arg == "python" else arg for arg in argv]


def decode_output(data: bytes | None) -> str:
    """字节流转文本，非法字节替换而非抛异常（测试输出可能含各种编码）。"""
    return (data or b"").decode("utf-8", errors="replace")


class LocalExecutor:
    """宿主机进程执行器（Phase 1 行为的等价搬运）。

    **超时处理**：``subprocess.run(timeout=...)`` 会杀掉直接子进程。
    测试框架可能 spawn 孙进程，因此设置 ``start_new_session=True``（POSIX）
    让子进程成为新进程组，超时后 ``os.killpg`` 杀整组。

    Windows 没有 ``start_new_session``，用 ``CREATE_NEW_PROCESS_GROUP`` +
    ``taskkill /T /F`` 作为降级路径。两条路径都不经过 shell 解析用户输入。
    """

    def prepare_argv(self, argv: list[str]) -> list[str]:
        """宿主机用 ``sys.executable``（当前虚拟环境的解释器）。"""
        return [sys.executable if arg == "python" else arg for arg in argv]

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        cancel_event: threading.Event | None = None,
    ) -> CommandResult:
        if not argv:
            raise InfraError("空 argv", code="empty_argv", retryable=False)
        if timeout_s <= 0:
            raise InfraError("timeout_s 必须 > 0", code="invalid_timeout", retryable=False)

        start = time.monotonic()
        is_windows = os.name == "nt"
        # 用显式参数而非 dict 展开：mypy 才能推断出 Popen[bytes] 重载。
        # start_new_session 让子进程成为新进程组，超时可整组杀掉。
        if is_windows:
            proc = subprocess.Popen(  # noqa: S603 - argv 列表，无 shell
                argv,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=build_safe_env(cwd),
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        else:
            proc = subprocess.Popen(  # noqa: S603 - argv 列表，无 shell
                argv,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=build_safe_env(cwd),
                start_new_session=True,
            )
        # 分批 communicate：既保留超时终止，也能在命令跑动期间响应取消。
        # 文档保证「捕获 TimeoutExpired 后重试 communicate 不丢输出」。
        deadline = start + timeout_s
        cancelled = False
        timed_out = False
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=POLL_INTERVAL_S)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                elif time.monotonic() >= deadline:
                    timed_out = True
                else:
                    continue
                _kill_process_tree(proc, is_windows)
                try:
                    stdout, stderr = proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:
                    stdout, stderr = b"", b""
                break

        duration = time.monotonic() - start
        if cancelled:
            logger.warning("local_executor_cancelled", argv=argv[:3])
            return CommandResult(
                exit_code=-1,
                stdout=decode_output(stdout),
                stderr=decode_output(stderr) + "\n[已取消：进程组被终止]",
                duration_s=duration,
                cancelled=True,
            )
        if timed_out:
            logger.warning("local_executor_timeout", argv=argv[:3], timeout_s=timeout_s)
            return CommandResult(
                exit_code=-1,
                stdout=decode_output(stdout),
                stderr=decode_output(stderr) + f"\n[执行超时：{timeout_s}s，已杀进程组]",
                duration_s=duration,
                timed_out=True,
            )
        return CommandResult(
            exit_code=proc.returncode,
            stdout=decode_output(stdout),
            stderr=decode_output(stderr),
            duration_s=duration,
        )


def _kill_process_tree(proc: subprocess.Popen[bytes], is_windows: bool) -> None:
    """杀掉进程及其所有子进程。尽力而为，不抛异常。"""
    try:
        if is_windows:
            # 解析绝对路径：既避免 S607（部分路径），也在工具缺失时给明确错误。
            taskkill = shutil.which("taskkill")
            if taskkill is None:
                logger.warning("taskkill_not_found", pid=proc.pid)
                return
            subprocess.run(  # noqa: S603 - argv 列表；PID 来自本进程，无注入面
                [taskkill, "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10.0,
                check=False,
            )
        else:
            # os.killpg / getpgid 在 Windows 的 typeshed 里不存在，
            # 但此分支在 Windows 永不可达（is_windows 由 os.name 判定）。
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)  # type: ignore[attr-defined]
    except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("kill_process_tree_failed", pid=proc.pid, error=str(exc)[:200])


def build_safe_env(cwd: Path) -> dict[str, str]:
    """构造执行环境：不污染工作区、强制 UTF-8、禁用缓存。"""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    env["PYTHONPATH"] = str(cwd) + os.pathsep + env.get("PYTHONPATH", "")
    # 关键：绝不把 API Key 传给被执行的仓库代码。
    # pytest 会 import conftest.py，如果密钥在 env 里，恶意仓库能直接读到。
    for key in list(env):
        if "API_KEY" in key.upper() or "SECRET" in key.upper() or "TOKEN" in key.upper():
            env.pop(key, None)
    return env
