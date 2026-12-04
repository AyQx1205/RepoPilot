"""RepoPilot：仓库级代码理解、问题诊断与自动修复 Agent。

分层结构（依赖方向严格单向，由 import-linter 强制）::

    api → orchestrator → runtime → tools → context → workspace → llm → infra → domain

任何反向 import 都会在质量门禁中被阻断。
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
