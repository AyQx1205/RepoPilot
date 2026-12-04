"""仓库摘要（RepoMap）：让 Agent 在**不读任何文件**的前提下先建立全局认知。

**为什么需要**：Agent 的第一个动作如果就是 ``read_file``，它是在盲猜路径。
仓库摘要用一次扫描给出「项目长什么样」——目录结构、语言分布、测试框架、
入口文件——把探索起点从「猜」变成「查」。

**为什么不用向量库 RAG**（Phase 0 决策）：
精确性优先 + 可解释 + 零运维。摘要 + 精确搜索（ripgrep）已经覆盖
「定位代码」这个真实需求，语义检索反而会召回相似但无关的代码。

**预算硬约束**（D19）：死守 32k 输入档。摘要占 5500 token 预算，
超出时**逐级降级**（砍深度 → 砍条目数），而不是静默截断——
被截断的摘要会让模型误以为「文件不存在」。
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repopilot.context.search import SKIP_DIRS
from repopilot.llm.tokens import estimate_tokens
from repopilot.logging import get_logger

__all__ = ["FileTypeStat", "RepoMap", "build_repo_map"]

logger = get_logger(__name__)

# 扫描上限：超大仓库不追求精确统计，够用即可
_MAX_FILES = 20_000
_MAX_FILE_BYTES = 2 * 1024 * 1024

# 二进制扩展名：统计行数没有意义
_BINARY_EXTENSIONS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tiff",
        ".pdf", ".zip", ".tar", ".gz", ".bz2", ".7z", ".rar",
        ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyo",
        ".class", ".jar", ".mp3", ".mp4", ".woff", ".woff2", ".ttf",
        ".db", ".sqlite", ".sqlite3",
    }
)  # fmt: skip

# 扩展名 → 语言名（给模型看比裸扩展名更有信息量）
_LANGUAGE_NAMES: dict[str, str] = {
    ".py": "Python",
    ".pyi": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".c": "C",
    ".h": "C/C++ 头",
    ".cc": "C++",
    ".cpp": "C++",
    ".hpp": "C++",
    ".cs": "C#",
    ".swift": "Swift",
    ".sh": "Shell",
    ".sql": "SQL",
    ".md": "Markdown",
    ".rst": "reStructuredText",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".json": "JSON",
    ".toml": "TOML",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".vue": "Vue",
    ".tf": "Terraform",
    ".dockerfile": "Dockerfile",
}

# Python 常见入口文件名（按「有多可能是入口」排序）
_PY_ENTRY_NAMES = (
    "main.py",
    "app.py",
    "__main__.py",
    "cli.py",
    "manage.py",
    "run.py",
    "server.py",
    "wsgi.py",
    "asgi.py",
)

# 测试文件名模式
_TEST_FILE_PREFIXES = ("test_",)
_TEST_FILE_SUFFIXES = ("_test.py", "_test.go", "_test.rs", ".test.ts", ".test.js", ".spec.ts")


@dataclass(frozen=True)
class FileTypeStat:
    """一类文件的统计。"""

    extension: str
    language: str
    files: int
    lines: int


@dataclass(frozen=True)
class RepoMap:
    """仓库摘要。不可变——它要进固定前缀（D17），不能逐轮变化。"""

    root_name: str
    total_files: int
    total_lines: int
    file_types: tuple[FileTypeStat, ...] = ()
    tree_lines: tuple[str, ...] = ()
    test_framework: str | None = None
    test_paths: tuple[str, ...] = ()
    entry_points: tuple[str, ...] = ()
    is_git_repo: bool = False
    depth: int = 1
    truncated: bool = False
    # 扫描是否因为文件数超限而提前停止
    scan_capped: bool = False
    _rendered: str = field(default="", repr=False, compare=False)

    def render(self) -> str:
        """渲染成给模型看的文本（预算内）。"""
        if self._rendered:
            return self._rendered

        lines: list[str] = [f"# 仓库摘要：{self.root_name}", ""]
        lines.append(f"- 文件总数：{self.total_files}，总行数：{self.total_lines}")
        if self.file_types:
            dist = "；".join(
                f"{stat.language} {stat.files} 文件 / {stat.lines} 行" for stat in self.file_types
            )
            lines.append(f"- 语言分布：{dist}")
        lines.append(f"- 测试框架：{self.test_framework or '未识别'}")
        if self.test_paths:
            lines.append(f"- 测试位置：{', '.join(self.test_paths)}")
        if self.entry_points:
            lines.append(f"- 入口文件：{', '.join(self.entry_points)}")
        lines.append(f"- Git 仓库：{'是' if self.is_git_repo else '否'}")
        if self.scan_capped:
            lines.append(f"- 注意：文件数超过扫描上限 {_MAX_FILES}，统计为部分结果")

        if self.tree_lines:
            lines.append("")
            lines.append(f"## 目录结构（深度 ≤ {self.depth}）")
            lines.append("")
            lines.extend(self.tree_lines)
            if self.truncated:
                lines.append("... [条目过多已省略，用 list_files 查看完整结构]")

        text = "\n".join(lines)
        object.__setattr__(self, "_rendered", text)
        return text

    def token_estimate(self) -> int:
        """渲染结果的 token 估算。"""
        return estimate_tokens(self.render())


# ------------------------------------------------------------------ 扫描
@dataclass
class _Scan:
    """一次扫描的原始结果（内部使用）。"""

    root: Path
    entries: list[tuple[str, int]] = field(default_factory=list)  # (相对 POSIX 路径, 行数)
    capped: bool = False


def _scan(root: Path) -> _Scan:
    """扫描仓库：收集文件清单与行数。

    用 ``os.walk`` 并**原地剪枝**噪声目录——比 ``rglob`` 后过滤快得多，
    大仓库上差别是数量级的。
    """
    scan = _Scan(root=root)
    count = 0

    for dirpath, dirnames, filenames in os.walk(root):
        # 原地剪枝：os.walk 会尊重对 dirnames 的修改
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        current = Path(dirpath)

        for filename in sorted(filenames):
            if count >= _MAX_FILES:
                scan.capped = True
                return scan
            path = current / filename
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue

            ext = path.suffix.lower()
            if ext in _BINARY_EXTENSIONS:
                scan.entries.append((rel, 0))
                count += 1
                continue

            try:
                if path.stat().st_size > _MAX_FILE_BYTES:
                    scan.entries.append((rel, 0))
                    count += 1
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            scan.entries.append((rel, content.count("\n") + (0 if content.endswith("\n") else 1)))
            count += 1

    return scan


# ------------------------------------------------------------------ 派生信息
def _file_type_stats(scan: _Scan) -> tuple[FileTypeStat, ...]:
    """按扩展名聚合文件数与行数（按文件数降序，最多 8 类）。"""
    agg: dict[str, list[int]] = {}
    for rel, lines in scan.entries:
        ext = Path(rel).suffix.lower() or "(无扩展名)"
        bucket = agg.setdefault(ext, [0, 0])
        bucket[0] += 1
        bucket[1] += lines

    stats = [
        FileTypeStat(
            extension=ext,
            language=_LANGUAGE_NAMES.get(ext, ext),
            files=files,
            lines=lines,
        )
        for ext, (files, lines) in agg.items()
    ]
    stats.sort(key=lambda s: (-s.files, -s.lines, s.extension))
    return tuple(stats[:8])


def _is_test_file(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(_TEST_FILE_PREFIXES) or lowered.endswith(_TEST_FILE_SUFFIXES)


def _detect_test_framework(root: Path, scan: _Scan) -> tuple[str | None, tuple[str, ...]]:
    """识别测试框架与测试所在目录。"""
    rel_paths = [rel for rel, _ in scan.entries]
    names = {Path(rel).name for rel in rel_paths}
    test_files = [rel for rel in rel_paths if _is_test_file(Path(rel).name)]

    test_dirs: list[str] = []
    for rel in test_files:
        parent = str(Path(rel).parent.as_posix())
        if parent not in test_dirs:
            test_dirs.append(parent)
    test_paths = tuple(sorted(test_dirs)[:5])

    # ---- Python ----
    if "conftest.py" in names or "pytest.ini" in names:
        return "pytest", test_paths
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        if "pytest" in data.get("tool", {}):
            return "pytest", test_paths
        if data.get("project", {}).get("scripts"):
            pass  # 入口信息由 _detect_entry_points 处理
    if any(rel.endswith(".py") for rel in test_files):
        return "pytest（推测：未找到 pytest 配置）", test_paths

    # ---- JavaScript / TypeScript ----
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(package_json.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = {}
        deps: dict[str, Any] = {
            **data.get("dependencies", {}),
            **data.get("devDependencies", {}),
        }
        if "vitest" in deps:
            return "vitest", test_paths
        if "jest" in deps:
            return "jest", test_paths
        if "@playwright/test" in deps:
            return "playwright", test_paths

    # ---- Go / Rust ----
    if "go.mod" in names and any(rel.endswith("_test.go") for rel in rel_paths):
        return "go test", test_paths
    if "Cargo.toml" in names and any(rel.endswith("_test.rs") for rel in rel_paths):
        return "cargo test", test_paths

    if test_files:
        return "未识别（存在测试文件）", test_paths
    return None, ()


def _detect_entry_points(root: Path, scan: _Scan) -> tuple[str, ...]:
    """识别入口文件。"""
    rel_paths = [rel for rel, _ in scan.entries]
    rel_set = set(rel_paths)
    found: list[str] = []

    # Python 常见入口名（根目录与 src/ 下）
    for name in _PY_ENTRY_NAMES:
        for prefix in ("", "src/"):
            candidate = f"{prefix}{name}"
            if candidate in rel_set and candidate not in found:
                found.append(candidate)

    # pyproject.toml 的 [project.scripts]
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        scripts = data.get("project", {}).get("scripts", {})
        if scripts:
            found.append(f"pyproject.toml [project.scripts]: {', '.join(sorted(scripts))}")

    # package.json 的 main / bin
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(package_json.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = {}
        main = data.get("main")
        if isinstance(main, str) and main in rel_set and main not in found:
            found.append(main)
        bin_field = data.get("bin")
        if isinstance(bin_field, dict):
            for target in sorted(bin_field.values()):
                if isinstance(target, str) and target in rel_set and target not in found:
                    found.append(target)

    # Go / Rust 约定入口
    for candidate in ("main.go", "src/main.rs", "cmd/main.go"):
        if candidate in rel_set and candidate not in found:
            found.append(candidate)
    for rel in rel_paths:
        if rel.startswith("cmd/") and rel.endswith("/main.go") and rel not in found:
            found.append(rel)

    return tuple(found[:6])


# ------------------------------------------------------------------ 目录树
def _build_tree_lines(
    scan: _Scan,
    *,
    max_depth: int,
    max_entries: int,
) -> tuple[tuple[str, ...], bool]:
    """渲染目录树。

    Returns:
        ``(树文本行, 是否因条目上限被截断)``。
    """
    root_node: dict[str, Any] = {"dirs": {}, "files": []}
    for rel, _ in scan.entries:
        parts = rel.split("/")
        node = root_node
        for part in parts[:-1]:
            node = node["dirs"].setdefault(part, {"dirs": {}, "files": []})
        node["files"].append(parts[-1])

    lines: list[str] = []
    truncated = False

    def walk(node: dict[str, Any], depth: int, indent: str) -> None:
        nonlocal truncated
        if len(lines) >= max_entries:
            truncated = True
            return

        for name in sorted(node["dirs"]):
            if len(lines) >= max_entries:
                truncated = True
                return
            child = node["dirs"][name]
            if depth + 1 >= max_depth:
                # 到达深度上限：不展开，只给文件数
                total = _count_files(child)
                lines.append(f"{indent}{name}/  ({total} 个文件)")
                continue
            lines.append(f"{indent}{name}/")
            walk(child, depth + 1, indent + "  ")

        for name in sorted(node["files"]):
            if len(lines) >= max_entries:
                truncated = True
                return
            lines.append(f"{indent}{name}")

    walk(root_node, 0, "")
    return tuple(lines), truncated


def _count_files(node: dict[str, Any]) -> int:
    total = len(node["files"])
    for child in node["dirs"].values():
        total += _count_files(child)
    return total


# ------------------------------------------------------------------ 构建
# 逐级降级配置：宁可给一个浅但完整的结构，也不要深但被截断的结构。
# 「被截断的摘要会让模型误以为文件不存在」——这是必须避免的失败模式。
_FALLBACK_CONFIGS: tuple[tuple[int, int], ...] = (
    (3, 150),
    (3, 80),
    (2, 80),
    (2, 40),
    (1, 40),
    (1, 15),
    (1, 5),
)


def build_repo_map(root: Path, *, max_tokens: int = 5_500) -> RepoMap:
    """扫描仓库并构建预算内的摘要。

    Args:
        root: 仓库根目录。
        max_tokens: 渲染结果的 token 预算（D19 中 ``repo_summary_tokens``）。

    Returns:
        :class:`RepoMap`。渲染结果保证 ``≤ max_tokens``（除非降到最低配置仍超）。
    """
    scan = _scan(root)
    file_types = _file_type_stats(scan)
    test_framework, test_paths = _detect_test_framework(root, scan)
    entry_points = _detect_entry_points(root, scan)
    total_lines = sum(lines for _, lines in scan.entries)
    is_git = (root / ".git").exists()

    chosen: RepoMap | None = None
    for depth, max_entries in _FALLBACK_CONFIGS:
        tree_lines, truncated = _build_tree_lines(scan, max_depth=depth, max_entries=max_entries)
        candidate = RepoMap(
            root_name=root.name,
            total_files=len(scan.entries),
            total_lines=total_lines,
            file_types=file_types,
            tree_lines=tree_lines,
            test_framework=test_framework,
            test_paths=test_paths,
            entry_points=entry_points,
            is_git_repo=is_git,
            depth=depth,
            truncated=truncated,
            scan_capped=scan.capped,
        )
        chosen = candidate
        if candidate.token_estimate() <= max_tokens:
            return candidate

    # 最低配置仍超预算：返回它并告警（调用方应提高预算或接受越档风险）
    assert chosen is not None
    logger.warning(
        "repo_map_over_budget",
        max_tokens=max_tokens,
        estimated=chosen.token_estimate(),
        root=str(root),
    )
    return chosen
