"""Git 操作封装。

**只提供 clone / status / diff，不实现 push**——不修改用户远端仓库。

设计要点：

1. **只接受公开 HTTPS URL**（用户决策 D21）：拒绝 ``ssh://`` / ``git@`` /
   ``file://``，不接受任何凭据参数。
2. **clone 后不配置 push 能力**：即使模型找到 push 命令也无工具可调。
3. **记录 base_commit**：任务起始 commit，用于生成最终 diff 与复现。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

from repopilot.exceptions import BusinessError, InfraError
from repopilot.logging import get_logger
from repopilot.workspace.base import GitStatus

__all__ = ["GitOps", "validate_public_repo_url"]

logger = get_logger(__name__)

# 公开 HTTPS 仓库 URL。允许 github/gitlab/bitbucket/codeberg 等。
_HTTPS_URL = re.compile(
    r"^https://(?P<host>[A-Za-z0-9.-]+)/(?P<path>[A-Za-z0-9._/-]+?)(?:\.git)?/?$"
)

# 明确拒绝的形式
_FORBIDDEN_PATTERNS = (
    re.compile(r"^ssh://", re.IGNORECASE),
    re.compile(r"^git@"),
    re.compile(r"^file://", re.IGNORECASE),
    re.compile(r"^git://", re.IGNORECASE),
    re.compile(r"^https?://[^/]*@"),  # URL 内嵌凭据
    re.compile(r"^[A-Za-z]:[\\/]"),  # Windows 本地路径
    re.compile(r"^/"),  # POSIX 绝对路径
    re.compile(r"^~"),  # home 目录
)


def validate_public_repo_url(url: str) -> str:
    """校验仓库 URL 必须是公开 HTTPS 地址。

    **安全边界（D21）**：只支持公开仓库，不接受任何凭据。
    私有仓库支持需要凭据存储、注入、清理一整套设计，
    且与「不挂载宿主机敏感目录」冲突——本项目明确不做。

    Args:
        url: 待校验的仓库 URL。

    Returns:
        规范化后的 URL（去掉尾部斜杠）。

    Raises:
        BusinessError: URL 形式非法或包含凭据。
    """
    if not url or not url.strip():
        raise BusinessError(
            "仓库地址不能为空",
            code="empty_repo_url",
            hint="提供公开仓库的 HTTPS 地址，如 https://github.com/owner/repo",
        )

    candidate = url.strip()

    for pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(candidate):
            raise BusinessError(
                f"不支持的仓库地址形式：{candidate}",
                code="repo_url_form_rejected",
                details={
                    "url": candidate,
                    "reason": "只支持公开仓库的 HTTPS 地址；不接受 SSH、本地路径或内嵌凭据",
                },
                hint="使用形如 https://github.com/owner/repo 的公开地址",
            )

    match = _HTTPS_URL.match(candidate)
    if match is None:
        raise BusinessError(
            f"仓库地址格式非法：{candidate}",
            code="repo_url_invalid",
            details={"url": candidate},
            hint="使用形如 https://github.com/owner/repo 的公开地址",
        )

    # 路径至少要有 owner/repo 两段
    path = match.group("path")
    if len(path.strip("/").split("/")) < 2:
        raise BusinessError(
            f"仓库地址缺少 owner/repo 部分：{candidate}",
            code="repo_url_incomplete",
            details={"url": candidate},
            hint="完整地址形如 https://github.com/owner/repo",
        )

    return candidate.rstrip("/")


class GitOps:
    """Git 只读操作封装。

    **不提供 push / commit / reset --hard 等破坏性操作。**
    代码修改由 ``apply_patch`` 工具通过文件写入完成，
    最终 diff 由 ``git diff`` 生成，交由人工审核。
    """

    def __init__(self, repo: Repo) -> None:
        self._repo = repo

    # ------------------------------------------------------------ 克隆
    @staticmethod
    def clone(url: str, target_dir: Path, *, depth: int = 1, timeout_s: float = 300.0) -> Repo:
        """克隆公开仓库到目标目录。

        Args:
            url: 公开 HTTPS 仓库地址（会被校验）。
            target_dir: 目标目录，必须不存在或为空。
            depth: 浅克隆深度。默认 1——我们只需要当前快照，
                完整历史会浪费大量时间与磁盘。
            timeout_s: 克隆超时。

        Returns:
            克隆后的 Repo 对象。

        Raises:
            BusinessError: URL 非法。
            InfraError: 克隆失败（网络、权限、仓库不存在）。
        """
        validated = validate_public_repo_url(url)

        if target_dir.exists() and any(target_dir.iterdir()):
            raise InfraError(
                f"目标目录非空，拒绝覆盖：{target_dir}",
                code="clone_target_not_empty",
                details={"target": str(target_dir)},
                retryable=False,
            )

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        logger.info("git_clone_start", url=validated, target=str(target_dir), depth=depth)

        import os
        import shutil
        import subprocess

        # 禁用交互式凭据提示：公开仓库不需要凭据，若弹窗会挂起
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "GCM_INTERACTIVE": "never",
        }

        # **不用 GitPython 的 ``Repo.clone_from``**：它的 ``kill_after_timeout`` 在 Windows
        # 上直接抛 ``GitCommandError('"kill_after_timeout" feature is not supported on Windows')``，
        # 且该异常 stderr 为空串——于是「平台不支持」被伪装成「克隆失败」，
        # 在 Windows 上等于**任何仓库都克隆不了**（2026-12-12 实测发现，此前被测试 skip 掩盖）。
        # 统一走 subprocess：argv 列表、无 shell、显式 timeout 真正生效、三平台语义一致。
        created_dir = not target_dir.exists()
        cmd = ["git", "clone", "--depth", str(depth), "--", validated, str(target_dir)]
        try:
            completed = subprocess.run(  # noqa: S603 - argv 列表、无 shell、URL 已白名单校验
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise InfraError(
                f"克隆仓库超时（>{timeout_s}s）：{validated}",
                code="git_clone_timeout",
                details={"url": validated, "timeout_s": timeout_s},
                retryable=True,
            ) from exc
        except OSError as exc:
            raise InfraError(
                f"无法启动 git 进程：{type(exc).__name__}",
                code="git_clone_unexpected",
                details={"url": validated, "error": str(exc)[:500]},
                retryable=False,
            ) from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or completed.stdout or "")[:500]
            # 失败时清理半成品：否则 ``retryable=True`` 的重试会撞上
            # ``clone_target_not_empty`` 而永久失败。只删本次创建的目录。
            if created_dir:
                shutil.rmtree(target_dir, ignore_errors=True)
            # 区分「仓库不存在/私有」与「网络问题」
            lower = stderr.lower()
            if (
                "not found" in lower
                or "does not exist" in lower
                or ("repository" in lower and "not" in lower)
            ):
                raise BusinessError(
                    f"仓库不存在或不是公开仓库：{validated}",
                    code="repo_not_found",
                    details={"url": validated, "stderr": stderr},
                    hint="确认仓库存在且为公开仓库",
                    retryable=False,
                )
            if "authentication" in lower or "permission" in lower or "403" in lower:
                raise BusinessError(
                    f"仓库需要认证（可能是私有仓库）：{validated}",
                    code="repo_requires_auth",
                    details={"url": validated, "stderr": stderr},
                    hint="本项目只支持公开仓库",
                    retryable=False,
                )
            raise InfraError(
                f"克隆仓库失败：{validated}",
                code="git_clone_failed",
                details={
                    "url": validated,
                    "stderr": stderr,
                    "returncode": completed.returncode,
                },
                retryable=True,
            )

        try:
            repo = Repo(str(target_dir))
        except (InvalidGitRepositoryError, NoSuchPathError) as exc:
            raise InfraError(
                f"克隆后目录不是有效 Git 仓库：{target_dir}",
                code="not_a_git_repo",
                details={"path": str(target_dir)},
                retryable=False,
            ) from exc

        logger.info("git_clone_ok", url=validated, commit=repo.head.commit.hexsha[:8])
        return repo

    @staticmethod
    def open(path: Path) -> Repo:
        """打开已存在的本地仓库。

        Raises:
            InfraError: 目录不是 Git 仓库。
        """
        try:
            return Repo(str(path))
        except InvalidGitRepositoryError as exc:
            raise InfraError(
                f"目录不是 Git 仓库：{path}",
                code="not_a_git_repo",
                details={"path": str(path)},
                retryable=False,
            ) from exc

    # ------------------------------------------------------------ 状态
    def status(self) -> GitStatus:
        """获取 Git 状态。"""
        try:
            head = self._repo.head.commit.hexsha
            branch = self._repo.active_branch.name
        except (ValueError, TypeError):
            # detached HEAD 或空仓库
            head = "unknown"
            branch = "detached"

        modified: list[str] = []
        untracked: list[str] = []
        staged: list[str] = []
        deleted: list[str] = []

        try:
            for item in self._repo.index.diff(None):
                path = item.b_path or item.a_path or ""
                if item.deleted_file:
                    deleted.append(path)
                else:
                    modified.append(path)
            staged = [item.b_path or item.a_path or "" for item in self._repo.index.diff("HEAD")]
            untracked = list(self._repo.untracked_files)
        except GitCommandError as exc:
            raise InfraError(
                "获取 Git 状态失败",
                code="git_status_failed",
                details={"error": str(exc)[:500]},
            ) from exc

        return GitStatus(
            branch=branch,
            commit=head,
            is_dirty=bool(modified or untracked or staged or deleted),
            modified=sorted(modified),
            untracked=sorted(untracked),
            staged=sorted(staged),
            deleted=sorted(deleted),
        )

    # ------------------------------------------------------------ diff
    def diff(self, relative_path: str | None = None, staged: bool = False) -> str:
        """获取 diff。

        Args:
            relative_path: 只看某个文件；None 表示全部。
            staged: 是否看暂存区（``--cached``）。

        Returns:
            unified diff 文本。
        """
        args: list[Any] = []
        if staged:
            args.append("--cached")
        if relative_path:
            args.append("--")
            args.append(relative_path)

        try:
            result = self._repo.git.diff(*args, unified=3)
        except GitCommandError as exc:
            raise InfraError(
                "获取 Git diff 失败",
                code="git_diff_failed",
                details={"path": relative_path, "error": str(exc)[:500]},
            ) from exc
        return str(result)

    def diff_against(self, base_commit: str, relative_path: str | None = None) -> str:
        """对比指定 commit 的 diff（用于生成任务最终变更）。"""
        args: list[Any] = [base_commit]
        if relative_path:
            args.extend(["--", relative_path])
        try:
            result = self._repo.git.diff(*args, unified=3)
        except GitCommandError as exc:
            raise InfraError(
                f"对比 commit {base_commit[:8]} 的 diff 失败",
                code="git_diff_against_failed",
                details={"base_commit": base_commit, "error": str(exc)[:500]},
            ) from exc
        return str(result)

    def head_commit(self) -> str:
        """当前 HEAD commit SHA。"""
        try:
            return str(self._repo.head.commit.hexsha)
        except (ValueError, TypeError) as exc:
            raise InfraError(
                "无法获取 HEAD commit（可能是空仓库）",
                code="no_head_commit",
                retryable=False,
            ) from exc

    def is_clean(self) -> bool:
        """工作区是否干净。"""
        return not self.status().is_dirty

    def close(self) -> None:
        """释放 Git 持有的文件句柄。

        **Windows 上必须调用**：否则 ``.git`` 下的文件被占用，
        后续删除工作目录会失败。
        """
        try:
            self._repo.close()
        except Exception:
            logger.debug("git_repo_close_failed")
