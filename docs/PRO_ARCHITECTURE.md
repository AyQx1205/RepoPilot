# RepoPilot Pro — 目标架构与技术栈迁移方案

> 状态：设计稿（待确认，未开始编码）
> 前提：本仓库已存在 Phase 1–3 的实现（13.7k 行 src / 12.0k 行 tests），**不是空目录**。
> 本文档定义「Pro」目标态，以及从现状迁移到目标态的路径。

---

## 一、现状基线（事实清点，2026-12-12）

| 项 | 事实 |
|---|---|
| 代码量 | `src/` 67 文件 13,719 行；`tests/` 36 文件 12,040 行 |
| 分层 | eval → api → worker → orchestrator → runtime → tools → context → workspace → llm → infra → domain，由 import-linter 3 条契约 + AST 测试双重强制 |
| 已落地阶段 | Phase 1（MVP Agent + 5 条合成 fixture 评测）、Phase 2（Docker 执行隔离）、Phase 3（Redis 队列 + 状态机 + 独立 Worker + 取消 + 审核端点） |
| 已跑通的真实结果 | `docs/EVAL_PHASE3.md`：qwen3.7-flash，5 fixture，端到端 100%，总成本 ¥0.0191 |
| 依赖 | openai、gitpython、fastapi、sqlalchemy[asyncio]、asyncpg、alembic、redis、structlog、tenacity、pydantic |
| **新要求的技术栈命中情况** | LangChain ✗ / LangGraph ✗ / MCP ✗ / Celery ✗ / Milvus ✗ / BM25(混合) ✗ / Langfuse ✗ / 用户体系 ✗ / 20 条真实评测 ✗ |
| 架构文档 | `docs/ARCHITECTURE.md`（101 KB，含决策记录 D1–D19、开源调研、错误矩阵）、`DATA_MODEL.md`、`DEVELOPMENT_PLAN.md`、`PRD.md` |

**结论**：业务闭环（提交 → 定位 → 改 → 测 → 审核）与安全边界已被验证；但技术栈与「Pro」要求几乎正交——现有实现是**手写编排器 + 自研队列 + 自研 Agent 循环**，新要求是**LangGraph + Celery + MCP + Milvus + Langfuse**。

这构成一个必须先决策的岔路，见 §十一。本文档按「**增量替换（strangler）**」编写，同时给出「推倒重来」的对照成本。

---

## 二、先回答：这个需求真的需要 Agent 吗（C3）

把链路拆开逐段判断，结论是「**一个确定性工作流 + 一段有限自主循环**」，不是多 Agent 系统。

| 环节 | 是否需要 LLM 决策 | 是否需要循环 | 形态 |
|---|---|---|---|
| clone / worktree / 索引 | 否 | 否 | 确定性代码 |
| AST 解析 / chunk / BM25 / 向量化 | 否 | 否 | 确定性代码 |
| 混合检索 + 上下文裁剪 | 否（排序算法） | 否 | 确定性代码 |
| 问题定位（从上下文里挑候选文件） | 是 | 否 | 单次结构化 LLM 调用 |
| 修复计划 | 是 | 否 | 单次结构化 LLM 调用 |
| **探索仓库、读文件、逐步收敛** | 是 | **是** | **受限 Agent 循环（唯一真正的 agentic 部分）** |
| 补丁生成 | 是 | 否 | 单次结构化 LLM 调用（输出编辑块，由程序拼 diff） |
| 人工审核 | 人 | — | LangGraph `interrupt()` |
| 沙箱测试 | 否 | 否 | 确定性代码 |
| **根据测试失败再修** | 是 | **是（≤2 次）** | **条件边回到探索/改补丁** |

**对外的诚实表述（面试用）**：
> 这不是多 Agent 系统，是一个「编排式 Agent」：骨架完全确定，自主性只存在于 `explore` 与 `repair` 两个回路里，且被步数、token 预算、墙钟、尝试次数四重约束。

**因此明确拒绝**（与规则 3 一致）：
- 多 Agent 角色扮演（Planner/Coder/Reviewer 三个 Agent 互相对话）——收益不确定，调试成本翻倍。
- 为展示而引入的消息总线 / 事件溯源完整实现 / 图数据库。
- 自研向量数据库、自研 diff 引擎、自研 MCP 协议。

---

## 三、目标架构

### 3.1 分层视图

```mermaid
flowchart TB
  subgraph Client
    U[开发者 / curl / OpenAPI]
  end

  subgraph API["API 层 · FastAPI"]
    A1[POST /tasks]
    A2[GET /tasks/:id]
    A3[POST /tasks/:id/review]
    A4[POST /tasks/:id/resume]
    A5[GET /tasks/:id/report]
  end

  subgraph Broker["协调层 · Redis"]
    R1[Celery broker]
    R2[幂等锁 lock:task:id]
    R3[取消信号 cancel:task:id]
  end

  subgraph Worker["执行层 · Celery Worker"]
    C1[run_task]
    C2[resume_task]
  end

  subgraph Graph["Agent Runtime · LangGraph"]
    G1[prepare]
    G2[index]
    G3[diagnose]
    G4[plan]
    G5[explore ↺ bounded]
    G6[propose_patch]
    G7[review ⏸ interrupt]
    G8[apply_and_test]
    G9[evaluate]
    G10[repair ↺ ≤2]
    G11[finalize]
  end

  subgraph Support["支撑服务"]
    M[MCP Server · stdio<br/>search_code / read_file / get_file_structure<br/>/ get_git_diff / run_tests / apply_edit]
    S[Sandbox Runner · Docker<br/>network=none · non-root · 只读根]
    V[检索: BM25 ⊕ Milvus · RRF 融合]
  end

  subgraph Store["存储与观测"]
    P[(PostgreSQL<br/>业务表 + LangGraph checkpoint)]
    MV[(Milvus)]
    LF[Langfuse]
  end

  U --> A1 & A2 & A3 & A4 & A5
  A1 --> P
  A1 --> R1
  R1 --> C1
  A4 --> R1 --> C2
  C1 --> Graph
  C2 --> Graph
  G5 --> M
  G8 --> S
  G3 --> V
  V --> MV
  Graph --> P
  Graph -.trace.-> LF
  M -.span.-> LF
  C1 -.检查.-> R3
```

### 3.2 组件职责表

| 组件 | 职责 | 输入 | 输出 | 失败处理 |
|---|---|---|---|---|
| `api/` | 受理任务、查询状态、审核、恢复、产物下载 | HTTP + JWT/API Key | 202 + task_id；产物 URL | 4xx 参数错误；5xx 不吞异常，返回 trace_id |
| `infra/celery_app.py` | Celery 实例、队列、超时、重试策略 | Redis broker | — | broker 不可达 → 503，不静默入队失败 |
| `worker/celery_tasks.py` | `run_task` / `resume_task` 包装 LangGraph | task_id | 状态落库 | `acks_late=True`；`time_limit` 硬杀；崩溃后靠 DB 状态兜底重入队 |
| `agent/graph.py` | 状态图、条件边、预算守卫 | `AgentState` | 终态 + 产物 | 任何节点异常 → `error` 边 → finalize 记录 `failure_reason` |
| `agent/checkpointer.py` | PostgresSaver，thread_id = task_id | — | 可恢复快照 | checkpoint 写失败 = 任务失败（不能假装能恢复） |
| `mcp_server/` | 真实 MCP 协议工具服务，一任务一进程 | repo_root + 调用 | JSON-RPC 结果 | 工具级结构化错误（不抛栈给模型） |
| `context/` | chunk、BM25、向量、RRF、预算裁剪 | repo + query | 上下文包 | 索引缺失 → 降级为纯 BM25，并打 `degraded` 标记 |
| `sandbox/` | 容器化 pytest、补丁校验 | worktree + patch | TestReport | 超时/容器起不来 → 明确 `infra_error`，不静默降级到宿主执行 |
| `obs/` | Langfuse span、指标落库 | — | trace | Langfuse 不可达 → 本地事件照常，trace 标记缺失 |

### 3.3 技术栈 → 模块 → 不可替代用途

| 技术 | 落点 | 具体用途（为什么不能用别的替代） | 可验证证据 |
|---|---|---|---|
| FastAPI | `api/` | 任务生命周期 REST + OpenAPI | 集成测试 + `/docs` |
| **LangChain** | `agent/llm.py` | `ChatOpenAI(base_url=...)` 统一 OpenAI 兼容端点；`with_structured_output(Pydantic)` 保证补丁/计划是可校验对象；prompt 以文件版本化 | 单测：结构化输出失败 → 修复重试 1 次；DB 记录 `prompt_version` |
| **LangGraph** | `agent/graph.py` | 图编排 + `PostgresSaver` 持久化 + `interrupt()/Command(resume=)` 人工中断恢复 | e2e：中断后杀 worker，重启能续跑 |
| **MCP** | `mcp_server/` | 真实协议（stdio JSON-RPC），`langchain-mcp-adapters` 转 LangChain tools；工具与 Agent 进程解耦 | 集成：起 server → `list_tools` → `call_tool` |
| PostgreSQL | `infra/db` | 业务真相源 + LangGraph checkpoint 同库不同 schema | alembic 升降级 + 集成测试 |
| Redis | `infra/` | Celery broker、幂等锁、取消信号 pub/sub | fakeredis 单测 + 真实集成 |
| **Celery** | `worker/` | 耗时任务异步、`acks_late`、`soft_time_limit/time_limit`、重试退避 | 集成：提交 → 状态推进 → 终态 |
| **Milvus** | `context/vector.py` | chunk 向量检索，filter `repo_id/commit/path`；开发用 Lite、演示/部署用 standalone | 集成：写入 20 chunk → top-k 命中 |
| **BM25** | `context/bm25.py` | 标识符精确匹配（`_parse_args`、`ERR_1002` 这类符号向量检索很弱） | 单测：符号查询 recall 对比 |
| Docker | `sandbox/` + compose | pytest 隔离执行 + 服务编排 | 集成：容器内 `network=none`、`whoami` 非 root |
| pytest | `tests/` | 三层测试 + 门禁 + 评测 | `uv run pytest` |
| **Langfuse** | `obs/` | LLM/图/工具 span，trace 关联 task_id，成本与延迟看板 | 一条真实 trace + 截图 |

---

## 四、推荐目录结构（标注与现状的关系）

```text
repoPilot/
├── docker-compose.yml                 # [改造] +milvus(profile) +worker +langfuse
├── .env.example                       # [改造]
├── pyproject.toml                     # [改造] 新依赖 + import-linter 分层契约同步
├── alembic.ini / migrations/          # [改造] 0002_pro_schema
├── docker/
│   ├── Dockerfile                     # [保留] 应用镜像
│   └── sandbox.Dockerfile             # [保留] 执行镜像
├── config/
│   ├── models.yaml                    # [保留] 模型与价格（业务代码无模型字面量）
│   └── prompts/                       # [新增] plan_v1.md / explore_v1.md / patch_v1.md / repair_v1.md
├── src/repopilot/
│   ├── domain/                        # [保留] 状态/事件/权限/成本模型
│   ├── api/                           # [改造] +review +resume
│   ├── agent/                         # [新增] LangGraph
│   │   ├── graph.py                   #        图定义与条件边
│   │   ├── state.py                   #        AgentState（必须可 JSON 序列化）
│   │   ├── checkpointer.py            #        PostgresSaver
│   │   ├── nodes/{prepare,index,diagnose,plan,explore,patch,test,evaluate,finalize}.py
│   │   ├── llm.py                     #        LangChain 模型 + 结构化输出
│   │   └── budget.py                  # [改造] 由 runtime/budget.py 升级为图级守卫
│   ├── mcp_server/                    # [新增] 真实 MCP
│   │   ├── server.py                  #        stdio server 入口
│   │   ├── tools/{search_code,read_file,structure,git_diff,run_tests,apply_edit}.py
│   │   └── security.py                #        路径限制 + 参数校验 + 审计（复用 PathGuard）
│   ├── context/                       # [改造] BM25 + Milvus + RRF
│   │   ├── chunker.py                 # [新增] AST chunk
│   │   ├── bm25.py                    # [新增]
│   │   ├── vector.py                  # [新增]
│   │   ├── hybrid.py                  # [新增] RRF 融合
│   │   ├── repo_map.py                # [保留]
│   │   └── assembler.py               # [保留] 预算裁剪（死守 32k 档）
│   ├── sandbox/                       # [改造] workspace/docker.py 提炼
│   │   ├── runner.py                  #        容器生命周期
│   │   └── patch_guard.py             #        补丁格式/路径/规模校验
│   ├── workspace/                     # [保留] path_guard / git_ops / worktree
│   ├── tools/                         # [收缩] 只留 mcp_client.py（LangChain tools 适配）
│   ├── worker/                        # [改造] Celery task 包装旧 worker 逻辑
│   ├── llm/                           # [改造] 保留 tokens.py 成本计算，模型调用交给 LangChain
│   ├── obs/                           # [新增] Langfuse 客户端 + span 装饰器
│   ├── infra/                         # [改造] queue.py 废弃；store/events/state_machine 保留
│   └── eval/                          # [改造] 5 → 20 条真实任务
├── evals/
│   ├── dataset/*.jsonl                # 20 条任务（repo/commit/issue/验证方式）
│   ├── runner.py                      # 批量执行 + 落库
│   ├── graders.py                     # 判定：patch 应用 / 测试通过 / 定位重叠
│   └── reports/                       # 真实运行结果
└── tests/{unit,integration,e2e,stack}
```

---

## 五、现状模块处理清单（迁移的关键）

| 现有模块 | 处理 | 理由 |
|---|---|---|
| `domain/types.py` | **保留** | 状态/事件/权限/成本模型是最值钱的设计资产，MCP 与 LangGraph 都能直接用 |
| `workspace/path_guard.py` | **保留并复用** | 路径穿越防护已验证，搬到 `mcp_server/security.py` 复用，不重写 |
| `workspace/docker.py` / `execution.py` | **保留** | 断网/非 root/资源限制/孤儿容器清扫已验证 → 成为 `sandbox/runner.py` |
| `workspace/git_ops.py` | **保留** | worktree、diff、补丁应用 |
| `tools/base.py` 的 `ToolResult/ToolError` | **保留为 MCP 返回契约** | 错误码 + `hint` 回灌模型是精华（对应 SWE-agent 的 FormatError 机制） |
| `tools/impl/*.py` | **改造** | 逻辑搬进 MCP server，去掉 `Workspace` 注入，改为 `repo_root` + `SandboxClient` |
| `runtime/loop.py` | **废弃 → 图** | while 循环改为节点 + 条件边；`guard/budget` 升级为节点装饰器 |
| `orchestrator/phases.py`、`pipeline.py` | **废弃 → 图** | 阶段编排由 StateGraph 取代，prompt 与阶段白名单语义保留 |
| `infra/queue.py` | **废弃 → Celery** | 自研队列无重试/超时/并发控制，Celery 是面试要求 |
| `infra/store.py`、`events.py`、`state_machine.py` | **保留** | append-only 事件表 + 状态机是权威数据源，Celery/LangGraph 都不提供 |
| `llm/openai_compatible.py` | **改造** | 换 `ChatOpenAI`；保留 `tokens.py` 的阶梯计价与 32k 越档告警 |
| `context/search.py` | **改造** | ripgrep 单路 → BM25 ⊕ Milvus 双路 RRF；`repo_map`/`assembler` 保留 |
| `eval/` | **保留骨架，扩充数据** | 5 条合成 fixture → 20 条真实仓库任务 |
| `cli_worker.py` | **废弃** | 由 `celery -A repopilot.infra.celery_app worker` 取代 |

**迁移纪律**：任何一层替换都必须先让「旧实现 + 新实现」共存并让测试保持全绿，再删旧实现。禁止一次性删除 12k 行测试对应的实现。

---

## 六、核心业务流程

### 6.1 提交与执行时序

```mermaid
sequenceDiagram
  participant C as Client
  participant A as FastAPI
  participant P as PostgreSQL
  participant R as Redis
  participant W as Celery Worker
  participant G as LangGraph
  participant M as MCP Server
  participant S as Docker Sandbox
  participant L as Langfuse

  C->>A: POST /tasks (repo_url, issue, Idempotency-Key)
  A->>P: INSERT task(status=queued)
  A->>R: SETNX lock:task:id
  A->>W: run_task.delay(id)  → 202
  W->>P: SELECT FOR UPDATE, status=queued→running
  W->>G: ainvoke(state, thread_id=id)
  G->>L: root span(agent.task)
  G->>G: prepare/index (确定性)
  G->>G: diagnose (LLM 结构化)
  G->>M: search_code / read_file (explore ≤6 步)
  G->>G: plan → propose_patch
  G-->>W: interrupt(review) → 状态 waiting_review
  C->>A: POST /review {decision: approve}
  A->>P: INSERT patch(review_status=approved)
  A->>W: resume_task.delay(id)
  W->>G: Command(resume="approve")
  G->>S: apply patch + pytest
  S-->>G: TestReport
  G->>G: evaluate → pass? finalize : repair(≤2)
  G->>P: 终态 + patch + test_runs + events
  C->>A: GET /tasks/:id/report → diff + 测试报告
```

### 6.2 任务状态机

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running
  running --> waiting_review: patch 生成完成
  waiting_review --> verifying: approve
  waiting_review --> rejected: reject（终态）
  verifying --> repairing: 测试失败且 attempt<max
  repairing --> verifying: 新补丁
  verifying --> succeeded: 测试通过
  verifying --> failed: 重试耗尽/基建错误
  running --> failed: 未捕获错误
  running --> cancelled: 取消
  waiting_review --> cancelled: 取消
  succeeded --> [*]
  failed --> [*]
  rejected --> [*]
  cancelled --> [*]
```

状态流转只允许经过 `infra/state_machine.py`（非法流转抛错，不允许 `UPDATE tasks SET status=...` 绕过）。

### 6.3 LangGraph 图定义

节点是纯函数 `AgentState -> dict(partial)`，副作用只有：写事件、调 MCP、调沙箱、调 LLM。

- `prepare`：解析 `repo_url` → `repos` 表（幂等：`(url, commit_sha)` 唯一）→ 建 worktree。
- `index`：AST chunk → BM25 落盘 + embedding → Milvus upsert（幂等：PK = hash(repo_id,path,symbol)）。
- `diagnose`：LLM 结构化输出 `Diagnosis{candidate_files[], root_cause_hypothesis, search_queries[]}`。
- `plan`：结构化 `Plan{steps[], target_files[], test_command}`。
- `explore`：bounded ReAct，只绑读工具，≤6 次工具调用 / ≤40k token。
- `propose_patch`：结构化 `PatchProposal{edits[{path, old_string, new_string}]}` → **程序拼 unified diff**（不信任模型直接产出的 diff）。
- `review`：`interrupt({"patch": diff, "plan": plan})`。
- `apply_and_test`：沙箱内 apply + pytest，产出 `TestReport`。
- `evaluate`：条件边（`passed` / `retryable` / `fatal`）。
- `repair`：把失败摘要注入状态 → 回到 `explore`，`attempt += 1`。
- `finalize`：写 patch/test_run/artifacts、算指标、关闭 span。

**全局守卫（每个节点入口执行）**：`max_steps`、`token_budget`、`deadline_ts`、`max_attempts`、取消信号。任一触发 → `finalize(stop_reason=...)`，不抛裸异常。

### 6.4 中断与恢复的硬性约束（易踩坑）

1. State **必须可 JSON 序列化**：只放 id 和原始数据，不放 `Path`、`Connection`、`Workspace` 实例。工具在节点运行时按 `repo_id` 现场构造。
2. `interrupt()` 之前的副作用会**在恢复时重放**：所有写库必须幂等（`ON CONFLICT DO NOTHING` 或带幂等键）。
3. checkpoint 与业务表在同一 PG、不同 schema；恢复只依赖 `thread_id`，不依赖 Redis 里的任何状态。
4. Worker 被杀后：DB 中 `status=running` 且 checkpoint 存在 → 启动时 `resume`；无 checkpoint → 标记 `failed(infra_error)`，不假装成功。

---

## 七、数据库设计（目标）

沿用现有 `0001_initial_schema`，新增 `0002_pro_schema`。**只增不删**，旧字段标 `deprecated` 后延后清理。

### 7.1 users

| 列 | 类型 | 约束 |
|---|---|---|
| id | uuid | PK |
| email | text | unique, not null |
| password_hash | text | not null（argon2） |
| is_active | bool | default true |
| created_at | timestamptz | default now() |

> 若砍掉多用户：退化为固定 API Key（`REPOPILOT_API_KEY`），`users` 表保留 1 行 system 用户，避免改动 task 外键。

### 7.2 repos

| 列 | 类型 | 约束/说明 |
|---|---|---|
| id | uuid | PK |
| url | text | not null |
| commit_sha | text | not null |
| language | text | 主要语言（本期只支持 Python） |
| file_count / loc | int | 索引统计 |
| local_path | text | 服务端路径，**不得出现在 API 响应** |
| index_status | text | pending / indexing / ready / failed |
| indexed_at | timestamptz | |
| owner_id | uuid | FK users |
| created_at | timestamptz | |
| — | — | **unique(url, commit_sha)**（幂等复用，重复提交不重复索引） |

### 7.3 tasks

| 列 | 类型 | 说明 |
|---|---|---|
| id | uuid | PK；同时是 LangGraph thread_id |
| user_id / repo_id | uuid | FK |
| issue_text | text | ≤ 8000 字符（API 层校验） |
| status | text | 见状态机（CHECK 约束） |
| attempt / max_attempts | int | 默认 0 / 2 |
| idempotency_key | text | unique(user_id, key)，重复提交返回原任务 |
| model / prompt_version | text | 可追溯 |
| stop_reason | text | `StopReason` 枚举 |
| failure_code / failure_detail | text / jsonb | 失败可解释 |
| prompt_tokens / completion_tokens / cost_cny | int / int / numeric | 真实用量 |
| trace_id | text | 关联 Langfuse |
| started_at / finished_at / created_at | timestamptz | |

索引：`(status, created_at)`、`(user_id, created_at desc)`。

### 7.4 task_events（append-only，保留现状）

`id, task_id, seq, event_type, phase, iteration, trace_id, payload jsonb, created_at`
索引 `(task_id, seq)`。**执行轨迹、耗时、token 全部从事件派生**，不建第二套明细表。

### 7.5 patches

| 列 | 类型 | 说明 |
|---|---|---|
| id / task_id | uuid | |
| attempt | int | 与 task.attempt 对齐 |
| base_commit | text | 生成补丁时的基线 |
| diff_text | text | 最终 unified diff（程序生成） |
| files_changed / additions / deletions | int | |
| validation | text | pending / valid / invalid（`git apply --check` 结果） |
| review_status | text | pending / approved / rejected |
| reviewer_id / review_comment | uuid / text | |
| created_at / reviewed_at / applied_at | timestamptz | |

### 7.6 test_runs

`id, task_id, patch_id, attempt, image_tag, exit_code, passed, failed, errors, duration_ms, timed_out, report jsonb, log_uri, created_at`
日志落对象存储/本地 artifacts 目录，DB 只存 URI（不把 10MB 日志塞进 PG）。

### 7.7 artifacts

`id, task_id, kind(diff/report/log/trace), uri, sha256, bytes, created_at`

### 7.8 LangGraph checkpoint

用 `langgraph-checkpoint-postgres` 自带表结构与自有 schema（`langgraph`），**不与业务表混放**，独立清理策略（终态任务 7 天后清 checkpoint）。

---

## 八、检索设计（BM25 ⊕ Milvus）

1. **Chunk**：Python 用 AST 切到函数/类级（保留 `qualname`、签名、docstring、行号）；其他文件按 60 行窗口 + 标题切。单 chunk ≤ 1200 字符。
2. **BM25**：`rank_bm25` + 代码感知分词（驼峰/下划线拆词、保留符号）。索引按 `(repo_id, commit_sha)` 落盘，懒加载。
3. **向量**：embedding 走 OpenAI 兼容端点（`EMBEDDING_BASE_URL`/`EMBEDDING_MODEL`），维度写进 collection 名（`repo_chunks_1536`）。Milvus filter：`repo_id == X and commit == Y`。
4. **融合**：RRF（k=60）合并 BM25 top-50 与向量 top-50 → 取 top-8 → assembler 按 32k 档预算裁剪。
5. **降级**：Milvus 不可用 → 纯 BM25，事件打 `retrieval_degraded=true`；embedding 失败 → 跳过向量路，不阻塞任务。
6. **不做的**：cross-encoder 重排（本期收益/工期比低，留作可选优化）。

---

## 九、MCP 工具契约

| 工具 | 入参（Pydantic，`extra=forbid`） | 出参 | 权限 | 硬限制 |
|---|---|---|---|---|
| `search_code` | `query`(1–200)、`glob?`、`limit`(1–50) | `hits[{path,line,snippet}]` | L0 | 只读；10s 超时；超限截断并标记 |
| `read_file` | `path`、`start_line?`、`end_line?` | `content,total_lines,truncated` | L0 | ≤200 KB / ≤400 行；路径必须在 repo root 内 |
| `get_file_structure` | `path?`、`max_depth`(1–6) | `tree[],symbols[]` | L0 | 节点数 ≤2000 |
| `get_git_diff` | `base?`、`path?` | `diff` | L0 | ≤200 KB |
| `run_tests` | `target?`、`timeout_s`(≤600) | `exit_code,passed,failed,report` | L1 | **只在沙箱执行**；argv 模板白名单；无 shell |
| `apply_edit` | `path`、`old_string`、`new_string` | `diff,applied` | L1 | 仅 `fix` 阶段注册；`.git/` 拒写；测试文件写保护 |

**安全实现**（三道独立防线，任何一道失效其余仍生效）：
1. 进程级：MCP server 启动参数 `--repo-root /path`，所有路径 `resolve()` 后必须 `is_relative_to(root)`，拒绝符号链接逃逸。
2. 协议级：写工具仅在 `--allow-write` 时注册；未注册的工具在 `list_tools` 里不可见，模型无从调用。
3. 图级：每个节点只 bind 白名单工具，`explore` 阶段物理上拿不到 `apply_edit`。

**审计**：每次调用写一条 `tool.call` 事件（工具名、参数摘要哈希、耗时、ok、错误码），并开 Langfuse span。

---

## 十、沙箱与补丁流水线

1. **补丁来源**：模型只输出 `edits[{path, old_string, new_string}]`；程序在 worktree 上应用并 `git diff` 生成补丁 → 杜绝「模型编造 diff 头」。
2. **校验（宿主侧，不执行）**：`git apply --check`；仅 unified diff；路径必须在 repo root；禁 `.git/`、二进制、符号链接；文件数 ≤20；diff ≤200 KB。
3. **隔离（容器侧）**：`--network none`、`--read-only` + `--tmpfs /tmp`、`--user 10001`、`--cap-drop ALL`、`--security-opt no-new-privileges`、`--cpus 1`、`--memory 1g`、`--pids-limit 256`，仅挂载任务 worktree；启动前剥离所有 `*_KEY/TOKEN/SECRET` 环境变量。
4. **测试**：镜像内预装 pytest（断网），`python -m pytest -q --json-report`；超时按 `timeout_s` 硬杀。
5. **结果**：退出码 + 汇总 + 失败用例 + 首段 traceback；落 `test_runs`，产物落 artifacts。
6. **测试篡改检测**：记录补丁涉及路径与基线测试文件哈希；若修改了测试文件，报告标记 `test_tampering=true`（评测时该条不计为通过）。

---

## 十一、起点决策（必须先定）

| 方案 | 内容 | 工期 | 代价 |
|---|---|---|---|
| **A. 增量替换（推荐）** | 保留 domain/workspace/sandbox 安全层 + 事件表 + 12k 行测试，按 §五 逐层替换编排/队列/检索/工具/观测 | ~22–26 天 | 中期会有「新旧两套并存」的脏期；需要严格顺序 |
| B. 推倒重来 | 按 §四 目录重写 | ~30–35 天（超出 1 个月） | 丢掉已验证的沙箱安全实现与 12k 行测试，风险最高的是「第 25 天才发现 MCP/沙箱集成不通」 |
| C. 只在旧项目补文档 | 不换栈 | 0 | 技术栈面试点全部缺失，等于放弃本次目标 |

**推荐 A**，理由：真正稀缺的不是代码行数，而是「已验证的安全边界 + 已完成真实模型评测的骨架」。而新要求的五项（LangGraph/Celery/MCP/Milvus/Langfuse）恰好是可以逐层插入的横切能力。

---

## 十二、30 天计划

| 阶段 | 天 | 目标 | 关键交付 | 验收（可执行） |
|---|---|---|---|---|
| S0 | D1 | 基线与决策 | 本文档定稿、`docs/MIGRATION.md`、依赖版本锁定 | 现有 `pytest` 基线记录；`ruff/mypy/import-linter` 全绿 |
| **S1** | D2–D6 | **技术栈竖切片**（五大件各通一条最小链路） | Celery ping 任务、MCP stdio server(read_file)、Milvus 写+查、LangGraph 2 节点图 + PG checkpointer + interrupt/resume、Langfuse 一条 trace | `pytest -m stack_smoke` 6/6 通过；总耗时 <90s |
| S2 | D7–D11 | 检索层 | chunker、BM25、Milvus、RRF、assembler 接入 | 20 条 query 的 recall@8 ≥ 0.8；纯 BM25 对照数据 |
| S3 | D12–D15 | MCP 工具服务 | 6 工具 + 三道防线 + 审计 + LangChain 适配 | 12 条越权/穿越/超限用例全部被拒；工具集成测试通过 |
| S4 | D16–D21 | 图重构与 HITL | `agent/` 全套节点、条件边、预算守卫、interrupt/resume | 5 条 fixture 在 Docker 内端到端通过；杀 worker 后能恢复；重放副作用幂等 |
| S5 | D22–D24 | 观测与成本 | Langfuse 全链路 span、指标 SQL、`/tasks/:id/trace` | 每条任务可查 trace；指标均为真实数据 |
| S6 | D25–D30 | 评测与交付 | 20 条真实任务数据集、runner、报告、README、compose、演示脚本 | 20 条跑完并产出真实报告；README 按「5 分钟可复现」标准验收 |

D30 为缓冲；任何阶段超期 >2 天，按 §十四 砍功能，不延工期。

---

## 十三、第一阶段（S1）开发任务与验收标准

**目标**：不写任何业务逻辑，只证明「新栈五件套在本机/本仓库能跑通并进 CI」。这是把风险前移的唯一手段。

### 任务清单

| # | 文件 | 内容 | 验收 |
|---|---|---|---|
| 1.1 | `pyproject.toml` | 加 `langchain` / `langgraph` / `langgraph-checkpoint-postgres` / `langchain-mcp-adapters` / `mcp` / `pymilvus` / `rank-bm25` / `celery` / `langfuse`，锁定精确版本；**同步更新 import-linter 分层契约**（新增 `agent`/`mcp_server`/`obs`/`sandbox` 层，否则 lint 报 Missing layer） | `uv sync` 成功；`uv run lint-imports` 通过 |
| 1.2 | `.env.example` | 新增 `CELERY_*`、`MILVUS_URI`、`EMBEDDING_*`、`LANGFUSE_*`（只写变量名，不写值） | 缺项时 `config` 启动报清晰错误 |
| 1.3 | `docker-compose.yml` | `milvus` 走 `--profile vector`；`worker` 服务；Langfuse 走 `--profile obs` 或用 Cloud | `docker compose --profile vector up -d` 后 19530 可连 |
| 1.4 | `infra/celery_app.py` | Celery 实例、`task_time_limit=1800`、`acks_late=True`、broker/backend 分库 | `celery -A ... inspect ping` 有回应 |
| 1.5 | `worker/celery_tasks.py` | `ping_task`（返回版本与 worker id） | 集成测试：`delay()` 后 5s 内拿到结果 |
| 1.6 | `mcp_server/server.py` + `security.py` | stdio server，只注册 `read_file`；路径限制复用 `PathGuard` | 集成测试：`list_tools` 有 read_file；越界路径返回结构化错误 |
| 1.7 | `context/vector.py` | `MilvusClient` 封装：create/upsert/search，后端 `lite|standalone` 可切 | 集成测试：写 20 条 → top-3 命中预期 |
| 1.8 | `agent/graph.py` + `checkpointer.py` | 2 节点演示图（`step_a → interrupt → step_b`），PostgresSaver | 集成测试：invoke 到 interrupt → `Command(resume=...)` 完成；`kill` 后重建图仍可续 |
| 1.9 | `obs/langfuse.py` | 客户端初始化 + `trace_task` 上下文管理器 | smoke：一条 trace 成功上报（无密钥时 skip，不假装通过） |
| 1.10 | `tests/stack/*.py` | 6 个 smoke，统一 `@pytest.mark.stack_smoke` | `uv run pytest -m stack_smoke -q` 全绿 |

### 验收标准（全部满足才算 Phase 1 通过）

1. `uv run pytest -q`：既有测试 **0 回归**，新增 smoke 6/6 通过。
2. `uv run ruff check . && ruff format --check . && mypy src && lint-imports` 全绿（mypy strict，不加 `type: ignore` 掩盖）。
3. `docker compose up -d` + `alembic upgrade head` + `celery worker` 三条命令能从零跑通，README 有对应步骤。
4. 每个新依赖都有**至少一个**真实调用点（不存在「装了不用」）。
5. 中断恢复用例：进程被 kill 后，同一 `thread_id` 能从 checkpoint 继续。
6. 单次 smoke 全套耗时 < 90s（保证能进 CI 门禁）。

### 测试用例（Phase 1 必须存在的）

- `test_celery_smoke`：入队 → 结果 → 幂等重复入队不重复执行。
- `test_mcp_smoke`：`list_tools` / `call_tool` / 路径穿越被拒（`../../etc/passwd`、绝对路径、符号链接）。
- `test_milvus_smoke`：upsert 幂等（同 PK 两次不重复）、filter `repo_id` 生效。
- `test_langgraph_interrupt`：中断 → 恢复 → 副作用只执行一次（用计数器断言）。
- `test_langfuse_smoke`：无密钥时 skip 并输出原因，有密钥时断言 trace_id 非空。
- `test_config_smoke`：缺失必填项时报错信息包含变量名。

---

## 十四、风险与技术难点

| # | 风险 | 概率 | 影响 | 应对 |
|---|---|---|---|---|
| R1 | 旧实现与新栈正交，迁移期出现两套状态机 | 高 | 高 | 严格按 §五 顺序；每步先共存后删除；状态只允许走 `state_machine` |
| R2 | LangGraph 状态不可序列化（注入 live 对象） | 高 | 中 | State 只放 id/原始数据；工具在节点内构造；CI 加「state 可 json.dumps」断言 |
| R3 | interrupt 前副作用在恢复时重放导致重复插入 | 中 | 高 | 所有写库带幂等键；smoke 用计数器断言「只执行一次」 |
| R4 | worker 容器内调 Docker（DinD）需挂 socket | 高 | 高 | 开发期 worker 跑宿主；部署期用 socket-proxy 限制到白名单镜像，README 标注风险 |
| R5 | Milvus standalone 资源占用大（etcd+minio+milvus） | 中 | 中 | 开发/CI 用 Milvus Lite，`--profile vector` 才起 standalone；两后端同一接口 |
| R6 | 新库版本漂移（LangGraph/MCP/Langfuse 迭代快） | 高 | 中 | 锁定精确版本 + smoke 测试；升级单独一个 PR |
| R7 | 20 条真实评测难以构造且烧钱 | 高 | 高 | 用单仓库历史 bugfix commit 反向构造（revert 修复）；单条成本上限 ¥0.5，总预算 ¥20；dry-run 先行 |
| R8 | 工期紧 | 高 | 中 | 砍功能清单见下 |
| R9 | 32k 成本断崖被破坏 | 中 | 中 | 保留 assembler 预算裁剪；每次 LLM 调用前断言输入 token < 32k，越档写事件 |
| R10 | 基线里 4 条 LLM smoke 全 skip（缺 key）、1 条真实克隆失败 | 已发生 | 中 | ✅ **已关闭（2026-12-12）**：LLM 4 条真跑通过（¥0.003）；克隆失败实为 `kill_after_timeout` 在 Windows 不支持，已改 subprocess + 按错误码分流，详见 `MIGRATION.md` §二 |

**可砍功能（按顺序砍，不影响验收主线）**：用户 JWT 多用户 → Langfuse 自托管（改 Cloud）→ Groovy/多语言 AST → 向量重排 → SSE 流式 → 简易前端页面。

---

## 十五、待确认清单

| # | 待确认 | 影响 |
|---|---|---|
| 1 | 起点选 A（增量替换）还是 B（重写） | 决定后续所有排期 |
| 2 | 模型供应商：保留 DashScope `qwen3.7-flash`，还是切通用 OpenAI 兼容配置 | 影响配置与成本表 |
| 3 | 向量/观测形态：Milvus Lite + Langfuse Cloud（省资源），还是全本地 Docker | 影响 compose 与机器要求 |
| 4 | 是否需要多用户 JWT（还是单 API Key） | 影响 1–1.5 天工期 |
| 5 | 评测仓库选型（自有小型仓库 vs 公开仓库历史 commit） | 影响数据集构造方式 |

### [待核实] 技术细节（禁止凭记忆硬编）

- `langfuse==5.3.0` 的 LangChain `CallbackHandler` 导入路径与初始化参数 —— 核实：Langfuse 官方 v3/v5 文档与迁移指南。
- `mcp==2.3.0` 的 `FastMCP` 构造与 stdio 启动方式 —— 核实：modelcontextprotocol/python-sdk README。
- `langgraph-checkpoint-postgres==3.3.0` 的 `AsyncPostgresSaver` 初始化与 schema 创建方式 —— 核实：LangGraph persistence 文档。
- `pymilvus==3.0.4` 本地 Lite 模式的功能边界（是否支持 filter/多 collection）—— 核实：Milvus Lite 限制页。
- `langchain-mcp-adapters==0.3.2` 的 `MultiServerMCPClient` stdio 配置写法 —— 核实：仓库 README。
- Langfuse 自托管是否需要 ClickHouse —— 核实：self-hosting 文档。

上述每一项都会在 S1 用一条 smoke 测试「先验证再使用」，验证不通过则换方案，不硬撑。
