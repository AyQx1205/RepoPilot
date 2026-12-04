"""只读工具测试：list_files / read_file / search_code / inspect_symbol / git_*。

重点：ACI 设计原则的落地验证——
- 带行号、行范围、截断告知
- 搜索结果简洁化 + 上限
- 空结果显式说明
"""

from __future__ import annotations

from pathlib import Path

import pytest
from git import Repo

from repopilot.tools.base import ToolContext
from repopilot.tools.impl.git_diff import GitDiffTool
from repopilot.tools.impl.git_status import GitStatusTool
from repopilot.tools.impl.inspect_symbol import InspectSymbolTool
from repopilot.tools.impl.list_files import ListFilesTool
from repopilot.tools.impl.read_file import ReadFileTool
from repopilot.tools.impl.search_code import SearchCodeTool
from repopilot.workspace.local import LocalWorkspace


@pytest.fixture
def ws(tmp_path: Path) -> LocalWorkspace:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "src" / "app.py").write_text(
        "def login(user, password):\n"
        '    """用户登录。"""\n'
        "    if password == 'correct':\n"
        "        return {'ok': True}\n"
        "    return None\n"
        "\n\n"
        "class UserService:\n"
        '    """用户服务。"""\n'
        "\n"
        "    def authenticate(self, user):\n"
        "        return login(user, 'correct')\n",
        encoding="utf-8",
    )
    (root / "src" / "utils.py").write_text(
        "def helper():\n    return 42\n\n\ndef 中文函数():\n    return '中文'\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_app.py").write_text(
        "def test_login():\n    assert True\n", encoding="utf-8"
    )
    (root / "README.md").write_text("# 项目\n", encoding="utf-8")
    (root / "long.py").write_text("\n".join(f"line_{i}" for i in range(1, 301)), encoding="utf-8")

    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return LocalWorkspace.open_existing(root)


@pytest.fixture
def ctx(ws: LocalWorkspace) -> ToolContext:
    return ToolContext(task_id="t1", phase="explore", workspace=ws)


# ------------------------------------------------------------------ list_files
class TestListFiles:
    @pytest.mark.asyncio
    async def test_list_all(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert "src/app.py" in result.data.files
        assert result.data.count > 0

    @pytest.mark.asyncio
    async def test_skips_git_dir(self, ctx: ToolContext) -> None:
        """默认跳过噪声目录，避免淹没模型。"""
        result = await ListFilesTool().execute({}, ctx)
        assert result.data is not None
        assert not any(f.startswith(".git/") for f in result.data.files)

    @pytest.mark.asyncio
    async def test_pattern_filter(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({"pattern": "*.py"}, ctx)
        assert result.data is not None
        assert all(f.endswith(".py") for f in result.data.files)

    @pytest.mark.asyncio
    async def test_directory_filter(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({"directory": "src"}, ctx)
        assert result.data is not None
        assert all(f.startswith("src/") for f in result.data.files)

    @pytest.mark.asyncio
    async def test_truncation_flagged(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({"max_results": 2}, ctx)
        assert result.data is not None
        assert result.data.truncated is True
        assert len(result.data.files) <= 2

    @pytest.mark.asyncio
    async def test_escape_rejected(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({"directory": "../.."}, ctx)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "parent_traversal_rejected"

    @pytest.mark.asyncio
    async def test_max_results_over_limit_rejected(self, ctx: ToolContext) -> None:
        result = await ListFilesTool().execute({"max_results": 9999}, ctx)
        assert result.error is not None
        assert result.error.code == "invalid_arguments"


# ------------------------------------------------------------------ read_file
class TestReadFile:
    @pytest.mark.asyncio
    async def test_read_with_line_numbers(self, ctx: ToolContext) -> None:
        """带行号是 ACI 关键：模型能准确引用位置。"""
        result = await ReadFileTool().execute({"path": "src/app.py"}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert "     1\t" in result.data.content
        assert "def login" in result.data.content

    @pytest.mark.asyncio
    async def test_line_range(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute(
            {"path": "src/app.py", "start_line": 1, "end_line": 2}, ctx
        )
        assert result.data is not None
        assert result.data.start_line == 1
        assert result.data.end_line == 2
        assert "return None" not in result.data.content

    @pytest.mark.asyncio
    async def test_truncation_informs_model(self, ctx: ToolContext) -> None:
        """截断必须告知模型如何继续。"""
        result = await ReadFileTool().execute({"path": "long.py"}, ctx)
        assert result.data is not None
        assert result.data.truncated is True
        assert "已截断" in result.data.content
        assert "start_line=" in result.data.content

    @pytest.mark.asyncio
    async def test_total_lines_reported(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": "long.py"}, ctx)
        assert result.data is not None
        assert result.data.total_lines == 300

    @pytest.mark.asyncio
    async def test_nonexistent(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": "nope.py"}, ctx)
        assert result.error is not None
        assert result.error.code == "file_not_found"
        assert "list_files" in (result.error.hint or "") or "search_code" in (
            result.error.hint or ""
        )

    @pytest.mark.asyncio
    async def test_escape_rejected(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": "../../etc/passwd"}, ctx)
        assert result.error is not None
        assert result.error.code == "parent_traversal_rejected"

    @pytest.mark.asyncio
    async def test_git_dir_rejected(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": ".git/config"}, ctx)
        assert result.error is not None
        assert result.error.code == "git_dir_forbidden"

    @pytest.mark.asyncio
    async def test_chinese_content(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": "src/utils.py"}, ctx)
        assert result.data is not None
        assert "中文函数" in result.data.content

    @pytest.mark.asyncio
    async def test_empty_path_rejected(self, ctx: ToolContext) -> None:
        result = await ReadFileTool().execute({"path": ""}, ctx)
        assert result.error is not None
        assert result.error.code == "invalid_arguments"


# ------------------------------------------------------------------ search_code
class TestSearchCode:
    @pytest.mark.asyncio
    async def test_find_function(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "def login"}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.count > 0
        assert any("app.py" in m.file for m in result.data.matches)

    @pytest.mark.asyncio
    async def test_returns_line_numbers(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "def login"}, ctx)
        assert result.data is not None
        assert all(m.line >= 1 for m in result.data.matches)

    @pytest.mark.asyncio
    async def test_no_match_returns_empty_not_error(self, ctx: ToolContext) -> None:
        """空结果显式返回结构，不报错（模型需要知道「确实没有」）。"""
        result = await SearchCodeTool().execute({"query": "ZZZ_NONEXISTENT"}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.count == 0
        assert result.data.matches == []

    @pytest.mark.asyncio
    async def test_result_limit_enforced(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "def", "max_results": 2}, ctx)
        assert result.data is not None
        assert len(result.data.matches) <= 2

    @pytest.mark.asyncio
    async def test_truncation_reported(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "def", "max_results": 1}, ctx)
        assert result.data is not None
        assert result.data.truncated is True
        assert result.data.total_found >= len(result.data.matches)

    @pytest.mark.asyncio
    async def test_file_pattern_filter(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "def", "file_pattern": "*.py"}, ctx)
        assert result.data is not None
        assert all(m.file.endswith(".py") for m in result.data.matches)

    @pytest.mark.asyncio
    async def test_case_sensitivity(self, ctx: ToolContext) -> None:
        insensitive = await SearchCodeTool().execute({"query": "DEF LOGIN"}, ctx)
        sensitive = await SearchCodeTool().execute(
            {"query": "DEF LOGIN", "case_sensitive": True}, ctx
        )
        assert insensitive.data is not None and insensitive.data.count > 0
        assert sensitive.data is not None and sensitive.data.count == 0

    @pytest.mark.asyncio
    async def test_invalid_regex_rejected(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "[unclosed"}, ctx)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_regex"

    @pytest.mark.asyncio
    async def test_chinese_search(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "中文函数"}, ctx)
        assert result.data is not None
        assert result.data.count > 0

    @pytest.mark.asyncio
    async def test_backend_reported(self, ctx: ToolContext) -> None:
        """必须报告使用的后端（ripgrep 或 python 降级）。"""
        result = await SearchCodeTool().execute({"query": "def"}, ctx)
        assert result.data is not None
        assert result.data.backend in ("ripgrep", "python")

    @pytest.mark.asyncio
    async def test_context_lines(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": "return None", "context_lines": 2}, ctx)
        assert result.data is not None
        # 至少有一个匹配带上下文
        assert any(m.context_before or m.context_after for m in result.data.matches)

    @pytest.mark.asyncio
    async def test_empty_query_rejected(self, ctx: ToolContext) -> None:
        result = await SearchCodeTool().execute({"query": ""}, ctx)
        assert result.error is not None
        assert result.error.code == "invalid_arguments"


# ------------------------------------------------------------------ inspect_symbol
class TestInspectSymbol:
    @pytest.mark.asyncio
    async def test_find_function(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "login"}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.count > 0
        defn = result.data.definitions[0]
        assert defn.name == "login"
        assert defn.kind == "function"
        assert "def login" in defn.signature

    @pytest.mark.asyncio
    async def test_signature_includes_params(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "login"}, ctx)
        assert result.data is not None
        assert "user" in result.data.definitions[0].signature
        assert "password" in result.data.definitions[0].signature

    @pytest.mark.asyncio
    async def test_docstring_extracted(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "login"}, ctx)
        assert result.data is not None
        assert "用户登录" in result.data.definitions[0].docstring

    @pytest.mark.asyncio
    async def test_find_class(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "UserService"}, ctx)
        assert result.data is not None
        assert result.data.definitions[0].kind == "class"

    @pytest.mark.asyncio
    async def test_find_method(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "authenticate"}, ctx)
        assert result.data is not None
        assert result.data.definitions[0].kind == "method"

    @pytest.mark.asyncio
    async def test_line_range(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "login"}, ctx)
        assert result.data is not None
        defn = result.data.definitions[0]
        assert defn.end_line >= defn.line

    @pytest.mark.asyncio
    async def test_not_found_returns_empty(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "nonexistent_fn"}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.count == 0

    @pytest.mark.asyncio
    async def test_path_scoped(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "login", "path": "src/app.py"}, ctx)
        assert result.data is not None
        assert all(d.file == "src/app.py" for d in result.data.definitions)

    @pytest.mark.asyncio
    async def test_chinese_symbol(self, ctx: ToolContext) -> None:
        result = await InspectSymbolTool().execute({"symbol": "中文函数"}, ctx)
        assert result.data is not None
        assert result.data.count > 0

    @pytest.mark.asyncio
    async def test_syntax_error_file_degrades(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        """语法错误的文件降级为正则匹配，不中断流程。"""
        (ws.root / "broken.py").write_text("def target_fn(:\n    pass\n", encoding="utf-8")
        result = await InspectSymbolTool().execute({"symbol": "target_fn"}, ctx)
        # 不崩溃；正则降级可能找到也可能找不到
        assert result.ok is True


# ------------------------------------------------------------------ git_status
class TestGitStatus:
    @pytest.mark.asyncio
    async def test_clean_status(self, ctx: ToolContext) -> None:
        result = await GitStatusTool().execute({}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.is_dirty is False
        assert "干净" in result.data.summary

    @pytest.mark.asyncio
    async def test_modified_detected(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "changed\n")
        result = await GitStatusTool().execute({}, ctx)
        assert result.data is not None
        assert result.data.is_dirty is True
        assert "src/app.py" in result.data.modified

    @pytest.mark.asyncio
    async def test_untracked_detected(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        ws.write_file("new_file.py", "x = 1\n")
        result = await GitStatusTool().execute({}, ctx)
        assert result.data is not None
        assert "new_file.py" in result.data.untracked

    @pytest.mark.asyncio
    async def test_commit_sha(self, ctx: ToolContext) -> None:
        result = await GitStatusTool().execute({}, ctx)
        assert result.data is not None
        assert len(result.data.commit) == 40


# ------------------------------------------------------------------ git_diff
class TestGitDiff:
    @pytest.mark.asyncio
    async def test_no_changes(self, ctx: ToolContext) -> None:
        result = await GitDiffTool().execute({}, ctx)
        assert result.ok is True
        assert result.data is not None
        assert result.data.has_changes is False

    @pytest.mark.asyncio
    async def test_diff_after_change(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "def login(): return None\n")
        result = await GitDiffTool().execute({}, ctx)
        assert result.data is not None
        assert result.data.has_changes is True
        assert "diff --git" in result.data.diff

    @pytest.mark.asyncio
    async def test_path_filter(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        ws.write_file("src/app.py", "x\n")
        ws.write_file("src/utils.py", "y\n")
        result = await GitDiffTool().execute({"path": "src/app.py"}, ctx)
        assert result.data is not None
        assert "src/app.py" in result.data.diff
        assert "src/utils.py" not in result.data.diff

    @pytest.mark.asyncio
    async def test_against_base_default(self, ctx: ToolContext, ws: LocalWorkspace) -> None:
        """默认对比任务起始 commit。"""
        ws.write_file("src/app.py", "x\n")
        result = await GitDiffTool().execute({}, ctx)
        assert result.data is not None
        assert result.data.has_changes is True

    @pytest.mark.asyncio
    async def test_escape_path_rejected(self, ctx: ToolContext) -> None:
        result = await GitDiffTool().execute({"path": "../../etc/passwd"}, ctx)
        # git diff 对非法路径返回空或报错，不应泄露外部内容
        assert result.ok is True or result.error is not None
        if result.ok:
            assert result.data is not None
            assert "root:" not in result.data.diff
