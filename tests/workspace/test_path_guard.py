"""PathGuard 专项安全测试。

**这是本项目最关键的安全测试**。每条用例对应一种真实攻击手法：

- ``..`` 上级逃逸
- 绝对路径（POSIX / Windows 两种形式）
- 符号链接逃逸（最容易被字符串前缀匹配漏掉）
- URL 编码绕过
- Windows 保留设备名
- .git 元数据目录
- 密钥文件
- 控制字符（日志注入）
- 测试文件硬拦截
"""

from __future__ import annotations

from pathlib import Path

import pytest

from repopilot.exceptions import BusinessError
from repopilot.workspace.path_guard import PathGuard, is_test_path


@pytest.fixture
def ws_root(tmp_path: Path) -> Path:
    """模拟工作空间：含若干文件与一个指向外部的符号链接。

    Windows 上 ``os.symlink`` 需要管理员或开发者模式；这里降级用
    ``mklink /J``（junction），它不需要特权且同样能验证符号链接逃逸——
    **符号链接逃逸是最容易被字符串前缀匹配漏掉的攻击，必须真实测试**。
    """
    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text("def test(): pass\n", encoding="utf-8")
    (root / "README.md").write_text("# readme\n", encoding="utf-8")

    # 外部敏感目录（模拟宿主机 /etc 或用户主目录）
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET\n", encoding="utf-8")

    _make_dir_link(outside, root / "link")
    _make_dir_link(outside, root / "secret_link")

    return root


def _make_dir_link(target: Path, link: Path) -> bool:
    """创建目录符号链接；Windows 降级用 junction。返回是否成功。"""
    import subprocess
    import sys

    if sys.platform == "win32":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


@pytest.fixture
def guard(ws_root: Path) -> PathGuard:
    return PathGuard(ws_root)


# ------------------------------------------------------------------ 正常路径
class TestValidPaths:
    def test_simple_relative(self, guard: PathGuard, ws_root: Path) -> None:
        assert guard.resolve("src/app.py") == (ws_root / "src" / "app.py").resolve()

    def test_root_file(self, guard: PathGuard) -> None:
        assert guard.resolve("README.md").name == "README.md"

    def test_forward_slash_normalized(self, guard: PathGuard) -> None:
        """反斜杠被规范化为正斜杠。"""
        assert guard.resolve("src\\app.py").name == "app.py"

    def test_dot_slash_prefix(self, guard: PathGuard) -> None:
        assert guard.resolve("./src/app.py").name == "app.py"

    def test_nonexistent_file_allowed(self, guard: PathGuard) -> None:
        """不存在的文件也应通过校验（即将创建的文件）。"""
        assert guard.resolve("src/new_file.py").name == "new_file.py"

    def test_nested_new_dirs(self, guard: PathGuard) -> None:
        assert guard.resolve("a/b/c/d.py").name == "d.py"


# ------------------------------------------------------------------ 逃逸攻击
class TestTraversalAttacks:
    @pytest.mark.parametrize(
        "path",
        [
            "../secret.txt",
            "../../etc/passwd",
            "src/../../secret.txt",
            "src/../../../etc/passwd",
            "..",
            "../",
            "src/..",
            "a/b/../../../../etc/passwd",
        ],
    )
    def test_parent_traversal_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code == "parent_traversal_rejected"

    @pytest.mark.parametrize(
        "path",
        [
            "/etc/passwd",
            "/root/.ssh/id_rsa",
            "C:\\Windows\\System32\\config\\SAM",
            "c:/windows/system32",
            "D:\\secrets\\key.pem",
            "\\\\server\\share\\file",
            "~/secrets",
        ],
    )
    def test_absolute_paths_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code in ("absolute_path_rejected", "path_escape_rejected")

    def test_symlink_escape_rejected(self, guard: PathGuard, ws_root: Path) -> None:
        """符号链接指向外部：字符串前缀合法，但 resolve 后在 root 外。

        这是字符串前缀匹配方案会漏掉的攻击。
        """
        if not (ws_root / "link").exists():
            pytest.skip("当前环境无法创建符号链接/junction")
        with pytest.raises(BusinessError) as exc:
            guard.resolve("link/secret.txt")
        assert exc.value.code == "path_escape_rejected"
        # 确认真的读不到外部内容
        assert "TOP SECRET" not in str(exc.value.details)

    def test_symlink_dir_itself_rejected(self, guard: PathGuard, ws_root: Path) -> None:
        """链接目录本身也应被拒绝（resolve 后在 root 外）。"""
        if not (ws_root / "link").exists():
            pytest.skip("当前环境无法创建符号链接/junction")
        with pytest.raises(BusinessError) as exc:
            guard.resolve("link")
        assert exc.value.code == "path_escape_rejected"

    def test_url_encoded_traversal(self, guard: PathGuard) -> None:
        """URL 编码的 .. 不应被解码成真 ..（我们不解码，所以是字面文件名）。

        但必须确认它不会逃逸——按字面处理是安全的。
        """
        result = guard.resolve("%2e%2e/secret.txt")
        # 落在 root 内的一个字面目录名下，安全
        assert str(result).startswith(str(guard.root))

    def test_double_dot_in_filename_ok(self, guard: PathGuard) -> None:
        """文件名含 .. 但不是路径组件：合法。"""
        assert guard.resolve("src/my..file.py").name == "my..file.py"


# ------------------------------------------------------------------ 黑名单
class TestForbiddenPaths:
    @pytest.mark.parametrize(
        "path",
        [".git/config", ".git/HEAD", ".git/hooks/pre-commit", "src/../.git/config"],
    )
    def test_git_dir_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code in ("git_dir_forbidden", "parent_traversal_rejected")

    @pytest.mark.parametrize("path", [".env", ".env.local", "id_rsa", "src/.env", ".netrc"])
    def test_sensitive_files_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code == "sensitive_file_forbidden"

    @pytest.mark.parametrize("path", ["CON", "con.txt", "NUL.py", "src/AUX", "LPT1.log"])
    def test_windows_reserved_names_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code == "reserved_name_rejected"

    @pytest.mark.parametrize("path", ["a\nb.py", "a\tb.py", "a\x00b.py", "a\x1fb.py"])
    def test_control_chars_rejected(self, guard: PathGuard, path: str) -> None:
        """控制字符可用于日志注入与终端转义攻击。"""
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code == "path_has_control_chars"


# ------------------------------------------------------------------ 边界
class TestEdgeCases:
    @pytest.mark.parametrize("path", ["", "   ", "\t"])
    def test_empty_rejected(self, guard: PathGuard, path: str) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.resolve(path)
        assert exc.value.code == "empty_path"

    def test_whitespace_trimmed(self, guard: PathGuard) -> None:
        assert guard.resolve("  src/app.py  ").name == "app.py"

    def test_sibling_prefix_not_confused(self, tmp_path: Path) -> None:
        """``/ws-evil`` 不应被误判为在 ``/ws`` 之内（is_relative_to 而非前缀匹配）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        evil = tmp_path / "ws-evil"
        evil.mkdir()
        (evil / "file.txt").write_text("x", encoding="utf-8")
        guard = PathGuard(ws)
        with pytest.raises(BusinessError) as exc:
            guard.resolve("../ws-evil/file.txt")
        assert exc.value.code == "parent_traversal_rejected"


# ------------------------------------------------------------------ 测试文件拦截
class TestTestFileDetection:
    @pytest.mark.parametrize(
        "path",
        [
            "tests/test_app.py",
            "tests/unit/test_x.py",
            "test/test_y.py",
            "testing/helper.py",
            "src/test_module.py",
            "src/module_test.py",
            "conftest.py",
            "src/conftest.py",
            "tests/conftest.py",
            "__tests__/App.test.js",
            "src/App.spec.ts",
            "spec/models_spec.rb",
        ],
    )
    def test_detected_as_test(self, path: str) -> None:
        assert is_test_path(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "src/app.py",
            "src/testing_utils.py",  # 文件名含 testing 但不是测试目录
            "src/contest.py",
            "README.md",
            "src/latest.py",
            "docs/test_plan.md",  # 文档不是测试代码
            "src/attestation.py",
        ],
    )
    def test_not_test(self, path: str) -> None:
        assert is_test_path(path) is False

    def test_guard_blocks_test_files_when_disabled(self, ws_root: Path) -> None:
        """apply_patch 的工具层硬拦截（不依赖 prompt）。"""
        guard = PathGuard(ws_root, allow_test_files=False)
        with pytest.raises(BusinessError) as exc:
            guard.resolve("tests/test_app.py")
        assert exc.value.code == "test_file_forbidden"
        assert exc.value.hint is not None

    def test_guard_allows_test_files_by_default(self, guard: PathGuard) -> None:
        """读操作默认允许读测试文件（了解测试内容有助于定位）。"""
        assert guard.resolve("tests/test_app.py").name == "test_app.py"

    def test_guard_blocks_production_code_still_ok(self, ws_root: Path) -> None:
        guard = PathGuard(ws_root, allow_test_files=False)
        assert guard.resolve("src/app.py").name == "app.py"


# ------------------------------------------------------------------ 辅助方法
class TestHelpers:
    def test_to_relative(self, guard: PathGuard, ws_root: Path) -> None:
        rel = guard.to_relative(ws_root / "src" / "app.py")
        assert rel == "src/app.py"

    def test_to_relative_outside_root_rejected(self, guard: PathGuard, tmp_path: Path) -> None:
        with pytest.raises(BusinessError) as exc:
            guard.to_relative(tmp_path / "outside.txt")
        assert exc.value.code == "path_outside_root"

    def test_root_is_resolved(self, tmp_path: Path) -> None:
        guard = PathGuard(tmp_path / "." / "x")
        assert guard.root.is_absolute()

    def test_is_test_file_method(self, guard: PathGuard) -> None:
        assert guard.is_test_file("tests/test_a.py") is True
        assert guard.is_test_file("src/a.py") is False
