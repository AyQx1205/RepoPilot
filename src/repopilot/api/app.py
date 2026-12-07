"""FastAPI 应用工厂。

**为什么用工厂而不是模块级 ``app = FastAPI()``**：模块级实例会让测试无法
注入假依赖（假 LLM、内存存储），只能靠 monkeypatch 改全局状态——
项目明确禁止用全局变量共享状态。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from repopilot.api.deps import LLMFactory
from repopilot.api.routes.tasks import router as tasks_router
from repopilot.api.store import TRACE_HEADER, InMemoryTaskStore, TaskStore
from repopilot.config import ModelsConfig, Settings, load_settings
from repopilot.exceptions import RepoPilotError
from repopilot.logging import configure_logging, get_logger

__all__ = ["create_app"]

logger = get_logger(__name__)

API_PREFIX = "/api/v1"


def _default_llm_factory(settings: Settings, models_config: ModelsConfig) -> LLMFactory:
    """默认 LLM 工厂：每个任务一个客户端实例。"""

    def factory() -> Any:
        from repopilot.llm.openai_compatible import OpenAICompatibleClient

        api_key = settings.dashscope_api_key
        if api_key is None:
            raise RepoPilotError(
                "缺少 DASHSCOPE_API_KEY",
                code="api_key_missing",
                hint="复制 .env.example 为 .env 并填入百炼 API Key",
            )
        return OpenAICompatibleClient(
            models_config,
            api_key=api_key.get_secret_value(),
            base_url_override=settings.llm_base_url,
        )

    return factory


def create_app(
    *,
    settings: Settings | None = None,
    models_config: ModelsConfig | None = None,
    store: TaskStore | None = None,
    llm_factory: LLMFactory | None = None,
    queue: Any | None = None,
    db: Any | None = None,
    configure_logs: bool = True,
) -> FastAPI:
    """创建 FastAPI 应用。

    Args:
        settings: 运行时设置；省略则从环境变量加载。
        models_config: 模型配置；省略则从 ``config/models.yaml`` 加载。
        store: 任务存储；省略则用内存实现。
        llm_factory: LLM 客户端工厂；省略则用真实百炼客户端。
        queue: Redis 任务队列。注入后创建任务走「入队 + 独立 Worker」模式；
            不注入则保持 Phase 1 的 BackgroundTasks 行为（测试用）。
        db: 队列模式下的 PostgreSQL 句柄，与 queue 必须同时提供。
        configure_logs: 是否配置日志（测试可关闭以免污染输出）。
    """
    if settings is None or models_config is None:
        loaded_settings, loaded_models = load_settings(require_api_key=False)
        settings = settings or loaded_settings
        models_config = models_config or loaded_models

    if configure_logs:
        configure_logging(level=settings.log_level, fmt=settings.log_format)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Phase 2：启动时清理上次进程遗留的孤儿容器。
        # 失败不阻止 API 启动——可能用户就是想用 local 模式，
        # 但必须留下明确的告警事件，不能静默。
        if settings.execution_backend == "docker":
            try:
                import asyncio

                from repopilot.workspace.docker import ContainerManager
                from repopilot.workspace.execution import ExecutionBackend

                manager = ContainerManager(
                    ExecutionBackend(
                        backend="docker",
                        image=settings.executor_image,
                        memory_mb=settings.container_memory_mb,
                        cpus=settings.container_cpus,
                    )
                )
                cleaned = await asyncio.to_thread(manager.remove_orphans)
                if cleaned:
                    logger.warning("startup_orphans_cleaned", count=cleaned)
            except Exception as exc:
                logger.warning(
                    "startup_orphan_scan_failed",
                    error=f"{type(exc).__name__}: {exc}",
                    hint="Docker 不可用；如需 local 模式设 REPOPILOT_EXECUTION_BACKEND=local",
                )

        logger.info(
            "api_started",
            default_model=models_config.default_model,
            task_budget_cny=models_config.budget.task_default_cny,
            execution_backend=settings.execution_backend,
        )
        yield
        logger.info("api_stopped")

    app = FastAPI(
        title="RepoPilot",
        version="0.1.0",
        description="仓库级代码理解、问题诊断与自动修复 Agent",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.models_config = models_config
    app.state.store = store or InMemoryTaskStore()
    app.state.llm_factory = llm_factory or _default_llm_factory(settings, models_config)
    if (queue is None) != (db is None):
        raise ValueError("队列模式必须同时注入 queue 与 db")
    app.state.queue = queue
    app.state.db = db

    app.include_router(tasks_router)
    _register_exception_handlers(app)

    @app.get("/health", tags=["system"], summary="健康检查")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": app.version}

    return app


def _register_exception_handlers(app: FastAPI) -> None:
    """统一错误响应格式。

    **422 必须给出明确错误信息**（项目验证要求）：FastAPI 默认的
    ``{"detail": [...]}`` 对调用方不够友好，这里补上 trace_id 与摘要。
    """

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        trace_id = request.headers.get(TRACE_HEADER)
        errors = exc.errors()
        summary = "; ".join(
            f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg', '')}"
            for err in errors[:5]
        )
        return JSONResponse(
            status_code=422,
            content={
                "error_code": "validation_error",
                "message": summary or "请求参数校验失败",
                "details": {"errors": _safe_errors(errors)},
                "trace_id": trace_id,
            },
            headers={TRACE_HEADER: trace_id} if trace_id else None,
        )

    @app.exception_handler(RepoPilotError)
    async def _domain_handler(request: Request, exc: RepoPilotError) -> JSONResponse:
        trace_id = request.headers.get(TRACE_HEADER)
        status_code = 400 if exc.category.value == "business" else 500
        return JSONResponse(
            status_code=status_code,
            content={
                "error_code": exc.code,
                "message": exc.message,
                "details": exc.details,
                "trace_id": trace_id,
            },
        )


def _safe_errors(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """把 pydantic 错误转成可 JSON 序列化的结构（去掉不可序列化的 ctx）。"""
    safe: list[dict[str, Any]] = []
    for err in list(errors)[:20]:
        if not isinstance(err, dict):
            continue
        safe.append(
            {
                "loc": [str(x) for x in err.get("loc", ())],
                "type": str(err.get("type", "")),
                "message": str(err.get("msg", "")),
            }
        )
    return safe
