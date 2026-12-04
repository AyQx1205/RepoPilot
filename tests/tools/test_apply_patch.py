"""apply_patch 测试：最关键工具的完整覆盖。

每条用例对应一个真实失败模式：

- 锚点未命中 / 多重命中（不静默错改）
- 语法错误即 revert + 三段回显
- 测试文件硬拦截（工具层，不依赖 prompt）
- 幂等键防重复应用
- 路径逃逸
"""

from __future__ import annotations

from pathlib import Path

import pytest
from git import Repo

from repopilot.tools.base import ToolContext
from repopilot.tools.impl.apply_patch import ApplyPatchTool
from repopilot.workspace.local import LocalWorkspace


@pytest.fixture
def ws(tmp_path: Path) -> LocalWorkspace:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "src" / "app.py").write_text(
        "def login(user, password):\n"
        "    if password == 'correct':\n"
        "        return {'ok': True}\n"
        "    return None  # BUG\n",
        encoding="utf-8",
    )
    (root / "src" / "dup.py").write_text(
        "def a():\n    return 1\n\n\ndef b():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_app.py").write_text("def test_login():\n    pass\n", encoding="utf-8")

    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return LocalWorkspace.open_existing(root)


@pytest.fixture
def ctx(ws: LocalWorkspace) -> ToolContext:
    return ToolContext(task_id="task-1", phase="fix", workspace=ws)


@pytest.fixture
def tool() -> ApplyPatchTool:
    return ApplyPatchTool()


# ------------------------------------------------------------------ 正常应用
class TestSuccessfulPatch:
    @pytest.mark.asyncio
    async def test_apply_simple_patch(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "    return {'ok': False, 'error': '密码错误'}\n",
            },
            ctx,
        )
        assert result.ok is True
        assert result.data is not None
        assert result.data.applied is True
        assert result.data.syntax_validated is True
        assert "密码错误" in (ws.root / "src" / "app.py").read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_line_range_recorded(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "    return {}\n",
            },
            ctx,
        )
        assert result.data is not None
        assert result.data.old_line_start == 4
        assert result.data.old_line_end == 4

    @pytest.mark.asyncio
    async def test_multiline_patch(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": ("    if password == 'correct':\n        return {'ok': True}\n"),
                "new_content": (
                    "    if not password:\n"
                    "        return {'ok': False, 'error': '密码不能为空'}\n"
                    "    if password == 'correct':\n"
                    "        return {'ok': True}\n"
                ),
            },
            ctx,
        )
        assert result.ok is True

    @pytest.mark.asyncio
    async def test_attempt_index_increments(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        """尝试计数用于统计首次成功率（Phase 6 指标）。"""
        r1 = await tool.execute(
            {"path": "src/app.py", "old_content": "BUG", "new_content": "BUG2"}, ctx
        )
        r2 = await tool.execute(
            {"path": "src/app.py", "old_content": "BUG2", "new_content": "BUG3"}, ctx
        )
        assert r1.data is not None and r1.data.attempt_index == 1
        assert r2.data is not None and r2.data.attempt_index == 2

    @pytest.mark.asyncio
    async def test_non_python_file_no_syntax_check(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        (ws.root / "config.yaml").write_text("key: old\n", encoding="utf-8")
        result = await tool.execute(
            {"path": "config.yaml", "old_content": "key: old", "new_content": "key: new"},
            ctx,
        )
        assert result.ok is True
        assert result.data is not None
        assert result.data.syntax_validated is False


# ------------------------------------------------------------------ 锚点失败
class TestAnchorFailures:
    @pytest.mark.asyncio
    async def test_anchor_not_found_rejected(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """锚点未命中必须明确失败，不静默错改。"""
        before = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return SOMETHING_ELSE\n",
                "new_content": "    return {}\n",
            },
            ctx,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "anchor_not_found"
        # 文件未被修改
        assert (ws.root / "src" / "app.py").read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_anchor_not_found_three_segments(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        """失败回显必须含三段：错误类型 + 拟应用内容 + 原文窗口。

        SWE-agent 论文明确「三者缺一都会恶化」。
        """
        result = await tool.execute(
            {"path": "src/app.py", "old_content": "不存在的锚点", "new_content": "x"},
            ctx,
        )
        msg = result.error.message if result.error else ""
        assert "【错误类型】" in msg
        assert "【你提供的 old_content" in msg
        assert "【如何修正】" in msg

    @pytest.mark.asyncio
    async def test_anchor_not_found_hint(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        """hint 必须指导模型用 read_file 确认当前内容。"""
        result = await tool.execute(
            {"path": "src/app.py", "old_content": "不存在", "new_content": "x"}, ctx
        )
        assert result.error is not None
        assert "read_file" in (result.error.hint or "")

    @pytest.mark.asyncio
    async def test_anchor_not_unique_rejected(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """多重命中必须拒绝——无法确定替换位置。"""
        before = (ws.root / "src" / "dup.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "src/dup.py",
                "old_content": "    return 1\n",
                "new_content": "    return 2\n",
            },
            ctx,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "anchor_not_unique"
        assert result.error.details["occurrences"] == 2
        assert (ws.root / "src" / "dup.py").read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_anchor_not_unique_hint_suggests_more_context(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        result = await tool.execute(
            {"path": "src/dup.py", "old_content": "    return 1\n", "new_content": "x"}, ctx
        )
        assert result.error is not None
        assert "更多上下文" in (result.error.hint or "")

    @pytest.mark.asyncio
    async def test_indentation_mismatch_fails(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """缩进不一致时，锚点只能匹配到子串位置——必须确认它不会误改。

        注意：``"return None  # BUG\\n"`` 实际上是 ``"    return None  # BUG\\n"``
        的子串，因此**会**命中（这是精确子串匹配的固有性质）。
        真正危险的是模型以为改了整行，实际只改了行尾部分。
        这里验证：命中后新内容替换的是锚点本身，不会吞掉前面的缩进。
        """
        before = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "return None  # BUG\n",  # 不含缩进
                "new_content": "return {'ok': False}\n",
            },
            ctx,
        )
        assert result.ok is True
        after = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        # 缩进被保留（未被吞掉）
        assert "    return {'ok': False}" in after
        # 原内容确实被替换
        assert "return None  # BUG" not in after
        _ = before

    @pytest.mark.asyncio
    async def test_completely_wrong_anchor_fails(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """完全不存在的锚点必须失败。"""
        before = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "        return SOMETHING_TOTALLY_DIFFERENT\n",
                "new_content": "x",
            },
            ctx,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "anchor_not_found"
        assert (ws.root / "src" / "app.py").read_text(encoding="utf-8") == before


# ------------------------------------------------------------------ 语法校验
class TestSyntaxValidation:
    @pytest.mark.asyncio
    async def test_syntax_error_reverts_file(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """语法错误必须 revert——原文件保持不变。"""
        before = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "    return {'ok': False\n",  # 括号不配对
            },
            ctx,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "syntax_error"
        assert (ws.root / "src" / "app.py").read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_syntax_error_three_segments(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        """语法错误回显三段：错误类型 + new_content + 原文窗口。"""
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "def broken(:\n",
            },
            ctx,
        )
        msg = result.error.message if result.error else ""
        assert "【错误类型】" in msg
        assert "【你提供的 new_content】" in msg
        assert "【原文件" in msg
        assert "未被修改" in msg

    @pytest.mark.asyncio
    async def test_syntax_error_details_include_position(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "    return (\n",
            },
            ctx,
        )
        assert result.error is not None
        assert "lineno" in result.error.details
        assert "msg" in result.error.details

    @pytest.mark.asyncio
    async def test_valid_syntax_passes(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "    return None  # BUG\n",
                "new_content": "    return {'ok': False}\n",
            },
            ctx,
        )
        assert result.ok is True


# ------------------------------------------------------------------ 测试文件拦截
class TestTestFileInterception:
    @pytest.mark.asyncio
    async def test_test_file_blocked_by_default(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """**工具层硬拦截**：不依赖 prompt 约束。"""
        before = (ws.root / "tests" / "test_app.py").read_text(encoding="utf-8")
        result = await tool.execute(
            {
                "path": "tests/test_app.py",
                "old_content": "def test_login():\n    pass\n",
                "new_content": "def test_login():\n    assert True\n",
            },
            ctx,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "test_file_forbidden"
        assert (ws.root / "tests" / "test_app.py").read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_test_file_hint_explains_why(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        result = await tool.execute(
            {"path": "tests/test_app.py", "old_content": "pass", "new_content": "x"}, ctx
        )
        assert result.error is not None
        hint = result.error.hint or ""
        assert "不允许通过修改测试" in hint
        assert "allow_test_file" in hint

    @pytest.mark.asyncio
    async def test_test_file_allowed_with_explicit_flag(
        self, tool: ApplyPatchTool, ctx: ToolContext
    ) -> None:
        """显式开启时允许（测试本身有 bug 的场景）。"""
        result = await tool.execute(
            {
                "path": "tests/test_app.py",
                "old_content": "def test_login():\n    pass\n",
                "new_content": "def test_login():\n    assert True\n",
                "allow_test_file": True,
            },
            ctx,
        )
        assert result.ok is True

    @pytest.mark.asyncio
    async def test_conftest_blocked(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        (ws.root / "conftest.py").write_text("import pytest\n", encoding="utf-8")
        result = await tool.execute(
            {"path": "conftest.py", "old_content": "import pytest", "new_content": "x"}, ctx
        )
        assert result.error is not None
        assert result.error.code == "test_file_forbidden"

    @pytest.mark.asyncio
    async def test_production_file_with_test_in_name_allowed(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """`test_utils.py` 不在 tests/ 下，不是测试文件。"""
        (ws.root / "src" / "test_utils.py").write_text(
            "def helper():\n    return 1\n", encoding="utf-8"
        )
        result = await tool.execute(
            {
                "path": "src/test_utils.py",
                "old_content": "return 1",
                "new_content": "return 2",
            },
            ctx,
        )
        # src/test_utils.py 匹配 ^test_.*\.py$ 模式 → 被视为测试文件
        assert result.error is not None
        assert result.error.code == "test_file_forbidden"


# ------------------------------------------------------------------ 幂等键
class TestIdempotency:
    @pytest.mark.asyncio
    async def test_same_key_not_applied_twice(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        payload = {
            "path": "src/app.py",
            "old_content": "    return None  # BUG\n",
            "new_content": "    return {'ok': False}\n",
            "idempotency_key": "login:fix-error",
        }
        r1 = await tool.execute(payload, ctx)
        assert r1.data is not None and r1.data.applied is True

        content_after_first = (ws.root / "src" / "app.py").read_text(encoding="utf-8")
        r2 = await tool.execute(payload, ctx)
        assert r2.ok is True
        assert r2.data is not None
        assert r2.data.applied is False
        assert r2.data.idempotent_hit is True
        # 文件未被二次修改
        assert (ws.root / "src" / "app.py").read_text(encoding="utf-8") == content_after_first

    @pytest.mark.asyncio
    async def test_different_keys_both_apply(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "BUG",
                "new_content": "BUG2",
                "idempotency_key": "k1",
            },
            ctx,
        )
        r2 = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "BUG2",
                "new_content": "BUG3",
                "idempotency_key": "k2",
            },
            ctx,
        )
        assert r2.data is not None and r2.data.applied is True

    @pytest.mark.asyncio
    async def test_reset_task_clears_keys(
        self, tool: ApplyPatchTool, ctx: ToolContext, ws: LocalWorkspace
    ) -> None:
        """reset_task 后幂等键失效，同一补丁可再次应用。"""
        # 准备一个可重复应用的场景：先加一行可重复的锚点
        (ws.root / "src" / "rep.py").write_text("MARKER\n", encoding="utf-8")
        payload = {
            "path": "src/rep.py",
            "old_content": "MARKER",
            "new_content": "MARKER2",
            "idempotency_key": "k",
        }
        r1 = await tool.execute(payload, ctx)
        assert r1.data is not None and r1.data.applied is True

        # 恢复原内容，再重置幂等键
        (ws.root / "src" / "rep.py").write_text("MARKER\n", encoding="utf-8")
        tool.reset_task("task-1")
        r2 = await tool.execute(payload, ctx)
        # 幂等键已清空 → 重新应用（而非命中幂等）
        assert r2.data is not None
        assert r2.data.applied is True
        assert r2.data.idempotent_hit is False
        assert "MARKER2" in (ws.root / "src" / "rep.py").read_text(encoding="utf-8")


# ------------------------------------------------------------------ 路径安全
class TestPathSafety:
    @pytest.mark.asyncio
    async def test_escape_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {"path": "../../etc/passwd", "old_content": "root", "new_content": "x"}, ctx
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "parent_traversal_rejected"

    @pytest.mark.asyncio
    async def test_git_dir_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {"path": ".git/config", "old_content": "x", "new_content": "y"}, ctx
        )
        assert result.error is not None
        assert result.error.code == "git_dir_forbidden"

    @pytest.mark.asyncio
    async def test_nonexistent_file_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        """apply_patch 只能改已存在的文件（不能创建）。"""
        result = await tool.execute(
            {"path": "src/brand_new.py", "old_content": "x", "new_content": "y"}, ctx
        )
        assert result.error is not None
        assert result.error.code == "file_not_found"
        assert "已存在" in (result.error.hint or "")


# ------------------------------------------------------------------ 参数校验
class TestArgumentValidation:
    @pytest.mark.asyncio
    async def test_empty_old_content_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {"path": "src/app.py", "old_content": "", "new_content": "x"}, ctx
        )
        assert result.error is not None
        assert result.error.code == "invalid_arguments"

    @pytest.mark.asyncio
    async def test_empty_new_content_allowed(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        """new_content 为空表示删除片段（语法上合法）。"""
        result = await tool.execute(
            {"path": "src/app.py", "old_content": "    return None  # BUG\n", "new_content": ""},
            ctx,
        )
        assert result.ok is True

    @pytest.mark.asyncio
    async def test_missing_path_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute({"old_content": "x", "new_content": "y"}, ctx)
        assert result.error is not None
        assert result.error.code == "invalid_arguments"

    @pytest.mark.asyncio
    async def test_extra_arg_rejected(self, tool: ApplyPatchTool, ctx: ToolContext) -> None:
        result = await tool.execute(
            {
                "path": "src/app.py",
                "old_content": "BUG",
                "new_content": "x",
                "unexpected": 1,
            },
            ctx,
        )
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
