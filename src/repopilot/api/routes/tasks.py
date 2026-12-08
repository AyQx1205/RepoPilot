"""任务路由。

**Phase 1 是同步执行 + BackgroundTasks**：``POST /tasks`` 立即返回 202，
任务在后台跑。这不是最终形态（Phase 3 换成队列 + 独立 worker），
但接口契约先定下来，后续替换实现不影响调用方。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response, status

from repopilot.api.deps import (
    LLMFactory,
    get_llm_factory,
    get_models_config,
    get_settings,
    get_store,
    get_task_dep,
    get_trace_id,
)
from repopilot.api.schemas import (
    CreateTaskRequest,
    DiffResponse,
    EventListResponse,
    EventResponse,
    IterationResponse,
    ReportResponse,
    TaskDetailResponse,
    TaskResponse,
)
from repopilot.api.store import TRACE_HEADER, TaskRecord, TaskStore, new_task_id
from repopilot.config import ModelsConfig, Settings
from repopilot.domain.types import TaskStatus
from repopilot.logging import bind_trace_id, clear_trace_id, get_logger
from repopilot.orchestrator.pipeline import PipelineConfig, TaskPipeline, TaskResult

__all__ = ["router"]

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"])


def _links(task_id: str) -> dict[str, str]:
    base = f"/api/v1/tasks/{task_id}"
    return {
        "self": base,
        "diff": f"{base}/diff",
        "report": f"{base}/report",
        "events": f"{base}/events",
    }


def _to_response(record: TaskRecord) -> TaskResponse:
    result: TaskResult | None = record.result
    return TaskResponse(
        task_id=record.task_id,
        status=record.status,
        stop_reason=str(result.stop_reason) if result else None,
        repo_url=record.request.repo_url,
        local_path=record.request.local_path,
        issue=record.request.issue,
        created_at=record.created_at,
        updated_at=record.updated_at,
        trace_id=record.trace_id,
        iterations=len(result.iterations) if result else 0,
        incomplete_note=result.incomplete_note if result else "",
        error=record.error or (result.error if result else None),
        budget=result.budget_snapshot if result else {},
        links=_links(record.task_id),
    )


def _to_detail(record: TaskRecord) -> TaskDetailResponse:
    base = _to_response(record)
    result: TaskResult | None = record.result
    details: list[IterationResponse] = []
    explore_conclusion = ""
    plan = ""

    if result is not None:
        if result.explore is not None:
            explore_conclusion = result.explore.conclusion
        if result.plan is not None:
            plan = result.plan.plan
        details = [
            IterationResponse(
                index=item.index,
                patches_applied=item.fix.patches_applied,
                patches_rejected=item.fix.patches_rejected,
                changed_files=item.fix.changed_files,
                tests_passed=item.verify.passed,
                exit_code=item.verify.exit_code,
                tests_total=item.verify.tests_total,
                tests_passed_count=item.verify.tests_passed,
                tests_failed_count=item.verify.tests_failed,
                failures=item.verify.failures,
            )
            for item in result.iterations
        ]

    return TaskDetailResponse(
        **base.model_dump(),
        explore_conclusion=explore_conclusion,
        plan=plan,
        iteration_details=details,
    )


# ------------------------------------------------------------------ 创建
@router.post(
    "",
    response_model=TaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="创建修复任务",
)
async def create_task(
    payload: CreateTaskRequest,
    background: BackgroundTasks,
    request: Request,
    response: Response,
    store: Annotated[TaskStore, Depends(get_store)],
    settings: Annotated[Settings, Depends(get_settings)],
    models_config: Annotated[ModelsConfig, Depends(get_models_config)],
    llm_factory: Annotated[LLMFactory, Depends(get_llm_factory)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> TaskResponse:
    """创建任务并立即返回。

    队列模式（生产）：写 PostgreSQL + Redis 入队，Worker 独立进程消费。
    无队列（测试）：保持 Phase 1 的 BackgroundTasks 行为，接口契约不变。
    """
    response.headers[TRACE_HEADER] = trace_id
    # 队列从 app.state 取，不用 Depends——FastAPI 对 Annotated[Any | None,
    # Depends(...)] 会当成可选查询参数解析，导致队列模式静默失效。
    queue = getattr(request.app.state, "queue", None)

    # 预算不能超过配置硬上限——这是防止「调用方传个天文数字把账单打爆」
    limit = payload.budget_cny or models_config.budget.task_default_cny
    hard_limit = models_config.budget.task_hard_limit_cny
    if limit > hard_limit:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=422,
            detail={
                "error_code": "budget_exceeds_hard_limit",
                "message": f"budget_cny={limit} 超过硬上限 {hard_limit}",
            },
        )

    if payload.model is not None:
        try:
            models_config.get_model(payload.model)
        except Exception as exc:  # ConfigError
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail={"error_code": "unknown_model", "message": str(exc)},
            ) from exc

    task_id = new_task_id()
    record = TaskRecord(
        task_id=task_id,
        request=payload,
        status=TaskStatus.PENDING,
        trace_id=trace_id,
    )
    if queue is not None:
        # 队列模式：任务状态由 PostgreSQL 权威保管，Redis 只发唤醒信号。
        # 这一步只有两次短 IO，不含任何 Agent 执行——响应时间可稳定 < 200ms。
        from repopilot.domain.types import utc_now
        from repopilot.infra.store import PostgresTaskStore, TaskSnapshot

        snapshot = TaskSnapshot(
            task_id=task_id,
            repo_url=payload.repo_url,
            local_path=payload.local_path,
            issue=payload.issue,
            status=TaskStatus.PENDING,
            config_snapshot={
                "model": payload.model,
                "trace_id": trace_id,
                "prompt_version": "v1.0.0",
                # local_path 存在快照里：repo_url 字段只放公开仓库 HTTPS URL。
                "local_path": payload.local_path,
            },
            budget_cny=limit,
            max_iterations=payload.max_iterations,
            current_run_id=None,
            failure_reason=None,
            trace_id=trace_id,
            created_at=utc_now(),
            updated_at=utc_now(),
            finished_at=None,
        )
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise RuntimeError("队列模式必须注入 db")
        pg_store = PostgresTaskStore(db)
        await pg_store.create(snapshot)
        # pending → queued 后入队，顺序不能反：先入队会让 Worker 在
        # 状态还是 pending 时来认领，claim 失败导致任务永远不被执行。
        await pg_store.transition(task_id, expected=TaskStatus.PENDING, new=TaskStatus.QUEUED)
        await queue.enqueue(task_id)
        # 响应体来自内存 record，同步状态避免返回 pending 与库中 queued 不一致
        record.status = TaskStatus.QUEUED
        # 响应体来自内存 record，同步状态避免返回 pending 与库中 queued 不一致
        record.status = TaskStatus.QUEUED
        logger.info(
            "task_queued",
            task_id=task_id,
            trace_id=trace_id,
            repo_url=payload.repo_url,
        )
    else:
        store.create(record)
        background.add_task(
            run_task,
            record=record,
            store=store,
            settings=settings,
            models_config=models_config,
            llm_factory=llm_factory,
            budget_cny=limit,
        )

    logger.info(
        "task_created",
        task_id=task_id,
        trace_id=trace_id,
        repo_url=payload.repo_url,
        local_path=payload.local_path,
        budget_cny=limit,
    )
    return _to_response(record)


# ------------------------------------------------------------------ 查询
@router.get("", response_model=list[TaskResponse], summary="列出任务")
async def list_tasks(
    response: Response,
    request: Request,
    store: Annotated[TaskStore, Depends(get_store)],
    trace_id: Annotated[str, Depends(get_trace_id)],
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[TaskResponse]:
    """列出任务（按创建时间倒序，支持分页）。"""
    response.headers[TRACE_HEADER] = trace_id
    if getattr(request.app.state, "queue", None) is not None:
        from repopilot.api.deps import _snapshot_to_record
        from repopilot.infra.store import PostgresTaskStore

        db = getattr(request.app.state, "db", None)
        if db is None:
            raise RuntimeError("队列模式必须注入 db")
        snapshots = await PostgresTaskStore(db).list(limit=limit, offset=offset)
        return [_to_response(_snapshot_to_record(s)) for s in snapshots]
    return [_to_response(record) for record in store.list()]


@router.get("/{task_id}", response_model=TaskDetailResponse, summary="查询任务详情")
async def get_task(
    response: Response,
    record: Annotated[TaskRecord, Depends(get_task_dep)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> TaskDetailResponse:
    """查询任务详情（含各阶段产物）。"""
    response.headers[TRACE_HEADER] = trace_id
    return _to_detail(record)


@router.get("/{task_id}/diff", response_model=DiffResponse, summary="查询任务 diff")
async def get_task_diff(
    response: Response,
    record: Annotated[TaskRecord, Depends(get_task_dep)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> DiffResponse:
    """查询任务产生的 diff。

    任务未完成时返回空 diff——**不返回 404**，因为「还没产出 diff」
    与「任务不存在」是两种不同状态。
    """
    response.headers[TRACE_HEADER] = trace_id
    result: TaskResult | None = record.result
    if result is None or result.report is None:
        return DiffResponse(task_id=record.task_id, diff="", changed_files=[], status_summary="")
    return DiffResponse(
        task_id=record.task_id,
        diff=result.report.diff,
        changed_files=result.report.changed_files,
        status_summary=result.report.status_summary,
    )


@router.get("/{task_id}/report", response_model=ReportResponse, summary="查询任务报告")
async def get_task_report(
    response: Response,
    record: Annotated[TaskRecord, Depends(get_task_dep)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> ReportResponse:
    """查询任务的 Markdown 报告。"""
    response.headers[TRACE_HEADER] = trace_id
    result: TaskResult | None = record.result
    markdown = result.report.markdown if result and result.report else ""
    return ReportResponse(task_id=record.task_id, markdown=markdown)


@router.get("/{task_id}/events", response_model=EventListResponse, summary="查询任务事件")
async def get_task_events(
    response: Response,
    record: Annotated[TaskRecord, Depends(get_task_dep)],
    trace_id: Annotated[str, Depends(get_trace_id)],
    after_seq: Annotated[int, Query(ge=0, description="只返回 seq 大于该值的事件")] = 0,
    limit: Annotated[int, Query(ge=1, le=1000, description="最多返回条数")] = 200,
) -> EventListResponse:
    """增量拉取事件。

    ``seq`` 单调递增，前端据此增量拉取，也能检测事件丢失。
    """
    response.headers[TRACE_HEADER] = trace_id
    events = [e for e in record.recorder.events(record.task_id) if e.seq > after_seq]
    page = events[:limit]
    next_seq = page[-1].seq if page else after_seq
    return EventListResponse(
        task_id=record.task_id,
        events=[
            EventResponse(
                seq=e.seq,
                event_type=str(e.event_type),
                phase=str(e.phase) if e.phase else None,
                iteration=e.iteration,
                trace_id=e.trace_id,
                payload=e.payload,
                created_at=e.created_at,
            )
            for e in page
        ],
        next_seq=next_seq,
        has_more=len(events) > len(page),
    )


@router.post("/{task_id}/cancel", status_code=status.HTTP_202_ACCEPTED, summary="取消任务")
async def cancel_task(
    response: Response,
    task_id: str,
    request: Request,
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> dict[str, str]:
    """协作式取消：写 Redis 标志，Worker 下一步开头检查后优雅退出。

    **不 kill -9**：强杀会留下不一致的 workspace 与容器状态。
    """
    response.headers[TRACE_HEADER] = trace_id
    queue = getattr(request.app.state, "queue", None)
    if queue is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "cancel_requires_queue",
                "message": "取消功能需要队列模式（生产配置）",
            },
        )
    await queue.request_cancel(task_id)
    logger.warning("cancel_requested_via_api", task_id=task_id, trace_id=trace_id)
    return {"task_id": task_id, "status": "cancel_requested"}


@router.post("/{task_id}/approve", summary="人工批准修复结果")
async def approve_task(
    response: Response,
    task_id: str,
    request: Request,
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> dict[str, str]:
    """``reviewing → completed``。高风险操作必须人工确认，这是状态机唯一出口。"""
    response.headers[TRACE_HEADER] = trace_id
    from fastapi import HTTPException

    from repopilot.infra.store import PostgresTaskStore

    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(
            status_code=400,
            detail={"error_code": "review_requires_db", "message": "审核需要队列模式"},
        )
    store = PostgresTaskStore(db)
    if not await store.transition(task_id, expected=TaskStatus.REVIEWING, new=TaskStatus.COMPLETED):
        current = await store.get(task_id)
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "invalid_status_for_approve",
                "message": f"当前状态 {current.status.value if current else 'unknown'}，只有 reviewing 可批准",
            },
        )
    logger.info("task_approved", task_id=task_id, trace_id=trace_id)
    return {"task_id": task_id, "status": "completed"}


@router.post("/{task_id}/reject", summary="人工驳回并要求重跑")
async def reject_task(
    response: Response,
    task_id: str,
    request: Request,
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> dict[str, str]:
    """``reviewing → queued``，产生新的 attempt 而非复用旧结果。"""
    response.headers[TRACE_HEADER] = trace_id
    from fastapi import HTTPException

    from repopilot.infra.store import PostgresTaskStore

    db = getattr(request.app.state, "db", None)
    queue = getattr(request.app.state, "queue", None)
    if db is None or queue is None:
        raise HTTPException(
            status_code=400,
            detail={"error_code": "review_requires_db", "message": "审核需要队列模式"},
        )
    store = PostgresTaskStore(db)
    if not await store.transition(task_id, expected=TaskStatus.REVIEWING, new=TaskStatus.QUEUED):
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "invalid_status_for_reject",
                "message": "只有 reviewing 状态可驳回",
            },
        )
    await queue.clear_dedup(task_id)
    await queue.enqueue(task_id)
    logger.warning("task_rejected", task_id=task_id, trace_id=trace_id)
    return {"task_id": task_id, "status": "queued"}


# ------------------------------------------------------------------ 后台执行
async def run_task(
    *,
    record: TaskRecord,
    store: TaskStore,
    settings: Settings,
    models_config: ModelsConfig,
    llm_factory: LLMFactory,
    budget_cny: float,
) -> None:
    """后台执行任务。

    **绝不抛异常**：后台任务抛异常只会进日志，调用方拿不到任何信息。
    所有失败都写进 ``record.error`` 与 ``record.status``。
    """
    from pathlib import Path

    from repopilot.context.assembler import ContextAssembler
    from repopilot.exceptions import RepoPilotError
    from repopilot.orchestrator.pipeline import build_workspace
    from repopilot.runtime.budget import Budget
    from repopilot.tools.registry import build_default_registry

    task_id = record.task_id
    bind_trace_id(record.trace_id or task_id)
    record.touch(TaskStatus.RUNNING)

    workspace: Any | None = None
    llm: Any | None = None
    container_manager: Any | None = None
    container_handle: Any | None = None
    try:
        workspace = build_workspace(
            repo_url=record.request.repo_url,
            local_path=Path(record.request.local_path) if record.request.local_path else None,
            workspace_root=settings.workspace_root,
            task_id=task_id,
        )
        record.workspace = workspace

        # Phase 2：Docker 执行隔离。
        # **绝不静默降级**：配置选了 docker 但容器起不来就直接失败，
        # 否则用户会以为测试跑在隔离环境里，实际却在宿主机执行仓库代码。
        tool_extra: dict[str, Any] = {"test_timeout_s": settings.test_timeout_s}
        if settings.execution_backend == "docker":
            from repopilot.workspace.docker import ContainerManager, DockerExecutor
            from repopilot.workspace.execution import ExecutionBackend

            backend = ExecutionBackend(
                backend="docker",
                image=settings.executor_image,
                memory_mb=settings.container_memory_mb,
                cpus=settings.container_cpus,
                timeout_s=settings.test_timeout_s,
            )
            container_manager = ContainerManager(backend)
            container_handle = container_manager.create(task_id, workspace.root)
            tool_extra["executor"] = DockerExecutor(container_handle)
            logger.info(
                "task_execution_isolated",
                task_id=task_id,
                container_id=container_handle.container_id,
                image=backend.image,
            )
        else:
            logger.warning(
                "task_execution_not_isolated",
                task_id=task_id,
                reason="execution_backend=local（测试代码在宿主机执行）",
            )

        budget = Budget(
            limit_cny=budget_cny,
            tier_warn_tokens=models_config.budget.tier_breach_warn_input_tokens,
        )
        llm = llm_factory()
        pipeline = TaskPipeline(
            llm=llm,
            registry=build_default_registry(),
            recorder=record.recorder,
            budget=budget,
            assembler=ContextAssembler(models_config.context),
            config=PipelineConfig(
                max_iterations=record.request.max_iterations,
                model_override=record.request.model,
            ),
        )

        result = await pipeline.run(
            task_id=task_id,
            issue=record.request.issue,
            workspace=workspace,
            trace_id=record.trace_id,
            tool_extra=tool_extra,
        )
        record.result = result
        record.touch(result.status)
    except RepoPilotError as exc:
        record.error = exc.message
        record.touch(TaskStatus.FAILED)
        logger.error("task_failed", task_id=task_id, error_code=exc.code, message=exc.message)
    except Exception as exc:  # 后台任务兜底：不能让异常逃逸
        record.error = f"未预期错误：{type(exc).__name__}: {exc}"
        record.touch(TaskStatus.FAILED)
        logger.exception("task_unexpected_error", task_id=task_id)
    finally:
        if llm is not None:
            try:
                await llm.aclose()
            except Exception:
                logger.warning("llm_close_failed", task_id=task_id)
        # 顺序很重要：先删容器（里面可能还在跑测试），再删工作目录。
        if container_handle is not None and container_manager is not None:
            try:
                await asyncio.to_thread(container_manager.remove, container_handle)
            except Exception:
                logger.warning("container_cleanup_failed", task_id=task_id)
        if workspace is not None:
            try:
                workspace.cleanup()
            except Exception:
                logger.warning("workspace_cleanup_failed", task_id=task_id)
        clear_trace_id()
