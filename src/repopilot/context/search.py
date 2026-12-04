"""代码搜索引擎：ripgrep 优先，Python 降级。

**为什么放在 context 层而不是工具里**：
搜索能力有两个消费者——``search_code`` 工具（给模型用）与
Context Builder（给仓库摘要用）。工具层在 context 层之上，
把引擎放在下层可以避免重复实现，也不会让下层反向依赖上层。

**ACI 设计要点**（SWE-agent 论文实测）：
- 只返回命中文件 + 行号 + 少量上下文，不倾倒整个文件。
  论文明确：给模型更多每个命中的上下文「被证明会让模型困惑」。
- 结果数有上限，超限时**要求更具体的 query**，而不是返回部分结果。
  （迭代式 grep 搜索得分 12.0%，比完全无搜索 15.7% 更差——搜索质量很关键）
- 空结果显式返回说明，而不是空字符串。

**必须保留降级路径**：部署环境可能没装 ripgrep，不能因此让搜索能力失效。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from repopilot.exceptions import BusinessError, InfraError
from repopilot.logging import get_logger

__all__ = [
    "MAX_LINE_CHARS",
    "SKIP_DIRS",
    "SearchHit",
    "SearchOutcome",
    "SearchParams",
    "find_ripgrep",
    "search_code",
    "search_code_sync",
]

logger = get_logger(__name__)

# 默认跳过的目录（噪声）
SKIP_DIRS: tuple[str, ...] = (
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

# 单行文本截断上限（避免超长行占满上下文，如 minified JS / 生成代码）
MAX_LINE_CHARS = 300

# ripgrep 搜索超时（秒）
_SEARCH_TIMEOUT_S = 60


@dataclass(frozen=True)
class SearchParams:
    """搜索参数。"""

    query: str
    file_pattern: str | None = None
    case_sensitive: bool = False
    max_results: int = 30
    context_lines: int = 1


@dataclass(frozen=True)
class SearchHit:
    """单个命中。"""

    file: str
    line: int
    text: str
    context_before: tuple[str, ...] = ()
    context_after: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchOutcome:
    """搜索结果。"""

    hits: list[SearchHit] = field(default_factory=list)
    total_found: int = 0
    # "ripgrep" 或 "python"
    backend: str = "python"


def find_ripgrep() -> str | None:
    """定位 ripgrep 可执行文件。

    Windows 上 winget 安装的 rg 可能在 WinGet/Links 目录而不在 PATH 中。
    返回 None 时调用方降级为 Python 实现。
    """
    found = shutil.which("rg")
    if found:
        return found
    # Windows winget 常见安装位置
    candidates = [Path.home() / "AppData/Local/Microsoft/WinGet/Links/rg.exe"]
    packages = Path.home() / "AppData/Local/Microsoft/WinGet/Packages"
    if packages.exists():
        candidates.extend(packages.glob("*ripgrep*/**/rg.exe"))
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


async def search_code(root: Path, params: SearchParams) -> SearchOutcome:
    """搜索代码（异步入口）。

    ripgrep 是阻塞的 subprocess，用 ``asyncio.to_thread`` 包装避免阻塞事件循环。
    """
    rg = find_ripgrep()
    if rg is None:
        return search_code_sync(root, params)
    return await asyncio.to_thread(_search_ripgrep, rg, root, params)


def search_code_sync(root: Path, params: SearchParams) -> SearchOutcome:
    """纯 Python 搜索（同步）。

    既是 ripgrep 缺失时的降级路径，也可直接用于不需要异步的调用点
    （如仓库摘要构建）。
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
    hits: list[SearchHit] = []
    total = 0

    for path in sorted(root.rglob(file_glob)):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(p in SKIP_DIRS for p in parts):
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
            if len(hits) >= params.max_results:
                continue
            before = tuple(
                _truncate_line(lines[i])
                for i in range(max(0, idx - 1 - params.context_lines), idx - 1)
            )
            after = tuple(
                _truncate_line(lines[i])
                for i in range(idx, min(len(lines), idx + params.context_lines))
            )
            hits.append(
                SearchHit(
                    file=path.relative_to(root).as_posix(),
                    line=idx,
                    text=_truncate_line(line),
                    context_before=before,
                    context_after=after,
                )
            )

    return SearchOutcome(hits=hits, total_found=total, backend="python")


# ------------------------------------------------------------------ ripgrep
def _search_ripgrep(rg: str, root: Path, params: SearchParams) -> SearchOutcome:
    """用 ripgrep 搜索（JSON 输出，精确拿到行号与上下文）。

    **注意行尾**：ripgrep 原样返回行内容，Windows 上会带 ``\\r``。
    必须与 Python 降级路径（``splitlines()`` 会去掉行尾）保持一致，
    否则换后端就换行为——评测结论将不可复现。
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
    for skip in SKIP_DIRS:
        args.extend(["--glob", f"!{skip}/"])
    if params.file_pattern:
        args.extend(["--glob", params.file_pattern])
    args.extend(["--", params.query, str(root)])

    try:
        # S603：参数是模型提供的查询串，但这里**没有 shell**——``args`` 是列表，
        # 不经过 shell 解析；``rg`` 路径来自 ``shutil.which`` 或已知安装位置；
        # 查询串放在 ``--`` 之后，不会被 ripgrep 当成选项解析。
        # 因此不存在命令注入路径。
        proc = subprocess.run(  # noqa: S603
            args,
            capture_output=True,
            timeout=_SEARCH_TIMEOUT_S,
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
        return search_code_sync(root, params)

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

    hits: list[SearchHit] = []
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
            if len(hits) >= params.max_results:
                continue
            path_text = data.get("path", {}).get("text", "")
            line_no = data.get("line_number", 1)
            text = data.get("lines", {}).get("text", "").rstrip("\r\n")
            hits.append(
                SearchHit(
                    file=_to_relative(path_text, root),
                    line=line_no,
                    text=_truncate_line(text),
                )
            )
        elif kind in ("context", "before", "after"):
            path_text = data.get("path", {}).get("text", "")
            line_no = data.get("line_number", 0)
            text = data.get("lines", {}).get("text", "").rstrip("\r\n")
            pending_context.setdefault(path_text, {}).setdefault(line_no, []).append(
                _truncate_line(text)
            )

    return SearchOutcome(
        hits=_attach_context(hits, pending_context, root, params.context_lines),
        total_found=total,
        backend="ripgrep",
    )


def _attach_context(
    hits: list[SearchHit],
    context_map: dict[str, dict[int, list[str]]],
    root: Path,
    context_lines: int,
) -> list[SearchHit]:
    """把 ripgrep 的上下文事件挂到命中上（返回新列表，命中是不可变的）。"""
    if not context_map or context_lines == 0:
        return hits

    enriched: list[SearchHit] = []
    for hit in hits:
        abs_key = str(root / hit.file)
        file_ctx = context_map.get(abs_key)
        if not file_ctx:
            enriched.append(hit)
            continue
        before: list[str] = []
        after: list[str] = []
        for offset in range(1, context_lines + 1):
            if hit.line - offset in file_ctx:
                before.insert(0, file_ctx[hit.line - offset][0])
            if hit.line + offset in file_ctx:
                after.append(file_ctx[hit.line + offset][0])
        enriched.append(
            SearchHit(
                file=hit.file,
                line=hit.line,
                text=hit.text,
                context_before=tuple(before),
                context_after=tuple(after),
            )
        )
    return enriched


def _to_relative(path_text: str, root: Path) -> str:
    try:
        return Path(path_text).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return Path(path_text).name


def _truncate_line(text: str) -> str:
    """截断超长行。"""
    if len(text) <= MAX_LINE_CHARS:
        return text
    return text[:MAX_LINE_CHARS] + f"... [行过长已截断，共 {len(text)} 字符]"
