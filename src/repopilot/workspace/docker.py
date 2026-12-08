"""DockerWorkspace：用 Docker 容器承载测试执行的 Workspace 实现。

**隔离边界（必须清楚）**：

- 容器只挂载**该任务的工作目录**（rw）。宿主机敏感目录、Docker Socket
  都不挂载；根文件系统只读；默认 ``--network none``。
- 文件读写仍在宿主机由 ``LocalWorkspace`` 完成——工具层已有 PathGuard，
  且文本读写不执行仓库代码，进容器没有安全收益。
  因此本模块提供的是 **DockerExecutor（执行隔离）** 与
  **ContainerManager（生命周期）**，不改变 Workspace 协议。

**命令执行**：全部 argv 列表 + ``docker exec``，无 shell。模型只能选择
``run_tests`` 的白名单模板，无法构造任意命令。

**孤儿清理**：每个容器打 label ``repopilot.managed=true`` 与 ``repopilot.task_id``。
服务启动时扫描并清理所有带此 label 的容器——避免进程被 kill 后残留。

**异常处理**：可预期失败全部映射为 ``InfraError``（带 code / retryable）。
Docker CLI 不存在或 daemon 未启动属于 ``retryable=False``（环境配置问题，
重试无意义）。
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from repopilot.exceptions import InfraError
from repopilot.logging import get_logger
from repopilot.workspace.execution import (
    POLL_INTERVAL_S,
    CommandResult,
    ExecutionBackend,
    build_safe_env,
)

__all__ = ["ContainerHandle", "ContainerManager", "DockerExecutor"]

logger = get_logger(__name__)

# 容器内的挂载点。固定值，不来自模型输入。
_CONTAINER_WORKDIR = "/workspace"

# label 键：用于孤儿扫描与归属判定
_LABEL_MANAGED = "repopilot.managed=true"
_LABEL_TASK_PREFIX = "repopilot.task_id="


def _docker_bin() -> str:
    """解析 docker CLI 绝对路径。

    不用 ``shutil.which`` 结果直接拼命令字符串——始终 argv 列表形式。
    """
    binary = shutil.which("docker")
    if binary is None:
        raise InfraError(
            "未找到 docker CLI，无法使用容器执行",
            code="docker_cli_missing",
            retryable=False,
            hint="安装 Docker Desktop 并确保 docker 在 PATH 中",
        )
    return binary


def _run_docker(args: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[bytes]:
    """执行 docker CLI。argv 列表形式，无 shell。"""
    cmd = [_docker_bin(), *args]
    try:
        return subprocess.run(  # noqa: S603 - argv 列表，无 shell，参数均来自本模块
            cmd,
            capture_output=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise InfraError(
            f"docker 命令超时：{args[0] if args else '<empty>'}",
            code="docker_cli_timeout",
            details={"args": args[:6], "timeout_s": timeout_s},
            retryable=True,
        ) from exc
    except OSError as exc:
        raise InfraError(
            f"docker CLI 执行失败：{exc}",
            code="docker_cli_exec_failed",
            details={"error": str(exc)[:300]},
            retryable=False,
        ) from exc


def _check_docker_result(proc: subprocess.CompletedProcess[bytes], op: str) -> str:
    """把非零退出码转成结构化 InfraError。"""
    if proc.returncode == 0:
        return proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    # daemon 未启动是配置问题，重试无意义
    daemon_down = "cannot connect to the docker daemon" in stderr.lower()
    raise InfraError(
        f"docker {op} 失败：{stderr[:400]}",
        code="docker_daemon_unavailable" if daemon_down else f"docker_{op}_failed",
        details={"operation": op, "stderr": stderr[:500]},
        retryable=not daemon_down,
        hint=(
            "启动 Docker Desktop 后重试" if daemon_down else "检查镜像是否存在、容器是否仍在运行"
        ),
    )


@dataclass(frozen=True)
class ContainerHandle:
    """一个已创建容器的句柄。"""

    container_id: str
    task_id: str
    host_workdir: Path
    config: ExecutionBackend

    @property
    def container_workdir(self) -> str:
        return _CONTAINER_WORKDIR


class ContainerManager:
    """容器生命周期管理：创建 / 清理 / 孤儿扫描。

    所有清理操作**幂等**——重复调用不报错（容器不存在视为已清理）。
    """

    def __init__(self, config: ExecutionBackend) -> None:
        self._config = config
        # daemon 可用性在构造时校验一次，避免每次执行都重复探测
        probe = _run_docker(["version", "--format", "{{.Server.Version}}"])
        _check_docker_result(probe, "version")

    def create(self, task_id: str, host_workdir: Path) -> ContainerHandle:
        """为任务创建容器并挂载工作目录。

        Args:
            task_id: 任务 ID（写 label，用于孤儿扫描）。
            host_workdir: 宿主机上的独立工作目录（必须已存在）。

        Raises:
            InfraError: 目录不存在、容器创建失败。
        """
        if not host_workdir.is_dir():
            raise InfraError(
                f"工作目录不存在：{host_workdir}",
                code="workspace_missing",
                details={"path": str(host_workdir)},
                retryable=False,
            )

        args = [
            "run",
            "-d",
            "--name",
            self._container_name(task_id),
            "--label",
            _LABEL_MANAGED,
            "--label",
            f"{_LABEL_TASK_PREFIX}{task_id}",
            "--network",
            self._config.network,
            "--memory",
            f"{self._config.memory_mb}m",
            "--cpus",
            str(self._config.cpus),
            "--pids-limit",
            str(self._config.pids_limit),
            "--read-only",
            # tmpfs：让 /tmp 可写（pytest 需要临时目录），但限制大小
            "--tmpfs",
            "/tmp:rw,size=64m,mode=1777",  # noqa: S108 - Docker tmpfs 参数，非 Python 文件操作
            # 不挂载 Docker Socket，不挂载宿主机敏感目录——只有工作目录
            "-v",
            f"{host_workdir}:{_CONTAINER_WORKDIR}:rw",
            "-w",
            _CONTAINER_WORKDIR,
            self._config.image,
            # 保持容器存活；exec 才真正执行命令
            "sleep",
            "infinity",
        ]
        proc = _run_docker(args, timeout_s=120.0)
        container_id = _check_docker_result(proc, "run")[:12]
        logger.info(
            "container_created",
            task_id=task_id,
            container_id=container_id,
            image=self._config.image,
            network=self._config.network,
        )
        return ContainerHandle(
            container_id=container_id,
            task_id=task_id,
            host_workdir=host_workdir,
            config=self._config,
        )

    def remove(self, handle: ContainerHandle) -> None:
        """删除容器（幂等）。容器不存在视为已清理。"""
        proc = _run_docker(["rm", "-f", handle.container_id])
        if proc.returncode == 0:
            logger.info("container_removed", container_id=handle.container_id)
        elif b"No such container" not in proc.stderr:
            logger.warning(
                "container_remove_failed",
                container_id=handle.container_id,
                stderr=proc.stderr.decode("utf-8", errors="replace")[:300],
            )

    def scan_orphans(self) -> list[str]:
        """扫描本服务遗留的容器 ID（服务启动时调用）。"""
        proc = _run_docker(
            [
                "ps",
                "-aq",
                "--filter",
                f"label={_LABEL_MANAGED}",
                "--format",
                "{{.ID}}",
            ]
        )
        output = _check_docker_result(proc, "ps")
        return [line.strip()[:12] for line in output.splitlines() if line.strip()]

    def remove_orphans(self) -> int:
        """清理所有孤儿容器，返回清理数量。"""
        ids = self.scan_orphans()
        for container_id in ids:
            proc = _run_docker(["rm", "-f", container_id])
            if proc.returncode != 0:
                logger.warning(
                    "orphan_remove_failed",
                    container_id=container_id,
                    stderr=proc.stderr.decode("utf-8", errors="replace")[:200],
                )
        if ids:
            logger.warning("orphans_cleaned", count=len(ids), ids=ids[:10])
        return len(ids)

    @staticmethod
    def _container_name(task_id: str) -> str:
        """容器名只能含安全字符。

        **拒绝而非清洗**：``../evil`` 清洗后会变成 ``evil``，看似合法，实则
        掩盖了非法输入——调用方以为传了合法 ID，未来换成别的命名方案就可能
        越界。静默清洗是安全审核里的常见反模式。
        """
        if not task_id or any(not (c.isalnum() or c in "-_") for c in task_id):
            raise InfraError(
                f"task_id 只能包含字母、数字、- 和 _，实际：{task_id!r}",
                code="invalid_task_id",
                details={"task_id": task_id[:100]},
                retryable=False,
            )
        return f"repopilot-{task_id}"


class DockerExecutor:
    """在指定容器内执行命令（实现 :class:`Executor` 协议）。

    **超时双保险**：
    1. 宿主机侧 ``subprocess.run(timeout=...)`` 杀 docker CLI 进程；
    2. 超时后返回 ``timed_out=True``，调用方应触发容器清理
       （容器一删，里面残留的进程随之终止）。
    """

    def __init__(self, handle: ContainerHandle) -> None:
        self._handle = handle

    def prepare_argv(self, argv: list[str]) -> list[str]:
        """容器内用 PATH 里的 ``python``，不能塞宿主机绝对路径。"""
        return list(argv)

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

        # cwd 必须是容器内路径；宿主机路径在此无意义，直接忽略并记日志。
        # run_tests 传的是 workspace.root（宿主机），我们固定用容器挂载点。
        del cwd

        docker_args = ["exec"]
        # 注入经过脱敏的环境（去掉 API Key 等），防止仓库代码读到密钥
        env = build_safe_env(Path(_CONTAINER_WORKDIR))
        for key in ("PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONUTF8", "NO_COLOR", "CI"):
            if key in env:
                docker_args.extend(["-e", f"{key}={env[key]}"])
        docker_args.extend(["-w", _CONTAINER_WORKDIR, self._handle.container_id, *argv])

        start = time.monotonic()
        cmd = [_docker_bin(), *docker_args]
        # 用 Popen + 轮询而非 subprocess.run：取消要能中断正在跑的 docker exec。
        # 杀掉 docker CLI 进程即断开 exec 流；容器内进程随容器清理一并终止。
        proc = subprocess.Popen(  # noqa: S603 - argv 列表，无 shell
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = start + timeout_s
        cancelled = False
        timed_out = False
        while True:
            try:
                out, err = proc.communicate(timeout=POLL_INTERVAL_S)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                elif time.monotonic() >= deadline:
                    timed_out = True
                else:
                    continue
                proc.kill()
                try:
                    out, err = proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:
                    out, err = b"", b""
                break

        duration = time.monotonic() - start
        if cancelled:
            logger.warning("docker_exec_cancelled", container_id=self._handle.container_id)
            return CommandResult(
                exit_code=-1,
                stdout=(out or b"").decode("utf-8", errors="replace"),
                stderr="[已取消：docker exec 被中断]",
                duration_s=duration,
                cancelled=True,
            )
        if timed_out:
            logger.warning(
                "docker_exec_timeout",
                container_id=self._handle.container_id,
                timeout_s=timeout_s,
            )
            return CommandResult(
                exit_code=-1,
                stdout=(out or b"").decode("utf-8", errors="replace"),
                stderr=f"[容器内执行超时：{timeout_s}s；请清理容器]",
                duration_s=duration,
                timed_out=True,
            )

        returncode = proc.returncode
        stdout_bytes = out or b""
        stderr = (err or b"").decode("utf-8", errors="replace")
        # docker exec 自身的错误不是测试失败，是基础设施失败。
        # **不能只看 exit code**：本机实测容器被删时 docker 返回 1（非 125），
        # 必须同时检查 stderr 特征，否则会被误当成「测试失败」回灌给模型，
        # 让模型以为是自己代码有问题。
        stderr_lower = stderr.lower()
        cli_error = (
            returncode == 125
            or "no such container" in stderr_lower
            or "is not running" in stderr_lower
            or "error response from daemon" in stderr_lower
        )
        if cli_error:
            raise InfraError(
                f"docker exec 失败：{stderr[:300]}",
                code="docker_exec_failed",
                details={"container_id": self._handle.container_id},
                retryable=False,
            )

        return CommandResult(
            exit_code=returncode,
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr,
            duration_s=time.monotonic() - start,
        )
