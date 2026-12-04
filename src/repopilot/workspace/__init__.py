"""Workspace 层：仓库与文件操作。

**所有路径操作必须经过 :class:`~repopilot.workspace.path_guard.PathGuard`**——
模型不能绕过工具权限直接操作文件。
"""

from repopilot.workspace.base import (
    FileReadResult,
    GitStatus,
    Workspace,
    WriteResult,
)
from repopilot.workspace.git_ops import GitOps, validate_public_repo_url
from repopilot.workspace.local import LocalWorkspace
from repopilot.workspace.path_guard import PathGuard, is_test_path

__all__ = [
    "FileReadResult",
    "GitOps",
    "GitStatus",
    "LocalWorkspace",
    "PathGuard",
    "Workspace",
    "WriteResult",
    "is_test_path",
    "validate_public_repo_url",
]
