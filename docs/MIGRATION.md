# RepoPilot Pro — 迁移执行手册（S0 产物）

> 配套文档：`docs/PRO_ARCHITECTURE.md`（目标架构）
> 本文件只回答一件事：**按什么顺序、以什么为验收、坏了怎么退**。

---

## 一、已确认决策（2026-12-12）

| 编号 | 决策 | 结论 | 影响 |
|---|---|---|---|
| DP-1 | 起点策略 | **增量替换（strangler）** | 保留 domain / workspace / sandbox 安全层与 12k 行测试；编排、队列、检索、工具、观测逐层替换 |
| DP-2 | 向量与观测形态 | **Milvus Lite（开发/CI）+ Langfuse Cloud（演示）** | compose 只加 `--profile vector` 才起 standalone；省 4GB 内存 |
| DP-3 | 用户体系 | **最小 JWT** | 注册/登录 + argon2 + Bearer；tasks.user_id 非空 |
| DP-4 | 模型 | 保留 DashScope `qwen3.7-flash`，走 OpenAI 兼容端点 | 业务代码无模型字面量，切换只改 `config/models.yaml` |
| DP-5 | 多 Agent | **不做** | 单图 + 两个受限回路 |

---

## 二、基线快照（S0 实测，2026-12-12）

| 门禁 | 命令 | 实测结果（修复后） |
|---|---|---|
| 类型 | `mypy src` | ✅ 67 source files，strict，0 issue |
| 分层契约 | `lint-imports` | ✅ 3 kept / 0 broken（67 文件，233 依赖） |
| Lint | `ruff check .` | ✅ All checks passed（修复前 8 errors） |
| 格式 | `ruff format --check .` | ✅ 116 files already formatted |
| 测试规模 | `pytest --collect-only` | 980 条，其中 `-m integration` 仅 5 条 |
| **全量测试** | `pytest -q` | ✅ 976 passed / 4 skipped（`REPOPILOT_TEST_REPO_URL` 已设）<br>✅ **980 passed / 0 skipped / 0 failed**（另导出真实 key），303.91s |

**跳过原因（真实，不是猜测）**：
- 4 条 `tests/llm/test_smoke.py`：需真实 `DASHSCOPE_API_KEY`。
- 1 条 `tests/workspace/test_local_workspace.py:336`：克隆 `https://github.com/octocat/Hello-World` 失败（网络）。

### R10 缺口补齐（同日 14:50–15:05，已实测）

| 缺口 | 处理 | 结果 |
|---|---|---|
| 4 条 LLM smoke 全 skip | 从 `.env` 导出 `DASHSCOPE_API_KEY` 后跑 `-m integration` | **4 passed in 15.23s，总成本 ¥0.0030** |
| 1 条真实克隆 skip | 修产品缺陷 + 地址可经 `REPOPILOT_TEST_REPO_URL` 覆盖 | **PASSED in 4.83s**（gitee 镜像） |

LLM 实测（真实数字，`qwen3.7-flash`）：
- usage：`reasoning_tokens` 关思考为 `null`、开思考为 210；`cached_tokens` 为 0（未命中）。
- 思考开关生效：开思考 214 completion / 关思考 1。
- function calling：`finish_reason=tool_calls`，`read_file({"path": "src/app.py"})`。
- token 口径：108,000 字符 → 估算 27,018 / 实际 13,522（7.99 字符/token）；**估算 ≥ 实际**成立，命中 `tier_32k`。

**过程中抓到一个真实缺陷（不是测试问题，是产品代码问题）**

`GitOps.clone` 原先用 `Repo.clone_from(..., kill_after_timeout=timeout_s)`。GitPython 在 Windows 上
直接抛 `GitCommandError('"kill_after_timeout" feature is not supported on Windows')`，且该异常
`stderr` 是空串 → 包装层把空串塞进 `details.stderr` 并归成 `git_clone_failed` → 测试再 skip 成「网络不好」。

> **净效果：Windows 上任何仓库都克隆不了，而且被测试静默掩盖成「环境问题」。**
> 这正是「验证方式缺失的约束等于没有约束」的实例：那条 skip 分支同时吞掉了真故障。

修复（`src/repopilot/workspace/git_ops.py`）：
1. 改 `subprocess.run(["git","clone",...], timeout=timeout_s)`：argv 列表、无 shell、超时真正生效、
   三平台语义一致（满足「外部调用必须有显式超时」）。
2. 新增错误码 `git_clone_timeout`；`git_clone_unexpected` 仅用于进程起不来。
3. 失败时清理本次创建的半成品目录——否则 `retryable=True` 的重试会撞 `clone_target_not_empty` 永久失败。

测试侧（`tests/workspace/test_local_workspace.py`）同步改成**按错误码分流**：
只有 `git_clone_failed` / `git_clone_unexpected` / `git_clone_timeout` 允许 skip；
`repo_not_found` / `repo_requires_auth` / URL 校验失败一律 `pytest.fail`。
另外补了一条断言「`len(list(repo.iter_commits())) == 1`」守住 `depth=1` 的懒克隆设计。

跑法（GitHub 不可达的环境）：

```bash
export DASHSCOPE_API_KEY=$(grep -E '^DASHSCOPE_API_KEY=' .env | cut -d= -f2- | tr -d '\r"')
export REPOPILOT_TEST_REPO_URL=https://gitee.com/mirrors/requests
.venv/Scripts/python.exe -m pytest -m integration -v
```

**最终回归（两个环境变量都设）**：`980 passed, 1 warning in 303.91s`，0 failed / 0 skipped。
这是本项目第一次「全量用例无一跳过」的绿色基线。

**环境已知现象（不是代码问题，别被吓到）**：本机跑完之后日志尾部可能跟一段
`SystemExit: 1` 的 traceback（`sitecustomize.py` 里 `_check_bulk_delete_guard` → `rm_rf(garbage)`），
它发生在 pytest 已打印汇总行**之后**、由沙箱 shim 在回收旧 basetemp 时触发，
进程退出码仍是 0。判定以汇总行为准；若它开始影响退出码，把旧的
`%TEMP%/pytest-of-<user>/pytest-N` 目录整体改名（`mv`，不要 `rm -rf`）即可绕开。

**L0 三件事的落地记录**

1. 基础设施：`docker compose up -d` 起 PG/Redis（5433/6380），`alembic upgrade head` 无需执行迁移（已在 head）。
2. 全量测试：见上表，已落真实条数。
3. migrations lint：定调为「人写的修、生成的排」，不使用任何 `# noqa`、不放宽规则。
   - `migrations/env.py`（人写）：`ruff --fix` 修 I001，删未使用的 `engine_from_config`。
   - `migrations/versions/`（autogenerate 产物）：`[tool.ruff] extend-exclude` 整体排除出 check 与 format。
   - `migrations/script.py.mako`（模板）：import 顺序按 isort 排列，`typing.Union` → `collections.abc.Sequence` + PEP 604，
     保证下次 autogenerate 出来的文件天然干净（根治，而不是每次事后加豁免）。
4. 附带：`docs/PHASE4_PLAN.md` 里一处 Python 代码块被 `ruff format` 波及（注释前多一个空格），已按格式化结果修正。

---

## 三、迁移纪律（违反即回滚）

1. **一 PR 一层**：每个 L 层单独 commit + tag `migrate-L{n}`，回滚 = `git revert` 单个 commit。
2. **先共存后删除**：新实现必须先能跑通且测试通过，才允许删除旧实现；禁止同一 commit 里既加新又删旧。
3. **不删测试、不改通过线**：旧测试在新实现下若语义仍成立，必须继续通过；确实语义变了，改测试必须单独 commit 并写明理由。
4. **状态只走一个入口**：任何状态变更必须经 `infra/state_machine.py`，禁止裸 `UPDATE tasks SET status`。
5. **新依赖必须有真实调用点**：装而不用 = 回滚（这是规则 3 的红线）。
6. **每层结束必须过四件套**：`ruff` / `ruff format --check` / `mypy src` / `lint-imports`，外加该层对应测试。

---

## 四、分层替换顺序

| 层 | 阶段 | 内容 | 入口条件 | 退出条件（可验证） | 回滚点 |
|---|---|---|---|---|---|
| **L0** | S0 | 基线补齐（docker / 全量 pytest / 修 migrations lint） | — | ✅ 2026-12-12 完成：975 passed / 5 skipped；四件套全绿 | `tag baseline-pre-pro` |
| **L1** | S1 | 加依赖 + 更新 import-linter 分层 + `stack_smoke` marker | L0 | `uv sync` 成功；`lint-imports` 仍 3/3 kept；既有测试 0 回归 | `migrate-L1` |
| **L2** | S1 | 新增 Celery（`infra/celery_app.py` + `ping_task`），**不动旧队列** | L1 | `ping_task` 5s 内返回；重复入队只执行一次 | `migrate-L2` |
| **L3** | S1 | 新增 MCP Server（只 `read_file`），复用 `PathGuard` | L2 | `list_tools` 含 read_file；3 条越界路径全拒 | `migrate-L3` |
| **L4** | S1 | 新增 `context/vector.py`（Milvus Lite），**不接检索** | L3 | 写入 20 条 → top-3 命中；同 PK 二次 upsert 不重复 | `migrate-L4` |
| **L5** | S1 | 新增 `agent/graph.py`（2 节点 + interrupt）+ PostgresSaver | L4 | 中断→恢复→完成；副作用计数器断言 =1 | `migrate-L5` |
| **L6** | S1 | 新增 `obs/`（Langfuse Cloud trace） | L5 | 有密钥时 trace_id 非空；无密钥 skip 并打印原因 | `migrate-L6`（S1 关门） |
| **L7** | S2 | `context/` 换混合检索：chunker / bm25 / hybrid(RRF)，`search.py` 降级为兜底 | L6 | recall@8 ≥ 0.8（20 query）；纯 BM25 对照数据入表 | `migrate-L7` |
| **L8** | S3 | MCP 六工具成型：`tools/impl/*` 逻辑搬入 `mcp_server/tools/*`，旧类保留为适配 | L7 | 12 条越权/穿越/超限用例全拒；旧工具测试仍通过 | `migrate-L8` |
| **L9** | S4 | **图接管编排**：`agent/` 全节点 + 条件边 + 预算守卫；Celery 接管 worker | L8 | 5 fixture 沙箱内端到端通过；kill worker 后能续跑 | `migrate-L9` |
| **L10** | S4 | 删除 `runtime/loop.py`、`orchestrator/*`、`infra/queue.py`、`cli_worker.py` | L9 稳定 3 天 | 全量测试仍全绿；`lint-imports` 契约去掉旧层 | `migrate-L10` |
| **L11** | S5 | Langfuse 全链路 span + 指标 SQL + `/tasks/:id/trace` | L10 | 每条任务可查 trace；指标全部来自真实运行 | `migrate-L11` |
| **L12** | S6 | 20 条真实评测集 + runner + 报告 | L11 | 报告含成功率/耗时/token/成本/失败原因 | `migrate-L12` |
| **JWT** | 穿插 | 最小 JWT（可并行 L2–L6 的空闲时段） | L1 | 注册/登录/鉴权 3 条集成测试；越权访问他人任务 403 | 单独 tag |

**关键顺序理由**：L2–L6 全是「只增不改」，任何一步失败都能单独 revert 而不影响主线；真正的替换（L9/L10）放在所有新组件已被验证之后，避免「第 25 天才发现 MCP 不通」。

---

## 五、L1 的具体改动（下一步就要动手的）

### 5.1 依赖

参考值（2026-12-12 查 PyPI 最新；**实际版本由 `uv add` 解析后写进 `uv.lock`，不手填**）：

| 包 | 参考最新 | 用途 |
|---|---|---|
| `langchain` | 1.6.0 | 模型调用 + 结构化输出 |
| `langgraph` | 1.3.3 | 图编排 |
| `langgraph-checkpoint-postgres` | 3.3.0 | 持久化 checkpointer |
| `langchain-mcp-adapters` | 0.3.2 | MCP 工具转 LangChain tools |
| `mcp` | 2.3.0 | MCP Server 协议实现 |
| `pymilvus` | 3.0.4 | Milvus（含 Lite 模式） |
| `rank-bm25` | 0.2.2 | BM25 |
| `celery` | 5.7.0 | 异步执行 |
| `langfuse` | 5.3.0 | LLM/Graph trace |
| `pyjwt` | 2.15.1 | JWT |
| `argon2-cffi` | 25.1.0 | 密码哈希 |
| `python-multipart` | 0.0.34 | OAuth2 表单登录 |
| `fakeredis` | 2.41.0（dev） | Redis 单测替身 |

> 命令：`uv add langchain langgraph langgraph-checkpoint-postgres langchain-mcp-adapters mcp pymilvus rank-bm25 celery langfuse pyjwt argon2-cffi python-multipart` + `uv add --dev fakeredis`
> **冲突就停下来看解析结果，不要用 `--no-deps` 硬装。**

### 5.2 import-linter 契约（必须同步，否则直接报 Missing layer）

新分层（`agent` 取代 `orchestrator`/`runtime` 之前，旧层保留共存）：

```text
eval → api → mcp_server → worker → agent → tools → context → sandbox
     → workspace → llm → obs → infra → domain
```

落地规则：
- L1 只**新增** `mcp_server` / `agent` / `sandbox` / `obs` 四层，`orchestrator` / `runtime` 留到 L10 删除。
- `mcp_server` 不得 import `agent` / `api` / `worker`（它是被 stdio 调起的独立进程，只能是「入口」）。
- `obs` 必须低于 `agent`（agent 可以打点，obs 不能反向依赖业务）。
- 每次改层级顺序都要重跑 `lint-imports`，把 3 kept 截图/日志留档。

### 5.3 pytest

`pyproject.toml` 增加 marker：`stack_smoke: 技术栈竖切片验证，需要外部服务，CI 必跑`。
既有 `integration` / `slow` 语义不变。

---

## 六、S1 任务分解（10 项，逐项验收）

| # | 文件 | 内容 | 验收 |
|---|---|---|---|
| 1.0 | — | 启动 Docker Desktop，`docker start repopilot-postgres repopilot-redis`，`alembic upgrade head`，跑全量 `pytest`；顺手修 migrations lint | ✅ 完成：975 passed / 5 skipped；四件套全绿（详见第二节） |
| 1.1 | `pyproject.toml`、`uv.lock` | `uv add` 新依赖 + 更新分层契约 + `stack_smoke` marker | `uv sync` 成功；`lint-imports` 3/3；`pytest` 0 回归 |
| 1.2 | `.env.example`、`src/repopilot/config.py` | 新增 `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` / `MILVUS_URI` / `MILVUS_BACKEND=lite\|standalone` / `EMBEDDING_*` / `LANGFUSE_*` / `JWT_SECRET`（只写变量名） | 缺必填项时报错信息**含变量名** |
| 1.3 | `docker-compose.yml` | `milvus`（`profiles: [vector]`）、`worker`（Celery） | `--profile vector up -d` 后 19530 可连 |
| 1.4 | `src/repopilot/infra/celery_app.py` | Celery 实例：broker=redis/0、backend=redis/1、`task_acks_late=True`、`task_time_limit=1800`、`worker_prefetch_multiplier=1` | `celery -A repopilot.infra.celery_app inspect ping` 有回包 |
| 1.5 | `src/repopilot/worker/celery_tasks.py` | `ping_task` 返回 worker 名与版本 | `pytest -m stack_smoke`：`delay()` → 5s 内取到结果；同参数重复入队只执行一次 |
| 1.6 | `src/repopilot/mcp_server/server.py`、`security.py` | stdio server，只注册 `read_file`；路径校验复用 `workspace/path_guard.py` | `list_tools` 含 read_file；`../../etc/passwd`、绝对路径、符号链接 3 条全拒且返回结构化错误 |
| 1.7 | `src/repopilot/context/vector.py` | `MilvusClient` 封装：`create_collection/upsert/search`，后端 lite/standalone 可切 | 写 20 条 → top-3 命中预期；同 PK 重复 upsert 后行数不变 |
| 1.8 | `src/repopilot/agent/graph.py`、`checkpointer.py` | 2 节点 demo：`step_a → interrupt → step_b`，PostgresSaver，thread_id 参数化 | invoke 到 interrupt → `Command(resume=...)` 完成；`kill` 后重建图可续；副作用计数器=1 |
| 1.9 | `src/repopilot/obs/langfuse.py` | 客户端初始化 + `trace_task(task_id)` 上下文管理器 | 有密钥 → trace_id 非空；无密钥 → `skip` 并打印缺失变量名（不假装通过） |
| 1.10 | `tests/stack/test_*.py` | 6 个 smoke（celery / mcp / milvus / langgraph_interrupt / langfuse / config） | `pytest -m stack_smoke -q` 6/6，总耗时 <90s |

**S1 关门条件**：1.0–1.10 全部满足 + 四件套全绿 + 每个新依赖至少一个真实调用点。
任一 smoke 因库版本/API 差异失败 → 按 `[待核实]` 清单回查官方文档，**改方案而不是改断言**。

---

## 七、最小 JWT 设计（DP-3）

| 项 | 设计 |
|---|---|
| 端点 | `POST /api/v1/auth/register`、`POST /api/v1/auth/token`（OAuth2 password form）、`GET /api/v1/auth/me` |
| 存储 | `users(email unique, password_hash=argon2id, is_active)`；`tasks.user_id` 非空 FK |
| 令牌 | HS256，`sub=user_id`，`exp=24h`；密钥仅从 `JWT_SECRET` 读取，缺失启动即失败 |
| 鉴权 | `Depends(get_current_user)`；所有 `/tasks/*` 强制；查询他人任务返回 **404 而非 403**（不泄露存在性） |
| 不做 | 刷新令牌、邮箱验证、角色权限、密码找回（面试不考，且是纯工期黑洞） |

---

## 八、待核实（随 L1 一起消项）

| 项 | 核实方式 | 消项标志 |
|---|---|---|
| `langchain 1.6` 与 `langgraph 1.3` 的兼容矩阵 | `uv add` 解析结果 + 官方安装页 | `uv sync` 无冲突 |
| `langfuse 5.3` 的 LangChain CallbackHandler 导入路径 | Langfuse 官方文档 | 1.9 smoke 通过 |
| `mcp 2.3` 的 FastMCP stdio 启动 | python-sdk README | 1.6 smoke 通过 |
| `langgraph-checkpoint-postgres 3.3` 初始化与建表 | LangGraph persistence 文档 | 1.8 smoke 通过 |
| `pymilvus 3.0.4` Lite 模式是否支持 filter | Milvus Lite 限制页 | 1.7 smoke 通过 |
| `langchain-mcp-adapters 0.3.2` stdio 配置写法 | 仓库 README | L3/L8 联调通过 |
| Langfuse 自托管是否需 ClickHouse | self-hosting 文档 | 本轮不涉及（用 Cloud） |
