"""Worker 进程入口。

用法::

    python -m repopilot.cli_worker --worker-id w1

**为什么独立模块而不是复用 cli.py**：API 与 Worker 必须能分别部署、分别扩缩容。
共用入口会让「启动 API」误带 Worker，破坏"API 进程与 Worker 进程分离"的验收项。
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from contextlib import suppress
from typing import Any

from repopilot.config import load_settings
from repopilot.infra.db.session import make_session_factory
from repopilot.infra.queue import TaskQueue, make_redis
from repopilot.logging import configure_logging, get_logger
from repopilot.worker.worker import Worker, WorkerConfig

logger = get_logger(__name__)


async def run_worker(args: argparse.Namespace) -> int:
    settings, models = load_settings(require_api_key=True)
    configure_logging(level=settings.log_level, fmt=settings.log_format)

    db = make_session_factory(settings.database_url)
    redis = make_redis(settings.redis_url)
    queue = TaskQueue(redis)
    worker = Worker(
        db=db,
        queue=queue,
        settings=settings,
        models_config=models,
        llm_factory=_default_llm_factory(settings, models),
        config=WorkerConfig(
            worker_id=args.worker_id,
            poll_timeout_s=args.poll_timeout_s,
            max_retries=args.max_retries,
        ),
    )

    # 启动即恢复：进程重启后处理遗留任务
    requeued, failed = await worker.recover_orphans()
    swept = await worker.sweep_stale_workspaces()
    logger.info("worker_recovery_done", requeued=requeued, failed=failed, workspaces_swept=swept)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows 上 add_signal_handler 不完整支持，Ctrl+C 仍由 KeyboardInterrupt 处理
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, worker.stop)

    try:
        await worker.run_forever()
    except KeyboardInterrupt:
        worker.stop()
    finally:
        await queue.close()
        await db.close()
    return 0


def _default_llm_factory(settings: Any, models: Any) -> Any:
    def factory() -> Any:
        from repopilot.llm.openai_compatible import OpenAICompatibleClient

        key = settings.dashscope_api_key
        if key is None:
            raise RuntimeError("Worker 需要 DASHSCOPE_API_KEY")
        return OpenAICompatibleClient(
            models,
            api_key=key.get_secret_value(),
            base_url_override=settings.llm_base_url,
        )

    return factory


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoPilot 异步 Worker")
    parser.add_argument("--worker-id", default="worker-1")
    parser.add_argument("--poll-timeout-s", type=float, default=1.0)
    parser.add_argument("--max-retries", type=int, default=2)
    args = parser.parse_args()
    return asyncio.run(run_worker(args))


if __name__ == "__main__":
    sys.exit(main())
