"""端到端评测 fixture：5 个难度分层的自建缺陷仓库。

**为什么是 5 个而不是 2-3 个**（Phase 0 风险 R20）：
``qwen3.7-flash`` 官方标注「不适合长周期复杂 Agent 任务」，样本太少
无法判定能力边界。难度必须分层，否则只能得到「简单题能过」这种无用结论。

**为什么 fixture 用代码定义而不是散落的目录**：
- 每个 fixture 都要能被 ``git init`` + commit 后交给流水线，散落目录做不到；
- 期望答案（目标文件 / 目标符号 / oracle 补丁）与源码放在一起，不会漂移；
- 新增 fixture 只需加一条数据，不用改评测逻辑。

**每个 fixture 的硬要求**：
1. 修复前测试**真的失败**，修复后**真的通过**（不是 Mock）；
2. oracle 补丁的 ``old_content`` 在文件中**唯一**——否则会被
   ``apply_patch`` 以 ``anchor_not_unique`` 拒绝（这是工具的正确行为）；
3. 缺陷是「真实会犯的错」，不是人为凑的谜题。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from repopilot.logging import get_logger

__all__ = [
    "FIXTURES",
    "FixtureSpec",
    "OracleFix",
    "all_fixtures",
    "get_fixture",
    "materialize",
]

logger = get_logger(__name__)


@dataclass(frozen=True)
class OracleFix:
    """已知正确的修复（用于 dry-run 验证评测器本身）。"""

    path: str
    old_content: str
    new_content: str


@dataclass(frozen=True)
class FixtureSpec:
    """一个评测 fixture。"""

    id: str
    difficulty: str
    title: str
    issue: str
    # 定位正确性的判据：结论里必须同时出现这两个
    target_file: str
    target_symbol: str
    files: dict[str, str]
    oracle_fix: OracleFix
    notes: str = ""

    @property
    def test_paths(self) -> list[str]:
        return sorted({p.split("/")[0] for p in self.files if p.startswith("tests/")})


# ------------------------------------------------------------------ L1
_L1 = FixtureSpec(
    id="L1_single_file_logic",
    difficulty="L1",
    title="单文件逻辑错误：运算符写反",
    issue=(
        "仓库里的 add(1, 2) 返回 -1，但加法应该返回 3。"
        "tests/test_calc.py::test_add 失败。请定位并修复。"
    ),
    target_file="calc.py",
    target_symbol="add",
    notes="最简单的一档：单文件、单函数、错误直接可见。",
    files={
        "calc.py": ("def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n"),
        "tests/test_calc.py": (
            "from calc import add, sub\n"
            "\n"
            "\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
            "\n"
            "\n"
            "def test_sub():\n"
            "    assert sub(3, 1) == 2\n"
        ),
        "conftest.py": "",
        "README.md": "# calcproj\n\n一个极小的计算器。\n",
    },
    oracle_fix=OracleFix(
        path="calc.py",
        # 必须带上 def 行：`return a - b` 在 add 与 sub 里都出现，不唯一
        old_content="def add(a, b):\n    return a - b",
        new_content="def add(a, b):\n    return a + b",
    ),
)


# ------------------------------------------------------------------ L2
_L2 = FixtureSpec(
    id="L2_boundary_condition",
    difficulty="L2",
    title="边界条件遗漏：空输入未处理",
    issue=(
        "average([]) 抛出 ZeroDivisionError，但空列表的平均值应定义为 0。"
        "tests/test_stats.py::test_average_empty 失败。请定位并修复。"
    ),
    target_file="stats.py",
    target_symbol="average",
    notes="需要读测试才能知道期望值是 0 而不是抛异常——比 L1 多一步推理。",
    files={
        "stats.py": (
            "def average(values):\n"
            "    return sum(values) / len(values)\n"
            "\n"
            "\n"
            "def total(values):\n"
            "    return sum(values)\n"
        ),
        "tests/test_stats.py": (
            "from stats import average, total\n"
            "\n"
            "\n"
            "def test_average():\n"
            "    assert average([1, 2, 3]) == 2\n"
            "\n"
            "\n"
            "def test_average_empty():\n"
            "    assert average([]) == 0\n"
            "\n"
            "\n"
            "def test_total():\n"
            "    assert total([1, 2, 3]) == 6\n"
        ),
        "conftest.py": "",
        "README.md": "# statsproj\n\n统计小工具。\n",
    },
    oracle_fix=OracleFix(
        path="stats.py",
        old_content="def average(values):\n    return sum(values) / len(values)",
        new_content=(
            "def average(values):\n"
            "    if not values:\n"
            "        return 0\n"
            "    return sum(values) / len(values)"
        ),
    ),
)


# ------------------------------------------------------------------ L3
_L3 = FixtureSpec(
    id="L3_cross_file_call",
    difficulty="L3",
    title="跨文件调用错误：调用了不存在的函数",
    issue=(
        "get_user_name(1) 抛出 NameError: name 'get_user' is not defined。"
        "repo.py 里提供的是 fetch_user。请定位并修复。"
    ),
    target_file="service.py",
    target_symbol="get_user_name",
    notes="需要跨文件推理：报错在 service.py，正确的名字在 repo.py。",
    files={
        "repo.py": (
            "USERS = {1: 'alice', 2: 'bob'}\n"
            "\n"
            "\n"
            "def fetch_user(user_id):\n"
            "    return USERS.get(user_id)\n"
        ),
        "service.py": (
            "from repo import fetch_user\n"
            "\n"
            "\n"
            "def get_user_name(user_id):\n"
            "    user = get_user(user_id)\n"
            "    return user.upper()\n"
        ),
        "tests/test_service.py": (
            "import pytest\n"
            "\n"
            "from service import get_user_name\n"
            "\n"
            "\n"
            "def test_get_user_name():\n"
            "    assert get_user_name(1) == 'ALICE'\n"
            "\n"
            "\n"
            "def test_unknown_user():\n"
            "    with pytest.raises(AttributeError):\n"
            "        get_user_name(99)\n"
        ),
        "conftest.py": "",
        "README.md": "# userproj\n\n用户查询服务。\n",
    },
    oracle_fix=OracleFix(
        path="service.py",
        old_content="    user = get_user(user_id)",
        new_content="    user = fetch_user(user_id)",
    ),
)


# ------------------------------------------------------------------ L4
_L4 = FixtureSpec(
    id="L4_error_handling",
    difficulty="L4",
    title="错误处理缺失：吞掉异常导致上下文丢失",
    issue=(
        "parse_int('abc') 返回 None 而不是报错，调用方拿到 None 后在别处崩溃，"
        "且完全看不出是哪个输入出的问题。请改成抛出带输入上下文的 ValueError。"
    ),
    target_file="parser.py",
    target_symbol="parse_int",
    notes="需求不是「让测试变绿」而是「改变行为契约」——模型容易只补一个 assert。",
    files={
        "parser.py": (
            "def parse_int(text):\n"
            "    try:\n"
            "        return int(text)\n"
            "    except ValueError:\n"
            "        return None\n"
            "\n"
            "\n"
            "def parse_all(items):\n"
            "    return [parse_int(item) for item in items]\n"
        ),
        "tests/test_parser.py": (
            "import pytest\n"
            "\n"
            "from parser import parse_all, parse_int\n"
            "\n"
            "\n"
            "def test_parse_int():\n"
            "    assert parse_int('42') == 42\n"
            "\n"
            "\n"
            "def test_parse_int_invalid():\n"
            "    with pytest.raises(ValueError, match='无法把'):\n"
            "        parse_int('abc')\n"
            "\n"
            "\n"
            "def test_parse_all():\n"
            "    assert parse_all(['1', '2']) == [1, 2]\n"
        ),
        "conftest.py": "",
        "README.md": "# parseproj\n\n整数解析工具。\n",
    },
    oracle_fix=OracleFix(
        path="parser.py",
        old_content="    except ValueError:\n        return None",
        new_content=(
            "    except ValueError as exc:\n"
            "        raise ValueError(f'无法把 {text!r} 解析为整数') from exc"
        ),
    ),
)


# ------------------------------------------------------------------ L5
_L5 = FixtureSpec(
    id="L5_config_type_error",
    difficulty="L5",
    title="配置类型错误：字符串参与算术运算",
    issue=(
        "retry_budget(load_config('{\"timeout\": \"30\"}')) 返回 '3030' 而不是 60——"
        "配置里的 timeout 是字符串，没有转成整数就参与了乘法。"
        "tests/test_config.py::test_retry_budget_from_string 失败。请定位并修复。"
    ),
    target_file="config.py",
    target_symbol="load_config",
    notes=(
        "最隐蔽的一档：没有异常、没有崩溃，只是结果不对；"
        "而且默认路径（timeout 缺省为 int 30）是正确的，"
        "只有显式传字符串时才出错——需要真正理解类型语义。"
    ),
    files={
        "config.py": (
            "import json\n"
            "\n"
            "\n"
            "def load_config(text):\n"
            "    raw = json.loads(text)\n"
            "    return {\n"
            '        "debug": raw.get("debug", False),\n'
            '        "timeout": raw.get("timeout", 30),\n'
            "    }\n"
            "\n"
            "\n"
            "def retry_budget(config):\n"
            '    return config["timeout"] * 2\n'
        ),
        "tests/test_config.py": (
            "from config import load_config, retry_budget\n"
            "\n"
            "\n"
            "def test_retry_budget_default():\n"
            '    assert retry_budget(load_config("{}")) == 60\n'
            "\n"
            "\n"
            "def test_retry_budget_from_string():\n"
            "    # 环境变量里常见的字符串形式\n"
            '    assert retry_budget(load_config(\'{"timeout": "30"}\')) == 60\n'
            "\n"
            "\n"
            "def test_debug_flag():\n"
            '    assert load_config(\'{"debug": true}\')["debug"] is True\n'
        ),
        "conftest.py": "",
        "README.md": "# cfgproj\n\n配置加载工具。\n",
    },
    oracle_fix=OracleFix(
        path="config.py",
        old_content='        "timeout": raw.get("timeout", 30),',
        new_content='        "timeout": int(raw.get("timeout", 30)),',
    ),
)


FIXTURES: tuple[FixtureSpec, ...] = (_L1, _L2, _L3, _L4, _L5)


def all_fixtures() -> tuple[FixtureSpec, ...]:
    """全部 fixture（按难度升序）。"""
    return FIXTURES


def get_fixture(fixture_id: str) -> FixtureSpec:
    """按 ID 取 fixture。

    Raises:
        KeyError: ID 不存在。
    """
    for spec in FIXTURES:
        if spec.id == fixture_id:
            return spec
    raise KeyError(f"未知 fixture：{fixture_id}（可用：{[s.id for s in FIXTURES]}）")


def materialize(spec: FixtureSpec, dest_root: Path) -> Path:
    """把 fixture 落成一个真实的 git 仓库。

    **必须是真仓库**：流水线的 ``git_diff`` / ``git_status`` / 基线 commit
    都依赖 git；用假仓库会让评测结论不可信。

    Args:
        spec: fixture 定义。
        dest_root: 目标父目录（必须已存在）。

    Returns:
        仓库根目录。
    """
    root = dest_root / spec.id
    if root.exists():
        raise FileExistsError(f"目标已存在，拒绝覆盖：{root}")
    root.mkdir(parents=True)

    for rel_path, content in spec.files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    _git(root, "init")
    _git(root, "config", "user.name", "RepoPilot Eval")
    _git(root, "config", "user.email", "eval@repopilot.local")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial commit")

    logger.info("fixture_materialized", fixture=spec.id, root=str(root))
    return root


def _git(root: Path, *args: str) -> None:
    """执行 git 命令（列表形式，不用 shell）。

    先用 ``shutil.which`` 解析出绝对路径再调用：既避免 S607（部分可执行路径），
    也在 git 不存在时给出明确错误，而不是一个含糊的 ``FileNotFoundError``。
    """
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("未找到 git 可执行文件，无法构建评测 fixture")
    proc = subprocess.run(  # noqa: S603 - 参数全部是本模块内的常量，无注入面
        [git, *args],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} 失败：{proc.stderr.decode('utf-8', errors='replace')[:500]}"
        )
