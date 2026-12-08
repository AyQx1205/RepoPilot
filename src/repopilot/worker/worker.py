"""Worker 主循环：认领 → 执行 → 落库 → 清理。

**关键设计**：
1. 不重写 Agent 执行逻辑，只调用 :class:`TaskPipeline`。
2. 状态流转全部走 :class:`PostgresTaskStore` 的条件更新，并发安全。
3. 事件用 :class:`DbEventRecorder` 缓冲，在阶段边界和任务结束时 flush。
4. 取消是协作式的：每步开头检查 Redis 标志；不 kill -9，不留脏 workspace。
5. 服务重启后扫描 ``queued`` 任务重新入队；``running`` 任务标记失败
   （进程已死，无法确认现场状态，宁可显式失败也不假装成功）。
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

from repopilot.config import ModelsConfig, Settings
from repopilot.context.assembler import ContextAssembler
from repopilot.domain.types import EventType, TaskStatus
from repopilot.exceptions import RepoPilotError
from repopilot.infra.db.session import Database
from repopilot.infra.events import DbEventRecorder
from repopilot.infra.queue import CancelFlag, TaskQueue
from repopilot.infra.store import PostgresTaskStore, TaskSnapshot
from repopilot.logging import bind_trace_id, clear_trace_id, get_logger
from repopilot.orchestrator.pipeline import PipelineConfig, TaskPipeline, build_workspace
from repopilot.runtime.budget import Budget
from repopilot.tools.registry import build_default_registry
from repopilot.worker.retry import decide_retry

__all__ = ["Worker", "WorkerConfig"]

logger = get_logger(__name__)

# 把 Redis 取消标志桥接成线程事件的轮询间隔。
# 1s 足够让「取消 30 秒内生效」有 30 倍余量，且每任务只有 1 QPS。
_CANCEL_WATCH_INTERVAL_S = 1.0


def _sweep_dirs(rows: list[dict[str, object]], workspace_root: str) -> None:
    """删除 workspace_root 之下的目录；root 之外一律不删。"""
    root = Path(workspace_root).resolve()
    for row in rows:
        path = Path(str(row.get("root_path", ""))).resolve()
        if path != root and path.is_relative_to(root):
            shutil.rmtree(path, ignore_errors=True)
        else:
            logger.warning(
                "stale_workspace_outside_root",
                task_id=str(row.get("task_id")),
                path=str(path),
            )


class WorkerConfig:
    """Worker 运行参数。"""

    def __init__(
        self,
        *,
        worker_id: str,
        poll_timeout_s: float = 1.0,
        max_retries: int = 2,
        recover_interval_s: float = 5.0,
    ) -> None:
        self.worker_id = worker_id
        self.poll_timeout_s = poll_timeout_s
        self.max_retries = max_retries
        self.recover_interval_s = recover_interval_s


class Worker:
    """单个 Worker 进程/协程。多个实例可并行消费同一队列。"""

    def __init__(
        self,
        *,
        db: Database,
        queue: TaskQueue,
        settings: Settings,
        models_config: ModelsConfig,
        llm_factory: Any,
        config: WorkerConfig,
    ) -> None:
        self._db = db
        self._queue = queue
        self._settings = settings
        self._models = models_config
        self._llm_factory = llm_factory
        self._config = config
        self._store = PostgresTaskStore(db)
        self._stop = asyncio.Event()
        self._processed = 0

    @property
    def processed_count(self) -> int:
        return self._processed

    def stop(self) -> None:
        """优雅停止：不再取新任务，当前任务跑完。"""
        self._stop.set()

    async def run_forever(self) -> None:
        """主循环。用事件控制退出，不使用 ``while True``。"""
        logger.info("worker_started", worker_id=self._config.worker_id)
        last_recover = 0.0
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            task_id = await self._queue.dequeue(timeout_s=self._config.poll_timeout_s)
            if task_id is None:
                now = loop.time()
                if now - last_recover >= self._config.recover_interval_s:
                    await self.recover_orphans()
                    last_recover = now
                continue
            try:
                await self.process_task(task_id)
            except Exception:
                # 单任务失败不能掀翻 Worker 主循环
                logger.exception("worker_task_crashed", task_id=task_id)
            self._processed += 1
        logger.info("worker_stopped", worker_id=self._config.worker_id)

    # ---------------------------------------------------------------- 核心
    async def process_task(self, task_id: str) -> bool:
        """处理一个任务。返回是否执行了流水线（认领失败返回 False）。"""
        snapshot = await self._store.get(task_id)
        if snapshot is None:
            logger.warning("worker_task_not_found", task_id=task_id)
            return False

        # 认领：条件更新，两个 Worker 只有一个能成功
        if not await self._store.claim(task_id):
            logger.debug("worker_claim_lost", task_id=task_id, status=snapshot.status.value)
            return False

        trace_id = snapshot.trace_id or task_id
        bind_trace_id(trace_id)
        snapshot = await self._store.get(task_id) or snapshot
        await self._store.set_trace_id(task_id, trace_id)

        flag = CancelFlag(self._queue, task_id)
        # 阻塞中的执行器（subprocess/docker exec）看不到 asyncio，需要线程事件。
        cancel_event = threading.Event()

        async def watch_cancel() -> None:
            """轮询 Redis 取消标志并置位线程事件（跨 await 边界）。"""
            while not cancel_event.is_set():
                try:
                    if await flag.is_set():
                        cancel_event.set()
                        return
                except Exception as exc:
                    logger.warning("cancel_watch_failed", task_id=task_id, error=str(exc)[:200])
                await asyncio.sleep(_CANCEL_WATCH_INTERVAL_S)

        cancel_watcher = asyncio.create_task(watch_cancel())
        run_id = await self._store.create_run(task_id, await self._store.next_attempt(task_id))
        recorder = DbEventRecorder(
            task_id=task_id,
            run_id=run_id,
            trace_id=trace_id,
            db=self._db,
        )

        workspace: Any | None = None
        llm: Any | None = None
        container_manager: Any | None = None
        container_handle: Any | None = None
        workspace_id: str | None = None
        error: BaseException | None = None
        result: Any | None = None

        try:
            if await flag.is_set():
                await self._cancel(task_id, run_id, recorder)
                return True

            workspace = self._build_workspace(snapshot)
            tool_extra, container_manager, container_handle = await self._build_execution(
                task_id, workspace, recorder
            )
            tool_extra["cancel_event"] = cancel_event

            workspace_id = await self._store.register_workspace(
                task_id,
                root_path=str(workspace.root),
                workspace_type=self._settings.execution_backend,
                container_id=(container_handle.container_id if container_handle else None),
                image=(self._settings.executor_image if container_handle else None),
                network_mode="none" if container_handle else "host",
            )

            llm = self._llm_factory()
            pipeline = TaskPipeline(
                llm=llm,
                registry=build_default_registry(),
                recorder=recorder,
                budget=Budget(
                    limit_cny=snapshot.budget_cny,
                    tier_warn_tokens=self._models.budget.tier_breach_warn_input_tokens,
                ),
                assembler=ContextAssembler(self._models.context),
                config=PipelineConfig(
                    max_iterations=snapshot.max_iterations,
                    model_override=str(snapshot.config_snapshot["model"])
                    if snapshot.config_snapshot.get("model")
                    else None,
                ),
            )
            result = await pipeline.run(
                task_id=task_id,
                issue=snapshot.issue,
                workspace=workspace,
                trace_id=trace_id,
                tool_extra=tool_extra,
                cancel_check=flag.is_set,
            )
            await recorder.flush()

            if result.status is TaskStatus.CANCELLED:
                # 用户取消不是失败：走取消路径（不写 failure_reason、不清预算）。
                # 之前这里落到 else 分支标成 FAILED，用户会看到「任务失败」。
                await self._cancel(task_id, run_id, recorder)
            elif result.status is TaskStatus.COMPLETED:
                await self._store.transition(
                    task_id,
                    expected=TaskStatus.RUNNING,
                    new=TaskStatus.REVIEWING,
                )
            else:
                error = RepoPilotError(
                    result.error or result.incomplete_note or str(result.stop_reason),
                    code="pipeline_failed",
                    retryable=False,
                )
                await self._fail(task_id, run_id, recorder, error)
        except RepoPilotError as exc:
            error = exc
            await self._fail(task_id, run_id, recorder, exc)
        except Exception as exc:
            error = exc
            await self._fail(task_id, run_id, recorder, exc)
        finally:
            cancel_watcher.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_watcher
            await recorder.flush()
            if llm is not None:
                try:
                    await llm.aclose()
                except Exception:
                    logger.warning("worker_llm_close_failed", task_id=task_id)
            # 顺序：先删容器，再删工作目录
            if container_handle is not None and container_manager is not None:
                try:
                    await asyncio.to_thread(container_manager.remove, container_handle)
                except Exception:
                    logger.warning("worker_container_cleanup_failed", task_id=task_id)
            if workspace_id is not None:
                try:
                    await self._store.destroy_workspace(workspace_id)
                except Exception:
                    logger.warning("workspace_mark_failed", task_id=task_id)
            if workspace is not None:
                try:
                    workspace.cleanup()
                except Exception:
                    logger.warning("worker_workspace_cleanup_failed", task_id=task_id)
            await self._queue.clear_cancel(task_id)
            clear_trace_id()

        # 重试决策在清理完成后做，避免上一个 run 的资源还没释放就重排
        attempt = await self._store.next_attempt(task_id) - 1
        decision = decide_retry(
            error,
            attempt=attempt,
            max_retries=self._config.max_retries,
        )
        if decision.should_retry:
            await self._store.clear_failure(task_id)
            await self._store.transition(
                task_id,
                expected=TaskStatus.FAILED,
                new=TaskStatus.QUEUED,
            )
            await self._queue.clear_dedup(task_id)
            await self._queue.enqueue(task_id)
            logger.warning(
                "task_requeued",
                task_id=task_id,
                attempt=attempt,
                reason=decision.reason,
            )

        return True

    # ---------------------------------------------------------------- 辅助
    def _build_workspace(self, snapshot: TaskSnapshot) -> Any:
        return build_workspace(
            repo_url=snapshot.repo_url,
            local_path=Path(snapshot.local_path) if snapshot.local_path else None,
            workspace_root=self._settings.workspace_root,
            task_id=snapshot.task_id,
        )

    async def _build_execution(
        self,
        task_id: str,
        workspace: Any,
        recorder: DbEventRecorder,
    ) -> tuple[dict[str, Any], Any | None, Any | None]:
        """构造工具执行环境（Docker 或 local）。

        返回 ``(tool_extra, container_manager, container_handle)``——后两者
        由调用方在 finally 中清理，不用隐藏在 dict 里。
        """
        extra: dict[str, Any] = {
            "test_timeout_s": self._settings.test_timeout_s,
            "patch_sink": recorder.buffer_patch,
        }
        manager: Any | None = None
        handle: Any | None = None
        if self._settings.execution_backend == "docker":
            from repopilot.workspace.docker import ContainerManager, DockerExecutor
            from repopilot.workspace.execution import ExecutionBackend

            backend = ExecutionBackend(
                backend="docker",
                image=self._settings.executor_image,
                memory_mb=self._settings.container_memory_mb,
                cpus=self._settings.container_cpus,
                timeout_s=self._settings.test_timeout_s,
            )
            manager = ContainerManager(backend)
            handle = manager.create(task_id, workspace.root)
            extra["executor"] = DockerExecutor(handle)
            logger.info("worker_execution_isolated", task_id=task_id)
        else:
            logger.warning("worker_execution_not_isolated", task_id=task_id)
        return extra, manager, handle

    async def _fail(
        self, task_id: str, run_id: str, recorder: DbEventRecorder, error: BaseException
    ) -> None:
        message = str(error)
        if isinstance(error, RepoPilotError):
            message = error.message
        recorder.record(
            EventType.ERROR,
            payload={
                "error_type": type(error).__name__,
                "message": message[:500],
                "retryable": bool(getattr(error, "retryable", False)),
            },
        )
        await self._store.mark_failed(task_id, message)
        await self._store.finish_run(
            run_id,
            status="failed",
            error_class=type(error).__name__,
            error_message=message,
        )

    async def _cancel(self, task_id: str, run_id: str, recorder: DbEventRecorder) -> None:
        recorder.record(EventType.STOP, payload={"reason": "cancelled"})
        await recorder.flush()
        await self._store.transition(
            task_id,
            expected=TaskStatus.RUNNING,
            new=TaskStatus.CANCELLED,
        )
        await self._store.finish_run(run_id, status="cancelled")
        await self._queue.clear_cancel(task_id)
        clear_trace_id()

    async def sweep_stale_workspaces(self) -> int:
        """清理上次进程遗留的工作空间（服务重启后的僵尸目录）。

        **只删 workspace_root 之下的目录**：``open_existing`` 打开的用户
        本地仓库也可能登记过，但它不在 workspace_root 下，绝不能删
        （Phase 1 的 ``owns_directory`` 红线）。

        返回清理条数。删除失败不抛异常——清扫是尽力而为，记录后继续，
        否则一个权限问题会卡住整个 Worker 启动。
        """
        rows = await self._store.list_live_workspaces()
        # 目录解析与删除都是阻塞 IO，整段放线程里做——
        # Worker 的事件循环还要继续消费队列，不能被清扫卡住。
        await asyncio.to_thread(_sweep_dirs, rows, str(self._settings.workspace_root))
        swept = 0
        for row in rows:
            await self._store.destroy_workspace(str(row.get("id")))
            swept += 1
        if swept:
            logger.warning("stale_workspaces_swept", count=swept)
        return swept

    # ---------------------------------------------------------------- 恢复
    async def recover_orphans(self) -> tuple[int, int]:
        """扫描遗留任务：queued 重新入队，running 标记失败。

        返回 ``(requeued, failed)`` 计数。服务重启后调用一次即可。
        """
        queued = await self._store.list_by_status(TaskStatus.QUEUED, limit=100)
        running = await self._store.list_by_status(TaskStatus.RUNNING, limit=100)
        requeued = 0
        failed = 0

        for task in queued:
            if await self._queue.enqueue(task.task_id):
                requeued += 1

        for task in running:
            # 进程已死，无法确认现场状态 → 显式失败，不假装成功
            await self._store.mark_failed(task.task_id, "服务重启：running 任务无活跃 Worker")
            run_id = await self._store.get_run_id(task.task_id)
            if run_id:
                await self._store.finish_run(
                    run_id,
                    status="failed",
                    error_class="orphan",
                    error_message="服务重启导致执行中断",
                )
            await self._queue.clear_cancel(task.task_id)
            failed += 1

        if requeued or failed:
            logger.warning(
                "orphan_recovery",
                requeued=requeued,
                failed=failed,
                worker_id=self._config.worker_id,
            )
        return requeued, failed
