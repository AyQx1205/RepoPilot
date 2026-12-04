"""路径安全守卫：这是本项目**最关键的安全边界**。

模型可以生成任意字符串作为文件路径。如果不做严格校验，一次
``read_file("../../../../etc/passwd")`` 就能读取宿主机敏感文件。

**校验策略（纵深防御，不依赖单一手段）**：

1. **拒绝绝对路径**：模型不应该传绝对路径，一律要求相对仓库根。
2. **规范化后必须在 root 之内**：用 ``Path.resolve()`` 消解 ``..`` 与符号链接，
   然后用 ``is_relative_to`` 判断。**这一步是核心**——它同时挡住了
   ``..`` 逃逸与符号链接逃逸。
3. **拒绝黑名单路径**：``.git/``（可篡改仓库元数据）、``.env``（密钥）等。
4. **拒绝 Windows 保留名与非法字符**：``CON`` / ``NUL`` / ``AUX`` 等在
   Windows 上有特殊含义，可能导致意外行为。
5. **测试文件识别**：供 ``apply_patch`` 做工具层硬拦截（不依赖 prompt 约束）。

**为什么必须用 resolve() 而不是字符串前缀匹配**：
字符串前缀匹配可被符号链接绕过——``workspace/link -> /etc``，
``workspace/link/passwd`` 的字符串前缀是合法的，但实际指向 ``/etc/passwd``。
``resolve()`` 会跟随符号链接得到真实路径，此时再判断是否在 root 内才可靠。

**已知的边界情况与处理**：

- 目标文件不存在时 ``resolve()`` 仍能工作（Python 3.6+ 的
  ``strict=False`` 语义），因此可用于「即将创建的文件」校验。
- Windows 上 ``resolve()`` 会做大小写规范化，但仍需注意大小写不敏感
  导致的绕过——本模块统一用 ``resolve()`` 后的路径比较，规避此问题。
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from repopilot.exceptions import BusinessError

__all__ = ["PathGuard", "is_test_path"]

# Windows 保留设备名（大小写不敏感）。这些名字在 Windows 上有特殊语义，
# 尝试写入会导致意外行为或错误。
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)

# 禁止访问的路径前缀（相对仓库根）。.git 目录可篡改仓库元数据与凭据。
_FORBIDDEN_PREFIXES = (".git/", ".git\\")

# 禁止访问的文件名模式：密钥文件
_FORBIDDEN_FILENAMES = frozenset(
    {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519", ".npmrc", ".netrc"}
)

# 测试文件识别模式。用于 apply_patch 的工具层硬拦截。
_TEST_DIR_NAMES = frozenset({"test", "tests", "testing", "__tests__", "spec", "specs"})
_TEST_FILE_PATTERNS = (
    re.compile(r"^test_[^/]*\.py$"),
    re.compile(r"^[^/]*_test\.py$"),
    re.compile(r"^conftest\.py$"),
    re.compile(r"^[^/]*\.test\.[jt]sx?$"),
    re.compile(r"^[^/]*\.spec\.[jt]sx?$"),
)

# 路径中不允许的控制字符（可能用于日志注入或终端转义攻击）
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def is_test_path(relative_path: str) -> bool:
    """判断路径是否属于测试文件。

    **这是工具层硬拦截的依据**（对应项目要求「不允许通过删除测试或降低
    检查标准解决问题」）。SWE-agent 的调研发现它只靠 prompt 软约束，
    本项目必须在工具层强制。

    Args:
        relative_path: 相对仓库根的路径（POSIX 或 Windows 分隔符均可）。

    Returns:
        是否为测试文件/目录。
    """
    normalized = relative_path.replace("\\", "/").strip("/")
    if not normalized:
        return False
    parts = PurePosixPath(normalized).parts
    # 任一父目录是测试目录
    for part in parts[:-1]:
        if part.lower() in _TEST_DIR_NAMES:
            return True
    filename = parts[-1].lower()
    return any(pattern.match(filename) for pattern in _TEST_FILE_PATTERNS)


class PathGuard:
    """路径安全守卫。

    用法::

        guard = PathGuard(Path("/path/to/workspace"))
        safe_path = guard.resolve("src/app.py")     # 返回绝对路径
        guard.resolve("../../etc/passwd")           # 抛 BusinessError
    """

    def __init__(self, root: Path, *, allow_test_files: bool = True) -> None:
        """初始化守卫。

        Args:
            root: 工作空间根目录。会被 resolve 为绝对真实路径。
            allow_test_files: 是否允许访问测试文件。读操作默认允许；
                ``apply_patch`` 会用 ``False`` 做硬拦截。
        """
        self._root = root.resolve()
        self._allow_test_files = allow_test_files

    @property
    def root(self) -> Path:
        """工作空间根目录（已 resolve 的绝对路径）。"""
        return self._root

    def resolve(self, relative_path: str) -> Path:
        """校验并解析相对路径，返回绝对路径。

        Args:
            relative_path: 相对仓库根的路径。

        Returns:
            规范化后的绝对路径，保证位于 root 之内。

        Raises:
            BusinessError: 路径非法（绝对路径、逃逸、黑名单、测试文件等）。
        """
        if not relative_path or not relative_path.strip():
            raise BusinessError(
                "路径不能为空",
                code="empty_path",
                hint="提供相对仓库根的文件路径，如 src/app.py",
            )

        raw = relative_path.strip()

        # ---- 1. 控制字符（防日志注入）----
        if _CONTROL_CHARS.search(raw):
            raise BusinessError(
                "路径包含控制字符",
                code="path_has_control_chars",
                details={"path": repr(raw)},
                hint="路径中不得包含换行、制表符等控制字符",
            )

        # ---- 2. 绝对路径 ----
        # 同时检查 POSIX 与 Windows 形式，因为模型可能生成任一风格
        if (
            raw.startswith("/")
            or raw.startswith("\\")
            or raw.startswith("~")  # home 目录展开（shell 风格）
            or PureWindowsPath(raw).is_absolute()
            or PurePosixPath(raw).is_absolute()
            or re.match(r"^[A-Za-z]:", raw)
        ):
            raise BusinessError(
                f"不接受绝对路径：{raw}",
                code="absolute_path_rejected",
                details={"path": raw},
                hint="必须使用相对仓库根的路径，如 src/app.py",
            )

        # ---- 3. 统一分隔符并做纯字符串层面的 .. 检查 ----
        # （resolve() 会处理 ..，但提前拒绝能给出更明确的错误信息）
        normalized = raw.replace("\\", "/")
        if ".." in PurePosixPath(normalized).parts:
            raise BusinessError(
                f"路径包含 .. 上级引用：{raw}",
                code="parent_traversal_rejected",
                details={"path": raw},
                hint="路径不得包含 ..；使用相对仓库根的路径",
            )

        # ---- 4. Windows 保留设备名 ----
        for part in PurePosixPath(normalized).parts:
            stem = part.split(".")[0].upper()
            if stem in _WINDOWS_RESERVED_NAMES:
                raise BusinessError(
                    f"路径包含 Windows 保留设备名：{part}",
                    code="reserved_name_rejected",
                    details={"path": raw, "part": part},
                    hint="Windows 保留名（CON/NUL/AUX 等）不可用作文件名",
                )

        # ---- 5. 黑名单前缀与文件名 ----
        lower = normalized.lower()
        for prefix in _FORBIDDEN_PREFIXES:
            if lower.startswith(prefix) or f"/{prefix}" in f"/{lower}":
                raise BusinessError(
                    f"禁止访问 Git 元数据目录：{raw}",
                    code="git_dir_forbidden",
                    details={"path": raw},
                    hint="不得读写 .git 目录（可篡改仓库元数据与凭据）",
                )
        filename = PurePosixPath(normalized).name.lower()
        if filename in _FORBIDDEN_FILENAMES:
            raise BusinessError(
                f"禁止访问敏感文件：{raw}",
                code="sensitive_file_forbidden",
                details={"path": raw},
                hint="密钥文件（.env / id_rsa 等）不得访问",
            )

        # ---- 6. 规范化后必须在 root 之内（核心防线）----
        candidate = (self._root / normalized).resolve()
        if not self._is_within_root(candidate):
            raise BusinessError(
                f"路径逃出工作目录：{raw}",
                code="path_escape_rejected",
                details={
                    "path": raw,
                    "resolved": str(candidate),
                    "root": str(self._root),
                },
                hint="路径必须位于工作目录之内（符号链接指向外部同样被拒绝）",
            )

        # ---- 7. 测试文件 ----
        if not self._allow_test_files and is_test_path(normalized):
            raise BusinessError(
                f"禁止修改测试文件：{raw}",
                code="test_file_forbidden",
                details={"path": raw},
                hint="不允许通过修改测试来「让测试通过」；"
                "必须修改生产代码。若确需修改测试，请显式开启允许标志",
            )

        return candidate

    def _is_within_root(self, candidate: Path) -> bool:
        """判断规范化后的路径是否位于 root 之内。

        用 ``is_relative_to`` 而非字符串前缀，避免 ``/ws-evil`` 被误判为
        在 ``/ws`` 之内。
        """
        try:
            candidate.relative_to(self._root)
        except ValueError:
            return False
        return True

    def to_relative(self, absolute_path: Path) -> str:
        """绝对路径转相对仓库根的 POSIX 路径（用于展示与记录）。

        Raises:
            BusinessError: 路径不在 root 之内。
        """
        resolved = absolute_path.resolve()
        if not self._is_within_root(resolved):
            raise BusinessError(
                f"路径不在工作目录内：{absolute_path}",
                code="path_outside_root",
                details={"path": str(absolute_path), "root": str(self._root)},
            )
        return resolved.relative_to(self._root).as_posix()

    def is_test_file(self, relative_path: str) -> bool:
        """判断相对路径是否为测试文件。"""
        return is_test_path(relative_path)
