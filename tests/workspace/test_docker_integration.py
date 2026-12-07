"""Docker 执行隔离集成测试（使用真实 Docker，不用 Mock）。

**为什么必须是真 Docker**：
容器的网络隔离、只读根文件系统、资源限制、label 清理都是 Docker daemon
的行为，Mock 掉就等于什么都没验证。这类测试失败必须暴露真实问题。

**运行前置**：Docker Desktop 守护进程可用。不可用时不静默跳过——
用 ``pytest.mark.skipif`` 明确标注，并在 CI 中要求该标记不得触发。
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from repopilot.exceptions import InfraError
from repopilot.workspace.docker import ContainerManager, DockerExecutor, _docker_bin
from repopilot.workspace.execution import ExecutionBackend


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=10.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


DOCKER_AVAILABLE = _docker_available()
pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason="Docker 守护进程不可用")


@pytest.fixture
def backend() -> ExecutionBackend:
    return ExecutionBackend(
        backend="docker",
        image="repopilot-executor:1.0.0",
        network="none",
        memory_mb=256,
        cpus=0.5,
        pids_limit=64,
    )


@pytest.fixture
def manager(backend: ExecutionBackend) -> ContainerManager:
    return ContainerManager(backend)


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """独立的任务工作目录，含一个最小 Python 测试。"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def container(manager: ContainerManager, workdir: Path) -> object:
    """创建一个任务容器，测试结束自动清理。"""
    task_id = f"pytest-{uuid.uuid4().hex[:12]}"
    handle = manager.create(task_id, workdir)
    yield handle
    manager.remove(handle)


class TestDockerBinary:
    def test_resolves_absolute_path(self) -> None:
        path = _docker_bin()
        assert Path(path).is_absolute()


class TestContainerLifecycle:
    def test_creates_container(self, manager: ContainerManager, workdir: Path) -> None:
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        try:
            assert len(handle.container_id) >= 12
            assert handle.container_workdir == "/workspace"
        finally:
            manager.remove(handle)

    def test_rejects_missing_workdir(self, manager: ContainerManager, tmp_path: Path) -> None:
        with pytest.raises(InfraError, match="工作目录不存在"):
            manager.create("pytest-missing", tmp_path / "nope")

    def test_remove_is_idempotent(self, manager: ContainerManager, workdir: Path) -> None:
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        manager.remove(handle)
        manager.remove(handle)  # 第二次不抛异常

    def test_rejects_unsafe_task_id(self, manager: ContainerManager, workdir: Path) -> None:
        with pytest.raises(InfraError, match="task_id"):
            manager.create("../evil", workdir)


class TestDockerExecutor:
    def test_runs_python_in_container(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "print('container-ok')"],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok, result.stderr
        assert "container-ok" in result.stdout

    def test_workdir_is_mounted(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "import pathlib; print(pathlib.Path('calc.py').read_text())"],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok
        assert "def add" in result.stdout

    def test_run_pytest_in_container(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-m", "pytest", "-q"],
            cwd=Path("/workspace"),
            timeout_s=120,
        )
        assert result.ok, result.stdout + result.stderr
        assert "1 passed" in result.stdout

    def test_writes_stay_in_workdir(self, container: object, workdir: Path) -> None:
        """容器内写入只影响挂载的工作目录。"""
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "open('probe.txt', 'w').write('from-container')"],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok, result.stderr
        assert (workdir / "probe.txt").read_text(encoding="utf-8") == "from-container"

    def test_root_filesystem_is_readonly(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "open('/etc/should_not_write', 'w').write('x')"],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert not result.ok
        assert "Read-only" in result.stderr or "read-only" in result.stderr.lower()

    def test_timeout_returns_timed_out(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "import time; time.sleep(30)"],
            cwd=Path("/workspace"),
            timeout_s=1.0,
        )
        assert result.timed_out
        assert not result.ok

    def test_api_key_not_in_container_env(self, container: object, workdir: Path) -> None:
        """关键安全测试：宿主机 API Key 不得出现在容器内。"""
        executor = DockerExecutor(container)
        result = executor.run(
            [
                "python",
                "-c",
                "import os; print('LEAK' if 'DASHSCOPE_API_KEY' in os.environ else 'CLEAN')",
            ],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok
        assert "CLEAN" in result.stdout


class TestIsolation:
    def test_network_is_disabled(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            ["python", "-c", "import socket; socket.create_connection(('8.8.8.8', 53), 2)"],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert not result.ok
        assert "Network is unreachable" in result.stderr or "Errno 101" in result.stderr

    def test_no_docker_socket(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            [
                "python",
                "-c",
                "import pathlib; print('EXISTS' if pathlib.Path('/var/run/docker.sock').exists() else 'ABSENT')",
            ],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok
        assert "ABSENT" in result.stdout

    def test_two_containers_have_separate_workdirs(
        self, manager: ContainerManager, tmp_path: Path
    ) -> None:
        """两个任务并行时工作目录互不可见。"""
        root_a = tmp_path / "task-a"
        root_b = tmp_path / "task-b"
        root_a.mkdir()
        root_b.mkdir()
        (root_a / "marker.txt").write_text("A", encoding="utf-8")
        (root_b / "marker.txt").write_text("B", encoding="utf-8")

        handle_a = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", root_a)
        handle_b = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", root_b)
        try:
            out_a = DockerExecutor(handle_a).run(
                ["python", "-c", "print(open('marker.txt').read())"],
                cwd=Path("/workspace"),
                timeout_s=30,
            )
            out_b = DockerExecutor(handle_b).run(
                ["python", "-c", "print(open('marker.txt').read())"],
                cwd=Path("/workspace"),
                timeout_s=30,
            )
            assert "A" in out_a.stdout
            assert "B" in out_b.stdout
            assert "B" not in out_a.stdout
            assert "A" not in out_b.stdout
        finally:
            manager.remove(handle_a)
            manager.remove(handle_b)


class TestOrphanCleanup:
    def test_scan_orphans_returns_list(self, manager: ContainerManager) -> None:
        ids = manager.scan_orphans()
        assert isinstance(ids, list)

    def test_orphan_created_by_label_is_detected(
        self, manager: ContainerManager, workdir: Path
    ) -> None:
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        try:
            assert handle.container_id in manager.scan_orphans()
        finally:
            manager.remove(handle)

    def test_remove_orphans_cleans_labeled_containers(
        self, manager: ContainerManager, workdir: Path
    ) -> None:
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        assert handle.container_id in manager.scan_orphans()
        cleaned = manager.remove_orphans()
        assert cleaned >= 1
        assert handle.container_id not in manager.scan_orphans()


class TestResourceLimits:
    """资源限制必须真的生效，不能只是参数传了。"""

    def test_memory_limit_enforced(self, manager: ContainerManager, workdir: Path) -> None:
        """256MB 限额下，申请超大内存必须被 OOM killer 杀掉。"""
        backend = ExecutionBackend(
            backend="docker",
            image="repopilot-executor:1.0.0",
            network="none",
            memory_mb=128,
            cpus=0.5,
        )
        strict_manager = ContainerManager(backend)
        handle = strict_manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        try:
            result = DockerExecutor(handle).run(
                ["python", "-c", "x = bytearray(512 * 1024 * 1024)"],
                cwd=Path("/workspace"),
                timeout_s=60,
            )
            # OOM 被杀时 exit code 非 0（137 = SIGKILL）
            assert not result.ok
            assert result.exit_code != 0
        finally:
            strict_manager.remove(handle)

    def test_cpu_limit_configured(self, manager: ContainerManager, workdir: Path) -> None:
        """CPU 限制参数必须出现在容器配置里（用 docker inspect 验证）。"""
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        try:
            proc = subprocess.run(
                ["docker", "inspect", "--format", "{{.HostConfig.NanoCpus}}", handle.container_id],
                capture_output=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0
            # 0.5 CPU = 500000000 nanocpus
            assert proc.stdout.decode().strip() == "500000000"
        finally:
            manager.remove(handle)


class TestSensitiveMounts:
    """敏感目录绝不能出现在容器挂载列表里。"""

    def test_no_host_sensitive_dirs_mounted(self, manager: ContainerManager, workdir: Path) -> None:
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{range .Mounts}}{{.Source}}|{{.Destination}}|{{.RW}}\\n{{end}}",
                    handle.container_id,
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0
            mounts = proc.stdout.decode("utf-8", errors="replace")
            # 只有任务工作目录一个挂载源
            assert str(workdir.resolve()) in mounts
            for sensitive in ("/etc", ".ssh", ".aws", "docker.sock", "C://Users"):
                assert sensitive not in mounts, f"敏感目录被挂载：{sensitive}"
            # 根文件系统只读（工作目录挂载点除外）
            assert "true" in mounts  # /workspace 是 rw
        finally:
            manager.remove(handle)

    def test_container_cannot_read_host_ssh_dir(self, container: object, workdir: Path) -> None:
        executor = DockerExecutor(container)
        result = executor.run(
            [
                "python",
                "-c",
                "import pathlib; print('EXISTS' if pathlib.Path('/root/.ssh').exists() else 'ABSENT')",
            ],
            cwd=Path("/workspace"),
            timeout_s=30,
        )
        assert result.ok
        assert "ABSENT" in result.stdout


class TestContainerFailurePaths:
    """容器异常退出 / 取消路径下的状态与清理。"""

    def test_container_killed_externally_is_detected(
        self, manager: ContainerManager, workdir: Path
    ) -> None:
        """容器被外部杀掉后，exec 返回明确错误而非静默成功。"""
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        manager.remove(handle)  # 模拟外部杀容器

        from repopilot.exceptions import InfraError

        executor = DockerExecutor(handle)
        with pytest.raises(InfraError, match="docker exec"):
            executor.run(
                ["python", "-c", "print('should not run')"], cwd=Path("/workspace"), timeout_s=10
            )

    def test_cancel_path_still_cleans_container(
        self, manager: ContainerManager, workdir: Path
    ) -> None:
        """取消（提前终止任务）时容器必须被清理——模拟 finally 路径。"""
        handle = manager.create(f"pytest-{uuid.uuid4().hex[:12]}", workdir)
        assert handle.container_id in manager.scan_orphans()

        # 模拟任务被取消：直接走 finally 里的清理
        manager.remove(handle)
        assert handle.container_id not in manager.scan_orphans()
