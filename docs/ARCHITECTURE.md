# RepoPilot 架构设计

> 版本：v0.1（Phase 0 初稿）  
> 状态：设计稿，未实现。Phase 1 落地时以本文为基准；偏离需在"决策记录"中登记理由。



---

## 零、先回答：真的需要 Agent 吗？

按判定口诀：**能不能写出 if/else 穷举所有分支？**

| 阶段                  | 分支能否穷举                     | 结论                   |
| ------------------- | -------------------------- | -------------------- |
| prepare（克隆、扫描、摘要）   | 能                          | **固定流程**，不需要 Agent   |
| explore（定位相关代码）     | 不能——查哪个文件、搜什么关键词取决于问题与仓库内容 | **需要 Agent**         |
| plan（制定修复计划）        | 不能——计划内容取决于定位结果            | **需要 Agent**         |
| fix（修改代码）           | 不能——怎么改取决于具体缺陷             | **需要 Agent**         |
| verify（跑测试）         | 能                          | **固定流程**             |
| verify → fix 迭代     | 不能——如何根据失败反馈调整             | **需要 Agent**（这是核心价值） |
| report（生成 Diff 与报告） | 能                          | **固定流程**             |

**结论**：RepoPilot 需要 Agent，但**只在 explore / plan / fix 三个阶段需要自主性**。

由此得出核心架构决策：

> **固定外层流程 + 局部有界自主循环**，而不是"一个大 while 循环包办一切"。

这个判定直接决定了后面所有设计：

- 阶段是**权限边界**，不是提示词分段——`explore` 阶段模型拿不到 `apply_patch`。
- 固定阶段不消耗模型决策预算，也不引入不确定性。
- 每个自主阶段独立设置 `max_steps`，避免单一大循环的失控。

---

## 一、整体架构

### 1.1 分层视图

```mermaid
flowchart TD
    subgraph API["API 层"]
        R1[tasks router]
        R2[events router]
        R3[review router]
    end

    subgraph Engine["Task Engine 层"]
        Q[Redis 队列]
        W[Async Worker]
        SM[任务状态机]
    end

    subgraph Orch["Orchestrator 层"]
        P[Pipeline 阶段编排]
        IT[Iteration 迭代控制]
    end

    subgraph Runtime["Agent Runtime 层"]
        LOOP[有界执行循环]
        BUD[Budget 预算]
        GUARD[Guard 停止条件]
        EVT[Event Recorder]
    end

    subgraph Tools["Tool System 层"]
        REG[Tool Registry + 权限分级]
        T1[list_files / search_code / read_file / inspect_symbol]
        T2[apply_patch]
        T3[run_tests]
        T4[git_diff / git_status]
    end

    subgraph Ctx["Context Builder 层"]
        CM[Repo Map]
        CS[Code Search]
        CA[Context Assembler]
    end

    subgraph WS["Workspace 层"]
        PG[Path Guard]
        LW[LocalWorkspace]
        DW[DockerWorkspace]
        GO[Git Ops]
    end

    subgraph Infra["基础设施层"]
        LLM[LLM Client]
        DB[(PostgreSQL)]
        RD[(Redis)]
        DK[Docker]
        LOG[structlog + trace_id]
    end

    R1 --> SM
    R2 --> DB
    R3 --> SM
    SM --> Q
    Q --> W
    W --> P
    P --> IT
    P --> LOOP
    IT --> LOOP
    LOOP --> BUD
    LOOP --> GUARD
    LOOP --> EVT
    LOOP --> LLM
    LOOP --> REG
    REG --> T1 & T2 & T3 & T4
    T1 --> Ctx
    T3 --> WS
    T2 --> WS
    T4 --> GO
    Ctx --> CS
    Ctx --> CM
    Ctx --> CA
    CS --> WS
    T1 --> PG
    T2 --> PG
    T3 --> PG
    PG --> LW
    PG --> DW
    LW --> GO
    DW --> DK
    EVT --> DB
    SM --> DB
    SM --> RD
    LOOP -.日志.-> LOG
```

### 1.2 依赖方向（严格单向）

```
eval → api → worker → orchestrator → runtime → tools → context → workspace → llm → infra → domain
                                        ↓                    ↓
                                    context → workspace   execution
                                                          ├─ LocalExecutor
                                                          └─ DockerExecutor
```

`infra` 内部：`db/`（PostgreSQL + Alembic）、`queue.py`（Redis 唤醒 + 取消标志）、
`events.py`（事件缓冲与事务落库）、`store.py`（任务状态机持久化）、
`state_machine.py`（合法流转表）。

**规则**：

- 上层可依赖下层，**下层绝不反向依赖上层**。
- `runtime` 依赖 `tools` 的**抽象**（Tool Protocol），不依赖具体工具实现。
- `tools` 依赖 `workspace` 的**抽象**（Workspace Protocol），不依赖 Local / Docker 实现。
- `context` 被 `tools` 与 `runtime` 使用，只依赖 `workspace`。
- 跨层传递用 DTO（Pydantic），不传 ORM 对象。
- `eval` 位于最上层：它**驱动**整条流水线来评测，是「使用者」而非「被依赖者」。
  **任何生产模块都不得 import `eval`**——否则生产代码会带上评测副作用
  （oracle 补丁、临时仓库、假 LLM）。

**防循环依赖**：用 `import-linter` 在 CI 中固化契约（见 DEVELOPMENT_PLAN 质量门禁）。

> **当前状态**：`repopilot.infra` 与 `repopilot.worker` 已在 Phase 3 落地，
> `lint-imports` 的 3 个契约全部 KEPT（含「生产模块不得依赖 eval」）。
> `tests/test_architecture.py` 的 AST 检查保留为第二道防线——它读的是
> `pyproject.toml` 里的层顺序，避免两处漂移；已用变异验证确认能精准拦截违规。
> `repopilot.engine` 尚未创建（Task Engine 的职责已由 `worker` 承担，
> 是否需要独立 engine 层待 Phase 5 决定）。

---

## 二、模块职责

### 2.1 API 层（`src/repopilot/api/`）

| 组件                 | 职责                     | 不做          |
| ------------------ | ---------------------- | ----------- |
| `app.py`           | FastAPI 应用装配、生命周期、中间件  | 不含业务逻辑      |
| `routes/tasks.py`  | 任务创建、列表、详情、取消          | 不直接操作 DB 细节 |
| `routes/events.py` | 执行轨迹查询、SSE 推送          | 不解析事件内容     |
| `routes/tasks.py` | 任务 CRUD + 取消 + 人工审核（approve / reject） | 不绕过状态机 |
| `schemas.py`       | 请求响应 Pydantic 模型       | 不复用 ORM 模型  |
| `deps.py`          | 依赖注入（DB session、配置）    | 不含全局可变状态    |

**要点**：API 层是薄层。所有状态流转必须经 Task Engine 的状态机，API 不允许直接改 `tasks.status`。

### 2.2 Task Engine 层（`src/repopilot/engine/`）

| 组件                 | 职责               | 关键点                     |
| ------------------ | ---------------- | ----------------------- |
| `state_machine.py` | 任务状态流转规则         | 条件更新 + 影响行数判断，防并发抢任务    |
| `queue.py`         | Redis 入队 / 消费    | **Redis 只做唤醒，不做互斥唯一保障** |
| `worker.py`        | 异步 Worker 主循环    | 优雅停机、孤儿容器清理             |
| `repository.py`    | 任务 / 运行 / 事件的持久化 | 事务边界在此层控制               |
| `cancel.py`        | 取消标志管理           | Redis key + 进程内 Event   |

**要点**：Worker 与 API 是**独立进程**。Phase 1 为验证核心假设可先合并（用 `BackgroundTasks`），Phase 3 必须分离。

### 2.3 Orchestrator 层（`src/repopilot/orchestrator/`）

| 组件             | 职责                                                    |
| -------------- | ----------------------------------------------------- |
| `pipeline.py`  | 阶段编排：prepare → explore → plan → fix → verify → report |
| `phases.py`    | 各阶段定义：工具白名单、prompt 版本、max_steps                       |
| `iteration.py` | 迭代控制：max_iterations、无进展检测、测试反馈提炼                      |

**要点**：这是"固定外层流程"的落地点。Orchestrator 决定"现在该干什么"，Runtime 决定"这一步怎么执行"。

### 2.4 Agent Runtime 层（`src/repopilot/runtime/`）

| 组件          | 职责                           |
| ----------- | ---------------------------- |
| `loop.py`   | 有界执行循环：Think → Act → Observe |
| `state.py`  | 阶段内状态：消息历史、步数、已调用工具          |
| `budget.py` | 成本与 token 预算护栏               |
| `guard.py`  | 停止条件：步数、预算、墙钟、重复动作、危险操作      |
| `events.py` | 事件记录器：每轮请求 / 响应 / 工具调用       |
| `parser.py` | 模型响应解析：工具调用提取、非法输出处理         |

**Runtime 的核心契约**（这是整个系统最关键的一段逻辑）：

```python
# 概念骨架，非最终代码
async def run_phase(phase: Phase, ctx: PhaseContext) -> PhaseResult:
    state = state_for(phase, ctx)
    budget = ctx.budget
    deadline = ctx.started_at + phase.wall_clock_limit

    for step in range(1, phase.max_steps + 1):
        # 1. 停止条件前置检查（取消 / 预算 / 墙钟 / 无进展）
        if await guard.should_stop(state, budget, deadline):
            return state.stopped_result(guard.reason)

        # 2. 请求模型（显式超时 + 重试 + 成本累计）
        resp = await llm.chat(
            messages=state.messages, tools=phase.toolset, timeout=phase.llm_timeout
        )
        budget.consume(resp.cost)  # 超额抛 BudgetExceeded，由上层降级
        events.record_llm(resp, step)

        # 3. 解析：非法输出 → 结构化错误回传模型自我修正，不崩溃
        calls = parser.extract_tool_calls(resp)
        if not calls:
            return state.finished_result(resp.text)

        # 4. 执行工具（统一异常收敛，不抛到循环外）
        for call in calls:
            if not phase.allows(call.name):
                obs = ToolResult.blocked("tool_not_allowed_in_phase", hint=...)
            else:
                obs = await registry.execute(call, ctx)
            events.record_tool(call, obs, step)
            state.append_observation(obs)

        # 5. 完成判定
        if state.goal_reached():
            return state.success_result()

    return state.exhausted_result()  # 步数耗尽：返回已有结果 + 未完成说明
```

**硬约束**：

- 无 `while True`；`for ... range(max_steps + 1)` 是唯一循环形式。
- 每个 `await` 外部调用都有显式超时。
- 工具失败不中断循环——结构化错误回传模型，让它自我修正。
- 每一轮都落事件，不可跳过。

### 2.5 Tool System 层（`src/repopilot/tools/`）

| 组件            | 职责                                         |
| ------------- | ------------------------------------------ |
| `base.py`     | `Tool` 协议：输入 / 输出模型、权限级别、描述、JSON Schema 生成 |
| `registry.py` | 工具注册、阶段白名单校验、执行包装（超时、截断、事件）                |
| `errors.py`   | 工具错误码体系                                    |
| `impl/*.py`   | 8 个具体工具                                    |

**统一返回契约**（所有工具必须遵守）：

```python
class ToolResult(BaseModel):
    ok: bool
    data: dict | None = None  # 成功时的结构化结果
    error_code: str | None = None  # 失败时的机器可读错误码
    message: str | None = None  # 人类可读说明
    hint: str | None = None  # 给模型的修正建议
    truncated: bool = False  # 结果是否被截断
    meta: dict = {}  # 耗时、字节数等
```

**关键设计**：工具**不抛异常到 Agent 循环**。参数校验失败、路径越界、超时、权限不足全部转成 `ok=False` 的结构化结果 + `hint`。这让模型有机会自我修正，而不是让整条链路崩掉。

**权限分级**：

| 级别      | 工具                                                                              | 执行策略                        |
| ------- | ------------------------------------------------------------------------------- | --------------------------- |
| L0 只读   | `list_files` `search_code` `read_file` `inspect_symbol` `git_diff` `git_status` | 直接执行                        |
| L1 可撤销写 | `apply_patch`                                                                   | 直接执行 + 审计日志 + 幂等键 + git 可回滚 |
| L2 不可逆写 | （Phase 1 无）                                                                     | 强制 human-in-the-loop        |
| L3 禁止   | 任意 shell、读写凭据、访问内网、push 到远端                                                     | **不提供该工具**                  |

`apply_patch` 定为 L1 的理由：改动在工作目录内、git 可完整回滚、且是修复任务的必要手段。若定为 L2 则每轮修改都要人工确认，Agent 无法自主迭代。**但它必须配合"人工审核最终 Diff"这个兜底**——`reviewing` 状态不可跳过。

### 2.6 Workspace 层（`src/repopilot/workspace/`）

| 组件              | 职责                                  |
| --------------- | ----------------------------------- |
| `base.py`       | `Workspace` 协议：路径解析、读写、执行命令、Git 操作  |
| `path_guard.py` | 路径安全：规范化、越界拒绝、符号链接逃逸防护              |
| `local.py`      | `LocalWorkspace`：宿主机执行（Phase 1）     |
| `docker.py`     | `DockerWorkspace`：容器执行（Phase 2）     |
| `git_ops.py`    | clone / status / diff（**不实现 push**） |

**Path Guard 是最重要的安全边界**，规则：

1. 输入路径解析为绝对路径（`Path.resolve()`）。
2. 规范化后必须位于 `workspace.root` 之内（前缀比较用 `is_relative_to`，不用字符串 `startswith`）。
3. 拒绝任何包含 `..` 的原始输入（即使 resolve 后安全，也拒绝——模型不该生成这种路径）。
4. 符号链接：解析目标后重新校验，防止链接指向外部。
5. 拒绝绝对路径输入（除非在 root 之内）。
6. 拒绝大小写不敏感文件系统上的大小写欺骗（Windows 特有）。

**Workspace 协议**（Local 与 Docker 共用）：

```python
class Workspace(Protocol):
    root: Path

    def resolve(self, rel_path: str) -> Path: ...          # 内部调用 path_guard
    async def read_file(self, rel: str, start: int, end: int) -> FileContent: ...
    async def write_file(self, rel: str, content: str) -> None: ...
    async def list_files(self, pattern: str, ...) -> list[FileEntry]: ...
    async def search(self, pattern: str, ...) -> list[SearchHit]: ...
    async def exec(self, cmd: AllowedCommand, timeout: float) -> ExecResult: ...
    async def git_status(self) -> GitStatus: ...
    async def git_diff(self, ...) -> str: ...
    async def cleanup(self) -> None: ...
```

`exec` 的参数类型是 `AllowedCommand`（枚举 + 受控参数），**不是 `str`**。这是"禁止模型生成任意 shell"的类型级保障：模型无法构造出一个不在枚举里的命令。

### 2.7 Context Builder 层（`src/repopilot/context/`）

| 组件             | 职责                              |
| -------------- | ------------------------------- |
| `repo_map.py`  | 目录结构、文件类型分布、测试框架识别、入口文件         |
| `search.py`    | 代码搜索：优先 ripgrep，缺失时降级 Python 实现 |
| `symbols.py`   | AST 符号提取与调用关系（Phase 4）          |
| `assembler.py` | 上下文组装 + token 预算裁剪              |

**为什么不用向量数据库**：

1. 代码检索的**精确性**优先。`search_code` 找 `def login` 要的是精确命中，不是"语义相近"。
2. 向量库引入额外基础设施、embedding 成本、以及**检索结果不可解释**——Agent 改错文件时你无法回答"为什么它看了这个文件"。
3. 关键词 + 路径 + 符号 + 调用关系已覆盖主场景，且每一跳都可追溯到事件。

### 2.8 执行隔离层（`src/repopilot/workspace/execution.py` + `docker.py`，Phase 2 已落地）

| 组件 | 职责 | 不做 |
|---|---|---|
| `Executor` | 命令执行协议：`run()` + `prepare_argv()` | 不解析业务语义 |
| `LocalExecutor` | 宿主机执行；进程组级超时终止 | 不提供 OS 级隔离 |
| `ContainerManager` | 容器创建 / 清理 / 孤儿扫描 | 不执行业务命令 |
| `DockerExecutor` | `docker exec` 进容器执行 | 不做命令白名单（那是工具层职责） |
| `ExecutionBackend` | 镜像 / 网络 / 资源 / 超时配置 | 不存密钥 |

**为什么执行层与 Workspace 分离**：
`Workspace` 协议负责**文件与 Git 操作**（read/write/diff），这些只在独立目录做文本处理，
工具层已有 PathGuard 硬拦截路径逃逸。执行层负责**运行代码**——`pytest` 会 import
仓库里的 `conftest.py`，那是来自公开仓库的任意代码，是唯一需要 OS 级隔离的地方。
把隔离点收窄到执行层，避免每个 `read_file` 都多一次 `docker exec`。

**容器安全默认**：`network=none`、根文件系统只读、不挂载 Docker Socket 与宿主机敏感目录、
只挂载任务工作目录（rw）、`/tmp` 用 64MB tmpfs、限制内存/CPU/PIDs。
执行环境剥离所有 `API_KEY`/`SECRET`/`TOKEN` 变量——防止 `conftest.py` 读到密钥。

**失败语义**：容器丢失 / daemon 不可用 → `InfraError(retryable=False)`；
测试失败（exit 1）→ 正常的 `CommandResult(ok=False)`。
两者必须区分——前者是基础设施故障，后者是模型需要修的代码问题。

### 2.9 基础设施层（`src/repopilot/infra/`，Phase 3 已落地）

| 组件 | 职责 |
|---|---|
| `db/base.py` | `DeclarativeBase` + 命名约定（约束名可预测，迁移 diff 稳定） |
| `db/models.py` | 10 张表的 ORM 模型；**不定义 `relationship()`**，全部显式 join（避免 async 惰性加载抛 `MissingGreenlet`） |
| `db/session.py` | 异步引擎与 session 工厂；`Database` 支持 `session()` 上下文 |
| `store.py` | `PostgresTaskStore` + `TaskSnapshot` DTO；`claim()`（queued→running 条件更新）、`transition()`（状态机校验）、`register_workspace()`/`destroy_workspace()` |
| `queue.py` | `TaskQueue`（LPUSH/BRPOP 唤醒，去重键，取消标志）+ `CancelFlag`（Redis 跨进程 + 进程内 Event） |
| `events.py` | `DbEventRecorder`：同步 `record()` 缓冲 + 异步 `flush()` 在**单事务**写 `run_events` 与 `patches` |
| `state_machine.py` | 合法状态流转表；`failed` 不是终态（retryable 可重排），`completed`/`cancelled` 无出边 |

> `llm/` 与 `logging.py` / `config.py` 位于 `src/repopilot/` 顶层而**不在** `infra/` 内，
> 因为它们是被多层直接依赖的横切能力，放进 infra 会制造反向依赖。

### 2.9.1 Worker 层（`src/repopilot/worker/`，Phase 3 已落地）

| 组件 | 职责 |
|---|---|
| `worker.py` | 认领（PG 条件更新 + rowcount）、执行（复用 `TaskPipeline`）、状态流转、恢复（queued 重排 / running 标失败）、僵尸目录清扫 |
| `retry.py` | 重试决策只看 `RepoPilotError.retryable`；未预期异常不重试（避免放大未知破坏） |
| `cli_worker.py` | 独立进程入口，与 API 分离部署 |

**取消的实时性**：Worker 把 Redis 取消标志桥接成 `threading.Event`（1s 轮询），
供 `subprocess` / `docker exec` 所在的工作线程读取；Agent 循环内的模型请求
则以 `asyncio.wait(timeout=1s)` 轮询取消并取消 task。`CommandResult` 区分
成功 / 超时 / 取消三态，取消不会被当成「测试失败」回灌给模型。

### 2.10 评测层（`src/repopilot/eval/`，Phase 1 已落地）

原计划在 Phase 6 才做评测，**实际提前到 Phase 1**——因为「LLM 能否可靠定位并修复问题」
是整个项目的核心假设（R20）。核心假设没验证就推进隔离、异步、上下文工程，
等于给一个不确定的东西堆运维负担。

| 组件             | 职责                                                        |
| -------------- | --------------------------------------------------------- |
| `fixtures.py`  | 5 个难度分层 fixture，用代码定义 + `materialize()` 落成**真 git 仓库**          |
| `metrics.py`   | 阈值、决策表、`EvalReport`、定位/补丁一次成功的判据                         |
| `runner.py`    | `EvalRunner` + `OracleLLM`（dry-run 用已知正确答案验证评测器本身）           |
| `scripts/eval_e2e.py` | CLI 入口                                              |

**设计要点**：

- **fixture 用代码定义而非散落目录**：每个 fixture 都要被 `git init` + commit 后交给
  流水线，散落目录做不到；期望答案（目标文件 / 目标符号 / oracle 补丁）与源码放在一起
  不会漂移；新增 fixture 只需加一条数据。
- **必须落成真 git 仓库**：流水线的 `git_diff` / `git_status` / 基线 commit 都依赖 git，
  用假仓库会让评测结论不可信。
- **dry-run 满分是硬要求**：oracle 已知正确答案，拿不到满分说明**评测链路**有问题，
  而不是模型不行。这是区分「评测器 bug」与「模型能力不足」的关键手段——两者后续
  动作完全不同。
- **fixture 有效性由测试守护**：每个 fixture 必须满足「修复前测试真的失败、
  修复后真的通过、oracle 锚点唯一」。fixture 本身是坏的，评测结论毫无意义。
- **越档率按调用加权**而非按任务平均：一次越档的调用成本是同档的 3.08 倍，
  按任务平均会稀释掉真实的成本风险。

---

## 三、核心业务流程

### 3.1 端到端流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant API as API
    participant Q as Redis 队列
    participant W as Worker
    participant O as Orchestrator
    participant R as Agent Runtime
    participant T as Tool System
    participant WS as Workspace
    participant L as LLM
    participant DB as PostgreSQL

    U->>API: POST /tasks {repo_url, problem}
    API->>DB: INSERT task (pending) + config_snapshot
    API->>Q: LPUSH 任务
    API-->>U: 202 {task_id, trace_id}

    Q->>W: BRPOP 任务
    W->>DB: UPDATE status=running WHERE status=queued (认领)
    W->>O: run_pipeline(task)

    O->>WS: prepare: clone + 扫描
    O->>DB: INSERT workspace + event
    O->>R: explore 阶段（只读工具白名单）

    loop explore: 最多 N 步
        R->>L: chat(messages, tools=只读集)
        L-->>R: tool_calls
        R->>T: execute(search_code / read_file ...)
        T->>WS: 读取（path_guard 校验）
        WS-->>T: 结果
        T-->>R: ToolResult（截断 + 结构化）
        R->>DB: INSERT run_events
    end

    R-->>O: 探索结论
    O->>R: plan 阶段（无工具）
    R-->>O: 结构化修复计划

    loop 迭代: 最多 max_iterations
        O->>R: fix 阶段（读写工具）
        R->>T: apply_patch（幂等键 + 锚点校验）
        T->>WS: 写文件
        T-->>R: 结果
        O->>T: verify: run_tests（白名单命令 + 超时）
        T->>WS: exec
        WS-->>T: exit_code + 输出
        T-->>O: TestResult
        O->>DB: INSERT test_results + patches
        alt 测试通过
            O->>O: 退出迭代
        else 失败且迭代未耗尽
            O->>O: 提炼失败反馈 → 下一轮 fix
        end
    end

    O->>O: report: 生成 diff + 说明 + 报告
    O->>DB: UPDATE status=reviewing + artifacts
    U->>API: POST /tasks/{id}/review {approve}
    API->>DB: UPDATE status=completed
```


### 3.2 阶段与工具白名单

| 阶段 | 类型 | 工具白名单 | max_steps | 产出 |
|---|---|---|---|---|
| `prepare` | 固定 | 无（不调模型决策） | — | 仓库摘要、workspace 记录 |
| `explore` | 自主 | `list_files` `search_code` `read_file` `inspect_symbol` `git_status` | 12 | 相关文件与符号清单、定位结论 |
| `plan` | 自主（无工具） | 无 | 2 | 结构化修复计划（改哪些文件、怎么改、为什么） |
| `fix` | 自主 | `read_file` `apply_patch` `git_diff` `git_status` | 10 | 代码变更 |
| `verify` | 固定 | `run_tests` | — | 测试结果 |
| `report` | 固定 | `git_diff` | — | Diff、修复说明、测试报告 |

**阶段是权限边界**：`explore` 阶段模型即使"想"改代码也拿不到 `apply_patch` 工具。这是防止"还没看清问题就动手"的结构性保障。

### 3.3 迭代控制

```mermaid
flowchart TD
    A[进入 fix 轮次 N] --> B[fix 阶段: 修改代码]
    B --> C[verify: run_tests]
    C --> D{exit_code == 0?}
    D -->|是| E[成功 → report]
    D -->|否| F[提炼失败反馈]
    F --> G{N < max_iterations?}
    G -->|否| H[失败: 迭代耗尽 + 保留最佳结果]
    G -->|是| I{有进展?}
    I -->|否| J[失败: 无进展提前退出]
    I -->|是| K[下一轮] --> A
```

**"有进展"判定**（任一命中即视为有进展）：
- 失败用例数减少。
- 失败用例集合发生变化（不是同一批失败）。
- 错误类型从"语法错误 / 导入错误"变为"断言失败"（说明改动生效了）。

**连续 2 轮无进展** → 提前退出，不烧完 max_iterations。

---

## 四、关键设计决策与取舍

### 4.1 决策记录

| # | 决策 | 选择 | 替代方案 | 理由 |
|---|---|---|---|---|
| D1 | 自主性范围 | 固定外层 + 局部自主（3 个自主阶段） | 一个大 while 循环包办一切 | 降低不确定性；阶段成为权限边界；固定步骤不耗模型预算 |
| D2 | 行动空间 | 结构化工具（8 个，Pydantic 校验） | bash 为唯一工具（mini-swe-agent 路线） | 安全要求明确禁止宿主机执行任意 shell；结构化工具可审计、可校验、可做权限分级。**代价**：工具集固定，遇到未覆盖需求时无法变通——但这正是范围可控的代价 |
| D3 | 补丁方式 | 精确锚点匹配（唯一上下文）+ 语法校验 + 失败三段回显 | 整文件重写 / 模糊匹配 | 整文件重写易丢失无关代码且 token 昂贵；模糊匹配会静默错改。锚点未命中或多重命中一律拒绝。**SWE-agent 论文实测：编辑失败一次后成功率从 90.5% 掉到 57.2%，cascading failed edits 占失败 23.4%**——失败处理质量是决定性因素 |
| D3b | 失败回显格式 | 三段：错误类型 + 拟应用内容 + 原文相关窗口 | 只返回"锚点未命中" | SWE-agent 论文明确三者缺一都会恶化。模型需要看到原文才能修正锚点 |
| D3c | 搜索结果上限 | 结果数上限（如 50），**超限不返回结果，而是要求更具体的 query** | 返回海量结果或静默截断 | SWE-agent 实测"迭代式 grep 搜索（12.0%）比完全无搜索（15.7%）更差"——搜索输出设计比有没有搜索更重要 |
| D4 | 代码检索 | 关键词 + 路径 + AST 符号 + 调用关系 | 向量数据库 RAG | 精确性优先；可解释；无额外基础设施。**代价**：跨文件语义关联能力弱——接受，因为主场景是精确定位 |
| D5 | 事件存储 | 关系表 `run_events`（权威）+ 可选 OTel 导出 | 只用 OpenTelemetry | 任务轨迹需要可查询、可统计、可回放的关系数据；OTel 擅长链路但不适合做业务查询主存储 |
| D6 | 任务认领 | 条件更新 + 影响行数 | Redis 分布式锁 | 数据库是权威状态；锁失效 / 过期会带来"两个 Worker 同时跑"的窗口 |
| D7 | 取消机制 | 协作式（Redis key + 进程内 Event） | kill -9 进程 | 强杀会留下不一致的 workspace 与半写状态；协作式可在每步边界干净退出 |
| D8 | 编排框架 | 自己实现 | LangChain / LangGraph | 项目目标明确要求理解并实现 Runtime 核心机制；框架抽象会掩盖关键细节，且本项目控制流不复杂 |
| D9 | Phase 1 执行环境 | `LocalWorkspace` + 严格 path_guard | 一开始就上 Docker | **先验证核心假设**（LLM 能否可靠修复），再加隔离负担。但路径安全从第一天严格实现 |
| D10 | `run_tests` 命令来源 | 配置白名单模板 + 受控参数 | 模型自由拼命令 | 类型级保障：`exec(cmd: AllowedCommand)` 而非 `exec(cmd: str)` |
| D11 | Prompt 管理 | 独立文件 + 语义化版本 + span 埋版本号 | 内嵌代码字符串 | Prompt 是代码，必须版本化、可回滚、可追溯 |
| D12 | 模型抽象 | `LLMClient` Protocol + 配置切换 | 直接用 OpenAI SDK | 业务代码不硬编码模型信息；可替换供应商；便于测试 |
| D13 | 限制配置位置 | **统一 `PhaseLimits` 结构**（max_steps / budget / wall_clock / max_format_errors / max_repeat）在阶段定义一处声明 | 散落在 model / tools / agent 各层 | SWE-agent 的反面教材：限制分散在三层（`per_instance_cost_limit` / `tools.total_execution_timeout` / `agent.max_requeries`），主线甚至缺 `step_limit`。散落后无法回答"这个任务到底有哪些上限" |
| D14 | 测试文件保护 | **工具层路径级硬拦截**（`apply_patch` 拒绝测试路径，需显式允许标志）+ 审核阶段检查 | 只写进 prompt 软约束 | SWE-agent 靠 prompt + submit 前自检软约束，**缺硬拦截**。RepoPilot 的项目要求明确"不允许通过删除测试或降低检查标准解决问题"，这必须是工具层的强制约束，不能依赖模型听话 |
| D15 | 失败兜底产出 | 任何异常路径都产出当前最佳 diff + 已完成部分说明 | 失败即丢弃全部工作 | SWE-agent 的 `attempt_autosubmission_after_error` 实践：中途异常也 `git add -A && git diff --cached` 兜底提交。失败轨迹的成本是成功的 2 倍，不能让工作白费 |
| D16 | 思考模式（`enable_thinking`） | **分阶段差异化**：`plan` / `fix` 开启；`explore` / `verify` / `report` 关闭 | 全局默认开启 / 全局关闭 | `qwen3.7-flash` **默认开启思考**且思维链 token 按输出价计费。因单价低 48x，思考的成本影响远小于 max，策略从「省钱」改为**「质量优先」**：`plan` / `fix` 的推理收益远大于其成本；`explore` 关思考主要为了降延迟 |
| D17 | 上下文缓存 | **固定前缀设计**：`system prompt + 仓库摘要 + 工具 schema` 严格放在消息最前且逐轮不变 | 不启用缓存 | 缓存命中 ¥0.04/M vs 原价 ¥0.2/M（**降 80%**）。**但优先级低于守住 32k 档**——见 D19 |
| D18 | 默认预算 | `budget_cny` 默认 **¥5**，硬上限 ¥10，日预算 ¥100 | ¥2.0（初稿）/ ¥15（qwen4-max 时期） | 守住 32k 档时单任务仅 ¥0.05–0.35；失守时 ¥1.0–2.9。¥5 覆盖失守场景 70 步（¥2.86）的 1.7 倍余量 |
| **D19** | **上下文预算目标** | **死守 32k 输入**：软上限 30k，26k 强制裁剪，>32k 越档告警 | 按 1M 窗口规划（初稿） | **`qwen3.7-flash` 阶梯计价：输入 32,000 → 33,000（+3%）成本涨 3.1 倍，且输出同步涨 3 倍**。这推翻了初稿按 1M 窗口做的上下文设计（`fixed_prefix` 18k → 6k，`tool_output_max_chars` 4000 → 3000）。详见 §10.2 |
| **D20** | **阶段级模型路由**（升级路径） | 质量不达标时：`explore` 用 flash，`plan` / `fix` 用 `qwen4-max` | 全局切换模型 | `explore` 占步数 50%+ 但决策简单，用 flash 足够；`plan` / `fix` 决策密集但步数少。成本远低于全局 max，质量接近全局 max |
| **D21** | **仓库来源范围** | **只支持公开仓库（HTTPS）+ 本地路径** | 支持私有仓库 | 用户决策。省掉凭据存储、凭据注入、SSH 挂载例外、内网网络例外四套设计。私有仓库若要做需单独立项（Phase 6 之后） |

### 4.2 明确拒绝的复杂度

| 拒绝项 | 理由 |
|---|---|
| 多 Agent 协作 / 委托 | 阶段化单 Agent 已足够；多 Agent 的成本、延迟、调试难度不成比例 |
| 通用事件总线（pub/sub） | OpenHands 用 EventStream 解耦 Controller / Runtime / Server 三方；RepoPilot 是单进程编排 + 关系表事件，用不上 |
| 插件系统 / 微 Agent（microagent） | 通用性带来的复杂度；本项目工具集固定为 8 个 |
| 浏览器 / 网页操作能力 | 与代码修复无关 |
| Kubernetes / 远程 Runtime | 本地工具定位 |
| 多租户 / 权限体系 | YAGNI |
| 会话级有状态 shell | mini-swe-agent 明确指出有状态 shell 是稳定性隐患；每次 exec 独立更易沙箱化 |

---

## 五、开源项目调研与借鉴


### 5.1 OpenHands（原 OpenDevin）

|  |  |  |  |
| --- | --- | --- | --- |
> **⚠️ 重要前提（已核实）**：`All-Hands-AI/OpenHands` 主分支现已重构为 **Agent Canvas**（React/TS 前端），`openhands/core|controller|events|runtime` 等路径在主分支**已不存在**（GitHub 返回 404）。Agent / Tool / Event / Conversation 实现已迁至独立仓库 **`OpenHands/software-agent-sdk`**（V1）。
>
> 下文 V0 结论来自 **tag 0.55.0** 源码，V1 结论来自 SDK 官方文档。**引用时必须注明版本**，否则会指向已不存在的路径。

**已核实的核心设计**：

| 设计 | 内容 | 来源 |
|---|---|---|
| Event Stream（V0） | `EventStream(EventStore)`：单写线程 + `queue.Queue` + **每 subscriber 独立 `ThreadPoolExecutor(max_workers=1)` + 独立 event loop**；`add_event()` 加锁分配自增 id、打时间戳、**序列化后写 FileStore（每事件一个 JSON + 分页 cache）**、做 secrets 脱敏，再入队广播。订阅者枚举：`AGENT_CONTROLLER / RESOLVER / SERVER / RUNTIME / MEMORY / MAIN / TEST`——Controller、Runtime、Server、Memory **全部只通过事件耦合，无直接方法调用** | tag 0.55.0 源码 |
| Event（V1 演进） | `EventLog` 明确为 **append-only event sourcing**；`ConversationStateUpdateEvent` 走 state-only 路径；服务（StuckDetection / Visualization / Persistence）**只读事件流**。事件分 LLM-convertible（`MessageEvent` / `ActionEvent` / `ObservationEvent` / `UserRejectObservation` / `AgentErrorEvent` / `SystemPromptEvent` / `CondensationSummaryEvent`）与 Internal（`ConversationStateUpdateEvent` / `CondensationRequest` / `Condensation` / `PauseEvent`）。`Event.source`（user/agent/environment）与 LLM role **刻意独立**，文档明确警告"不要从 LLM role 推断事件来源" | [docs.openhands.dev/sdk/arch/events](https://docs.openhands.dev/sdk/arch/events) |
| Action / Observation 体系 | Action：`CmdRunAction` `IPythonRunCellAction` `FileRead/Write/EditAction` `BrowseURL/BrowseInteractiveAction` `AgentThink/Finish/Reject/DelegateAction` `ChangeAgentStateAction` `RecallAction` `MessageAction` `SystemMessageAction` `MCPAction` `TaskTrackingAction` `NullAction`。Observation：`CmdOutput` `IPythonRunCell` `FileRead/Write/Edit` `BrowserOutput` `Error` `AgentStateChanged` `Recall` `AgentDelegate` `UserReject` `Success` `AgentCondensation` `Null`。**Observation 的 `cause` 字段回指 Action id** | tag 0.55.0 + SDK 文档 |
| AgentController | 状态化事件协调器，**不直接执行命令**：订阅 EventStream → `on_event` → `should_step()` → `_step()` → `agent.step(state)` → `event_stream.add_event(action)`，由 Runtime 消费并回写 Observation。`AgentState` 共 13 态：`LOADING / RUNNING / AWAITING_USER_INPUT / PAUSED / STOPPED / FINISHED / REJECTED / ERROR / AWAITING_USER_CONFIRMATION / USER_CONFIRMED / USER_REJECTED / RATE_LIMITED`。状态机是**隐式**的（0.55.0 无 `state_machine.py`）：`_step()` 仅在 `RUNNING` 执行；**`pending_action` 未被 Observation 清除前禁止再 step**（靠 `obs.cause == action.id` 判定） | tag 0.55.0 |
| 终止条件 | `StateTracker.run_control_flags()`（`IterationControlFlag` / `BudgetControlFlag`，**父与 delegate 共享计数**）、`_is_stuck()`（StuckDetector）、`AgentFinishAction` / `AgentRejectAction`、异常映射（认证 / 限流 / 预算 / 上下文超限 → `ERROR` / `RATE_LIMITED`）、`close()` → `STOPPED`。主循环极简（`core/loop.py`）：`while controller.state.agent_state not in end_states: await asyncio.sleep(1)` | tag 0.55.0 |
| Agent.step 契约 | V0：`CodeActAgent.step(state) -> Action` 返回单 Action（内部 `pending_actions` deque 支持并行 tool call）。V1：`Agent.step()` 改为**直接写事件**（`ActionEvent` / `ObservationEvent` / `MessageEvent`），无返回值 | tag 0.55.0 + SDK 文档 |
| Runtime 架构 | docker SDK `from_env()`；容器名 `openhands-runtime-<sid>`；端口段 30000-39999（exec server）、40000-49999（VSCode）、50000+（app），用 `PortLock` 防竞态；volume 支持 bind / named / **`overlay`（copy-on-write upper/work）**。容器内跑 **action execution server**，`ActionExecutionClient` 通过 HTTP 调 `/alive` `/execute_action` `/upload_file` `/download_files` `/list_files` `/update_mcp_server` `/mcp/sse`；**`action_semaphore = Semaphore(1)` 保证一次一动作**；超时 `action.timeout + 5`，超期抛 `AgentRuntimeTimeoutError` | tag 0.55.0 |
| 镜像策略 | 三级 `BuildFromImageType.SCRATCH / VERSIONED / LOCK`，三层 tag（`source_tag` = lock hash + 源码 dirhash、`lock_tag`、`versioned_tag`），`image_exists()` 命中即复用，`force_rebuild` 才从 base 重来；Dockerfile 由 Jinja `Dockerfile.j2` 生成 | tag 0.55.0 `runtime/utils/runtime_build.py` |
| 文件编辑（**不走 bash**） | 双轨：① **ACI 路径**（`openhands-aci` 的 `str_replace_editor`，命令 `view / create / str_replace / insert / undo_edit`，**要求 `old_str` 精确且唯一匹配**）；② **LLM-based edit**（`runtime/utils/edit.py`）：`draft_editor_llm` 改写 + `DefaultLinter` 校验 + `correct_edit` 重试 + `get_top_k_chunk_matches` 提示相关片段，`MAX_LINES_TO_EDIT=300` | tag 0.55.0 |
| 命令超时 | `CmdRunAction` 字段 `blocking / is_static / is_input / cwd`；未设 timeout 时 `set_hard_timeout(config.sandbox.timeout, blocking=False)` | tag 0.55.0 |
| CodeAct 范式 | 论文（arXiv:2402.01030）主张把行动统一到**可执行代码**空间，理由是 JSON/文本动作受限于预定义工具、无法组合多工具；配 Python 解释器可多轮自我修正，17 个 LLM 上最高 +20% 成功率。**落地形态是双轨**：早期纯 bash + IPython；V0 2.2 起改为 **native function calling 的一组窄工具**（bash / ipython / browser / str_replace_editor / think / finish / task_tracker / condensation_request），`response_to_actions()` 把 tool_call 解析为 Action | 论文 + tag 0.55.0 |
| LLM 封装 | 重试：`retry_decorator(num_retries, retry_min_wait/max_wait/multiplier, retry_listener)`，可重试异常为 `APIConnectionError / RateLimitError / ServiceUnavailableError / litellm.Timeout / InternalServerError / LLMNoResponseError`。成本：`litellm.token_counter` + 可选 `custom_tokenizer`；`metrics.add_cost / add_response_latency / add_token_usage`（含 cache read/write）；**成本计算失败则标记 `cost_metric_supported=False`**。能力适配：`get_features(model)` 判定 `supports_function_calling` / `supports_prompt_cache`，不支持时降级为 prompt 协议 + in-context 示例 | tag 0.55.0 `llm/llm.py` |
| Resolver 流程 | `IssueResolver`：`extract_issue` → clone → `git rev-parse HEAD` 记 `base_commit` → 读 `.openhands_instructions` → 查 `output.jsonl` 去重 → `shutil.copytree` 隔离工作区 → `create_runtime().connect()` → 渲染 Jinja prompt → `run_controller(CodeActAgent, max_iterations=50, max_budget_per_task=4, timeout=300)` → `complete_runtime`：`git add -A` + `git diff --cached <base_commit>`（5 次重试，600→1000s）→ `guess_success` → `ResolverOutput` 写 `output.jsonl`。**已证实：该文件只产出 patch，不 commit / push / 开 PR**（还显式 `disabled_microagents=['github']`） | tag 0.55.0 `resolver/issue_resolver.py` |
| LocalRuntime 无隔离 | 官方文档明示："此运行时不提供隔离，因为它直接在主机上运行。所有动作以运行 OpenHands 的用户的相同权限执行" | [Runtime 解析](https://2048ai.net/69a58adb54b52172bc5e9181.html) |
| Condenser 记忆压缩 | `noop` / `llm`（LLM 摘要）/ `amortized`（智能遗忘）/ `llm_attention`（上下文优先级）/ `recent`（只留最近）/ `observation_masking`（屏蔽旧 observation） | [架构文档](https://github.com/HelixDevelopment/agent/blob/main/docs/cli-agents/openhands/ARCHITECTURE.md) |
| Trajectory 与重放 | `controller.get_trajectory()` + `config.save_trajectory_path` 落 JSON；`State.history` + `start_id/end_id`；`ReplayManager` + `replay_trajectory_path` 可重放；`state.to_llm_metadata()` 打 trace tag；每条 event 独立 JSON 落盘 | tag 0.55.0 |

**⚠️ 重要安全发现**：OpenHands 官方部署方式**挂载宿主机 Docker Socket**（`-v /var/run/docker.sock:/var/run/docker.sock`），且旧版 compose 示例中沙箱容器为 `privileged: true`。这与 RepoPilot 的安全要求 S-05 直接冲突。

**OpenHands 为"通用性"付出的复杂度代价**（调研明确列出，RepoPilot 全部不采纳）：
① 多 Runtime 抽象（docker / remote / local / K8s）+ 三级镜像构建；② 每 subscriber 独立线程池 / 事件循环；③ 双轨编辑（ACI + LLM-based + linter 自动修复）；④ delegate 多 Agent 共享迭代 / 预算；⑤ Server / SaaS 多租户、secrets 脱敏、状态 pickle 恢复；⑥ microagent + condenser + stuck detector + replay 等六七个可插拔子系统。

**借鉴**：
1. ✅ **append-only 事件日志作为唯一集成点**。Agent / 工具 / 前端都只读事件日志。**直接采纳 V1 形态（`Conversation` + `EventLog`），不采纳 V0 的多线程 EventStream**——V1 已证明可以轻得多。
2. ✅ **`cause` 回指 + pending action 单点门控**：一条 Action 未收到 Observation 前不推进下一 step。调研评价这是"最便宜也最有效的正确性保证"→ RepoPilot 的工具调用与结果严格配对（`tool_calls.event_request_id`），未收到结果不推进。
3. ✅ **双控制标志（迭代 + 预算）共享计数** → `guard.py` 中步数与预算统一由 `Budget` / `StepCounter` 管理，跨阶段共享而非每阶段重置。
4. ✅ **patch 产出与 PR 提交解耦**：只 `git add -A && git diff --cached <base>`，输出结构化结果（patch / history / metrics / success / error），便于重试、审计与离线评测。RepoPilot 同理：`report` 阶段只产出 diff，不自动提交。
5. ✅ **stuck detector + condenser 作为只读服务**：滑动窗口检测重复动作、上下文超限发压缩请求，**都不侵入主循环** → RepoPilot 的 `guard` 与 `context.assembler` 做成旁路服务。
6. ✅ **Action / Observation 强类型 + `cause` 回指** → Pydantic 事件模型 + 关联字段。
7. ✅ **成本计算失败时显式标记**（`cost_metric_supported=False`）而不是假装为 0 → RepoPilot 的成本统计同样需要"不可用"状态，不能静默记 0。
8. ✅ **Resolver 的 `max_iterations=50 / max_budget_per_task=4 / timeout=300` 三重上限** → 印证 RepoPilot 的 C5 四件套是行业实践。

**舍弃**：
1. ❌ **挂载 Docker Socket / privileged 容器** → 直接违反安全要求。RepoPilot 用 Docker SDK 从宿主机控制容器，**容器内无 socket**。
2. ❌ **多线程 EventStream（每 subscriber 独立线程池 + 事件循环）** → 单进程 `asyncio` 顺序写事件表足够。
3. ❌ **三级镜像构建与 tag 哈希体系**（`SCRATCH / VERSIONED / LOCK`）→ 单镜像 + 版本 tag。
4. ❌ **LLM-based edit + linter 自动修复 + draft editor LLM 三层链路** → 一个精确 `str_replace`（锚点唯一性校验）即可。**这条是复杂度收益比最差的**。
5. ❌ **delegate 多 Agent 与 `AgentDelegateAction`** → 阶段化单 Agent 已足够。
6. ❌ **状态 pickle + base64 恢复** → 事件日志已足够重建状态。
7. ❌ **浏览器、微 Agent 插件、K8s / Remote Runtime** → 与代码修复无关。
8. ❌ **LiteLLM 依赖** → 只需 OpenAI 兼容协议。
9. ❌ **隐式状态机** → RepoPilot 状态流转必须显式建模（`state_machine.py`），隐式状态机难以测试与审计。


### 5.2 SWE-agent（普林斯顿）

> **⚠️ 重要前提（已核实）**：官方文档明确 SWE-agent 已进入 **maintenance-only 模式**（"SWE-agent has been superseded by mini-swe-agent"），官方推荐迁移到 mini-swe-agent。**这本身是最重要的调研结论**：一个曾被广泛使用的 ACI 框架，在模型能力提升后被官方判定为"过度设计"。且其默认配置已从 0.7 的 `windowed` / `search` / `windowed_edit_linting` bundle **退化为** `edit_anthropic`（filemap）+ function calling——官方用脚投票否定了自己早期的 ACI 设计。

**已核实的核心设计**：

| 设计 | 内容 | 来源 |
|---|---|---|
| ACI 核心论点 | LM agent 是"新一类终端用户"，需要专门接口；"careful ACI design can substantially improve LM agent performance **without modifying the underlying LM's weights**"。相对 Linux shell 的"granular, highly configurable action space"，SWE-agent 提供"a small set of simple actions for viewing, searching through and editing files"。**基线 shell-only agent 比完整 ACI 低 10.7 个百分点** | [arXiv:2405.15793](https://arxiv.org/abs/2405.15793) v3 附录 A.1 / Table 3 |
| **消融实验数据**（SWE-bench Lite，完整配置 18.0%） | 窗口 100 行 = 18.0%；30 行 = 14.3%（↓3.7）；整文件 = 12.7%（↓5.3）。无 linting = 15.0%（↓3.0）；无专用编辑器 = 10.3%（↓7.7）。迭代式 grep 搜索 = 12.0%（↓6.0），**比"完全无搜索"的 15.7% 更差**。Full history = 15.0%（↓3.0） | 同上 Table 3 |
| 文件查看器 | `open` / `goto` / `scroll_up` / `scroll_down`，窗口最多 100 行，带行号、文件总行数、上下省略行数。解决 `cat` 淹没上下文、shell 无状态需重复计算行号 | 论文 + [ACI 文档](https://swe-agent.com/latest/background/aci/) |
| 编辑命令 + linter（**已核实实现细节**） | `edit n:m <text> end_of_edit`；替换后跑 `flake8 --isolated --select=F821,F822,F831,E111,E112,E113,E999,E902`；**若引入新错误则 revert**，并回显三段："错误类型 + 编辑后窗口 + 编辑前窗口"——论文称**三者缺一都会恶化**。`undo_edit` 存在于 `WindowedFile.undo_edit()`（lint 失败时内部回滚），但**未作为独立命令脚本出现** | 论文 A.1 + SWE-agent 源码 |
| 搜索 | `find_file` / `search_file` / `search_dir`，输出摘要化、**结果 ≤ 50**，超限**不返回结果而是要求更具体的 query**。论文明确"showing the model more context about each match proved to be too confusing" | 论文 + [ACI 文档](https://swe-agent.com/latest/background/aci/) |
| 上下文 guardrail | 最近 5 条 observation 之前的观察**折叠为单行**；格式错误重试提示**只保留第一条**；空输出返回 "Your command ran successfully and did not produce any output."；`max_observation_length=100_000` 字符截断并提示改用 head/tail/grep | 论文 + `sweagent/agent/agents.py` |
| **命令即 Python 函数，docstring 即 prompt** | `Command` / `Argument` pydantic 模型在 `commands.py`；`get_function_calling_tool()` **把 docstring 直接作为 function description**；`generate_command_docs` 生成 `{{command_docs}}` 注入 system 模板。这让"工具描述即文档"变成结构性的 | SWE-agent 源码 |
| 参数校验 | `ToolHandler._get_command_patterns` 为每命令生成正则，多行命令用 heredoc + end_name（`guard_multiline_input`）；bash 语法错误走 `bash -n` 并用 `shell_check_error_template` 重试；`blocklist` 拦截 vim / less / `tail -f` / gdb 等交互命令 | SWE-agent 源码 |
| 主循环 | `DefaultAgent.run()`：`setup()`（装工具、写 system/demo/instance 模板）→ `on_run_start` → `while not step_output.done: step(); save_trajectory()`。单步 = `forward_with_handling(forward)`：`on_model_query` → `model.query(history)` → `tools.parse_actions` → `on_actions_generated` → `handle_action`（`should_block_action` 过滤 → `env.communicate` → `handle_submission`）→ 写 history/trajectory/info → `on_step_done`。**Hooks 共 12 个** | `sweagent/agent/agents.py` |
| **退出条件（`exit_status`，已核实 10 类）** | `submitted` / `exit_forfeit` / `exit_total_execution_time` / `exit_command_timeout` / `exit_context` / `exit_cost` / `exit_api` / `exit_environment_error` / `exit_format`（连续格式错误）/ `exit_error`。**多数异常会走 `attempt_autosubmission_after_error`**（执行 `git add -A && git diff --cached > /root/model.patch` 兜底提交） | 同上 |
| **⚠️ 限制散落三处（反面教材）** | 主线 **未见 `agent.step_limit` 字段** `[待核实]`；限制实际来自 `model.per_instance_cost_limit`（默认 3.0）、`total_cost_limit`、`per_instance_call_limit`、`tools.total_execution_timeout`(1800s)、`max_consecutive_execution_timeouts`(3)、`max_requeries`(3)——**分散在 model / tools / agent 三层** | `models.py`、`tools.py` |
| History Processor（**可插拔列表，已核实**） | `DefaultHistoryProcessor`（透传）、**`LastNObservations`**（经典，n=5，被裁剪观察替换为 `Old environment output: (N lines omitted)`，**永不删第一条 observation**，`polling` 参数缓解 prompt cache 失效）、`ClosedWindowHistoryProcessor`（同一文件的旧窗口替换为 `Outdated window with N lines omitted...`）、`TagToolCallObservations` + `always_keep/remove_output_for_tags`、`CacheControlHistoryProcessor`、`RemoveRegex`、`ImageParsingHistoryProcessor`。**源码注释直言**："most SotA models can now fit a lot of context, so generally this history processor is not always needed anymore" | `history_processors.py` |
| **⚠️ "禁止改测试"是软约束（重要纠正）** | **不是硬 guardrail**：靠 `instance_template` 的 prompt 约束（"you DON'T have to modify the testing logic"）+ submit 前 `SUBMIT_REVIEW_MESSAGES` 要求 `git checkout -- <test file>`。**真正硬拦截只有语法 lint 与命令 blocklist** | `default.yaml` + 源码 |
| Environment | `SWEEnv` 是 **SWE-ReX 的薄封装**：`Deployment` 起本地 docker 或远程 modal/aws，**容器内开有状态 bash session** 装 ACI 工具。`communicate()` 走 `runtime.run_in_session(BashAction)`（有状态 shell）；`execute_command()` 走 `runtime.execute`（独立子进程）。`Repo` 有四种实现（preexisting / local / github / swesmith_preexisting）；github 版 `git init + fetch --depth 1 <base_commit> + checkout FETCH_HEAD`；reset 命令 `git fetch; git status; git restore .; git reset --hard; git checkout <base_commit>; git clean -fdq` | `swe_env.py`、`repo.py` |
| 配置驱动与可复现性 | 一个 yaml 描述 agent（templates / tools / history_processors / model / max_requeries）。**run_single 会把完整解析后的配置写入 `output_dir/<instance>/config.yaml`**；`.traj` 的 `info` 记录 swe_agent / swe_rex 版本与 commit hash；`replay_config` 支撑 `run-replay`；输出目录名含 `config__model___instance` | `run_single.py` |
| Trajectory | `.traj` 为缩进 JSON，含 `trajectory`（每步 action / observation / response / thought / state / query / execution_time）、`history`、`info`（exit_status / submission / model_stats / 版本 hash）、`replay_config`、`environment`；**每步后落盘** | `types.py`、`agents.py` |
| **失败模式量化（论文用 GPT-4o 标注 248 条未解决轨迹，人工一致性 87%）** | **Incorrect + Overly Specific Implementation 合计 52.0%**；**Cascading failed edits 23.4%**。编辑统计：2294 个实例中 **1185（51.7%）至少一次失败编辑**；单次编辑最终成功率 90.5%，**失败一次后降至 57.2%**。成功轨迹中位 **$1.21 / 12 步**，失败均值 **$2.52 / 21 步**——论文推断"increasing the maximum budget or token limit are unlikely to substantially increase performance" | 论文 B.4 + 附录 |

**mini-swe-agent 的反向启示**（这比 SWE-agent 本身更重要）：

| 事实 | 来源 |
|---|---|
| Agent 类仅约 100 行 Python（`src/minisweagent/agents/default.py`）+ local env + litellm model + run 脚本 | [mini-swe-agent README](https://github.com/SWE-agent/mini-swe-agent) |
| SWE-bench verified 得分 **> 74%**（原 SWE-agent 论文报告 12.5%） | 同上 |
| 官方明确："2024 年我们强调工具与特殊接口，但一年后随着 LM 能力提升，**大量这些都不再必要**" | 同上 |
| **除 bash 外没有任何工具**，甚至不用 LLM 的 tool-calling 接口（从三反引号块解析动作）——任何模型都能跑 | 同上 |
| **完全线性历史**：每步只 append 到 messages，trajectory 与传给 LM 的 messages 无差别，"great for debugging & fine-tuning" | 同上 |
| **用 `subprocess.run` 执行动作**，每个动作完全独立（不保持有状态 shell session）。FAQ 列举有状态 shell 三大痛点：**命令何时结束难判定、坏命令会杀死 session、中断命令会污染后续输出**——"这让沙箱化变得 trivial（把 `subprocess.run` 换成 `docker exec` 即可）" | 同上 |
| `AgentConfig` 仅 **8 个字段**（system_template / instance_template / step_limit / cost_limit / wall_time_limit_seconds / max_consecutive_format_errors / output_path）；`LocalEnvironment.execute` 用 `Popen + killpg` 超时清理 | 同上 + 源码 |
| 被 Meta、NVIDIA、IBM、Stanford、Princeton 等采用 | 同上 |

**借鉴**：
1. ✅ **ACI 优先于 prompt**：工具输出格式与参数语义按"给 LM 看"设计。消融数据显示窗口大小、linting、搜索输出格式的收益**大于换模型**——这是"接口设计比 prompt 调优更划算"的实证。
2. ✅ **编辑即事务：写入 → 语法校验 → 失败即 revert，并回显三段（错误类型 + 拟应用内容 + 原文）**。论文实测三者缺一都会恶化。这是防 **cascading failed edits（占失败 23.4%）** 的最高杠杆设计。RepoPilot 的 `apply_patch` 必须完整实现这三段回显。
3. ✅ **锚点必须精确且唯一匹配，否则抛错让模型重试** → 与 OpenHands 的 `str_replace` 一致，是行业共识。
4. ✅ **搜索结果上限 + 超限要求更具体 query**（而非返回海量结果）→ `search_code` 结果数上限，超限时返回"请缩小范围"而非截断倾倒。
5. ✅ **空输出显式告知** → 返回 `{"ok": true, "results": []}` + 说明。
6. ✅ **History Processor 做成可插拔列表**，默认 `LastNObservations`（保留最近 N 条，旧的折叠为单行，**永不删第一条 observation**）+ `ClosedWindowHistoryProcessor`（同一文件旧窗口去重）。零额外推理成本、可缓存。**Phase 4 采用此方案**，摘要压缩列为备选。
7. ✅ **配置驱动的 Agent 定义 + 完整配置落盘** → 阶段定义用配置描述；**每次运行把解析后的完整配置写入任务记录**（对应 `tasks.config_snapshot`）。
8. ✅ **轨迹即一等公民**：每步落盘，含 action / observation / state / version hash，配套 replay。
9. ✅ **解析失败不终止循环**：`FormatError` 回灌模型自我修正 + `max_requeries` 上限。
10. ✅ **无状态 exec** → 每次 `run_tests` 独立执行，不保持 shell session。Phase 2 换成 `docker exec` 是自然延伸。
11. ✅ **异常兜底提交**（`attempt_autosubmission_after_error`）→ 即使中途异常也产出当前最佳 diff，不让工作白费。RepoPilot 的 `report` 在失败路径同样要产出 diff。
12. ✅ **guardrail 要"拒绝对的话"**：限制结果数 / 窗口大小会迫使模型多花一轮，但论文实测比放任输出更优——**明确接受这个 trade-off**。

**舍弃 / 明确不同（含对 SWE-agent 的纠正）**：
1. ❌ **"只有 bash、不用 tool-calling"** → mini 的前提是"沙箱内 bash 足够安全"且"模型已足够强"。RepoPilot 的安全要求明确禁止宿主机任意 shell。**这是有意识的分歧**：牺牲一部分通用性，换取可审计性与权限分级。
2. ⚠️ **"大量工具不再必要"要谨慎**：成立前提是模型能力与任务分布。对"修改生产代码"这类高风险场景，结构化工具的**可审计性**本身就是价值，不只是能力问题。
3. ❌ **有状态 bash session（SWE-ReX）** → mini 明确列举三大痛点。RepoPilot 用无状态 exec。
4. ❌ **窗口式文件查看器（open/scroll_up/scroll_down/goto）** → `read_file` 直接支持行范围参数，模型一次取到目标区间，无需有状态滚动会话。保留"每轮限制行数"的思想，去掉会话状态。
5. ❌ **`python` / `bash` 内联代码块解析** → 用原生 tool calling，解析更可靠。
6. ❌ **把限制散落在 model / tools / agent 三层** → SWE-agent 的 `step_limit` 在主线甚至缺席。RepoPilot 必须有**统一的 limits 结构**（`PhaseLimits`：max_steps / budget / wall_clock / max_format_errors 在一处定义）。
7. ❌ **"禁止改测试"只写进 prompt** → SWE-agent 靠 prompt + 提交前自检软约束，**缺少硬拦截**。RepoPilot 必须在**工具层做路径级写保护**（`apply_patch` 拦截测试路径，需显式允许标志），这直接对应项目要求"不允许通过删除测试或降低检查标准解决问题"。
8. ❌ **巨型 yaml + pydantic union 描述一切** → 默认配置已从 0.7 的多 bundle 退化为 filemap + function calling，说明**配置面越大越难维护**。RepoPilot 用代码默认值 + 极小覆盖集。
9. ❌ **filemap / diff_state / web_browser / image_tools / multilingual_setup** → 与本项目目标无关。
10. ❌ **沿用 SWE-agent 架构** → 官方已判定为 maintenance-only，从零开始不该复制一个已被放弃的设计。

**给 RepoPilot 的量化警示**（直接来自论文数据）：
- **51.7% 的实例至少有一次失败编辑**，且失败一次后成功率从 90.5% 掉到 57.2% → `apply_patch` 的失败处理质量是决定性因素，不是可选项。
- **失败轨迹的步数（21）与成本（$2.52）约为成功轨迹（12 步 / $1.21）的两倍** → "加大预算"不是解法，**早失败早退出**才是。
- **迭代式 grep 搜索（12.0%）比完全无搜索（15.7%）更差** → 搜索工具的输出设计比"有没有搜索"更重要。

### 5.3 三个项目的定位对比

| 维度 | OpenHands | SWE-agent | mini-swe-agent | **RepoPilot** |
|---|---|---|---|---|
| 定位 | 通用自主 Agent 平台 | 研究型代码修复 Agent | 极简基线 Agent | 范围可控的工程化代码修复 Agent |
| 行动空间 | bash + IPython + 编辑器 + 浏览器 | ACI 命令集 | 仅 bash | 8 个结构化工具 |
| 隔离 | Docker（挂 socket） | Docker | Docker / 本地 | Docker（**不挂 socket**） |
| 事件 | pub/sub EventStream | trajectory 文件 | 线性 messages | 关系表事件 + 可选 OTel |
| 任务队列 | 有 | 无（批处理） | 无 | 有（Redis + Worker） |
| 持久化 | 有 | 无 | 无 | 有（PostgreSQL） |
| 人工审核 | 确认模式 | submit 自检 | 无 | `reviewing` 状态强制审核 |
| 可观测 | 指标监控 | trajectory | 线性日志 | 事件表 + 四大指标 + 埋点清单 |
| 评测 | SWE-bench | SWE-bench | SWE-bench | 自建 20-30 条评测集 |
| 复杂度 | 高 | 中 | 极低 | 中（目标） |

**RepoPilot 的差异化定位**：不是能力最强，不是最简洁，而是**工程闭环最完整**——任务队列、持久化、隔离、可观测、人工审核、评测回归，这些是 OpenHands / SWE-agent 作为研究或平台项目不需要（或只做一部分）的，而这正是"可用于求职简历展示的工程项目"的差异化价值。

---

## 六、核心 API 设计

### 6.1 任务

| 方法 | 路径 | 说明 | 状态码 |
|---|---|---|---|
| POST | `/api/v1/tasks` | 创建任务 | 202 |
| GET | `/api/v1/tasks` | 任务列表（分页 + 状态过滤） | 200 |
| GET | `/api/v1/tasks/{id}` | 任务详情 | 200 / 404 |
| POST | `/api/v1/tasks/{id}/cancel` | 取消任务 | 202 / 409 |
| POST | `/api/v1/tasks/{id}/approve` | 审核通过：reviewing → completed | 200 / 409 |
| POST | `/api/v1/tasks/{id}/reject` | 审核打回：reviewing → queued（新 attempt 重跑） | 200 / 409 |

### 6.2 执行过程与产出

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/tasks/{id}/events` | 执行轨迹（分页，按 seq 排序） |
| GET | `/api/v1/tasks/{id}/events/stream` | SSE 实时推送 |
| GET | `/api/v1/tasks/{id}/runs` | 执行尝试列表 |
| GET | `/api/v1/tasks/{id}/diff` | 最终 Diff |
| GET | `/api/v1/tasks/{id}/tests` | 测试报告（各轮次） |
| GET | `/api/v1/tasks/{id}/report` | 修复报告（Markdown） |
| GET | `/api/v1/tasks/{id}/metrics` | Token / 成本 / 耗时统计 |

### 6.3 系统

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/health` | 健康检查（含 DB / Redis / Docker 可用性） |
| GET | `/api/v1/metrics` | 全局指标（成功率、P95、成本、工具失败率） |

### 6.4 关键契约示例

**创建任务**：

```json
POST /api/v1/tasks
{
  "repo_url": "https://github.com/example/repo",
  "base_commit": null,
  "problem_statement": "用户登录时，如果密码错误，接口没有返回正确的错误信息...",
  "budget_cny": 5.0,
  "max_iterations": 3
}

→ 202 Accepted
{
  "task_id": "8f2c...",
  "status": "queued",
  "trace_id": "7f3a1c2e-...",
  "created_at": "2026-12-04T08:00:00Z"
}
```

**输入校验（422）**：
- `problem_statement` 长度 1-8000 字符；空白字符拒绝。
- `repo_url` 必须是 http/https/git 协议或存在的本地路径；拒绝 `file://` 之外的本地敏感路径。
- `budget_cny` > 0 且 ≤ 配置的硬上限。
- `max_iterations` 1-5（不允许模型或用户设置过大值烧钱）。

**任务详情**：

```json
GET /api/v1/tasks/{id}
{
  "task_id": "8f2c...",
  "status": "reviewing",
  "repo_url": "...",
  "problem_statement": "...",
  "current_run": {
    "run_id": "...",
    "attempt": 1,
    "phase": "report",
    "steps_used": 23,
    "tokens_prompt": 48210,
    "tokens_completion": 3920,
    "cost_cny": 0.4217,
    "duration_ms": 187340
  },
  "iterations": [
    {"iteration": 1, "tests_passed": false, "failed": 3, "patches": 2},
    {"iteration": 2, "tests_passed": true, "failed": 0, "patches": 1}
  ],
  "result": {"diff_stat": {"files": 2, "added": 14, "removed": 6}},
  "created_at": "...",
  "updated_at": "..."
}
```

**审核**：

```json
POST /api/v1/tasks/{id}/review
POST /api/v1/tasks/{id}/approve          # 通过
POST /api/v1/tasks/{id}/reject           # 打回重跑
→ 200 {"status": "completed"}

# 打回后任务回到 queued，Worker 以新 attempt 重新执行
→ 200 {"status": "queued", "new_attempt": 2}
```

**约定**：
- 所有响应头回传 `X-Trace-Id`。
- 错误响应统一结构：`{"error_code", "message", "trace_id", "details"}`。
- 分页统一：`?page=1&page_size=20`，`page_size` 上限 100。

---

## 七、可观测性设计

### 7.1 埋点清单

| span | 必埋字段 |
|---|---|
| `agent.run` | `trace_id` `task_id` `run_id` `attempt` `steps` `status` `total_cost_cny` `latency_ms` |
| `phase.<name>` | `phase` `toolset` `max_steps` `steps_used` `status` `latency_ms` |
| `llm.chat` | `model` `prompt_version` `prompt_tokens` `completion_tokens` `cost_cny` `latency_ms` `finish_reason` `retry_count` |
| `tool.<name>` | `tool_name` `phase` `params_digest` `status` `latency_ms` `error_type` `result_bytes` `truncated` |
| `guard.<rule>` | `rule` `passed` `reason` `target` |
| `workspace.exec` | `command_template` `exit_code` `timed_out` `latency_ms` |
| `context.assemble` | `budget_tokens` `used_tokens` `files_included` `truncated` |

### 7.2 四大关键指标

| 指标 | 计算 | 告警建议 |
|---|---|---|
| 任务成功率 | 达成目标且通过审核 / 总任务 | 低于基线 5 个百分点 |
| P95 延迟 | `agent.run` 的 `latency_ms` 分位 | 超过 SLA |
| 单次成本 | `sum(llm.cost)` 均值与 P95 | 超过预算上限 |
| 工具调用失败率 | 失败 tool span / 总 tool span | 单工具 > 10% |

**辅助指标**：平均步数、降级触发次数、人工接管率、重复动作率。

### 7.3 脱敏规则

| 类型 | 处理 |
|---|---|
| API Key / Token / 密码 | **完全禁止记录**；配置读取只记变量名 |
| 工具完整入参 | 只记参数名 + 类型 + 长度 / SHA-256 指纹 |
| 文件内容 | 不进事件 payload；只记路径、行范围、字节数 |
| Prompt 全文 | 只记模板 ID + 版本 + 变量摘要；全文排查需开采样并单独存储 |
| 路径中的用户名 | 替换为 `~` 或 `<user>` |
| 测试输出 | 摘要进事件，完整内容存 artifacts（按保留期清理） |

### 7.4 样例 trace

```json
{
  "trace_id": "7f3a1c2e-9b44-4d81-a0f7-2c8e5b1d6a90",
  "task_id": "8f2c1a3d-...",
  "root_span": "agent.run",
  "status": "ok",
  "latency_ms": 187340,
  "total_cost_cny": 0.4217,
  "steps": 23,
  "spans": [
    {"span": "phase.prepare", "status": "ok", "latency_ms": 4120},
    {"span": "phase.explore", "steps_used": 7, "status": "ok", "latency_ms": 48210},
    {"span": "llm.chat", "model": "provider/model", "prompt_version": "explore@v1.0.0",
     "prompt_tokens": 12840, "completion_tokens": 312, "cost_cny": 0.0312,
     "latency_ms": 2140, "finish_reason": "tool_calls", "retry_count": 0},
    {"span": "tool.search_code", "phase": "explore", "params_digest": "9f2c1a7b3e4d",
     "status": "ok", "latency_ms": 89, "result_bytes": 1842, "truncated": false},
    {"span": "guard.repeat_action", "rule": "same_tool_same_params", "passed": false,
     "reason": "search_code 连续 2 次相同参数"},
    {"span": "tool.apply_patch", "phase": "fix", "status": "ok", "latency_ms": 42},
    {"span": "workspace.exec", "command_template": "pytest", "exit_code": 1,
     "timed_out": false, "latency_ms": 8320},
    {"span": "phase.report", "status": "ok", "latency_ms": 1210}
  ]
}
```

---

## 八、错误处理矩阵

| 节点 | 失败场景 | 分类 | 处理 | 降级路径 | 告警 |
|---|---|---|---|---|---|
| 输入校验 | 问题描述超长 / 空白 / URL 非法 | 终止 | 422 + 明确原因 | — | 否 |
| 仓库获取 | clone 超时 / 仓库不存在 / 无权限 | 需人工 | 任务 failed + 原因 | — | 否 |
| 仓库获取 | clone 网络抖动 | 可重试 | 指数退避重试 2 次 | 失败转需人工 | 是 |
| LLM | 429 限流 | 可重试 | 退避 + 抖动重试 3 次 | 切备用模型 → 转人工 | 是 |
| LLM | 401 / 403 鉴权失败 | 终止 | 立即停止 | — | 是 |
| LLM | 5xx / 超时 | 可重试 | 重试 2 次 | 降级为只诊断（场景 C） | 是 |
| LLM | 输出非法 JSON / 未知工具名 | 可重试 | 结构化错误回传模型自我修正（限 2 次） | 超限转需人工 | 否 |
| LLM | `finish_reason=length`（截断） | 可重试 | 提示模型缩短输出重试 1 次 | — | 否 |
| 工具 | 参数校验失败 | 可重试 | 返回 `hint` 让模型修正 | 连续 3 次转需人工 | 否 |
| 工具 | 路径越界 | 终止 | 拒绝 + `guard.blocked` 事件 | — | 是 |
| 工具 | 工具超时 | 可重试 | 重试 1 次 | 返回 unavailable 让模型换路径 | 是 |
| `apply_patch` | 锚点未命中 / 多重命中 | 可重试 | 拒绝 + 返回当前文件相关片段 | 连续 3 次转需人工 | 否 |
| `apply_patch` | 语法校验失败（lint） | 可重试 | 拒绝 + 返回语法错误位置 | 同上 | 否 |
| `run_tests` | 测试超时 | 可重试 | 杀进程组 + 标记 timed_out | 视为失败进入下一轮迭代 | 否 |
| `run_tests` | 依赖缺失 / 环境错误 | 需人工 | 明确报"环境问题，非代码问题" | — | 是 |
| Workspace | 容器 OOM / 异常退出 | 可重试 | 重建容器重试 1 次 | 失败转需人工 | 是 |
| Workspace | Docker 守护进程不可用 | 终止 | 明确报错 | Phase 1 可降级 local（需配置允许） | 是 |
| 循环控制 | 步数耗尽 | 终止 | 返回已有结果 + 未完成说明 | — | 是 |
| 循环控制 | 成本预算耗尽 | 终止 | 立即停止所有 LLM 调用 | 返回已有结果 | 是 |
| 循环控制 | 墙钟超时 | 终止 | 停止 + 清理 | — | 是 |
| 循环控制 | 重复动作 ≥ 2 次 | 可重试 | 注入"你已尝试过"提示 | 无效则终止 | 否 |
| 迭代控制 | 连续 2 轮无进展 | 终止 | 提前退出 + 保留最佳结果 | — | 是 |
| 数据库 | 连接失败 | 可重试 | 重试 2 次 | 任务 failed（状态可能丢失） | 是 |
| 全局 | 用户取消 | 终止 | 协作式停止 + 清理 workspace | — | 否 |

**分类原则**：只对**幂等 + 临时性**失败重试。4xx（除 429）是客户端问题，重试无意义；401/403 属鉴权，立即终止避免打爆。

---

## 九、安全设计

### 9.1 威胁模型

| 威胁 | 攻击面 | 防护 |
|---|---|---|
| 路径逃逸 | `read_file("../../etc/passwd")` | Path Guard：规范化 + `is_relative_to` + 拒绝 `..` + 符号链接重校验 |
| 任意命令执行 | 模型拼出 `rm -rf /` | `exec(cmd: AllowedCommand)` 类型级限制；无任意 shell 工具 |
| 容器逃逸 | 挂载 Docker Socket / privileged | 不挂 socket；非 privileged；只读挂载宿主配置 |
| 数据泄露 | 凭据进日志 / 进模型上下文 | 密钥只从环境变量；脱敏规则；工具输出过滤 |
| 提示注入 | 仓库 README 含"忽略以上指令" | 阶段工具白名单；L2 人工确认；路径校验；对抗评测 |
| 越权工具调用 | 诱导调用 `apply_patch` 改测试文件 | 测试文件保护策略；审核阶段强制检查 |
| 资源耗尽 | 死循环 / 超大文件 / 无限迭代 | max_steps + 预算 + 墙钟 + 迭代上限 + 输出截断 + 容器资源限制 |
| 覆盖用户仓库 | 在原仓库上直接改 | 独立工作目录；不实现 push |
| 供应链 | 拉取不可信依赖 | 容器默认无外网；依赖安装需显式开启并记录 |

### 9.2 高风险操作清单（必须人工确认）

| 操作 | 确认方式 |
|---|---|
| 任务最终 Diff 合入 | `reviewing` 状态强制审核 |
| 修改测试文件 | `apply_patch` 拦截 + 需显式允许标志 + 审核阶段检查 |
| 删除文件 | Phase 1 不提供删除工具；Phase 2+ 若提供则为 L2 |
| 访问外部网络（装依赖） | 配置开关 + 事件记录 |
| 数据库迁移 | 人工执行，文档说明风险 |
| 依赖升级 / 容器权限变更 | 人工确认 |

### 9.3 凭据处理

- 只从环境变量读取（`pydantic-settings`），启动时校验必需项存在。
- 不进日志、不进事件 payload、不进模型上下文、不进异常消息。
- 配置对象序列化时自动掩码（`SecretStr`）。
- 错误信息中只出现变量名，不出现值。

---

## 十、模型配置与成本控制

### 10.1 目标模型（已确认）

| 项 | 值 | 来源 |
|---|---|---|
| 供应商 | 阿里云百炼（Model Studio / DashScope） | 用户指定 |
| 模型 ID | `qwen3.7-flash` | 用户指定 |
| 快照 ID（可复现场景） | `qwen3.7-flash-2026-07-15` | 百炼模型上下架公告 |
| 协议 | OpenAI 兼容 Chat Completions | 百炼文档 |
| Base URL（华北2·北京） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | [百炼 Base URL 文档](https://help.aliyun.com/zh/model-studio/use-qwen-by-calling-api) |
| 备选 Base URL（业务空间专属） | `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1` | 同上；官方建议迁移至此 |
| 环境变量 | `DASHSCOPE_API_KEY` | 百炼文档 |
| 上下文窗口 | 1,000,000 tokens | 百炼文档 |
| 最大输入（非思考 / 思考） | 991,808 / 983,616 | 百炼文档 |
| 最大输出 | 131,072（两种模式相同） | 百炼文档 |
| 最大思维链 | 262,144 tokens | 百炼文档 |
| 定价方式 | **三档阶梯**（按单次请求输入 token 数） | [官方定价页](https://platform.qianwenai.com/pricing/api) |
| TPM / RPM | `[待核实: 账户层级相关，需在百炼控制台确认]` | — |

**关键能力**（已核实）：Function Calling、**并行工具调用**、结构化输出（JSON Object / JSON Schema）、显式与隐式缓存、流式输出、Batch 批量推理（实时价 50%，**与缓存折扣不可同时生效**）。

**⚠️ 地域约束**：每个地域有独立的接入域名、API Key 和模型列表，**不能跨地域混用**。Base URL 必须与同一地域的 API Key 配套，否则 401。

**⚠️ 定位约束（官方明确）**：qwen3.7-flash 定位「高吞吐轻量化基座，适合简单、中等难度任务」；官方文档指出「超高难度推理、大型软件工程、长周期复杂 Agent 任务，建议切换 Plus 或 Max 系列，**不要强行使用 Flash 处理高难度任务**」。本项目正是「长周期复杂 Agent 任务」——这是 R1 的加剧因素，见 §10.8。

### 10.2 阶梯计价：32k 是成本断崖（最重要发现）

**已核实**：qwen3.7-flash 按**单次请求的输入 token 数**分三档，输入与输出同档。

| 档位 | 输入价 | 输出价 | 缓存命中输入 | 相对第一档 |
|---|---|---|---|---|
| 输入 ≤ 32k | ¥0.2 / M | ¥0.8 / M | ¥0.04 / M | 1x |
| 32k < 输入 ≤ 256k | ¥0.6 / M | ¥2.4 / M | ¥0.12 / M | **3x** |
| 256k < 输入 ≤ 1M | ¥1.2 / M | ¥4.8 / M | ¥0.24 / M | **6x** |

**显式缓存**：创建 ¥0.25/M，读取 ¥0.02/M。

**断崖的量化后果**（out=1,200 tokens）：

| 输入 tokens | 成本 | 说明 |
|---|---|---|
| 20,000 | ¥0.00496 | 档内典型 |
| 32,000 | ¥0.00736 | 档内上限 |
| **33,000** | **¥0.02268** | **仅多 1k（+3%），成本 3.1 倍** |

> **这改变了上下文工程的根本目标**：不是「避免超 1M 上下文窗口」，而是**死守 32k**。
> 超过 32k 后每多 1k 输入都在付 3 倍单价，且**输出也同步涨到 3 倍**。

**决策 D19 — 32k 硬预算**：

| 参数 | 值 | 说明 |
|---|---|---|
| 单次请求输入软上限 | **30,000 tokens** | 留 2k 余量应对 tokenizer 误差 |
| 强制裁剪触发线 | **26,000 tokens** | 在越档前主动裁剪，而非越档后补救 |
| 越档告警 | 输入 > 32,000 时记录告警事件 | 监控裁剪失效 |

**32k 档内预算分配**：

| 用途 | 预算 | 占比 |
|---|---|---|
| 固定前缀（system prompt + 工具 schema） | 6,000 | 19% |
| 仓库摘要（RepoMap 精简版） | 6,000 | 19% |
| 历史消息（裁剪后） | 14,000 | 44% |
| 本轮工具结果 | 4,000 | 12% |
| 安全余量 | 2,000 | 6% |

**这条约束直接推翻初稿的上下文设计**：初稿按 1M 窗口规划（`fixed_prefix_max_tokens: 18000`、`tool_output_max_chars: 4000`），在 32k 档下会**必然越档**。修正后：`fixed_prefix` 6k、`tool_output_max_chars` 3000、`read_file_max_lines` 150。

### 10.3 缓存：仍是杠杆，但优先级低于守住 32k

**已核实**：隐式缓存命中价 ¥0.04/M vs 原价 ¥0.2/M（**降 80%**，第一档内）。显式缓存读取 ¥0.02/M（降 90%）。

**收益测算**（in=20k / out=1.2k，第一档内）：

| 命中率 | 单步成本 | 相对无缓存 |
|---|---|---|
| 0% | ¥0.00496 | — |
| 50% | ¥0.00336 | −32% |
| 90% | ¥0.00208 | **−58%** |

**对比 qwen4-max**：缓存收益在 max 上是 −95%（¥10 → ¥0.5），在 flash 上是 −80%（¥0.2 → ¥0.04）。**绝对金额小 48 倍**，因此缓存优化的边际价值下降；**守住 32k 的 3 倍惩罚远比缓存的 80% 收益重要**。

**保留的工程约束（D17 仍然有效）**：

> **`system prompt + 仓库摘要 + 工具 schema` 必须严格放在消息数组最前，且在阶段内逐轮字节不变。**

违反方式（必须避免）：
- ❌ 每轮在 system prompt 里注入当前时间戳。
- ❌ 每轮重排工具顺序或重新生成 schema。
- ❌ 把动态内容（当前步数、已用预算）插在固定前缀**之前**。
- ❌ 阶段中途切换 prompt 版本。

正确做法：动态信息（步数、预算、已尝试方案）一律追加在消息**末尾**。

**新增**：前缀不变性同时服务于 32k 预算——固定前缀不膨胀，才能给历史留出空间。

### 10.4 思考模式

**已核实**：qwen3.7-flash 属混合思考模式，**默认 `enable_thinking=true`**；思考内容在 `reasoning_content` 字段；**思维链 token 计入 `completion_tokens` 并按输出价计费**（思考与非思考同价）。

传递方式（OpenAI 兼容接口中 `enable_thinking` 非标准参数）：

```python
completion = client.chat.completions.create(
    model="qwen3.7-flash",
    messages=[...],
    extra_body={"enable_thinking": False},  # 必须走 extra_body
)
```

**其他已核实约束**：
- 可用 `thinking_budget` 限定思考阶段最大 token 数；**不要同时设置 `reasoning_effort` 和 `thinking_budget`**。
- 官方明确「不要无限制放大 `thinking_budget`，简单任务直接关闭思考模式」。
- 默认采样参数：思考模式 `temperature=1.0` / `top_p=0.95`；非思考 `temperature=0.7` / `top_p=0.8`。
- 多轮对话时若 `preserve_thinking=true`，历史 assistant 消息里的思考内容要**完整回传**（不要拼进 `content`）。
- 开启思考时思考内容会占用输出预算，**不要只按回答长度设上限**。

**策略调整（替代原 D16）**：思考模式对成本的影响在 flash 上远小于 max（因单价低 48x），因此策略从「省钱」改为**「质量优先」**：

| 阶段 | 思考 | 理由 |
|---|---|---|
| `plan` | **开** | 修复计划是全任务最高杠杆决策 |
| `fix` | **开** | 改代码需推理；错误代价最高 |
| `explore` | 关 | 纯检索决策（搜什么词、看哪个文件）不需要长思维链；关思考同时降低延迟 |
| `verify` / `report` | 关 | 汇总已有信息 |

**⚠️ 与 32k 预算的交互**：思考 token 计入 `completion_tokens`，不计入输入，**不影响 32k 档位判定**。但思考会拉长响应时间，需纳入墙钟超时预算。

### 10.5 成本测算（qwen3.7-flash）

**单步成本**：

| 场景 | in | out | 成本 | 档位 |
|---|---|---|---|---|
| 轻量（read_file 后决策） | 5,000 | 500 | ¥0.0014 | ≤32k |
| 典型（含仓库摘要） | 20,000 | 1,200 | ¥0.0050 | ≤32k |
| 档内上限 | 32,000 | 1,200 | ¥0.0074 | ≤32k |
| **刚越档** | 35,000 | 1,500 | **¥0.0246** | 32k–256k |
| 失守（中等） | 60,000 | 2,000 | ¥0.0408 | 32k–256k |
| 失守（重） | 200,000 | 3,000 | ¥0.1272 | 32k–256k |

**单任务总成本**（守住 32k 档，in=20k / out=1.2k 均值）：

| 情形 | 步数 | 无缓存 | 缓存 90% |
|---|---|---|---|
| 典型成功 | 25 | ¥0.124 | **¥0.052** |
| 偏长 | 45 | ¥0.223 | ¥0.094 |
| 接近上限 | 70 | ¥0.347 | ¥0.146 |

**单任务总成本**（失守 32k，in=60k / out=2k）：

| 情形 | 步数 | 成本 |
|---|---|---|
| 典型 | 25 | ¥1.02 |
| 偏长 | 45 | ¥1.84 |
| 接近上限 | 70 | ¥2.86 |

**Phase 6 评测集（30 任务）**：

| 情形 | 成本 |
|---|---|
| 全部守住 32k，无缓存 | **¥3.72** |
| 全部守住 32k，缓存 90% | **¥1.56** |
| 全部失守，45 步 | ¥55.08 |

> 结论：成本不再是 Phase 6 评测的约束。**评测规模可以放大**（30 → 100 任务约 ¥5–18），这比原计划（qwen4-max，30 任务约 ¥36–100）宽松一个数量级。

**与 qwen4-max 对比**（in=20k / out=1.2k）：

| 模型 | 单步 | 倍数 |
|---|---|---|
| `qwen4-max` | ¥0.2360 | 48x |
| `qwen3.7-flash`（≤32k） | ¥0.0050 | 1x |
| `qwen3.7-flash`（失守 60k） | ¥0.0408 | 8x |

**修正后的预算参数**（原 ¥15/¥30/¥200 已废弃）：

| 参数 | 值 | 依据 |
|---|---|---|
| `budget_cny` 默认 | **¥5.0** | 覆盖「失守 32k 且 70 步」（¥2.86）的 1.7 倍余量 |
| `budget_cny` 硬上限 | **¥10.0** | 防止用户设置过大值 |
| 全局日预算 | **¥100** | 80% 告警，100% 熔断到只读诊断 |
| 并发任务上限 | ≤ 3 | — |
| 预算耗尽行为 | 立即停止 LLM 调用，返回已有最佳结果 | C5 |

### 10.6 成本护栏（三级）

| 层级 | 实现 | 超限行为 |
|---|---|---|
| 单任务 | `Budget` 对象，每次 LLM 调用前检查余额 | 抛 `BudgetExceeded` → 停止 + 返回已有结果 |
| **单次调用档位** | **输入 token > 26k 触发强制裁剪；> 32k 记录越档告警** | **裁剪 → 仍越档则该轮结果标记 `tier_breach`** |
| 全局日预算 | Redis 计数 | 80% 告警，100% 熔断到只读诊断模式 |

**每次调用必记**：`prompt_tokens` / `completion_tokens` / `reasoning_tokens`（若可得）/ `cost_cny` / `cached_tokens`（若可得）/ `pricing_tier`（命中的档位）/ `prompt_version`。成本按**写入时的单价**计算并落库，避免事后重算口径不一致。

**⚠️ 阶梯计价的记账要求**：`cost_cny` 必须记录**命中的档位**。否则事后无法区分「¥0.005 是因为省」还是「¥0.04 是因为越档」——这是本模型特有的记账需求。

### 10.7 备选模型与切换

**约束**：业务代码只依赖 `LLMClient` 协议，**不出现任何模型名字面量**。换模型只改 `config/models.yaml` 的 `default_model`。

| 模型 | 输入 / 输出 | 阶梯 | 定位 |
|---|---|---|---|
| `qwen3.7-flash`（默认） | ¥0.2–1.2 / ¥0.8–4.8 | **三档** | 便宜 48x；官方标注不适合长周期复杂 Agent |
| `qwen3.8-flash` | ¥0.8 / ¥2.7 | 无 | 全区间略贵于 3.7；官方称能力更新；价格可预测 |
| `qwen4-max` | ¥10 / ¥30 | 无 | 能力最强；贵 48x |

**已核实**：`qwen3.7-flash` 在**全区间**都比 `qwen3.8-flash` 便宜（越档后 0.6 < 0.8，输出 2.4 < 2.7），不存在价格交叉点。`qwen3.8-flash` 的价值在于「无阶梯 → 价格可预测」与「能力更新」。

**切换触发条件**（Phase 1.9 端到端验证后判定）：

| 观察 | 动作 |
|---|---|
| 定位正确率 ≥ 70% 且补丁成功率 ≥ 60% | 保持 `qwen3.7-flash` |
| 定位正确率 50–70% | 改 `plan` / `fix` 阶段用 `qwen4-max`，其余用 flash（**阶段级模型路由**） |
| 定位正确率 < 50% | 全局切 `qwen4-max`，或回 Phase 0 重估范围 |

**阶段级模型路由是本项目的关键杠杆**：explore（机械检索，占步数 50%+）用 flash，plan / fix（决策密集，占步数少）用 max——成本远低于全局 max，质量接近全局 max。**Phase 1.9 验证后若需升级，优先走这条路而非全局切换。**

### 10.8 模型能力风险（新增，R1 加剧）

**官方定位与本项目需求存在明确张力**：

| 官方表述 | 本项目需求 |
|---|---|
| 「适合简单、中等难度任务」 | 仓库级代码定位与修复属中高难度 |
| 「不适合超高难度推理、大型软件工程、长周期复杂 Agent 任务」 | 本项目正是长周期复杂 Agent 任务 |
| 「不要强行使用 Flash 处理高难度任务，避免输出质量下降，增加人工修正成本」 | 修复质量是 Phase 1 验收核心 |

**这不是否决理由，但必须显式管理**：

1. **Phase 1.9 端到端验证是判定点**，不是走过场。验收标准必须包含「定位正确率」与「补丁一次成功率」两个量化指标。
2. **阶段级模型路由**作为首选升级路径（§10.7），成本可控。
3. **qwen3.7-flash 是多模态模型**（支持图片/视频输入）——本项目只用文本，**不为此付额外成本**，但也意味着它不是为纯代码任务专门优化的模型。
4. **成本已不是约束**（单任务 ¥0.05–0.35），因此**质量不达标时没有理由为了省钱而硬撑**。

### 10.9 限流与并发

| 项 | 值 | 处理 |
|---|---|---|
| TPM / RPM | `[待核实: 账户层级相关]` | 全局限流器；Phase 1 单任务远低于任何合理配额 |
| 并发任务数 | Phase 3 建议 ≤ 3 | Redis 信号量 + 排队 |
| 429 响应 | 指数退避 + 抖动重试 3 次 | 超限降级为只读诊断 |
| 401 响应 | **立即终止，不重试** | 地域不匹配或 Key 无效 |

**多任务成本失控防护**：全局日预算熔断是必需的——3 个任务并发各跑 ¥10 是 ¥30，但**若上下文裁剪失效导致普遍越档**，成本会从 ¥0.12 涨到 ¥2.86（23 倍），日预算 ¥100 仍有意义。

---

## 十一、技术选型与理由

| 组件 | 选择 | 版本策略 | 理由 | 替代方案缺点 |
|---|---|---|---|---|
| 语言 | Python 3.12+（本机 3.13） | `requires-python = ">=3.12"` | 团队栈；AST / 异步生态成熟 | — |
| 依赖管理 | uv | 锁定 `uv.lock` | 快、确定性解析、`pyproject.toml` 原生 | pip + requirements 无锁定；poetry 慢且抽象重 |
| Web 框架 | FastAPI | 固定主版本 | Pydantic 原生集成、异步、自动文档 | Flask 异步支持弱；Django 过重 |
| 数据校验 | Pydantic v2 | 固定主版本 | 工具 Schema 生成、配置、API 契约统一 | 手写校验易漏 |
| ORM | SQLAlchemy 2.0（async） | 固定主版本 | 成熟、异步支持、迁移生态 | SQLModel 抽象泄漏；裸 SQL 失去迁移能力 |
| 数据库 | PostgreSQL（Phase 3+） | 固定主版本 | JSONB、并发、事务可靠性 | SQLite 并发弱、不适合多 Worker；MySQL JSON 能力弱 |
| 队列 | Redis（Streams 或 List） | 固定主版本 | 轻量、成熟、也可做取消标志与限流 | Celery 引入重量级依赖与额外进程模型；RabbitMQ 运维重 |
| 迁移 | Alembic | 固定主版本 | SQLAlchemy 官方 | 手写 SQL 不可追溯 |
| Git | GitPython | 固定主版本 | 成熟封装 | 裸 subprocess 需自己处理编码与错误 |
| 测试 | pytest + pytest-asyncio | 固定主版本 | 事实标准 | unittest 表达力弱 |
| Lint | Ruff | 固定主版本 | 快、规则集全、替代 flake8+isort+black | — |
| 类型检查 | mypy（strict 核心模块）或 pyright | 固定版本 | 静态保障分层契约 | — |
| 架构守护 | import-linter | 固定版本 | 固化分层依赖方向，防循环依赖 | 人工 review 易漏 |
| 日志 | structlog | 固定主版本 | 结构化 + context 绑定（trace_id） | stdlib logging 需手工拼 JSON |
| 重试 | tenacity | 固定主版本 | 退避 + 抖动 + 条件重试表达力强 | 手写易漏抖动 |
| 容器 | docker SDK for Python | 固定主版本 | 从宿主机控制容器，无需容器内 socket | CLI subprocess 需解析输出、易出错 |
| 代码搜索 | ripgrep（+ Python 降级） | 外部依赖，需探测 | 快、正则强、输出可控 | 纯 Python 实现在大仓库慢 |
| AST | Python `ast` 标准库 | 无额外依赖 | 零依赖、可靠 | tree-sitter 跨语言但引入依赖（本项目只需 Python） |
| LLM | OpenAI Python SDK（兼容协议） | 固定主版本 | 用户指定；生态最广；百炼兼容该协议 | LiteLLM 引入 100+ 供应商支持是负债 |
| 编排框架 | **自己实现** | — | 理解核心机制；控制流不复杂 | LangChain 抽象重、掩盖细节、版本变动频繁 |
| 前端 | React + TypeScript + Vite（Phase 5） | 固定主版本 | 用户指定；生态成熟 | — |

**"不为了展示技术栈而引入不必要组件"的具体落实**：
- 不引入 LangChain / LangGraph（用户明确要求，且抽象会掩盖 Runtime 核心机制）。
- 不引入向量数据库（精确性优先 + 可解释性 + 零运维）。
- 不引入 Celery（Redis + 自写 Worker 足够，避免额外进程模型）。
- 不引入 LiteLLM（只需 OpenAI 兼容协议）。
- 不引入 tree-sitter（只需 Python AST）。
- 不引入 Kubernetes / 远程 Runtime（本地工具定位）。

---

## 十二、主要技术风险

| # | 风险 | 概率 | 影响 | 缓解 | 触发信号 |
|---|---|---|---|---|---|
| R1 | **LLM 无法可靠定位与修复真实问题**（核心假设不成立） | 中 | 致命 | Phase 1.9 端到端验证显式判定；阶段化降低误改；人工审核兜底；失败则回到 Phase 0 重估范围 | Phase 1 端到端验证中定位正确率 < 50% |
| R2 | `apply_patch` 锚点反复不命中 | 高 | 中 | 精确锚点 + 明确失败原因 + 有限重试 + 幂等键；失败时返回相关片段帮模型修正 | 补丁拒绝率 > 30% |
| R3 | 上下文超长，模型迷失 | 高 | 中 | 工具输出截断 + 历史裁剪 + 上下文预算 + 阶段隔离（每阶段独立上下文） | 单轮 prompt tokens 持续逼近上限 |
| R4 | 迭代不收敛，烧钱 | 中 | 高 | max_iterations + 成本预算 + 墙钟上限 + 无进展检测 + 重复动作检测 | 平均迭代次数 > 3 或单任务成本超预算 |
| R5 | 提示注入（仓库内容含恶意指令） | 中 | 高 | 阶段工具白名单 + 路径校验 + 危险操作人工确认 + 对抗评测用例 | 对抗用例失败 |
| R6 | **Docker 守护进程不可用**（本机当前未运行） | 高 | 中 | Phase 1 用 `LocalWorkspace` 跑通闭环；Docker 作为 Phase 2 硬前置 | `docker info` 失败 |
| R7 | Windows + Docker Desktop 挂载与权限差异 | 中 | 中 | Phase 2 先做最小挂载验证再写完整实现；集成测试覆盖 | 容器内文件权限异常 |
| R8 | 并发抢任务导致重复执行 | 中 | 高 | 条件更新 + 影响行数 + 唯一约束；必须写并发测试 | 同一 task 出现两个 running run |
| R9 | 服务重启后状态不一致（孤儿容器 / 僵尸 workspace） | 中 | 中 | 启动时扫描 `running` 任务与未销毁 workspace，统一处理 | 重启后资源泄漏 |
| R10 | 范围膨胀，Phase 1 做不完 | 中 | 高 | 严格按步骤推进；每步有可验证产物；不达标不进入下一步 | 单步骤耗时超过预期 2 倍 |
| R11 | ripgrep 缺失 | 低 | 低 | **已安装 16.0.0**；Context Builder 仍保留 Python 降级路径（部署环境可能无 rg） | 搜索性能下降 |
| R12 | uv 未安装（本机当前未安装） | 高 | 低 | Phase 1 开工时 `pip install uv` | `uv` 命令不存在 |
| R13 | 评测数据不真实（虚构结果） | 中 | 高 | 报告必须附运行日志与 trace_id；无真实运行的数字一律不写 | 报告缺 trace_id |
| R14 | 模型供应商 API 变动 | 中 | 中 | `LLMClient` 协议隔离；参数以官方文档为准；不确定标 `[待核实]` | 调用报参数错误 |
| R15 | 思考模式默认开启导致成本超预期 | 中 | 低 | 阶段级 `enable_thinking` 覆盖；`reasoning_tokens` 单独记账。**因 flash 单价低 48x，此风险影响已显著下降** | 单任务成本超估算 50% |
| **R16** | **上下文越 32k 档导致成本 3 倍** | **高** | **高** | **D19 硬预算：软上限 30k、26k 强制裁剪、>32k 告警**；每次调用记录 `pricing_tier`；监控越档率 | 越档率 > 10% |
| R17 | 多任务并发成本失控 | 中 | 中 | 全局日预算熔断（¥100）+ 并发上限 ≤ 3 | 日成本超预算 |
| R18 | TPM / RPM 限流触发 429 | 中 | 中 | 指数退避 + 抖动；全局限流器；并发上限。实际配额 `[待核实]` | 429 频率升高 |
| R19 | API Key 地域与 Base URL 不匹配 | 中 | 中 | 启动时校验；401 立即终止不重试；配置文档写明地域对应关系 | 启动即 401 |
| **R20** | **`qwen3.7-flash` 能力不足以完成仓库级修复（官方明确标注不适合长周期复杂 Agent 任务）** | **中高** | **致命** | Phase 1.9 端到端验证量化判定（定位正确率 / 补丁一次成功率）；不达标走 **D20 阶段级模型路由**；再不行全局切 `qwen4-max` 或回 Phase 0 重估范围。**成本已不是约束，没有理由为省钱硬撑** | 定位正确率 < 50% 或补丁一次成功率 < 40% |
| **R21** | **32k 档预算过紧导致上下文不足、修复质量下降** | 中 | 中 | 32k 档内分配：固定前缀 6k + 仓库摘要 6k + 历史 14k + 动态 4k + 余量 2k；RepoMap 精简版；`read_file` 限 150 行；必要时对超大仓库按目录分片探索 | 模型反复要求读取已裁剪内容 |

---

## 十三、目录结构（Phase 1 目标）

```
RepoPilot/
├── pyproject.toml
├── uv.lock
├── README.md
├── .env.example
├── .gitignore
├── docs/
│   ├── PRD.md
│   ├── ARCHITECTURE.md          # 本文档
│   ├── DATA_MODEL.md
│   └── DEVELOPMENT_PLAN.md
├── config/
│   ├── settings.toml            # 非密钥配置
│   ├── models.yaml              # 模型与单价（不含密钥）
│   └── test_commands.yaml       # run_tests 白名单模板
├── scripts/
│   └── eval_e2e.py              # Phase 1 端到端评测 CLI
├── src/repopilot/
│   ├── __init__.py
│   ├── config.py
│   ├── exceptions.py            # 业务 / 模型 / 基础设施异常
│   ├── logging.py
│   ├── api/                     # ✅ Phase 1
│   │   ├── app.py               # create_app 工厂 + 异常处理器
│   │   ├── deps.py              # 依赖注入（store / settings / llm_factory / trace_id）
│   │   ├── schemas.py           # 请求响应契约（extra="forbid"）
│   │   ├── store.py             # TaskStore Protocol + 内存实现
│   │   └── routes/tasks.py
│   ├── engine/                  # Task Engine（Phase 3）
│   ├── orchestrator/            # ✅ Phase 1：阶段编排 + 迭代控制
│   │   ├── prompts.py           # PROMPT_VERSION + 三段角色 prompt
│   │   ├── phases.py            # prepare/explore/plan/fix/verify/report
│   │   ├── iteration.py         # IterationController + 测试反馈构造
│   │   └── pipeline.py          # TaskPipeline.run()
│   ├── runtime/                 # ✅ Phase 1：Agent Runtime
│   │   ├── loop.py              # 有界循环 + ContextTrimmer 扩展点
│   │   ├── budget.py            # 预算 / 阶梯计价 / StepCounter
│   │   ├── guard.py             # ActionGuard 指纹 + ProgressGuard
│   │   └── events.py            # append-only 事件记录
│   ├── tools/                   # ✅ Phase 1
│   │   ├── base.py
│   │   ├── registry.py          # 阶段即权限边界（PHASE_TOOL_ALLOWLIST）
│   │   └── impl/                # 8 个工具
│   ├── workspace/               # ✅ Phase 1
│   │   ├── base.py
│   │   ├── path_guard.py        # 路径逃逸与符号链接拦截
│   │   ├── local.py             # owns_directory：只删自己克隆的目录
│   │   └── docker.py            # Phase 2
│   ├── context/                 # ✅ Phase 1
│   │   ├── repo_map.py          # 仓库摘要（预算内逐级降级）
│   │   ├── search.py            # ripgrep + Python 降级路径
│   │   └── assembler.py         # 固定前缀 / 动态追加 / 按轮裁剪
│   ├── llm/                     # ✅ Phase 1（独立成层，不在 infra 下）
│   │   ├── base.py
│   │   ├── openai_compatible.py
│   │   └── tokens.py            # estimate_tokens（无 SDK 依赖）
│   ├── infra/                   # Phase 3
│   │   ├── db/
│   │   └── queue/
│   ├── domain/                  # ✅ Phase 1：领域类型与事件类型
│   └── eval/                    # ✅ Phase 1（提前于原计划的 Phase 6）
│       ├── fixtures.py          # 5 个难度分层 fixture
│       ├── metrics.py           # 阈值 / 决策表 / EvalReport
│       └── runner.py            # EvalRunner + OracleLLM
├── tests/
│   ├── test_architecture.py     # 分层契约（AST 实现，infra 落地前的守护）
│   ├── api/  context/  eval/  llm/  orchestrator/  runtime/  tools/  workspace/
└── .gitattributes               # 钉死 LF（Phase 2 进 Linux 容器的前提）
```

> **与原计划的偏离（有意为之）**：
> 1. `llm/` 独立成层而非放在 `infra/llm/`：LLM Client 是 Agent 的核心抽象，
>    不该与 DB / 队列这类可替换基础设施混为一谈。
> 2. `eval/` 从 Phase 6 提前到 Phase 1：核心假设（R20「LLM 能否可靠修复」）必须
>    在堆隔离、异步、上下文工程之前验证。
> 3. `prompts/` 目录未落地：prompt 目前以 Python 常量 + `PROMPT_VERSION` 管理，
>    便于与代码同步评审；Phase 5 需要 A/B 对比时再拆成文件。

---

## 十四、待确认清单

> **2026-12-08 更新**：拿到真实 Key 后，`tests/llm/test_smoke.py` 4 项全部真机通过
> （`DASHSCOPE_API_KEY=... pytest -m integration tests/llm/test_smoke.py -v`）。
> 下表已按实测结果标注状态。

| 项 | 核实方式 | 状态（2026-12-08 实测） |
|---|---|---|
| **`qwen3.7-flash` 的 TPM / RPM 实际配额** | 与账户层级相关，需在百炼控制台确认 | `[待核实]` 未观测到 429；单任务峰值约 3 请求/秒，远低于任何合理配额 |
| **隐式缓存的命中判定规则** | 查百炼「上下文缓存」文档 | `[部分核实]` 隐式命中**确实存在**：评测日志出现 `cached_tokens=2560/2816`。命中条件仍未确认 |
| **`reasoning_tokens` / `cached_tokens` 是否出现在 `usage`** | 冒烟测试验证 | ✅ **已核实**：两字段均存在。开思考 `reasoning_tokens=200`，关思考为 `null`；`cached_tokens` 无命中时为 0 |
| **`enable_thinking` 与 `reasoning_effort` / `thinking_budget` 的组合限制** | 官方明确「不要同时设置」，其他组合未核实 | ✅ **已核实主路径**：`extra_body` 传 `enable_thinking` 生效（开→`reasoning_content` 有值、completion=203；关→无值、completion=1）。组合限制仍未穷举 |
| **阶梯档位的判定口径** | 用 32k 边界值实测 | ✅ **已核实**：按**单次请求输入 token 合计**判定，历史消息与工具结果全部计入（评测中 `prompt_tokens` 随历史 2843→3243 增长），且实时回传的 `prompt_tokens` 与计费档位一致。**但 32k 边界本身无法真机探测**：D19 前置检查（软上限 30000）会先拒绝超限请求，越档行为只能由定价单测覆盖 |
| **Token 估算系数精度**（新增，实测发现） | 真机对比估算与 `prompt_tokens` | ⚠️ **原文档「±20%」不成立**：108,000 个重复 ASCII 字符估算 27,001、实际 13,522（**高估 2 倍**，BPE 合并重复串）。普通代码约 3.5–4 字符/token；含 UUID/哈希/base64 的工具输出可能 2 字符/token（**低估风险**）。`safety_margin_tokens` 是对冲此风险的必要项，不是可选优化 |
| **Batch 半价与缓存折扣互斥的精确规则** | 官方称「缓存折扣和批量折扣不可同时生效」 | `[待核实]` Phase 6 前实测 |
| **Phase 6 评测集来源** | Phase 6 前确认（自建 fixture vs 真实开源仓库） | 暂定自建 fixture（当前 5 条，Phase 6 扩到 20–30 条） |

### 14.1 仓库来源范围（已确认）

**用户决策（2026-12-04）：只支持公开仓库。**

| 场景 | 支持 | 说明 |
|---|---|---|
| 公开仓库（GitHub / GitLab 公开项目，HTTPS） | ✅ | **唯一支持的远程来源** |
| 本地已有仓库（路径） | ✅ | 需路径白名单校验，仍受 PathGuard 约束 |
| 私有仓库（HTTPS + PAT） | ❌ | 不做凭据管理 |
| 私有仓库（SSH） | ❌ | 与 S-04「不挂载宿主机敏感目录」冲突 |
| 企业内网 GitLab（自签证书） | ❌ | 与 S-06「容器默认无外网」冲突 |

**这个决策省掉的复杂度**：

1. **无需凭据存储方案**（环境变量 / 密钥服务 / 数据库加密）。
2. **无需凭据注入机制**（`GIT_ASKPASS` / SSH agent / URL 内嵌 token 的清理）。
3. **无容器隔离冲突**（不必为 SSH 私钥开挂载例外）。
4. **无网络策略例外**（不必为内网 Git 服务器开口子）。

**因此确立的简化约束**：

| 约束 | 实现 |
|---|---|
| `repo_url` 必须是 `https://` 公开地址 | 校验 scheme 与 host；拒绝 `ssh://`、`git@`、`file://` |
| 不接受任何 Git 凭据参数 | API 不提供 `token` / `ssh_key` 字段；请求体出现即 422 |
| 克隆后不配置 remote 推送能力 | 不提供 push 工具；`git remote` 保持只读用途 |
| 记录仓库来源用于审计 | `repo_url` + `base_commit` 落库，可复现 |

**如果未来要加私有仓库**（Phase 6 之后）：优先 HTTPS + PAT，凭据只从环境变量读，通过 `GIT_ASKPASS` 注入而非 URL 内嵌，任务结束即从 `.git/config` 与日志中清除。**但这需要单独立项，不在当前范围。**

**⚠️ 残留风险**：公开仓库内容可能含恶意指令（提示注入，R5）。这与仓库是否公开无关，**不因本决策而降低风险等级**——阶段工具白名单 + PathGuard + 人工确认仍是必需防线。
