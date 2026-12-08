"""执行层单元测试（不依赖 Docker）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from repopilot.exceptions import InfraError
from repopilot.workspace.execution import (
    CommandResult,
    ExecutionBackend,
    LocalExecutor,
    build_safe_env,
    decode_output,
)


@pytest.fixture
def executor() -> LocalExecutor:
    return LocalExecutor()


class TestCommandResult:
    def test_ok_when_exit_zero(self) -> None:
        r = CommandResult(exit_code=0, stdout="", stderr="", duration_s=0.1)
        assert r.ok

    def test_not_ok_when_nonzero(self) -> None:
        r = CommandResult(exit_code=1, stdout="", stderr="", duration_s=0.1)
        assert not r.ok

    def test_not_ok_when_timeout_even_with_zero_exit(self) -> None:
        """超时即使 exit_code=0 也不能算成功。"""
        r = CommandResult(exit_code=0, stdout="", stderr="", duration_s=1.0, timed_out=True)
        assert not r.ok


class TestExecutionBackend:
    def test_default_is_local(self) -> None:
        config = ExecutionBackend()
        assert config.backend == "local"
        assert config.network == "none"
        assert config.read_only

    def test_rejects_unknown_backend(self) -> None:
        with pytest.raises(ValueError, match="backend"):
            ExecutionBackend(backend="kubernetes")

    @pytest.mark.parametrize("image", ["python:latest", "python"])
    def test_rejects_unpinned_image(self, image: str) -> None:
        """镜像必须固定 tag——否则评测结果不可复现。"""
        with pytest.raises(ValueError, match="tag"):
            ExecutionBackend(image=image)

    def test_accepts_pinned_image(self) -> None:
        config = ExecutionBackend(image="python:3.12-slim")
        assert config.image == "python:3.12-slim"

    def test_rejects_zero_timeout(self) -> None:
        with pytest.raises(ValueError):
            ExecutionBackend(timeout_s=0)


class TestLocalExecutor:
    def test_runs_command(self, executor: LocalExecutor, tmp_path: Path) -> None:
        result = executor.run([sys.executable, "-c", "print('hello')"], cwd=tmp_path, timeout_s=10)
        assert result.ok
        assert "hello" in result.stdout

    def test_captures_stderr_and_exit_code(self, executor: LocalExecutor, tmp_path: Path) -> None:
        result = executor.run(
            [sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"],
            cwd=tmp_path,
            timeout_s=10,
        )
        assert not result.ok
        assert result.exit_code == 3
        assert "boom" in result.stderr

    def test_timeout_returns_timed_out(self, tmp_path: Path) -> None:
        """超时必须返回 timed_out=True，不能无限等。"""
        executor = LocalExecutor()
        result = executor.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout_s=0.3,
        )
        assert result.timed_out
        assert not result.ok
        assert result.exit_code == -1

    def test_rejects_empty_argv(self, executor: LocalExecutor, tmp_path: Path) -> None:
        with pytest.raises(InfraError, match="空 argv"):
            executor.run([], cwd=tmp_path, timeout_s=10)

    def test_rejects_invalid_timeout(self, executor: LocalExecutor, tmp_path: Path) -> None:
        with pytest.raises(InfraError, match="timeout"):
            executor.run([sys.executable], cwd=tmp_path, timeout_s=0)

    def test_no_shell_injection(self, executor: LocalExecutor, tmp_path: Path) -> None:
        """参数里的 shell 元字符必须原样传递，不能被 shell 解释。"""
        result = executor.run(
            [
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "a; touch /tmp/should_not_exist",
            ],
            cwd=tmp_path,
            timeout_s=10,
        )
        assert result.ok
        assert "a; touch" in result.stdout
        assert not Path("/tmp/should_not_exist").exists()


class TestBuildSafeEnv:
    def test_strips_api_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """关键安全测试：密钥绝不能进入被执行的仓库代码环境。"""
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret-should-not-leak")
        monkeypatch.setenv("MY_TOKEN", "token-should-not-leak")
        env = build_safe_env(tmp_path)
        assert "DASHSCOPE_API_KEY" not in env
        assert "MY_TOKEN" not in env
        assert all("sk-secret" not in v for v in env.values())

    def test_sets_utf8_and_no_bytecode(self, tmp_path: Path) -> None:
        env = build_safe_env(tmp_path)
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert env["NO_COLOR"] == "1"
        assert env["CI"] == "1"

    def test_sets_pythonpath_to_workdir(self, tmp_path: Path) -> None:
        env = build_safe_env(tmp_path)
        assert env["PYTHONPATH"].startswith(str(tmp_path))


class TestDecodeOutput:
    def test_invalid_bytes_replaced(self) -> None:
        assert decode_output(b"abc\xffdef") == "abc\ufffddef"

    def test_none_returns_empty(self) -> None:
        assert decode_output(None) == ""


class TestPrepareArgv:
    def test_local_replaces_logical_python(self, executor: LocalExecutor) -> None:
        """宿主机执行器必须把逻辑 python 解析成当前解释器。"""
        result = executor.prepare_argv(["python", "-m", "pytest"])
        assert result[0] == sys.executable
        assert result[1:] == ["-m", "pytest"]

    def test_local_leaves_other_args_untouched(self, executor: LocalExecutor) -> None:
        result = executor.prepare_argv(["python3", "-m", "pytest"])
        assert result == ["python3", "-m", "pytest"]

    def test_never_passes_host_path_to_container(self) -> None:
        """回归测试：容器内不能用宿主机绝对路径的 python（exit 127）。"""
        from pathlib import Path

        from repopilot.workspace.docker import ContainerHandle, DockerExecutor
        from repopilot.workspace.execution import ExecutionBackend

        handle = ContainerHandle(
            container_id="fake-id",
            task_id="fake-task",
            host_workdir=Path("/tmp"),
            config=ExecutionBackend(),
        )
        ex = DockerExecutor(handle)
        assert ex.prepare_argv(["python", "-m", "pytest"]) == ["python", "-m", "pytest"]


class TestExecutorCancellation:
    """执行中的命令必须能被取消信号终止。"""

    def test_long_command_is_killed_on_cancel(self, tmp_path: Path) -> None:
        import threading
        import time as _time

        event = threading.Event()
        threading.Timer(0.5, event.set).start()

        executor = LocalExecutor()
        start = _time.monotonic()
        result = executor.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout_s=60,
            cancel_event=event,
        )
        elapsed = _time.monotonic() - start

        assert result.cancelled is True
        assert result.timed_out is False
        assert result.ok is False
        assert elapsed < 5.0, f"取消耗时 {elapsed:.1f}s"

    def test_cancelled_is_distinct_from_passed(self, tmp_path: Path) -> None:
        """三段语义必须可分：成功 / 超时 / 取消。"""
        import threading

        executor = LocalExecutor()
        normal = executor.run([sys.executable, "-c", "print(1)"], cwd=tmp_path, timeout_s=30)
        assert normal.ok and not normal.cancelled and not normal.timed_out

        timed = executor.run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            cwd=tmp_path,
            timeout_s=0.5,
        )
        assert timed.timed_out and not timed.cancelled and not timed.ok

        # 预先置位的信号要能终止正在跑的命令（命令必须真在跑，否则它自己先退出）
        event = threading.Event()
        event.set()
        cancelled = executor.run(
            [sys.executable, "-c", "import time; time.sleep(3)"],
            cwd=tmp_path,
            timeout_s=30,
            cancel_event=event,
        )
        assert cancelled.cancelled and not cancelled.timed_out and not cancelled.ok
