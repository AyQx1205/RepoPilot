"""异步 Worker：独立于 API 进程消费任务队列。

**职责边界**：Worker 只负责「认领任务 → 调用 pipeline → 落库状态/事件 → 清理」。
Agent 的执行逻辑完全在 orchestrator，Worker 不重复实现任何阶段。
"""
