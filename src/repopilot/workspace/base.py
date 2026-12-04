"""Workspace 协议：仓库与文件操作层。

Phase 1 提供 :class:`~repopilot.workspace.local.LocalWorkspace`；
Phase 2 的 ``DockerWorkspace`` 实现**同一协议**，业务代码无需改动。

**为什么需要协议抽象**：
隔离执行是安全要求，但 Phase 1 的核心假设（LLM 能否可靠修复）还没验证。
先在 local 上跑通闭环，Phase 2 换实现即可——如果 Phase 1 就绑死 Docker，
核心假设没验证就加了运维负担。

**所有路径操作必须经过 PathGuard**：模型不能绕过工具权限直接操作文件。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

__all__ = [
    "FileReadResult",
    "GitStatus",
    "Workspace",
    "WriteResult",
]


class FileReadResult(BaseModel):
    """文件读取结果。

    **带行号**是 ACI 设计的关键：模型能准确引用位置，
    ``apply_patch`` 的锚点也能基于行号校验。SWE-agent 消融显示
    窗口式查看器（带行号）比 ``cat`` 整文件得分高 5.3 个百分点。
    """

    model_config = {"frozen": True, "extra": "forbid"}

    path: str = Field(description="相对仓库根的路径")
    content: str = Field(description="带行号的内容")
    total_lines: int = Field(ge=0, description="文件总行数")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0)
    truncated: bool = Field(default=False, description="是否因行数上限被截断")
    encoding: str = "utf-8"


class WriteResult(BaseModel):
    """文件写入结果。"""

    model_config = {"frozen": True, "extra": "forbid"}

    path: str
    bytes_written: int = Field(ge=0)
    lines_written: int = Field(ge=0)
    created: bool = Field(description="是否新建文件（否则是覆盖）")


class GitStatus(BaseModel):
    """Git 状态快照。"""

    model_config = {"frozen": True, "extra": "forbid"}

    branch: str
    commit: str = Field(description="HEAD commit SHA")
    is_dirty: bool
    modified: list[str] = Field(default_factory=list)
    untracked: list[str] = Field(default_factory=list)
    staged: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)


@runtime_checkable
class Workspace(Protocol):
    """工作空间协议。

    实现类必须保证：

    1. **所有路径操作经过 PathGuard**——不可通过任何方法绕出 root。
    2. **不提供 push 能力**——不修改用户远端仓库。
    3. **不覆盖用户原始仓库**——每个任务独立工作目录。
    4. **文件写入是原子的**——写临时文件再 rename，避免半写状态。
    """

    @property
    def root(self) -> Path:
        """工作空间根目录（绝对路径）。"""
        ...

    @property
    def repo_name(self) -> str:
        """仓库名。"""
        ...

    # ---- 文件操作 ----
    def read_file(
        self, relative_path: str, start_line: int = 1, end_line: int | None = None
    ) -> FileReadResult:
        """读取文件（带行号、支持行范围）。"""
        ...

    def write_file(self, relative_path: str, content: str) -> WriteResult:
        """原子写入文件。"""
        ...

    def file_exists(self, relative_path: str) -> bool:
        """判断文件是否存在。"""
        ...

    def list_files(
        self, relative_dir: str = ".", pattern: str = "*", max_results: int = 200
    ) -> list[str]:
        """列出文件（相对仓库根的 POSIX 路径）。"""
        ...

    # ---- Git 操作（只读 + diff，不提供 push）----
    def git_status(self) -> GitStatus:
        """获取 Git 状态。"""
        ...

    def git_diff(self, relative_path: str | None = None, staged: bool = False) -> str:
        """获取 Git diff。"""
        ...

    def base_commit(self) -> str:
        """任务起始 commit SHA（用于生成最终 diff）。"""
        ...

    # ---- 生命周期 ----
    def cleanup(self) -> None:
        """清理工作空间。幂等。"""
        ...
