"""API 契约测试。

步骤 1.8 验证要求：API 契约测试；非法输入返回 422 且错误信息明确。

**背景任务用假 LLM，但补丁真的落盘、pytest 真的被执行**——
TestClient 会在响应返回后同步跑完 BackgroundTasks，因此可以断言最终状态。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from git import Repo

from repopilot.api.app import create_app
from repopilot.api.store import TRACE_HEADER, InMemoryTaskStore
from repopilot.config import load_settings
from repopilot.domain.types import CostRecord, TokenUsage
from repopilot.llm.base import LLMRequest, LLMResponse, ToolCall

REPO_ROOT = Path(__file__).resolve().parents[2]

FIX_OLD = "def add(a, b):\n    return a - b"
FIX_NEW = "def add(a, b):\n    return a + b"


# ------------------------------------------------------------------ 假 LLM
def _response(*, content: str = "", tool_calls: list[ToolCall] | None = None) -> LLMResponse:
    calls = tool_calls or []
    usage = TokenUsage(prompt_tokens=1_000, completion_tokens=100, total_tokens=1_100)
    return LLMResponse(
        content=content,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        cost=CostRecord(
            model="qwen3.7-flash",
            usage=usage,
            cost_cny=0.001,
            pricing_tier="tier_32k",
            latency_ms=10,
        ),
        model="qwen3.7-flash",
    )


class HappyLLM:
    """脚本化 LLM：explore → plan → fix（打补丁）→ 收尾。"""

    def __init__(self) -> None:
        self._script = [
            _response(content="根因：calc.py 的 add 用了减号。"),
            _response(content="计划：把 add 的减号改成加号。"),
            _response(
                tool_calls=[
                    ToolCall(
                        id="fix-1",
                        name="apply_patch",
                        arguments={
                            "path": "calc.py",
                            "old_content": FIX_OLD,
                            "new_content": FIX_NEW,
                        },
                    )
                ]
            ),
            _response(content="已修复。"),
        ]
        self.closed = False

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if not self._script:
            raise AssertionError("脚本耗尽")
        return self._script.pop(0)

    async def aclose(self) -> None:
        self.closed = True


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def repo_path(tmp_path: Path) -> Path:
    root = tmp_path / "calcproj"
    (root / "tests").mkdir(parents=True)
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_calc.py").write_text(
        "from calc import add, sub\n"
        "\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n"
        "\n\n"
        "def test_sub():\n    assert sub(3, 1) == 2\n",
        encoding="utf-8",
    )
    (root / "conftest.py").write_text("", encoding="utf-8")

    repo = Repo.init(str(root))
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    return root


@pytest.fixture
def llm_instances() -> list[HappyLLM]:
    return []


@pytest.fixture
def client(repo_path: Path, llm_instances: list[HappyLLM], tmp_path: Path) -> TestClient:
    settings, models_config = load_settings(
        REPO_ROOT / "config" / "models.yaml", require_api_key=False
    )
    settings.workspace_root = tmp_path / "workspaces"
    # 这些测试验证 API 行为与编排逻辑，不验证容器隔离（有专门的集成测试）。
    # 显式设 local，避免隐式依赖 Docker daemon 与环境默认配置。
    settings.execution_backend = "local"

    def factory() -> Any:
        instance = HappyLLM()
        llm_instances.append(instance)
        return instance

    app = create_app(
        settings=settings,
        models_config=models_config,
        store=InMemoryTaskStore(),
        llm_factory=factory,
        configure_logs=False,
    )
    return TestClient(app)


def create_payload(repo_path: Path, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "local_path": str(repo_path),
        "issue": "add(1, 2) 应该返回 3，但实际返回 -1",
    }
    payload.update(overrides)
    return payload


# ------------------------------------------------------------------ 健康检查
class TestHealth:
    def test_health(self, client: TestClient) -> None:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


# ------------------------------------------------------------------ 创建：成功
class TestCreateTask:
    def test_returns_202_and_task(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))

        assert response.status_code == 202
        body = response.json()
        assert body["task_id"]
        assert body["issue"].startswith("add(1, 2)")
        assert body["links"]["self"] == f"/api/v1/tasks/{body['task_id']}"
        assert body["links"]["diff"].endswith("/diff")
        assert body["links"]["report"].endswith("/report")
        assert body["links"]["events"].endswith("/events")

    def test_background_task_runs_to_completion(self, client: TestClient, repo_path: Path) -> None:
        """BackgroundTasks 在响应后同步执行，因此可以断言最终状态。"""
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        detail = client.get(f"/api/v1/tasks/{task_id}").json()
        assert detail["status"] == "reviewing"
        assert detail["stop_reason"] == "completed"
        assert detail["iterations"] == 1
        assert "add" in detail["explore_conclusion"]
        assert "减号" in detail["plan"]

    def test_patch_actually_applied(self, client: TestClient, repo_path: Path) -> None:
        client.post("/api/v1/tasks", json=create_payload(repo_path))
        content = (repo_path / "calc.py").read_text(encoding="utf-8")
        assert "return a + b" in content

    def test_user_repo_not_deleted(self, client: TestClient, repo_path: Path) -> None:
        """安全红线：任务结束不得删除用户本地仓库。"""
        client.post("/api/v1/tasks", json=create_payload(repo_path))
        assert repo_path.exists()
        assert (repo_path / "calc.py").exists()

    def test_llm_client_closed(
        self, client: TestClient, repo_path: Path, llm_instances: list
    ) -> None:
        client.post("/api/v1/tasks", json=create_payload(repo_path))
        assert llm_instances
        assert all(instance.closed for instance in llm_instances)

    def test_iteration_details_exposed(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        detail = client.get(f"/api/v1/tasks/{task_id}").json()
        assert len(detail["iteration_details"]) == 1
        item = detail["iteration_details"][0]
        assert item["index"] == 1
        assert item["patches_applied"] == 1
        assert item["tests_passed"] is True
        assert item["changed_files"] == ["calc.py"]

    def test_budget_recorded(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        detail = client.get(f"/api/v1/tasks/{task_id}").json()
        assert detail["budget"]["llm_calls"] == 4
        assert detail["budget"]["cost_metric_available"] is True


# ------------------------------------------------------------------ 创建：校验
class TestCreateValidation:
    def test_missing_issue(self, client: TestClient, repo_path: Path) -> None:
        payload = create_payload(repo_path)
        del payload["issue"]
        response = client.post("/api/v1/tasks", json=payload)

        assert response.status_code == 422
        body = response.json()
        assert body["error_code"] == "validation_error"
        assert "issue" in body["message"]

    def test_issue_too_short(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path, issue="太短"))
        assert response.status_code == 422
        assert "issue" in response.json()["message"]

    def test_no_source(self, client: TestClient) -> None:
        response = client.post("/api/v1/tasks", json={"issue": "一个足够长的问题描述"})
        assert response.status_code == 422
        assert "二选一" in response.json()["message"]

    def test_both_sources(self, client: TestClient, repo_path: Path) -> None:
        response = client.post(
            "/api/v1/tasks",
            json=create_payload(repo_path, repo_url="https://github.com/octocat/Hello-World"),
        )
        assert response.status_code == 422
        assert "二选一" in response.json()["message"]

    @pytest.mark.parametrize(
        "bad_url",
        [
            "git@github.com:owner/repo.git",
            "ssh://git@github.com/owner/repo.git",
            "file:///tmp/repo",
            "http://github.com/owner/repo",
            "https://github.com/only-owner",
            "https://user:pass@github.com/owner/repo",
        ],
    )
    def test_rejected_repo_url_forms(self, client: TestClient, bad_url: str) -> None:
        """D21：只接受公开 HTTPS，不接受 SSH / 本地 / 内嵌凭据。"""
        response = client.post(
            "/api/v1/tasks",
            json={"repo_url": bad_url, "issue": "一个足够长的问题描述"},
        )
        assert response.status_code == 422, f"{bad_url} 应被拒绝"
        assert response.json()["error_code"] == "validation_error"

    def test_valid_https_url_accepted(self, client: TestClient) -> None:
        """合法 URL 通过校验（任务会因无网络失败，但 422 不该出现）。"""
        response = client.post(
            "/api/v1/tasks",
            json={
                "repo_url": "https://github.com/octocat/Hello-World",
                "issue": "一个足够长的问题描述",
            },
        )
        assert response.status_code == 202

    @pytest.mark.parametrize("field", ["token", "password", "ssh_key", "credentials"])
    def test_credential_fields_rejected(
        self, client: TestClient, repo_path: Path, field: str
    ) -> None:
        """D21：API 不提供任何凭据字段，出现即 422（而非静默忽略）。"""
        response = client.post("/api/v1/tasks", json=create_payload(repo_path, **{field: "secret"}))
        assert response.status_code == 422
        assert field in response.json()["message"]

    def test_unknown_field_rejected(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path, unexpected="x"))
        assert response.status_code == 422

    def test_max_iterations_out_of_range(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path, max_iterations=99))
        assert response.status_code == 422

    def test_budget_exceeds_hard_limit(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path, budget_cny=10_000.0))
        assert response.status_code == 422
        assert response.json()["detail"]["error_code"] == "budget_exceeds_hard_limit"

    def test_unknown_model_rejected(self, client: TestClient, repo_path: Path) -> None:
        response = client.post(
            "/api/v1/tasks", json=create_payload(repo_path, model="不存在的模型")
        )
        assert response.status_code == 422
        assert response.json()["detail"]["error_code"] == "unknown_model"

    def test_validation_error_includes_trace_id(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/tasks", json={"issue": "x"}, headers={TRACE_HEADER: "trace-abc"}
        )
        assert response.status_code == 422
        assert response.json()["trace_id"] == "trace-abc"


# ------------------------------------------------------------------ trace_id
class TestTraceId:
    def test_generated_when_absent(self, client: TestClient) -> None:
        response = client.get("/health")
        assert response.status_code == 200

        response = client.get("/api/v1/tasks")
        assert TRACE_HEADER in response.headers
        assert response.headers[TRACE_HEADER]

    def test_echoed_when_provided(self, client: TestClient) -> None:
        response = client.get("/api/v1/tasks", headers={TRACE_HEADER: "my-trace-1"})
        assert response.headers[TRACE_HEADER] == "my-trace-1"

    def test_stored_on_task(self, client: TestClient, repo_path: Path) -> None:
        response = client.post(
            "/api/v1/tasks",
            json=create_payload(repo_path),
            headers={TRACE_HEADER: "trace-xyz"},
        )
        assert response.headers[TRACE_HEADER] == "trace-xyz"
        assert response.json()["trace_id"] == "trace-xyz"

    def test_unsafe_trace_id_replaced(self, client: TestClient) -> None:
        """含非法字符的 trace_id 会被替换，避免日志注入。"""
        response = client.get("/api/v1/tasks", headers={TRACE_HEADER: "bad\nvalue"})
        assert response.headers[TRACE_HEADER] != "bad\nvalue"

    def test_overlong_trace_id_truncated(self, client: TestClient) -> None:
        response = client.get("/api/v1/tasks", headers={TRACE_HEADER: "a" * 200})
        assert len(response.headers[TRACE_HEADER]) <= 64


# ------------------------------------------------------------------ 查询
class TestQueries:
    def test_list_empty(self, client: TestClient) -> None:
        response = client.get("/api/v1/tasks")
        assert response.status_code == 200
        assert response.json() == []

    def test_list_after_create(self, client: TestClient, repo_path: Path) -> None:
        client.post("/api/v1/tasks", json=create_payload(repo_path))
        response = client.get("/api/v1/tasks")
        assert len(response.json()) == 1

    def test_get_unknown_task_404(self, client: TestClient) -> None:
        response = client.get("/api/v1/tasks/nonexistent")
        assert response.status_code == 404
        assert response.json()["detail"]["error_code"] == "task_not_found"

    def test_diff_endpoint(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        diff = client.get(f"/api/v1/tasks/{task_id}/diff")
        assert diff.status_code == 200
        body = diff.json()
        assert "return a + b" in body["diff"]
        assert "calc.py" in body["changed_files"]

    def test_report_endpoint(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        report = client.get(f"/api/v1/tasks/{task_id}/report")
        assert report.status_code == 200
        assert "修复报告" in report.json()["markdown"]

    def test_diff_unknown_task_404(self, client: TestClient) -> None:
        assert client.get("/api/v1/tasks/nope/diff").status_code == 404

    def test_report_unknown_task_404(self, client: TestClient) -> None:
        assert client.get("/api/v1/tasks/nope/report").status_code == 404


# ------------------------------------------------------------------ 事件
class TestEvents:
    def test_events_returned_in_seq_order(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        events = client.get(f"/api/v1/tasks/{task_id}/events").json()
        seqs = [e["seq"] for e in events["events"]]
        assert seqs == sorted(seqs)
        assert events["next_seq"] == seqs[-1]

    def test_events_contain_lifecycle_types(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        events = client.get(f"/api/v1/tasks/{task_id}/events").json()
        types = {e["event_type"] for e in events["events"]}
        for expected in ("task.created", "phase.started", "llm.request", "tool.call", "agent.stop"):
            assert expected in types, f"缺少事件 {expected}"

    def test_incremental_fetch(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        first = client.get(f"/api/v1/tasks/{task_id}/events?limit=3").json()
        assert len(first["events"]) == 3
        assert first["has_more"] is True

        second = client.get(
            f"/api/v1/tasks/{task_id}/events", params={"after_seq": first["next_seq"]}
        ).json()
        assert all(e["seq"] > first["next_seq"] for e in second["events"])

    def test_after_seq_beyond_end_returns_empty(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]

        events = client.get(f"/api/v1/tasks/{task_id}/events?after_seq=99999").json()
        assert events["events"] == []
        assert events["has_more"] is False

    def test_events_carry_trace_id(self, client: TestClient, repo_path: Path) -> None:
        response = client.post(
            "/api/v1/tasks",
            json=create_payload(repo_path),
            headers={TRACE_HEADER: "trace-ev"},
        )
        task_id = response.json()["task_id"]

        events = client.get(f"/api/v1/tasks/{task_id}/events").json()
        assert any(e["trace_id"] for e in events["events"])

    def test_negative_after_seq_rejected(self, client: TestClient, repo_path: Path) -> None:
        response = client.post("/api/v1/tasks", json=create_payload(repo_path))
        task_id = response.json()["task_id"]
        assert client.get(f"/api/v1/tasks/{task_id}/events?after_seq=-1").status_code == 422


# ------------------------------------------------------------------ 失败路径
class TestFailurePaths:
    def test_nonexistent_local_path_fails_task(self, client: TestClient, tmp_path: Path) -> None:
        """后台任务失败要写进 record，不抛异常。"""
        response = client.post(
            "/api/v1/tasks",
            json=create_payload(tmp_path / "does-not-exist"),
        )
        task_id = response.json()["task_id"]

        detail = client.get(f"/api/v1/tasks/{task_id}").json()
        assert detail["status"] == "failed"
        assert detail["error"]

    def test_failed_task_still_returns_empty_diff(self, client: TestClient, tmp_path: Path) -> None:
        """「还没产出 diff」与「任务不存在」是两种状态——前者返回 200 空 diff。"""
        response = client.post("/api/v1/tasks", json=create_payload(tmp_path / "nope"))
        task_id = response.json()["task_id"]

        diff = client.get(f"/api/v1/tasks/{task_id}/diff")
        assert diff.status_code == 200
        assert diff.json()["diff"] == ""

    def test_llm_factory_error_recorded(self, repo_path: Path, tmp_path: Path) -> None:
        settings, models_config = load_settings(
            REPO_ROOT / "config" / "models.yaml", require_api_key=False
        )
        settings.workspace_root = tmp_path / "ws"

        def broken_factory() -> Any:
            raise RuntimeError("模型客户端初始化失败")

        app = create_app(
            settings=settings,
            models_config=models_config,
            store=InMemoryTaskStore(),
            llm_factory=broken_factory,
            configure_logs=False,
        )
        with TestClient(app) as c:
            response = c.post("/api/v1/tasks", json=create_payload(repo_path))
            task_id = response.json()["task_id"]
            detail = c.get(f"/api/v1/tasks/{task_id}").json()

        assert detail["status"] == "failed"
        assert "模型客户端初始化失败" in detail["error"]
