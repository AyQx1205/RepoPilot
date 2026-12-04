"""测试公共 fixture。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

# 测试环境不需要真实 API Key；必须在导入 repopilot.config 之前设置
os.environ.setdefault("DASHSCOPE_API_KEY", "test-key-not-real")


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
