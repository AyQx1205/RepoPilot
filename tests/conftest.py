"""测试公共 fixture。

**数据库隔离**：Phase 3 的集成测试会 ``TRUNCATE`` 全部业务表。测试库必须与
开发库分开，否则跑一次测试就清空开发数据。这里做两件事：

1. **硬性拦截**：库名不以 ``_test`` 结尾直接报错，防止误连开发库；
2. **自动迁移**：会话开始时对测试库执行 ``alembic upgrade head``，让测试
   跑在「迁移产物」上而不是运行期 ``create_all`` 的影子结构——两者的差异
   （索引、默认值、约束）正是迁移 bug 的高发区。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse

import pytest

# 测试环境不需要真实 API Key；必须在导入 repopilot.config 之前设置
os.environ.setdefault("DASHSCOPE_API_KEY", "test-key-not-real")

# 与各子目录 conftest 的常量保持一致；可用环境变量覆盖。
TEST_DATABASE_URL = os.environ.get(
    "REPOPILOT_DATABASE_URL",
    "postgresql+asyncpg://repopilot:repopilot@localhost:5433/repopilot_test",
)


@pytest.fixture
def repo_root() -> Path:
    """RepoPilot 仓库根目录。"""
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def models_config_path(repo_root: Path) -> Path:
    """真实的 ``config/models.yaml`` 路径。"""
    return repo_root / "config" / "models.yaml"


@pytest.fixture
def tmp_workspace(tmp_path: Path) -> Iterator[Path]:
    """临时工作目录，测试结束后自动清理。"""
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    yield ws


@pytest.fixture(scope="session", autouse=True)
def _prepare_test_database() -> Iterator[None]:
    """校验数据库名并应用迁移（幂等，一次会话只跑一遍）。"""
    db_name = urlparse(TEST_DATABASE_URL.replace("+asyncpg", "")).path.lstrip("/")
    if not db_name.endswith("_test"):
        raise pytest.UsageError(
            f"测试数据库名必须以 _test 结尾（当前：{db_name}）。"
            "测试会清空全部业务表，绝不允许指向开发库。"
        )

    env = {**os.environ, "REPOPILOT_DATABASE_URL": TEST_DATABASE_URL}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise pytest.UsageError(
            "测试库迁移失败（先确认 docker compose 的 PostgreSQL 已启动）：\n"
            f"{result.stdout}\n{result.stderr}"
        )
    yield
