"""分层架构依赖方向测试。

**为什么需要这个测试**：
``pyproject.toml`` 里的 import-linter 契约声明了 ``repopilot.infra`` 层，
但该层要到 Phase 3（异步任务系统）才落地，导致 ``lint-imports`` 现在直接报
``Missing layer`` 而无法运行。架构约束是本项目的硬要求，不能因为工具跑不起来
就失去守护——所以这里用 AST 独立实现同一份契约。

**为什么不直接断言 pyproject 里的层顺序**：
契约是唯一事实来源。如果这里另抄一份层顺序，两边会漂移。
所以测试直接用 ``tomllib`` 读 ``[tool.importlinter]`` 的第一个 layers 契约，
新增/调整层时只需改 ``pyproject.toml``。

**为什么用 AST 而不是 ``import repopilot.xxx``**：
真 import 会执行模块（有副作用、可能需要环境变量），并且无法发现
「函数内部的延迟 import」——那恰恰是最容易绕过检查的写法。
AST 遍历能覆盖函数体、类体、条件分支里的所有 import 语句。
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src" / "repopilot"
PYPROJECT = PROJECT_ROOT / "pyproject.toml"


def _load_layer_contracts() -> list[list[str]]:
    """从 pyproject 读取所有 ``type = "layers"`` 契约的层列表。"""
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    contracts = data["tool"]["importlinter"]["contracts"]
    return [c["layers"] for c in contracts if c["type"] == "layers"]


def _layer_name(dotted: str) -> str | None:
    """``repopilot.tools.base`` → ``tools``；``repopilot.config`` → ``None``。

    顶层模块（config / exceptions / logging / __init__）不属于任何层，
    任何层都可以依赖它们，因此不参与方向检查。
    """
    parts = dotted.split(".")
    if len(parts) < 2 or parts[0] != "repopilot":
        return None
    return parts[1]


def _iter_imports(tree: ast.AST) -> list[str]:
    """收集模块内全部绝对 import 的目标模块名。"""
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # level > 0 是相对 import（如 ``from .base import X``），
            # 它不可能跨层，不需要检查。
            modules.append(node.module)
    return modules


def _layered_sources() -> list[tuple[str, Path]]:
    """返回 (层名, 文件路径) —— 只包含属于某个契约层的文件。"""
    known = {name for contract in _load_layer_contracts() for name in contract}
    known = {_layer_name(name) for name in known}
    known.discard(None)

    result: list[tuple[str, Path]] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT)
        if len(rel.parts) < 2:
            continue  # src/repopilot/xxx.py 是顶层模块
        layer = rel.parts[0]
        if layer in known:
            result.append((layer, path))
    return result


LAYER_CONTRACTS = _load_layer_contracts()
LAYERED_SOURCES = _layered_sources()


def test_layer_contract_exists() -> None:
    """契约必须存在且非空，否则本测试文件等于空转。"""
    assert LAYER_CONTRACTS, "pyproject 中没有 type = 'layers' 的契约"
    assert LAYERED_SOURCES, "没有找到任何属于契约层的源文件"


def test_layers_are_declared_in_pyproject() -> None:
    """契约声明的层如果已存在，必须真的有代码——防止拼错层名。"""
    existing = {layer for layer, _ in LAYERED_SOURCES}
    declared = {_layer_name(name) for contract in LAYER_CONTRACTS for name in contract}
    declared.discard(None)

    missing = declared - existing
    # infra 等尚未落地的层是预期缺口；只断言「没有代码的层是已知待建层」
    allowed_missing = {"infra"}
    unexpected = missing - allowed_missing
    assert not unexpected, f"契约声明了但没有任何代码的层（疑似拼写错误）：{sorted(unexpected)}"


@pytest.mark.parametrize("contract", LAYER_CONTRACTS, ids=lambda c: f"layers[{len(c)}]")
def test_no_upward_dependency(contract: list[str]) -> None:
    """上层可以依赖下层；下层依赖上层即为违规。

    ``contract`` 的顺序就是从高到低：越靠前越「高」，越靠后越「底层」。
    """
    rank = {_layer_name(name): index for index, name in enumerate(contract)}
    rank.pop(None, None)

    violations: list[str] = []
    for layer, path in LAYERED_SOURCES:
        if layer not in rank:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _iter_imports(tree):
            target = _layer_name(module)
            if target is None or target not in rank:
                continue
            if rank[target] < rank[layer]:
                rel = path.relative_to(PROJECT_ROOT)
                violations.append(f"{rel}: {layer} → {target}（{module}）")

    assert not violations, "发现反向依赖（低层不得 import 高层）：\n" + "\n".join(
        f"  ✗ {v}" for v in violations
    )


def test_production_modules_never_import_eval() -> None:
    """评测代码不得被生产路径引用。

    ``eval`` 只「调用」流水线。若生产模块反向 import 它，
    生产代码会带上评测副作用（如 oracle 补丁、临时仓库）。
    """
    violations: list[str] = []
    for layer, path in LAYERED_SOURCES:
        if layer == "eval":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _iter_imports(tree):
            if _layer_name(module) == "eval":
                rel = path.relative_to(PROJECT_ROOT)
                violations.append(f"{rel}: {module}")

    assert not violations, "生产模块不得依赖 eval：\n" + "\n".join(f"  ✗ {v}" for v in violations)


def test_no_relative_import_escapes_package() -> None:
    """相对 import 的层级不得超过自身所在层。

    ``from ..api import x``（level=2）能从 tools 跳到 api，
    绕过上文的绝对 import 检查。这是常见的破窗手法。
    """
    violations: list[str] = []
    for _layer, path in LAYERED_SOURCES:
        rel = path.relative_to(SRC_ROOT)
        # 文件自身在包内的深度，例如 tools/impl/x.py → 2
        depth = len(rel.parts) - 1
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > depth:
                violations.append(
                    f"{path.relative_to(PROJECT_ROOT)}: from {'.' * node.level}"
                    f"{node.module or ''} 越过了包边界（自身深度 {depth}）"
                )

    assert not violations, "相对 import 越过包边界：\n" + "\n".join(f"  ✗ {v}" for v in violations)
