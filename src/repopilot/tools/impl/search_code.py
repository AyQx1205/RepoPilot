"""search_code 工具：搜索代码。

**ACI 设计要点**（SWE-agent 论文实测）：
- 只返回命中文件 + 行号 + 少量上下文，不倾倒整个文件。
  论文明确：给模型更多每个命中的上下文「被证明会让模型困惑」。
- 结果数有上限，超限时**要求更具体的 query**，而不是返回部分结果。
  （迭代式 grep 搜索得分 12.0%，比完全无搜索 15.7% 更差——搜索质量很关键）
- 空结果显式返回说明，而不是空字符串。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.exceptions import BusinessError, InfraError
from repopilot.logging import get_logger
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["SearchCodeTool", "find_ripgrep"]

logger = get_logger(__name__)

# 默认跳过的目录（噪声）
_SKIP_DIRS = (
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)


def find_ripgrep() -> str | None:
    """定位 ripgrep 可执行文件。

    Windows 上 winget 安装的 rg 可能在 WinGet/Links 目录而不在 PATH 中。
    返回 None 时 ``SearchCodeTool`` 会降级为 Python 实现。
    """
    found = shutil.which("rg")
    if found:
        return found
    # Windows winget 常见安装位置
    candidates = [
        Path.home() / "AppData/Local/Microsoft/WinGet/Links/rg.exe",
    ]
    packages = Path.home() / "AppData/Local/Microsoft/WinGet/Packages"
    if packages.exists():
        candidates.extend(packages.glob("*ripgrep*/**/rg.exe"))
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


class SearchCodeInput(ToolInputBase):
    """search_code 输入。"""

    query: str = Field(
        min_length=1,
        max_length=200,
        description="搜索内容。正则表达式（支持 ripgrep 语法）。搜索字面量时用简单字符串即可。",
    )
    file_pattern: str | None = Field(
        default=None,
        max_length=100,
        description="限定文件类型，如 '*.py'、'*.{ts,tsx}'。省略则搜索所有文本文件。",
    )
    case_sensitive: bool = Field(default=False, description="是否区分大小写")
    max_results: int = Field(default=30, ge=1, le=100, description="最多返回的命中数。上限 100。")
    context_lines: int = Field(
        default=1, ge=0, le=3, description="每个命中前后显示的上下文行数。上限 3。"
    )


class SearchMatch(BaseModel):
    """单个命中。"""

    model_config = {"frozen": True, "extra": "forbid"}

    file: str = Field(description="相对仓库根的路径")
    line: int = Field(ge=1, description="命中行号")
    text: str = Field(description="命中行内容（已截断）")
    context_before: list[str] = Field(default_factory=list)
    context_after: list[str] = Field(default_factory=list)


class SearchCodeOutput(BaseModel):
    """search_code 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    matches: list[SearchMatch]
    count: int = Field(ge=0)
    total_found: int = Field(ge=0, description="实际命中总数（可能超过返回数）")
    truncated: bool = Field(description="是否因 max_results 被截断")
    backend: str = Field(description="使用的搜索引擎：ripgrep 或 python")
    query: str


class SearchCodeTool(Tool[SearchCodeInput, SearchCodeOutput]):
    """搜索代码。

    **何时用**：需要定位某个函数、变量、错误信息或字符串出现在哪里时。
    **何时不用**：已知文件路径要读内容时用 ``read_file``（更快更准）。
    """

    name: ClassVar[str] = "search_code"
    description: ClassVar[str] = (
        "在仓库中搜索代码内容（支持正则）。返回命中的文件、行号与少量上下文，"
        "不会倾倒整个文件。若结果被截断，说明命中太多——请用更具体的 query "
        "或 file_pattern 缩小范围，不要重复同样的搜索。"
        "已知文件路径时用 read_file。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = SearchCodeInput
    output_model: ClassVar[type[BaseModel]] = SearchCodeOutput

    # 单行文本截断上限（避免超长行占满上下文）
    _MAX_LINE_CHARS: ClassVar[int] = 300

    async def _execute(self, validated: SearchCodeInput, ctx: ToolContext) -> SearchCodeOutput:
        root = Path(ctx.workspace.root)
        rg = find_ripgrep()

        if rg is not None:
            matches, total, backend = await self._search_ripgrep(rg, root, validated)
        else:
            matches, total, backend = self._search_python(root, validated)

        truncated = total > len(matches)
        return SearchCodeOutput(
            matches=matches,
            count=len(matches),
            total_found=total,
            truncated=truncated,
            backend=backend,
            query=validated.query,
        )

    # ------------------------------------------------------------ ripgrep
    async def _search_ripgrep(
        self, rg: str, root: Path, params: SearchCodeInput
    ) -> tuple[list[SearchMatch], int, str]:
        """用 ripgrep 搜索（JSON 输出，精确拿到行号与上下文）。

        用 ``asyncio.to_thread`` 包装阻塞的 subprocess.run，避免阻塞事件循环。
        """
        args = [
            rg,
            "--json",
            "--max-count",
            str(params.max_results * 2),  # 多取一些以便统计总数
            "--context",
            str(params.context_lines),
        ]
        if not params.case_sensitive:
            args.append("--ignore-case")
        for skip in _SKIP_DIRS:
            args.extend(["--glob", f"!{skip}/"])
        if params.file_pattern:
            args.extend(["--glob", params.file_pattern])
        args.extend(["--", params.query, str(root)])

        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                args,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise InfraError(
                "代码搜索超时",
                code="search_timeout",
                details={"query": params.query},
                hint="用更具体的 query 或 file_pattern 缩小范围",
            ) from exc
        except OSError as exc:
            # rg 不可用时降级为 Python 实现
            logger.warning("ripgrep_failed_fallback_python", error=str(exc)[:200])
            fallback_matches, fallback_total = self._search_python(root, params)[:2]
            return fallback_matches, fallback_total, "python"

        if proc.returncode not in (0, 1):
            # 1 表示无命中（正常），其他是错误
            stderr = proc.stderr.decode("utf-8", errors="replace")[:500]
            if "regex" in stderr.lower() or "parse" in stderr.lower():
                raise BusinessError(
                    f"正则表达式无效：{params.query}",
                    code="invalid_regex",
                    details={"query": params.query, "stderr": stderr},
                    hint="检查正则语法；搜索字面量时无需转义特殊字符",
                )
            raise InfraError(
                "代码搜索失败",
                code="search_failed",
                details={"stderr": stderr, "returncode": proc.returncode},
            )

        matches: list[SearchMatch] = []
        total = 0
        # 按文件聚合上下文：ripgrep JSON 的 context 事件需要配对
        pending_context: dict[str, dict[int, list[str]]] = {}

        for raw_line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            kind = event.get("type")
            data = event.get("data", {})

            if kind == "match":
                total += 1
                if len(matches) >= params.max_results:
                    continue
                path_text = data.get("path", {}).get("text", "")
                rel = self._to_relative(path_text, root)
                line_no = data.get("line_number", 1)
                lines = data.get("lines", {}).get("text", "")
                # 去掉 ripgrep 可能的行尾换行
                text = lines.rstrip("\n")
                matches.append(
                    SearchMatch(
                        file=rel,
                        line=line_no,
                        text=self._truncate_line(text),
                    )
                )
            elif kind in ("context", "before", "after"):
                path_text = data.get("path", {}).get("text", "")
                line_no = data.get("line_number", 0)
                text = data.get("lines", {}).get("text", "").rstrip("\n")
                pending_context.setdefault(path_text, {}).setdefault(line_no, []).append(
                    self._truncate_line(text)
                )

        # 把上下文挂到匹配上（简化：按文件内相邻行推断）
        self._attach_context(matches, pending_context, root, params.context_lines)
        return matches, total, "ripgrep"

    def _attach_context(
        self,
        matches: list[SearchMatch],
        context_map: dict[str, dict[int, list[str]]],
        root: Path,
        context_lines: int,
    ) -> None:
        """把 ripgrep 的上下文事件挂到匹配上。"""
        if not context_map or context_lines == 0:
            return
        for match in matches:
            abs_key = str(root / match.file)
            file_ctx = context_map.get(abs_key)
            if not file_ctx:
                continue
            before: list[str] = []
            after: list[str] = []
            for offset in range(1, context_lines + 1):
                if match.line - offset in file_ctx:
                    before.insert(0, file_ctx[match.line - offset][0])
                if match.line + offset in file_ctx:
                    after.append(file_ctx[match.line + offset][0])
            object.__setattr__(match, "context_before", before)
            object.__setattr__(match, "context_after", after)

    @staticmethod
    def _to_relative(path_text: str, root: Path) -> str:
        try:
            return Path(path_text).resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return Path(path_text).name

    def _truncate_line(self, text: str) -> str:
        """截断超长行（minified JS / 生成的代码可能有极长行）。"""
        if len(text) <= self._MAX_LINE_CHARS:
            return text
        return text[: self._MAX_LINE_CHARS] + f"... [行过长已截断，共 {len(text)} 字符]"

    # ------------------------------------------------------------ Python 降级
    def _search_python(
        self, root: Path, params: SearchCodeInput
    ) -> tuple[list[SearchMatch], int, str]:
        """纯 Python 搜索（ripgrep 不可用时的降级路径）。

        **必须实现降级**：部署环境可能没装 rg，不能因此让搜索能力失效。
        """
        try:
            flags = 0 if params.case_sensitive else re.IGNORECASE
            pattern = re.compile(params.query, flags)
        except re.error as exc:
            raise BusinessError(
                f"正则表达式无效：{params.query}",
                code="invalid_regex",
                details={"query": params.query, "error": str(exc)},
                hint="检查正则语法；搜索字面量时无需转义特殊字符",
            ) from exc

        file_glob = params.file_pattern or "*"
        matches: list[SearchMatch] = []
        total = 0

        for path in sorted(root.rglob(file_glob)):
            if not path.is_file():
                continue
            parts = path.relative_to(root).parts
            if any(p in _SKIP_DIRS for p in parts):
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = content.splitlines()
            for idx, line in enumerate(lines, start=1):
                if not pattern.search(line):
                    continue
                total += 1
                if len(matches) >= params.max_results:
                    continue
                before = [
                    self._truncate_line(lines[i])
                    for i in range(max(0, idx - 1 - params.context_lines), idx - 1)
                ]
                after = [
                    self._truncate_line(lines[i])
                    for i in range(idx, min(len(lines), idx + params.context_lines))
                ]
                matches.append(
                    SearchMatch(
                        file=path.relative_to(root).as_posix(),
                        line=idx,
                        text=self._truncate_line(line),
                        context_before=before,
                        context_after=after,
                    )
                )

        return matches, total, "python"
