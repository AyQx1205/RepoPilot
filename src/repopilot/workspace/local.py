"""LocalWorkspace：在宿主机本地目录上实现 Workspace 协议。

**安全前提**：Phase 1 用 local 是为了先验证核心假设（LLM 能否可靠修复），
但**路径安全从第一天就严格实现**——不能因为「还没隔离」就放松。

Phase 2 的 ``DockerWorkspace`` 实现同一协议，届时只需换实现类。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from git import Repo

from repopilot.exceptions import BusinessError, InfraError
from repopilot.logging import get_logger
from repopilot.workspace.base import FileReadResult, GitStatus, WriteResult
from repopilot.workspace.git_ops import GitOps
from repopilot.workspace.path_guard import PathGuard

__all__ = ["LocalWorkspace"]

logger = get_logger(__name__)

# 读取文件时尝试的编码顺序。utf-8 优先，latin-1 兜底（几乎不会失败）。
_ENCODINGS = ("utf-8", "utf-8-sig", "latin-1")

# 二进制文件扩展名：直接拒绝读取，避免把二进制内容当文本处理
_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".bmp",
        ".ico",
        ".webp",
        ".tiff",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".pyc",
        ".pyo",
        ".class",
        ".jar",
        ".mp3",
        ".mp4",
        ".avi",
        ".mov",
        ".wav",
        ".flac",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)


class LocalWorkspace:
    """本地工作空间。

    用法::

        ws = LocalWorkspace.create_from_url(
            "https://github.com/owner/repo", root=Path("./workspaces")
        )
        result = ws.read_file("src/app.py", start_line=1, end_line=50)
        ws.cleanup()
    """

    def __init__(
        self,
        root: Path,
        *,
        repo: Repo | None = None,
        allow_test_files: bool = True,
        max_read_lines: int = 150,
        owns_directory: bool = False,
    ) -> None:
        """初始化。

        Args:
            root: 工作空间根目录（必须是已存在的仓库目录）。
            repo: 已打开的 Repo 对象；为 None 时自动打开。
            allow_test_files: 是否允许访问测试文件（apply_patch 会传 False）。
            max_read_lines: 单次读取的最大行数（ACI 窗口限制）。
            owns_directory: **本实例是否拥有该目录**。只有克隆出来的工作目录
                才允许被 ``cleanup()`` 删除——对用户本地仓库调用 cleanup
                等于删掉用户代码，这是安全红线（不覆盖/破坏用户原仓库）。
        """
        self._root = root.resolve()
        if not self._root.exists():
            raise InfraError(
                f"工作空间目录不存在：{self._root}",
                code="workspace_not_found",
                details={"root": str(self._root)},
                retryable=False,
            )
        self._guard = PathGuard(self._root, allow_test_files=allow_test_files)
        self._git = GitOps(repo if repo is not None else GitOps.open(self._root))
        self._max_read_lines = max_read_lines
        self._base_commit = self._git.head_commit()
        self._owns_directory = owns_directory

    # ------------------------------------------------------------ 构造
    @classmethod
    def create_from_url(
        cls,
        url: str,
        workspace_root: Path,
        *,
        task_id: str | None = None,
        max_read_lines: int = 150,
    ) -> LocalWorkspace:
        """克隆公开仓库并创建工作空间。

        Args:
            url: 公开 HTTPS 仓库地址。
            workspace_root: 所有任务工作目录的根。
            task_id: 任务 ID，用于生成独立子目录；None 时用随机后缀。
            max_read_lines: 单次读取最大行数。

        Returns:
            已初始化的 LocalWorkspace。
        """
        import uuid

        sub = task_id or uuid.uuid4().hex[:12]
        target = workspace_root.resolve() / sub
        repo = GitOps.clone(url, target)
        logger.info("workspace_created", root=str(target), repo_url=url)
        return cls(target, repo=repo, max_read_lines=max_read_lines, owns_directory=True)

    @classmethod
    def open_existing(cls, path: Path, *, max_read_lines: int = 150) -> LocalWorkspace:
        """打开已存在的本地仓库（不克隆）。

        **不拥有该目录**——``cleanup()`` 不会删除它。用户本地仓库被删是
        不可接受的事故。
        """
        return cls(path, max_read_lines=max_read_lines, owns_directory=False)

    # ------------------------------------------------------------ 属性
    @property
    def root(self) -> Path:
        return self._root

    @property
    def repo_name(self) -> str:
        return self._root.name

    @property
    def guard(self) -> PathGuard:
        """暴露 PathGuard，供工具层复用同一套校验。"""
        return self._guard

    def base_commit(self) -> str:
        """任务起始 commit。"""
        return self._base_commit

    # ------------------------------------------------------------ 读文件
    def read_file(
        self, relative_path: str, start_line: int = 1, end_line: int | None = None
    ) -> FileReadResult:
        """读取文件（带行号、支持行范围）。

        Args:
            relative_path: 相对仓库根的路径。
            start_line: 起始行（1-based）。
            end_line: 结束行（含）；None 表示读到上限。

        Returns:
            带行号的内容。行号格式 ``%6d\\t`` 便于模型引用。

        Raises:
            BusinessError: 路径非法、文件不存在、是二进制或目录。
        """
        path = self._guard.resolve(relative_path)

        if not path.exists():
            raise BusinessError(
                f"文件不存在：{relative_path}",
                code="file_not_found",
                details={"path": relative_path},
                hint="用 list_files 或 search_code 确认文件路径",
            )
        if path.is_dir():
            raise BusinessError(
                f"路径是目录而非文件：{relative_path}",
                code="path_is_directory",
                details={"path": relative_path},
                hint="用 list_files 查看目录内容",
            )
        if path.suffix.lower() in _BINARY_EXTENSIONS:
            raise BusinessError(
                f"不接受二进制文件：{relative_path}",
                code="binary_file_rejected",
                details={"path": relative_path, "suffix": path.suffix},
                hint="二进制文件无法作为文本处理",
            )

        content, encoding = self._read_text(path)
        lines = content.splitlines()
        total = len(lines)

        if start_line < 1:
            start_line = 1
        if start_line > total and total > 0:
            raise BusinessError(
                f"起始行 {start_line} 超过文件总行数 {total}",
                code="start_line_out_of_range",
                details={"path": relative_path, "start_line": start_line, "total_lines": total},
                hint=f"文件共 {total} 行，请调整行范围",
            )

        # 应用窗口上限（ACI 设计：每轮限制行数，避免上下文淹没）
        effective_end = end_line if end_line is not None else total
        effective_end = min(effective_end, total)
        max_end = start_line + self._max_read_lines - 1
        truncated = False
        if effective_end > max_end:
            effective_end = max_end
            truncated = True

        selected = lines[start_line - 1 : effective_end]
        numbered = "\n".join(f"{start_line + i:6d}\t{line}" for i, line in enumerate(selected))

        if truncated:
            omitted = total - effective_end
            numbered += (
                f"\n... [已截断：本次最多显示 {self._max_read_lines} 行，"
                f"文件共 {total} 行，剩余 {omitted} 行未显示。"
                f"用 start_line={effective_end + 1} 继续读取]"
            )

        return FileReadResult(
            path=relative_path,
            content=numbered,
            total_lines=total,
            start_line=start_line,
            end_line=effective_end,
            truncated=truncated,
            encoding=encoding,
        )

    @staticmethod
    def _read_text(path: Path) -> tuple[str, str]:
        """按编码优先级读取文本。"""
        for encoding in _ENCODINGS:
            try:
                return path.read_text(encoding=encoding), encoding
            except UnicodeDecodeError:
                continue
            except OSError as exc:
                raise InfraError(
                    f"读取文件失败：{path.name}",
                    code="file_read_failed",
                    details={"path": str(path), "error": str(exc)[:200]},
                ) from exc
        raise BusinessError(
            f"文件编码无法识别：{path.name}",
            code="unknown_encoding",
            details={"path": str(path)},
            hint="仅支持文本文件",
        )

    # ------------------------------------------------------------ 写文件
    def write_file(self, relative_path: str, content: str) -> WriteResult:
        """原子写入文件。

        **原子性**：先写同目录临时文件，再 ``os.replace`` rename。
        这样即使中途崩溃，也不会留下半写状态的文件。

        Raises:
            BusinessError: 路径非法。
            InfraError: 写入失败（磁盘满、权限）。
        """
        path = self._guard.resolve(relative_path)
        created = not path.exists()

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 临时文件必须在同目录，否则 replace 可能跨文件系统失败
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                tmp_path.replace(path)
            except BaseException:
                # 任何失败都清理临时文件，避免留下垃圾
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise InfraError(
                f"写入文件失败：{relative_path}",
                code="file_write_failed",
                details={"path": relative_path, "error": str(exc)[:200]},
            ) from exc

        return WriteResult(
            path=relative_path,
            bytes_written=len(content.encode("utf-8")),
            lines_written=content.count("\n")
            + (1 if content and not content.endswith("\n") else 0),
            created=created,
        )

    def file_exists(self, relative_path: str) -> bool:
        """判断文件是否存在（路径仍需过 guard）。"""
        try:
            path = self._guard.resolve(relative_path)
        except BusinessError:
            return False
        return path.exists() and path.is_file()

    # ------------------------------------------------------------ 列文件
    def list_files(
        self, relative_dir: str = ".", pattern: str = "*", max_results: int = 200
    ) -> list[str]:
        """列出文件。

        **默认跳过 ``.git``、``node_modules``、``__pycache__`` 等噪声目录**——
        否则模型会被无关文件淹没（ACI 原则：给模型的信息要精炼）。

        Args:
            relative_dir: 相对仓库根的目录。
            pattern: glob 模式。
            max_results: 结果数上限。

        Returns:
            相对仓库根的 POSIX 路径列表（已排序）。

        Raises:
            BusinessError: 路径非法或目录不存在。
        """
        base = self._guard.resolve(relative_dir) if relative_dir != "." else self._root
        if not base.exists():
            raise BusinessError(
                f"目录不存在：{relative_dir}",
                code="dir_not_found",
                details={"dir": relative_dir},
            )
        if not base.is_dir():
            raise BusinessError(
                f"路径不是目录：{relative_dir}",
                code="path_is_not_directory",
                details={"dir": relative_dir},
            )

        results: list[str] = []
        for path in base.rglob(pattern):
            # 跳过噪声目录
            parts = path.relative_to(self._root).parts
            if any(p in _SKIP_DIRS for p in parts):
                continue
            if not path.is_file():
                continue
            results.append(path.relative_to(self._root).as_posix())
            if len(results) >= max_results:
                break

        return sorted(results)

    # ------------------------------------------------------------ Git
    def git_status(self) -> GitStatus:
        return self._git.status()

    def git_diff(self, relative_path: str | None = None, staged: bool = False) -> str:
        return self._git.diff(relative_path, staged)

    def git_diff_against_base(self, relative_path: str | None = None) -> str:
        """对比任务起始 commit 的 diff（任务最终变更）。"""
        return self._git.diff_against(self._base_commit, relative_path)

    # ------------------------------------------------------------ 生命周期
    @property
    def owns_directory(self) -> bool:
        """本实例是否拥有工作目录（决定 ``cleanup()`` 能否删除它）。"""
        return self._owns_directory

    def cleanup(self) -> None:
        """删除工作目录。幂等。

        **只删除自己克隆出来的目录**：对用户本地仓库调用 cleanup 等于删掉
        用户代码——这是安全红线。``open_existing`` 打开的工作空间会被跳过。

        **Windows 特别处理**：GitPython 持有的句柄可能延迟释放，且文件被
        占用时 ``rmtree`` 会失败。这里做有限次重试 + 逐文件降级删除，
        而不是用 ``ignore_errors=True`` 静默失败（那会留下僵尸工作空间，
        长期累积撑爆磁盘）。

        **注意**：只在任务结束且确认不再需要时调用。
        """
        # 先释放 Git 句柄，否则 Windows 上 .git 下文件被占用
        try:
            self._git.close()
        except Exception:
            logger.debug("git_close_failed", root=str(self._root))

        if not self._owns_directory:
            logger.debug("workspace_cleanup_skipped", root=str(self._root))
            return

        if not self._root.exists():
            return

        last_error: OSError | None = None
        # Windows 上句柄释放有延迟，重试 3 次（间隔递增）
        for attempt in range(3):
            try:
                shutil.rmtree(self._root)
            except OSError as exc:
                last_error = exc
                logger.debug(
                    "workspace_cleanup_retry",
                    root=str(self._root),
                    attempt=attempt + 1,
                    error=str(exc)[:200],
                )
                import gc
                import time

                gc.collect()  # 促使 GitPython 的延迟对象释放
                time.sleep(0.1 * (attempt + 1))
            else:
                logger.info("workspace_cleaned", root=str(self._root))
                return

        # 最后降级：逐文件删除并记录残留
        if self._root.exists():
            _force_remove_tree(self._root)
        if self._root.exists():
            logger.warning(
                "workspace_cleanup_incomplete",
                root=str(self._root),
                error=str(last_error)[:200] if last_error else "unknown",
            )
        else:
            logger.info("workspace_cleaned", root=str(self._root))


# 列文件时跳过的目录（噪声）
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
        "env",
        ".tox",
        ".nox",
        "dist",
        "build",
        "target",
        ".idea",
        ".vscode",
        ".DS_Store",
        ".next",
        ".nuxt",
        "coverage",
        "htmlcov",
    }
)


def _force_remove_tree(root: Path) -> None:
    """逐文件强制删除（rmtree 失败后的降级路径）。

    Windows 上只读属性与句柄占用是常见失败原因。这里先清只读位，
    再自底向上逐个删除，单个文件失败不阻止其余清理。
    """
    import contextlib
    import stat

    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if path.is_file() or path.is_symlink():
                # 清除只读属性，否则 Windows 上 unlink 失败
                path.chmod(stat.S_IWRITE)
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        except OSError:
            continue
    # 目录仍非空（部分文件被占用）时保留残留，由上层记录告警
    with contextlib.suppress(OSError):
        root.rmdir()
