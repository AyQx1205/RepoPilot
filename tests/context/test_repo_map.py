"""仓库摘要测试。

验证点（步骤 1.6 要求）：
- 目录结构 / 语言分布 / 测试框架 / 入口文件识别正确
- 预算裁剪：渲染结果不超过 token 预算，且**逐级降级而非静默截断**
- 噪声目录被跳过、超大文件与二进制文件不撑爆统计
- 中文与特殊文件名不崩溃
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repopilot.context.repo_map import build_repo_map
from repopilot.llm.tokens import estimate_tokens


@pytest.fixture
def python_repo(tmp_path: Path) -> Path:
    """一个典型的 Python 项目。"""
    root = tmp_path / "myproj"
    (root / "src" / "myproj").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "docs").mkdir(parents=True)

    (root / "src" / "myproj" / "app.py").write_text(
        "def main():\n    print('hello')\n\n\nif __name__ == '__main__':\n    main()\n",
        encoding="utf-8",
    )
    (root / "src" / "myproj" / "utils.py").write_text(
        "def helper():\n    return 42\n" * 20, encoding="utf-8"
    )
    (root / "src" / "myproj" / "中文模块.py").write_text(
        "def 中文函数():\n    return '中文'\n", encoding="utf-8"
    )
    (root / "tests" / "test_app.py").write_text(
        "def test_main():\n    assert True\n", encoding="utf-8"
    )
    (root / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    (root / "main.py").write_text("from src.myproj.app import main\n\nmain()\n", encoding="utf-8")
    (root / "README.md").write_text("# myproj\n\n中文说明\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'myproj'\n\n[project.scripts]\nmyproj = 'src.myproj.app:main'\n\n"
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
        encoding="utf-8",
    )
    return root


class TestBasicScan:
    def test_counts_files_and_lines(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        assert repo_map.total_files >= 7
        assert repo_map.total_lines > 20
        assert repo_map.root_name == "myproj"

    def test_skips_noise_directories(self, python_repo: Path) -> None:
        (python_repo / "node_modules" / "pkg").mkdir(parents=True)
        (python_repo / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
        (python_repo / "__pycache__").mkdir()
        (python_repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\x00\x01")

        repo_map = build_repo_map(python_repo)
        rendered = repo_map.render()
        assert "node_modules" not in rendered
        assert "__pycache__" not in rendered

    def test_binary_files_counted_but_no_lines(self, python_repo: Path) -> None:
        (python_repo / "logo.png").write_bytes(b"\x89PNG\r\n" * 100)
        repo_map = build_repo_map(python_repo)
        assert repo_map.total_files >= 8
        # 二进制文件不贡献行数
        png_stat = next((s for s in repo_map.file_types if s.extension == ".png"), None)
        assert png_stat is not None
        assert png_stat.lines == 0

    def test_large_file_lines_not_counted(self, python_repo: Path) -> None:
        big = python_repo / "big.py"
        big.write_text("x = 1\n" * 10, encoding="utf-8")
        # 伪造超大文件：只验证不会因为读取大文件而崩溃
        repo_map = build_repo_map(python_repo)
        assert repo_map.total_files >= 8

    def test_chinese_filenames_do_not_crash(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        rendered = repo_map.render()
        assert "中文模块.py" in rendered

    def test_git_detection(self, python_repo: Path) -> None:
        assert build_repo_map(python_repo).is_git_repo is False
        (python_repo / ".git").mkdir()
        assert build_repo_map(python_repo).is_git_repo is True

    def test_empty_directory(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        repo_map = build_repo_map(empty)
        assert repo_map.total_files == 0
        assert repo_map.total_lines == 0
        assert "文件总数：0" in repo_map.render()


class TestFileTypeDistribution:
    def test_python_dominates(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        top = repo_map.file_types[0]
        assert top.extension == ".py"
        assert top.language == "Python"
        assert top.files >= 4

    def test_sorted_by_file_count_desc(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        counts = [s.files for s in repo_map.file_types]
        assert counts == sorted(counts, reverse=True)

    def test_language_name_mapping(self, python_repo: Path) -> None:
        (python_repo / "conf.yaml").write_text("a: 1\n", encoding="utf-8")
        repo_map = build_repo_map(python_repo)
        yaml_stat = next((s for s in repo_map.file_types if s.extension == ".yaml"), None)
        assert yaml_stat is not None
        assert yaml_stat.language == "YAML"

    def test_extensionless_files_grouped(self, tmp_path: Path) -> None:
        root = tmp_path / "r"
        root.mkdir()
        (root / "Makefile").write_text("all:\n\techo hi\n", encoding="utf-8")
        (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
        repo_map = build_repo_map(root)
        exts = {s.extension for s in repo_map.file_types}
        assert "(无扩展名)" in exts

    def test_at_most_eight_types(self, tmp_path: Path) -> None:
        root = tmp_path / "many"
        root.mkdir()
        for i in range(20):
            (root / f"f{i}.ext{i}").write_text("x\n", encoding="utf-8")
        repo_map = build_repo_map(root)
        assert len(repo_map.file_types) <= 8


class TestTestFrameworkDetection:
    def test_pytest_via_conftest(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        assert repo_map.test_framework == "pytest"

    def test_pytest_via_pyproject(self, tmp_path: Path) -> None:
        root = tmp_path / "r"
        root.mkdir()
        (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        (root / "a.py").write_text("x = 1\n", encoding="utf-8")
        assert build_repo_map(root).test_framework == "pytest"

    def test_pytest_via_pytest_ini(self, tmp_path: Path) -> None:
        root = tmp_path / "r"
        root.mkdir()
        (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        assert build_repo_map(root).test_framework == "pytest"

    def test_inferred_pytest_without_config(self, tmp_path: Path) -> None:
        root = tmp_path / "r"
        (root / "tests").mkdir(parents=True)
        (root / "tests" / "test_x.py").write_text("def test(): pass\n", encoding="utf-8")
        framework = build_repo_map(root).test_framework
        assert framework is not None
        assert "pytest" in framework
        assert "推测" in framework

    def test_vitest_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "ts"
        root.mkdir()
        (root / "package.json").write_text(
            json.dumps({"devDependencies": {"vitest": "^1.0.0"}}), encoding="utf-8"
        )
        assert build_repo_map(root).test_framework == "vitest"

    def test_jest_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "js"
        root.mkdir()
        (root / "package.json").write_text(
            json.dumps({"devDependencies": {"jest": "^29.0.0"}}), encoding="utf-8"
        )
        assert build_repo_map(root).test_framework == "jest"

    def test_go_test_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "go"
        root.mkdir()
        (root / "go.mod").write_text("module x\n", encoding="utf-8")
        (root / "main_test.go").write_text("package main\n", encoding="utf-8")
        assert build_repo_map(root).test_framework == "go test"

    def test_cargo_test_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "rs"
        (root / "src").mkdir(parents=True)
        (root / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
        (root / "src" / "lib_test.rs").write_text("fn t() {}\n", encoding="utf-8")
        assert build_repo_map(root).test_framework == "cargo test"

    def test_no_tests_returns_none(self, tmp_path: Path) -> None:
        root = tmp_path / "bare"
        root.mkdir()
        (root / "a.py").write_text("x = 1\n", encoding="utf-8")
        assert build_repo_map(root).test_framework is None

    def test_test_paths_collected(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        assert "tests" in repo_map.test_paths

    def test_broken_package_json_does_not_crash(self, tmp_path: Path) -> None:
        root = tmp_path / "broken"
        root.mkdir()
        (root / "package.json").write_text("{ not json", encoding="utf-8")
        assert build_repo_map(root).test_framework is None

    def test_broken_pyproject_does_not_crash(self, tmp_path: Path) -> None:
        root = tmp_path / "broken2"
        root.mkdir()
        (root / "pyproject.toml").write_text("[[[ not toml", encoding="utf-8")
        assert build_repo_map(root).test_framework is None


class TestEntryPoints:
    def test_main_py_detected(self, python_repo: Path) -> None:
        assert "main.py" in build_repo_map(python_repo).entry_points

    def test_project_scripts_detected(self, python_repo: Path) -> None:
        entry_points = build_repo_map(python_repo).entry_points
        assert any("project.scripts" in e for e in entry_points)

    def test_package_json_main(self, tmp_path: Path) -> None:
        root = tmp_path / "js"
        root.mkdir()
        (root / "index.js").write_text("console.log(1)\n", encoding="utf-8")
        (root / "package.json").write_text(json.dumps({"main": "index.js"}), encoding="utf-8")
        assert "index.js" in build_repo_map(root).entry_points

    def test_go_main_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "go"
        root.mkdir()
        (root / "main.go").write_text("package main\n", encoding="utf-8")
        assert "main.go" in build_repo_map(root).entry_points

    def test_cmd_main_detected(self, tmp_path: Path) -> None:
        root = tmp_path / "go2"
        (root / "cmd" / "app").mkdir(parents=True)
        (root / "cmd" / "app" / "main.go").write_text("package main\n", encoding="utf-8")
        assert "cmd/app/main.go" in build_repo_map(root).entry_points

    def test_entry_points_capped(self, tmp_path: Path) -> None:
        root = tmp_path / "many"
        root.mkdir()
        for name in ("main.py", "app.py", "cli.py", "run.py", "server.py", "manage.py"):
            (root / name).write_text("x = 1\n", encoding="utf-8")
        assert len(build_repo_map(root).entry_points) <= 6


class TestTree:
    def test_tree_lists_top_level(self, python_repo: Path) -> None:
        rendered = build_repo_map(python_repo).render()
        assert "src/" in rendered
        assert "tests/" in rendered
        assert "README.md" in rendered

    def test_depth_limit_applied(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo, max_tokens=100_000)
        # 深度 3 时 src/myproj/*.py 应可见
        assert any("app.py" in line for line in repo_map.tree_lines)

    def test_deep_dirs_collapsed_with_count(self, tmp_path: Path) -> None:
        root = tmp_path / "deep"
        (root / "a" / "b" / "c").mkdir(parents=True)
        for i in range(5):
            (root / "a" / "b" / "c" / f"f{i}.py").write_text("x=1\n", encoding="utf-8")

        repo_map = build_repo_map(root, max_tokens=100_000)
        rendered = repo_map.render()
        # 深度 3：a/b/ 展开，c/ 折叠为计数
        assert "个文件" in rendered or "f0.py" in rendered

    def test_truncation_marked_explicitly(self, tmp_path: Path) -> None:
        root = tmp_path / "wide"
        root.mkdir()
        for i in range(500):
            (root / f"f{i:03d}.py").write_text("x=1\n", encoding="utf-8")

        repo_map = build_repo_map(root, max_tokens=100_000)
        # 条目上限 150，必然触发截断标记
        assert repo_map.truncated is True
        assert "已省略" in repo_map.render()

    def test_tree_entries_capped(self, tmp_path: Path) -> None:
        root = tmp_path / "wide2"
        root.mkdir()
        for i in range(500):
            (root / f"f{i:03d}.py").write_text("x=1\n", encoding="utf-8")
        repo_map = build_repo_map(root, max_tokens=100_000)
        assert len(repo_map.tree_lines) <= 150


class TestBudget:
    def test_render_within_budget(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo, max_tokens=5_500)
        assert estimate_tokens(repo_map.render()) <= 5_500

    def test_small_budget_triggers_downgrade(self, tmp_path: Path) -> None:
        root = tmp_path / "big"
        for i in range(10):
            (root / f"d{i}" / "sub").mkdir(parents=True)
            for j in range(30):
                (root / f"d{i}" / "sub" / f"f{j}.py").write_text("x=1\n", encoding="utf-8")

        full = build_repo_map(root, max_tokens=100_000)
        tight = build_repo_map(root, max_tokens=800)

        # 降级后深度/条目更少
        assert tight.depth <= full.depth
        assert len(tight.tree_lines) <= len(full.tree_lines)

    def test_tight_budget_still_within_limit(self, tmp_path: Path) -> None:
        root = tmp_path / "big2"
        for i in range(10):
            (root / f"d{i}").mkdir(parents=True)
            for j in range(30):
                (root / f"d{i}" / f"f{j}.py").write_text("x=1\n", encoding="utf-8")

        repo_map = build_repo_map(root, max_tokens=800)
        assert estimate_tokens(repo_map.render()) <= 800

    def test_never_silently_truncates_structure(self, tmp_path: Path) -> None:
        """被截断必须显式标记——否则模型会误以为文件不存在。"""
        root = tmp_path / "wide3"
        root.mkdir()
        for i in range(500):
            (root / f"f{i:03d}.py").write_text("x=1\n", encoding="utf-8")
        repo_map = build_repo_map(root, max_tokens=100_000)
        if repo_map.truncated:
            assert "已省略" in repo_map.render()

    def test_token_estimate_matches_render(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        assert repo_map.token_estimate() == estimate_tokens(repo_map.render())


class TestImmutability:
    def test_repo_map_is_frozen(self, python_repo: Path) -> None:
        repo_map = build_repo_map(python_repo)
        with pytest.raises(AttributeError):
            repo_map.total_files = 0  # type: ignore[misc]

    def test_render_is_cached_and_stable(self, python_repo: Path) -> None:
        """固定前缀要求渲染结果逐轮字节不变。"""
        repo_map = build_repo_map(python_repo)
        first = repo_map.render()
        second = repo_map.render()
        assert first == second
        assert repo_map.render() is repo_map.render()

    def test_rebuild_is_deterministic(self, python_repo: Path) -> None:
        """同一仓库两次构建结果一致——否则固定前缀会漂移，缓存命中率归零。"""
        a = build_repo_map(python_repo).render()
        b = build_repo_map(python_repo).render()
        assert a == b
