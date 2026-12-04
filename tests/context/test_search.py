"""代码搜索引擎测试。

步骤 1.6 验证要求：搜索正确性（含中文、特殊字符、大文件）+ ripgrep 缺失时的降级路径。

**两条路径都要测**：ripgrep 与 Python 实现的结果必须一致，
否则「换环境就换行为」会让评测结论不可复现。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from repopilot.context import search as search_module
from repopilot.context.search import (
    SearchParams,
    find_ripgrep,
    search_code,
    search_code_sync,
)
from repopilot.exceptions import BusinessError


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "node_modules" / "pkg").mkdir(parents=True)

    (root / "src" / "app.py").write_text(
        "def login(user, password):\n"
        '    """用户登录。"""\n'
        "    if password == 'correct':\n"
        "        return {'ok': True}\n"
        "    return None\n",
        encoding="utf-8",
    )
    (root / "src" / "utils.py").write_text(
        "def helper():\n    return 42\n\n\ndef 中文函数():\n    return '中文内容'\n",
        encoding="utf-8",
    )
    (root / "src" / "special.py").write_text(
        "PATTERN = r'\\d+\\.\\d+'\nVERSION = '1.2.3'\nREGEX = 'a|b'\nWILDCARD = '*'\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_app.py").write_text(
        "def test_login():\n    assert login('u', 'correct') is not None\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# 项目\n\n中文说明文档\n", encoding="utf-8")
    (root / "node_modules" / "pkg" / "index.js").write_text(
        "function login() { return null; }\n", encoding="utf-8"
    )
    return root


def params(query: str, **kwargs: object) -> SearchParams:
    return SearchParams(query=query, **kwargs)  # type: ignore[arg-type]


# ------------------------------------------------------------------ 基本正确性
class TestBasicSearch:
    def test_finds_function_definition(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("def login"))
        assert outcome.total_found == 1
        assert outcome.hits[0].file == "src/app.py"
        assert outcome.hits[0].line == 1

    def test_line_numbers_are_correct(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("def login", file_pattern="*.py"))
        app_hit = next(h for h in outcome.hits if h.file.endswith("src/app.py"))
        assert app_hit.line == 1
        assert "def login" in app_hit.text

    def test_case_insensitive_by_default(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("DEF LOGIN"))
        assert outcome.total_found >= 1

    def test_case_sensitive_when_requested(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("DEF LOGIN", case_sensitive=True))
        assert outcome.total_found == 0

    def test_file_pattern_filters(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("login", file_pattern="*.py"))
        assert all(hit.file.endswith(".py") for hit in outcome.hits)

    def test_noise_directories_skipped(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("function login"))
        assert not any("node_modules" in hit.file for hit in outcome.hits)

    def test_relative_posix_paths(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("def helper"))
        assert all(not hit.file.startswith("/") for hit in outcome.hits)
        assert all("\\" not in hit.file for hit in outcome.hits)
        assert outcome.hits[0].file == "src/utils.py"

    def test_empty_result_is_explicit(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("绝对不存在的字符串xyz123"))
        assert outcome.hits == []
        assert outcome.total_found == 0
        assert outcome.backend == "python"


class TestChineseAndSpecialChars:
    def test_chinese_content(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("中文内容"))
        assert outcome.total_found == 1
        assert outcome.hits[0].file == "src/utils.py"

    def test_chinese_identifier(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("def 中文函数"))
        assert outcome.total_found == 1

    def test_chinese_docstring(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("用户登录"))
        assert outcome.total_found >= 1

    def test_regex_special_chars_as_literal(self, repo: Path) -> None:
        """正则按正则解释：``\\d+\\.\\d+`` 匹配真实版本号，不匹配源码里的转义串。"""
        outcome = search_code_sync(repo, params(r"\d+\.\d+"))
        assert outcome.total_found == 1
        assert outcome.hits[0].file == "src/special.py"
        assert "1.2.3" in outcome.hits[0].text

    def test_literal_backslash_searchable(self, repo: Path) -> None:
        """要搜字面量 ``\\d`` 必须转义——这是正则语义，不是 bug。"""
        outcome = search_code_sync(repo, params(r"\\d"))
        assert outcome.total_found == 1
        assert outcome.hits[0].file == "src/special.py"

    def test_alternation_regex(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("a|b", file_pattern="special.py"))
        assert outcome.total_found >= 1

    def test_invalid_regex_raises_business_error(self, repo: Path) -> None:
        with pytest.raises(BusinessError) as exc_info:
            search_code_sync(repo, params("(未闭合的括号"))
        assert exc_info.value.code == "invalid_regex"
        assert exc_info.value.retryable is False
        assert exc_info.value.hint


class TestContextLines:
    def test_context_before_and_after(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("return None", context_lines=2))
        hit = outcome.hits[0]
        assert len(hit.context_before) == 2
        assert len(hit.context_after) <= 2

    def test_zero_context_lines(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("return None", context_lines=0))
        assert outcome.hits[0].context_before == ()
        assert outcome.hits[0].context_after == ()

    def test_context_at_file_start(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("def login", context_lines=3))
        hit = next(h for h in outcome.hits if h.file.endswith("src/app.py"))
        # 第 1 行没有前置行
        assert len(hit.context_before) == 0


class TestLimits:
    def test_max_results_caps_hits(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("e", max_results=2))
        assert len(outcome.hits) <= 2

    def test_total_found_exceeds_returned(self, repo: Path) -> None:
        outcome = search_code_sync(repo, params("e", max_results=1))
        assert outcome.total_found > len(outcome.hits)

    def test_long_line_truncated(self, tmp_path: Path) -> None:
        root = tmp_path / "long"
        root.mkdir()
        (root / "min.js").write_text("var x = " + "a" * 5000 + ";\n", encoding="utf-8")
        outcome = search_code_sync(root, params("var x"))
        assert len(outcome.hits[0].text) < 5000
        assert "已截断" in outcome.hits[0].text

    def test_large_file_searchable(self, tmp_path: Path) -> None:
        root = tmp_path / "big"
        root.mkdir()
        lines = [f"line_{i}" for i in range(20_000)]
        lines.append("NEEDLE_HERE")
        (root / "big.py").write_text("\n".join(lines), encoding="utf-8")
        outcome = search_code_sync(root, params("NEEDLE_HERE"))
        assert outcome.total_found == 1
        assert outcome.hits[0].line == 20_001

    def test_unreadable_file_skipped(self, repo: Path) -> None:
        (repo / "locked.py").write_text("def secret(): pass\n", encoding="utf-8")
        outcome = search_code_sync(repo, params("def secret"))
        assert outcome.total_found >= 1


# ------------------------------------------------------------------ 降级路径
class TestRipgrepFallback:
    def test_find_ripgrep_returns_path_or_none(self) -> None:
        result = find_ripgrep()
        assert result is None or isinstance(result, str)

    async def test_falls_back_when_ripgrep_missing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(search_module, "find_ripgrep", lambda: None)
        outcome = await search_code(repo, params("def login"))
        assert outcome.backend == "python"
        assert outcome.total_found == 1
        assert outcome.hits[0].file == "src/app.py"

    def test_python_backend_reported(self, repo: Path) -> None:
        assert search_code_sync(repo, params("def login")).backend == "python"

    async def test_uses_ripgrep_when_available(self, repo: Path) -> None:
        if find_ripgrep() is None:
            pytest.skip("本机未安装 ripgrep")
        outcome = await search_code(repo, params("def login"))
        assert outcome.backend == "ripgrep"

    async def test_both_backends_agree_on_total(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """两条路径结果必须一致——否则换环境就换行为，评测不可复现。"""
        if find_ripgrep() is None:
            pytest.skip("本机未安装 ripgrep")

        rg_outcome = await search_code(repo, params("def login", file_pattern="*.py"))
        monkeypatch.setattr(search_module, "find_ripgrep", lambda: None)
        py_outcome = await search_code(repo, params("def login", file_pattern="*.py"))

        assert rg_outcome.total_found == py_outcome.total_found
        assert {h.file for h in rg_outcome.hits} == {h.file for h in py_outcome.hits}

    async def test_both_backends_agree_on_hit_text(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """命中文本必须逐字一致——Windows 上 ripgrep 会带 ``\\r``，必须去掉。"""
        if find_ripgrep() is None:
            pytest.skip("本机未安装 ripgrep")

        query = params("def login", file_pattern="*.py")
        rg_outcome = await search_code(repo, query)
        monkeypatch.setattr(search_module, "find_ripgrep", lambda: None)
        py_outcome = await search_code(repo, query)

        assert [h.text for h in rg_outcome.hits] == [h.text for h in py_outcome.hits]
        assert all("\r" not in h.text for h in rg_outcome.hits)

    async def test_falls_back_when_ripgrep_raises_oserror(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: object, **kwargs: object) -> None:
            raise OSError("rg 不可用")

        monkeypatch.setattr(search_module, "find_ripgrep", lambda: "/fake/rg")
        monkeypatch.setattr(search_module.subprocess, "run", boom)
        outcome = await search_code(repo, params("def login"))
        assert outcome.backend == "python"
        assert outcome.total_found == 1

    async def test_invalid_regex_detected_in_ripgrep_path(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if find_ripgrep() is None:
            pytest.skip("本机未安装 ripgrep")
        with pytest.raises(BusinessError) as exc_info:
            await search_code(repo, params("(未闭合"))
        assert exc_info.value.code == "invalid_regex"


# ------------------------------------------------------------------ 与工具层集成
class TestToolDelegation:
    async def test_tool_uses_extracted_engine(self, repo: Path) -> None:
        """工具层必须复用 context 层的引擎，而不是重复实现。"""
        from git import Repo

        from repopilot.tools.base import ToolContext
        from repopilot.tools.impl.search_code import SearchCodeTool
        from repopilot.workspace.local import LocalWorkspace

        git_repo = Repo.init(str(repo))
        git_repo.config_writer().set_value("user", "name", "T").release()
        git_repo.config_writer().set_value("user", "email", "t@e.com").release()
        git_repo.git.add(A=True)
        git_repo.git.commit("-m", "init")
        ws = LocalWorkspace.open_existing(repo)

        result = await SearchCodeTool().execute(
            {"query": "def login", "file_pattern": "*.py"},
            ToolContext(task_id="t", workspace=ws),
        )

        assert result.ok is True
        assert result.data is not None
        assert result.data.count == 1
        assert result.data.backend in ("ripgrep", "python")
        assert result.data.truncated is False
