"""任务路由。

**Phase 1 是同步执行 + BackgroundTasks**：``POST /tasks`` 立即返回 202，
任务在后台跑。这不是最终形态（Phase 3 换成队列 + 独立 worker），
但接口契约先定下来，后续替换实现不影响调用方。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response, status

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
    response: Response,
    store: Annotated[TaskStore, Depends(get_store)],
    settings: Annotated[Settings, Depends(get_settings)],
    models_config: Annotated[ModelsConfig, Depends(get_models_config)],
    llm_factory: Annotated[LLMFactory, Depends(get_llm_factory)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> TaskResponse:
    """创建任务并立即返回（后台执行）。"""
    response.headers[TRACE_HEADER] = trace_id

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
    store: Annotated[TaskStore, Depends(get_store)],
    trace_id: Annotated[str, Depends(get_trace_id)],
) -> list[TaskResponse]:
    """列出全部任务（按创建时间倒序）。"""
    response.headers[TRACE_HEADER] = trace_id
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
