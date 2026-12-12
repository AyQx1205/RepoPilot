"""LocalWorkspace 与 GitOps 测试。

用真实 Git 仓库（fixture），不用 Mock 替代关键路径——项目要求
「不允许使用没有实际意义的 Mock 代替关键集成测试」。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from git import Repo

from repopilot.exceptions import BusinessError, InfraError
from repopilot.workspace.git_ops import GitOps, validate_public_repo_url
from repopilot.workspace.local import LocalWorkspace

# 只有传输层错误码才允许 skip。其余错误码说明是代码或仓库状态问题，必须 fail。
_TRANSPORT_ERRORS = frozenset({"git_clone_failed", "git_clone_unexpected", "git_clone_timeout"})


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    """创建一个真实的 Git 仓库 fixture。"""
    repo_dir = tmp_path / "sample"
    repo_dir.mkdir()
    (repo_dir / "src").mkdir()
    (repo_dir / "tests").mkdir()
    (repo_dir / "src" / "app.py").write_text(
        "def login(user, password):\n"
        "    if password == 'correct':\n"
        "        return {'ok': True}\n"
        "    return None  # BUG: 应该返回错误信息\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "utils.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
    (repo_dir / "tests" / "test_app.py").write_text(
        "def test_login():\n    assert True\n", encoding="utf-8"
    )
    (repo_dir / "README.md").write_text("# Sample\n", encoding="utf-8")

    repo = Repo.init(str(repo_dir))
    repo.config_writer().set_value("user", "name", "Test").release()
    repo.config_writer().set_value("user", "email", "test@example.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "initial commit")
    return repo_dir


@pytest.fixture
def ws(sample_repo: Path) -> LocalWorkspace:
    return LocalWorkspace.open_existing(sample_repo)


# ------------------------------------------------------------------ URL 校验
class TestRepoUrlValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/owner/repo",
            "https://github.com/owner/repo.git",
            "https://gitlab.com/group/project",
            "https://bitbucket.org/owner/repo",
            "https://codeberg.org/owner/repo",
            "https://github.com/owner/repo/",
        ],
    )
    def test_valid_public_urls(self, url: str) -> None:
        assert validate_public_repo_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "git@github.com:owner/repo.git",
            "ssh://git@github.com/owner/repo",
            "file:///etc/passwd",
            "git://github.com/owner/repo",
            "https://user:token@github.com/owner/repo",  # 内嵌凭据
            "http://github.com/owner/repo",  # 非 https（下方单独测）
            "/local/path/repo",
            "C:\\local\\repo",
            "~/repo",
            "https://github.com/owner",  # 缺 repo
            "",
            "   ",
        ],
    )
    def test_invalid_urls_rejected(self, url: str) -> None:
        with pytest.raises(BusinessError):
            validate_public_repo_url(url)

    def test_http_rejected(self) -> None:
        """http 会明文传输，且不在白名单正则内。"""
        with pytest.raises(BusinessError):
            validate_public_repo_url("http://github.com/owner/repo")

    def test_trailing_slash_normalized(self) -> None:
        assert validate_public_repo_url("https://github.com/o/r/") == "https://github.com/o/r"


# ------------------------------------------------------------------ 读文件
class TestReadFile:
    def test_read_whole_file(self, ws: LocalWorkspace) -> None:
        result = ws.read_file("src/app.py")
        assert "def login" in result.content
        assert result.total_lines == 4
        assert result.start_line == 1
        assert result.truncated is False

    def test_line_numbers_present(self, ws: LocalWorkspace) -> None:
        """带行号是 ACI 设计关键：模型能准确引用位置。"""
        result = ws.read_file("src/app.py")
        assert "     1\t" in result.content
        assert "     4\t" in result.content

    def test_line_range(self, ws: LocalWorkspace) -> None:
        result = ws.read_file("src/app.py", start_line=2, end_line=3)
        assert result.start_line == 2
        assert result.end_line == 3
        assert "def login" not in result.content  # 第 1 行不在范围内
        assert "password == 'correct'" in result.content
        assert "return None" not in result.content  # 第 4 行不在范围内

    def test_truncation_by_max_lines(self, tmp_path: Path, sample_repo: Path) -> None:
        """超过 max_read_lines 时截断并明确告知模型。"""
        ws = LocalWorkspace.open_existing(sample_repo, max_read_lines=2)
        result = ws.read_file("src/app.py")
        assert result.truncated is True
        assert "已截断" in result.content
        assert "start_line=3" in result.content  # 告知如何继续

    def test_start_line_beyond_total_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.read_file("src/app.py", start_line=100)
        assert exc.value.code == "start_line_out_of_range"

    def test_nonexistent_file(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.read_file("src/nope.py")
        assert exc.value.code == "file_not_found"

    def test_directory_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.read_file("src")
        assert exc.value.code == "path_is_directory"

    def test_binary_file_rejected(self, ws: LocalWorkspace, sample_repo: Path) -> None:
        (sample_repo / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        with pytest.raises(BusinessError) as exc:
            ws.read_file("image.png")
        assert exc.value.code == "binary_file_rejected"

    def test_escape_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.read_file("../../etc/passwd")
        assert exc.value.code == "parent_traversal_rejected"

    def test_git_dir_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.read_file(".git/config")
        assert exc.value.code == "git_dir_forbidden"

    def test_chinese_content(self, ws: LocalWorkspace, sample_repo: Path) -> None:
        (sample_repo / "cn.py").write_text("# 中文注释\ndef 函数():\n    pass\n", encoding="utf-8")
        result = ws.read_file("cn.py")
        assert "中文注释" in result.content
        assert result.encoding == "utf-8"

    def test_empty_file(self, ws: LocalWorkspace, sample_repo: Path) -> None:
        (sample_repo / "empty.py").write_text("", encoding="utf-8")
        result = ws.read_file("empty.py")
        assert result.total_lines == 0
        assert result.content == ""


# ------------------------------------------------------------------ 写文件
class TestWriteFile:
    def test_write_new_file(self, ws: LocalWorkspace) -> None:
        result = ws.write_file("src/new.py", "print('new')\n")
        assert result.created is True
        assert ws.read_file("src/new.py").content.strip().endswith("print('new')")

    def test_overwrite_existing(self, ws: LocalWorkspace) -> None:
        result = ws.write_file("src/app.py", "def login(): pass\n")
        assert result.created is False
        assert "return None" not in ws.read_file("src/app.py").content

    def test_creates_parent_dirs(self, ws: LocalWorkspace) -> None:
        ws.write_file("a/b/c/deep.py", "x = 1\n")
        assert ws.file_exists("a/b/c/deep.py")

    def test_atomic_no_temp_files_left(self, ws: LocalWorkspace, sample_repo: Path) -> None:
        """原子写入：成功后不应留下临时文件。"""
        ws.write_file("src/app.py", "new content\n")
        leftovers = list((sample_repo / "src").glob("*.tmp"))
        assert leftovers == []

    def test_write_escape_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError):
            ws.write_file("../evil.py", "x")

    def test_write_to_git_dir_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.write_file(".git/config", "x")
        assert exc.value.code == "git_dir_forbidden"

    def test_line_count(self, ws: LocalWorkspace) -> None:
        result = ws.write_file("x.py", "a\nb\nc\n")
        assert result.lines_written == 3

    def test_chinese_bytes_counted(self, ws: LocalWorkspace) -> None:
        result = ws.write_file("cn.py", "中文\n")
        assert result.bytes_written == len("中文\n".encode())


# ------------------------------------------------------------------ 列文件
class TestListFiles:
    def test_list_all(self, ws: LocalWorkspace) -> None:
        files = ws.list_files()
        assert "src/app.py" in files
        assert "tests/test_app.py" in files
        assert "README.md" in files

    def test_skips_git_dir(self, ws: LocalWorkspace) -> None:
        """默认跳过 .git——否则模型被无关文件淹没。"""
        files = ws.list_files()
        assert not any(f.startswith(".git/") for f in files)

    def test_pattern_filter(self, ws: LocalWorkspace) -> None:
        files = ws.list_files(pattern="*.py")
        assert all(f.endswith(".py") for f in files)

    def test_subdirectory(self, ws: LocalWorkspace) -> None:
        files = ws.list_files("src")
        assert "src/app.py" in files
        assert "tests/test_app.py" not in files

    def test_max_results(self, ws: LocalWorkspace) -> None:
        assert len(ws.list_files(max_results=2)) <= 2

    def test_nonexistent_dir(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.list_files("nope")
        assert exc.value.code == "dir_not_found"

    def test_file_as_dir_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError) as exc:
            ws.list_files("README.md")
        assert exc.value.code == "path_is_not_directory"

    def test_escape_rejected(self, ws: LocalWorkspace) -> None:
        with pytest.raises(BusinessError):
            ws.list_files("../..")


# ------------------------------------------------------------------ Git 操作
class TestGitOperations:
    def test_status_clean(self, ws: LocalWorkspace) -> None:
        status = ws.git_status()
        assert status.is_dirty is False
        assert status.branch in ("master", "main")
        assert len(status.commit) == 40

    def test_status_after_modify(self, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "modified\n")
        status = ws.git_status()
        assert status.is_dirty is True
        assert "src/app.py" in status.modified

    def test_status_after_new_file(self, ws: LocalWorkspace) -> None:
        ws.write_file("brand_new.py", "x = 1\n")
        status = ws.git_status()
        assert "brand_new.py" in status.untracked

    def test_diff_empty_when_clean(self, ws: LocalWorkspace) -> None:
        assert ws.git_diff() == ""

    def test_diff_shows_change(self, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "def login():\n    return {'ok': False, 'error': 'bad'}\n")
        diff = ws.git_diff()
        assert "diff --git" in diff
        assert "-    return None" in diff or "return None" in diff

    def test_diff_specific_file(self, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "x\n")
        ws.write_file("src/utils.py", "y\n")
        diff = ws.git_diff("src/app.py")
        assert "src/app.py" in diff
        assert "src/utils.py" not in diff

    def test_diff_against_base(self, ws: LocalWorkspace) -> None:
        """任务最终变更：对比起始 commit。"""
        base = ws.base_commit()
        ws.write_file("src/app.py", "fixed\n")
        diff = ws.git_diff_against_base()
        assert "src/app.py" in diff
        assert base

    def test_base_commit_recorded(self, ws: LocalWorkspace) -> None:
        base = ws.base_commit()
        assert len(base) == 40
        # 修改文件不应改变 base_commit
        ws.write_file("src/app.py", "changed\n")
        assert ws.base_commit() == base

    def test_no_push_method(self, ws: LocalWorkspace) -> None:
        """不提供 push：模型无法修改用户远端仓库。"""
        assert not hasattr(ws, "push")
        assert not hasattr(ws._git, "push")


# ------------------------------------------------------------------ 克隆
class TestClone:
    def test_clone_rejects_non_public_url(self, tmp_path: Path) -> None:
        with pytest.raises(BusinessError):
            GitOps.clone("git@github.com:o/r.git", tmp_path / "target")

    def test_clone_rejects_non_empty_target(self, tmp_path: Path, sample_repo: Path) -> None:
        """不覆盖已有内容。"""
        target = tmp_path / "target"
        target.mkdir()
        (target / "existing.txt").write_text("keep me", encoding="utf-8")
        with pytest.raises(InfraError) as exc:
            GitOps.clone("https://github.com/o/r", target)
        assert exc.value.code == "clone_target_not_empty"
        assert (target / "existing.txt").read_text(encoding="utf-8") == "keep me"

    @pytest.mark.integration
    @pytest.mark.slow
    def test_clone_real_public_repo(self, tmp_path: Path) -> None:
        """真实克隆一个小型公开仓库（需要网络）。

        地址可用 ``REPOPILOT_TEST_REPO_URL`` 覆盖：本机实测 ``curl github.com``
        直接超时（http=000），镜像可达。**覆盖的只是地址，判定语义不变**。

        原有实现把任何 ``InfraError`` / ``BusinessError`` 都 skip 成
        「网络不可用」——这等于「clone 逻辑坏了」也被 skip 掩盖，
        是最典型的一种「验证缺失」。现在按错误码分流：
        只有传输层错误（``git_clone_failed`` / ``git_clone_unexpected``）才 skip，
        仓库不存在 / 需要认证 / URL 校验拒绝一律 fail。
        """
        url = os.environ.get("REPOPILOT_TEST_REPO_URL", "https://github.com/octocat/Hello-World")
        try:
            repo = GitOps.clone(url, tmp_path / "hello", timeout_s=120.0)
        except BusinessError as exc:
            pytest.fail(
                f"克隆被业务规则拒绝（URL 校验或仓库状态异常，不是网络问题）：{exc.code} {exc.message}"
            )
        except InfraError as exc:
            if exc.code not in _TRANSPORT_ERRORS:
                pytest.fail(f"克隆失败且错误码不属于传输层：{exc.code} {exc.message}")
            pytest.skip(f"网络不可用（{exc.code}），非代码缺陷：{exc.message}")

        assert repo.head.commit.hexsha
        # depth=1 是刻意设计（只要当前快照，省时间省磁盘），守住它别退化成全量历史
        assert len(list(repo.iter_commits())) == 1
        ws = LocalWorkspace(tmp_path / "hello", repo=repo)
        assert ws.list_files()


# ------------------------------------------------------------------ 生命周期
class TestLifecycle:
    def test_open_nonexistent(self, tmp_path: Path) -> None:
        with pytest.raises(InfraError) as exc:
            LocalWorkspace.open_existing(tmp_path / "nope")
        assert exc.value.code == "workspace_not_found"

    def test_open_non_git_dir(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        with pytest.raises(InfraError) as exc:
            LocalWorkspace.open_existing(plain)
        assert exc.value.code == "not_a_git_repo"

    def test_cleanup_never_removes_user_repo(self, sample_repo: Path) -> None:
        """**安全红线**：对用户本地仓库调 cleanup 绝不能删库。

        ``open_existing`` 不拥有目录，cleanup 只释放 Git 句柄。
        （此前的实现会直接 rmtree 用户仓库——已修复。）
        """
        ws = LocalWorkspace.open_existing(sample_repo)
        assert ws.owns_directory is False

        ws.cleanup()

        assert sample_repo.exists()
        assert (sample_repo / "src").exists()

    def test_cleanup_removes_owned_dir(self, sample_repo: Path) -> None:
        """克隆出来的工作目录（owns_directory=True）必须被清理。

        否则僵尸工作空间会长期累积撑爆磁盘。
        """
        ws = LocalWorkspace(sample_repo, owns_directory=True)
        assert ws.owns_directory is True

        ws.cleanup()

        assert not sample_repo.exists()

    def test_cleanup_idempotent(self, sample_repo: Path) -> None:
        ws = LocalWorkspace(sample_repo, owns_directory=True)
        ws.cleanup()
        ws.cleanup()  # 不应抛异常

    def test_cleanup_idempotent_for_unowned(self, sample_repo: Path) -> None:
        ws = LocalWorkspace.open_existing(sample_repo)
        ws.cleanup()
        ws.cleanup()  # 不应抛异常
        assert sample_repo.exists()

    def test_repo_name(self, ws: LocalWorkspace) -> None:
        assert ws.repo_name == "sample"

    def test_guard_exposed(self, ws: LocalWorkspace) -> None:
        """工具层复用同一套 PathGuard，不另写一套。"""
        assert ws.guard is not None
        assert ws.guard.root == ws.root
