# RepoPilot 数据模型设计

> 版本：v0.1（Phase 0 初稿）
> 状态：**Phase 3 已按本文档落地**（10 张表 + Alembic 首版迁移）。
> 实现见 `src/repopilot/infra/db/models.py`；变更需同步更新本文与实际迁移。
> 约定：所有表使用 UUID 主键；时间戳统一 `TIMESTAMPTZ`（UTC 存储）；JSON 字段统一 `JSONB`。

---

## 一、设计原则

1. **不可变事件日志是核心**。`run_events` 表是系统的"事实来源"（source of truth）：任务详情、执行轨迹、Token 统计、耗时统计、失败原因全部从事件流派生，而不是散落在各处的可变字段。这样做同时解决了可观测性、问题定位、执行回放三个需求。

2. **任务状态与执行尝试分离**。一个 `task` 可以有多次 `task_run`（失败重试、取消后重跑）。任务级状态表达"用户视角的进展"，运行级状态表达"一次执行尝试的结果"，两者不混用。

3. **配置快照**。任务创建时把影响执行结果的配置（模型名、prompt 版本、工具集、预算、max_steps）快照进任务记录。否则半年后复盘时无法回答"当时用的哪个 prompt 版本"。

4. **工具入参脱敏存储**。工具入参不进日志原文，只存摘要指纹 + 长度；确需排查时存脱敏后的 JSON。

5. **不为未来过度设计**。不建"多租户 / 权限 / 审计审批"相关表，Phase 0 范围是单用户本地运行。

---

## 二、实体关系总览

```mermaid
erDiagram
    TASKS ||--o{ TASK_RUNS : "拥有多次执行尝试"
    TASK_RUNS ||--o{ RUN_EVENTS : "产生事件流"
    TASK_RUNS ||--o{ TOOL_CALLS : "调用工具"
    TASK_RUNS ||--o{ LLM_CALLS : "请求模型"
    TASK_RUNS ||--o{ PATCHES : "产生代码变更"
    TASK_RUNS ||--o{ TEST_RESULTS : "产生测试结果"
    TASKS ||--o| WORKSPACES : "绑定工作空间"
    TASKS ||--o{ ARTIFACTS : "产出物"
    RUN_EVENTS ||--o| TOOL_CALLS : "工具事件关联"
    RUN_EVENTS ||--o| LLM_CALLS : "模型事件关联"

    TASKS {
        uuid id PK
        text repo_url
        text problem_statement
        text status
        jsonb config_snapshot
        numeric budget_cny
        int max_iterations
        timestamptz created_at
        timestamptz updated_at
    }
    TASK_RUNS {
        uuid id PK
        uuid task_id FK
        int attempt
        text phase
        text status
        int steps_used
        numeric cost_cny
        int duration_ms
        text error_class
        text error_message
    }
    RUN_EVENTS {
        uuid id PK
        uuid run_id FK
        int seq
        text event_type
        text span_name
        jsonb payload
        int latency_ms
        timestamptz created_at
    }
```

---

## 三、表设计

### 3.1 `tasks` — 任务主表

用户视角的任务实体。一个仓库地址 + 一段问题描述 = 一个任务。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | 任务 ID |
| `repo_url` | TEXT | NOT NULL | 目标仓库地址。**仅支持公开仓库 HTTPS URL 或本地路径**；拒绝 `ssh://` / `git@` / `file://` |
| `base_commit` | TEXT | NULL | 起始 commit SHA；为空表示默认分支 HEAD |
| `problem_statement` | TEXT | NOT NULL | 用户描述的问题，长度上限 8000 字符 |
| `status` | TEXT | NOT NULL | `pending` / `queued` / `running` / `reviewing` / `completed` / `failed` / `cancelled` |
| `config_snapshot` | JSONB | NOT NULL | 创建时的配置快照，见下 |
| `budget_cny` | NUMERIC(10,4) | NOT NULL | 单任务成本上限，超限熔断 |
| `max_iterations` | INT | NOT NULL | 修复迭代上限（默认 3） |
| `current_run_id` | UUID | NULL, FK | 当前正在执行或最近一次 run |
| `failure_reason` | TEXT | NULL | 终态失败原因（人类可读） |
| `created_at` | TIMESTAMPTZ | NOT NULL | |
| `updated_at` | TIMESTAMPTZ | NOT NULL | |
| `finished_at` | TIMESTAMPTZ | NULL | 进入终态的时间 |

`config_snapshot` 结构（示例）：

```json
{
  "model": "provider/model-name",
  "prompt_version": "fix-loop@v1.0.0",
  "toolset": ["list_files", "search_code", "read_file", "inspect_symbol", "apply_patch", "run_tests", "git_diff", "git_status"],
  "workspace_type": "docker",
  "max_steps_per_phase": 12,
  "wall_clock_limit_s": 900,
  "test_command": "pytest -q"
}
```

**索引**：
- `idx_tasks_status_created` ON (`status`, `created_at` DESC) — 列表查询与队列扫描
- `idx_tasks_created` ON (`created_at` DESC) — 默认分页排序

**并发要点**：`status` 流转必须用条件更新（`UPDATE ... WHERE id = $1 AND status = 'queued'`），靠影响行数判断是否抢到任务，避免两个 Worker 同时取到同一任务。这是"任务认领"的核心，不依赖 Redis 分布式锁。

---

### 3.2 `task_runs` — 执行尝试

一次实际的 Agent 执行。任务失败重试、人工重跑都会产生新记录。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `task_id` | UUID | NOT NULL, FK → tasks.id ON DELETE CASCADE | |
| `attempt` | INT | NOT NULL | 第几次尝试，从 1 开始 |
| `phase` | TEXT | NOT NULL | 当前所处阶段，见"阶段模型" |
| `status` | TEXT | NOT NULL | `running` / `succeeded` / `failed` / `cancelled` |
| `steps_used` | INT | NOT NULL DEFAULT 0 | 累计 Agent 步数 |
| `tokens_prompt` | BIGINT | NOT NULL DEFAULT 0 | 累计输入 token |
| `tokens_completion` | BIGINT | NOT NULL DEFAULT 0 | 累计输出 token |
| `cost_cny` | NUMERIC(10,4) | NOT NULL DEFAULT 0 | 累计成本 |
| `duration_ms` | INT | NULL | 结束后回填 |
| `error_class` | TEXT | NULL | `retryable` / `needs_human` / `fatal` |
| `error_message` | TEXT | NULL | |
| `started_at` | TIMESTAMPTZ | NOT NULL | |
| `finished_at` | TIMESTAMPTZ | NULL | |

**唯一约束**：`uq_task_attempt` UNIQUE (`task_id`, `attempt`) — 防止并发重试产生重复 attempt。

**索引**：`idx_runs_task` ON (`task_id`, `attempt` DESC)

**阶段模型**（`phase` 取值）：

| 阶段 | 职责 | 工具集 |
|---|---|---|
| `prepare` | 克隆仓库、扫描结构、生成仓库摘要 | 无（固定流程，不调模型决策） |
| `explore` | 定位相关代码与调用关系 | 只读：list_files / search_code / read_file / inspect_symbol |
| `plan` | 产出结构化修复计划 | 无（纯推理） |
| `fix` | 修改代码 | 读写：read_file / apply_patch / git_diff / git_status |
| `verify` | 运行测试、收集失败反馈 | run_tests / git_diff / read_file |
| `report` | 生成 Diff、修复说明、测试报告 | git_diff |

阶段是**权限边界**，不是提示词分段。每个阶段只能看到自己的工具白名单，模型无法在 `explore` 阶段改代码。

---

### 3.3 `run_events` — 执行事件流（核心表）

Agent 执行的每一步都落一条事件，只增不改。这是执行轨迹查询、Token 统计、耗时统计、失败定位的统一数据源。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `run_id` | UUID | NOT NULL, FK → task_runs.id ON DELETE CASCADE | |
| `task_id` | UUID | NOT NULL, FK → tasks.id ON DELETE CASCADE | 冗余字段，避免轨迹查询多表 join |
| `seq` | INT | NOT NULL | run 内单调递增序号，从 1 开始 |
| `trace_id` | TEXT | NOT NULL | 全链路 trace ID |
| `span_name` | TEXT | NOT NULL | 如 `agent.run` / `llm.chat` / `tool.apply_patch` |
| `event_type` | TEXT | NOT NULL | 见下表 |
| `phase` | TEXT | NOT NULL | 所属阶段 |
| `step_index` | INT | NULL | Agent 第几步（模型轮次） |
| `payload` | JSONB | NOT NULL DEFAULT '{}' | 事件详情（已脱敏） |
| `latency_ms` | INT | NULL | 本 span 耗时 |
| `status` | TEXT | NOT NULL DEFAULT 'ok' | `ok` / `error` |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**唯一约束**：`uq_run_seq` UNIQUE (`run_id`, `seq`) — 保证事件顺序可校验、可去重。

**索引**：
- `idx_events_run_seq` ON (`run_id`, `seq`) — 轨迹按序拉取（主查询）
- `idx_events_task_created` ON (`task_id`, `created_at`) — 任务级全量轨迹
- `idx_events_type` ON (`event_type`, `created_at` DESC) — 按类型统计

**`event_type` 取值**：

| event_type | span_name | payload 关键字段 |
|---|---|---|
| `run.started` | `agent.run` | config 摘要、workspace_id |
| `run.finished` | `agent.run` | status、steps、total_cost、duration_ms |
| `phase.started` | `phase.<name>` | phase、toolset |
| `phase.finished` | `phase.<name>` | phase、status、steps |
| `llm.request` | `llm.chat` | model、prompt_version、messages 摘要（token 数、条数） |
| `llm.response` | `llm.chat` | model、prompt_tokens、completion_tokens、cost、finish_reason、retry_count |
| `tool.requested` | `tool.<name>` | tool_name、params_digest、params 脱敏摘要 |
| `tool.finished` | `tool.<name>` | tool_name、status、result_summary（长度 + 摘要）、latency_ms、error_type |
| `patch.applied` | `tool.apply_patch` | file_path、hunks、+lines/-lines |
| `patch.rejected` | `tool.apply_patch` | file_path、reason |
| `test.finished` | `tool.run_tests` | command、exit_code、passed、failed、duration_ms |
| `guard.blocked` | `guard.<rule>` | rule、reason、target |
| `budget.exceeded` | `guard.budget` | spent、limit |
| `iteration.started` | `fix.loop` | iteration、max_iterations |
| `human.review_required` | `human.review` | reason、pending_actions |

**为什么不用 OpenTelemetry 做主存储**：OTel 适合实时链路追踪与采样，但"任务执行轨迹可查询、可回放、可统计"需要结构化可查询的关系数据。方案是：事件先写 `run_events`（权威），同时可选导出 OTel span（Phase 5 决策）。不反过来依赖 OTel 后端。

**payload 大小控制**：单条 payload 上限 64KB。工具原始输出（如完整测试日志）不整条进事件，只存摘要 + 截断标记；完整内容存 `artifacts`。

---

### 3.4 `tool_calls` — 工具调用明细

从事件流派生的宽表，为"工具失败率""重复调用检测""工具耗时分布"等统计查询加速。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `run_id` | UUID | NOT NULL, FK | |
| `event_request_id` | UUID | NULL, FK → run_events.id | 关联请求事件 |
| `tool_name` | TEXT | NOT NULL | |
| `phase` | TEXT | NOT NULL | 调用时所处阶段 |
| `params_digest` | TEXT | NOT NULL | 入参 SHA-256 前 12 位，用于重复调用检测 |
| `params_redacted` | JSONB | NOT NULL DEFAULT '{}' | 脱敏后入参（路径保留，内容不保留） |
| `status` | TEXT | NOT NULL | `ok` / `error` / `blocked` / `timeout` |
| `error_type` | TEXT | NULL | |
| `result_bytes` | INT | NULL | 返回结果字节数 |
| `result_truncated` | BOOLEAN | NOT NULL DEFAULT false | |
| `latency_ms` | INT | NULL | |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**索引**：
- `idx_toolcalls_run` ON (`run_id`, `created_at`)
- `idx_toolcalls_name_status` ON (`tool_name`, `status`, `created_at` DESC) — 工具失败率统计
- `idx_toolcalls_digest` ON (`run_id`, `tool_name`, `params_digest`) — 重复动作检测（同一 run 内同工具同参数调用 ≥ 2 次即死循环征兆）

---

### 3.5 `llm_calls` — 模型调用明细

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `run_id` | UUID | NOT NULL, FK | |
| `event_request_id` | UUID | NULL, FK | |
| `model` | TEXT | NOT NULL | 实际使用的模型标识 |
| `prompt_version` | TEXT | NOT NULL | prompt 模板版本，必埋（否则无法回滚定位） |
| `phase` | TEXT | NOT NULL | |
| `prompt_tokens` | INT | NOT NULL | |
| `completion_tokens` | INT | NOT NULL | 含思维链 token（按输出价计费） |
| `reasoning_tokens` | INT | NULL | 思维链 token；`usage` 中不可得时为 NULL |
| `cached_tokens` | INT | NULL | 缓存命中 token（≤32k 档命中价 ¥0.04/M vs 原价 ¥0.2/M）；不可得时为 NULL |
| `pricing_tier` | TEXT | NULL | **阶梯计价命中的档位**：`tier_32k` / `tier_256k` / `tier_1m`；非阶梯模型为 NULL |
| `cost_cny` | NUMERIC(10,6) | NULL | 按配置单价计算。**供应商未返回 usage 或单价缺失时为 NULL，不静默记 0** |
| `enable_thinking` | BOOLEAN | NOT NULL DEFAULT true | 本次调用是否开启思考模式 |
| `reasoning_effort` | TEXT | NULL | `low` / `high` / `xhigh` |
| `finish_reason` | TEXT | NULL | `stop` / `tool_calls` / `length` / `content_filter` |
| `retry_count` | INT | NOT NULL DEFAULT 0 | |
| `latency_ms` | INT | NOT NULL | |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**索引**：`idx_llmcalls_run` ON (`run_id`)，`idx_llmcalls_model_created` ON (`model`, `created_at` DESC)

**成本单价不在代码里硬编**：单价表来自配置文件（`config/models.yaml`），随供应商定价变动更新。`cost_cny` 在写入时按当时单价计算并落库，避免事后重算口径不一致。

**思考与缓存 token 必须单独记账**：`qwen3.7-flash` 默认开启思考，思维链 token 计入 `completion_tokens` 并按输出价计费（思考与非思考同价）；隐式缓存命中输入仅 ¥0.04/M（原价 ¥0.2/M，≤32k 档）。若不区分 `reasoning_tokens` 与 `cached_tokens`，成本异常时无法定位原因是"思考太多"还是"缓存没命中"。

**阶梯计价必须记录命中档位**：`qwen3.7-flash` 按单次请求输入 token 数分三档（≤32k / ≤256k / ≤1M），**输入 32,000 → 33,000 成本涨 3.1 倍**。`llm_calls` 必须新增 `pricing_tier` 字段记录命中的档位，否则事后无法区分「¥0.005 是因为省」还是「¥0.04 是因为越档」。

**成本不可用时不得静默记 0**：若供应商未返回 usage 或单价缺失，`cost_cny` 记 NULL 并在任务上标记 `cost_metric_available=false`（借鉴 OpenHands 的 `cost_metric_supported` 做法）。

---

### 3.6 `patches` — 代码变更

每次 `apply_patch` 成功或失败都记一条。任务最终的完整 Diff 可由 `patches` 重建，也可直接从 workspace 的 git 取（后者是权威）。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `task_id` | UUID | NOT NULL, FK | |
| `run_id` | UUID | NOT NULL, FK | |
| `iteration` | INT | NOT NULL | 第几轮修复迭代 |
| `file_path` | TEXT | NOT NULL | 相对仓库根的路径 |
| `change_type` | TEXT | NOT NULL | `modify` / `create` / `delete` |
| `hunk_count` | INT | NOT NULL | |
| `added_lines` | INT | NOT NULL | |
| `removed_lines` | INT | NOT NULL | |
| `diff_text` | TEXT | NOT NULL | 该文件的 unified diff |
| `status` | TEXT | NOT NULL | `applied` / `rejected` / `reverted` |
| `reject_reason` | TEXT | NULL | 锚点未命中 / 语法校验失败 / 路径越界 |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**索引**：`idx_patches_task` ON (`task_id`, `created_at`)，`idx_patches_run_iter` ON (`run_id`, `iteration`)

---

### 3.7 `test_results` — 测试结果

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `task_id` | UUID | NOT NULL, FK | |
| `run_id` | UUID | NOT NULL, FK | |
| `iteration` | INT | NOT NULL | |
| `command` | TEXT | NOT NULL | 实际执行的命令（来自配置白名单模板） |
| `exit_code` | INT | NOT NULL | |
| `total` | INT | NULL | 用例总数（解析不出则为 NULL） |
| `passed` | INT | NULL | |
| `failed` | INT | NULL | |
| `errors` | INT | NULL | 收集错误数 |
| `duration_ms` | INT | NOT NULL | |
| `failures_summary` | JSONB | NOT NULL DEFAULT '[]' | 失败用例列表：`[{node_id, message(截断)}]` |
| `output_artifact_id` | UUID | NULL, FK → artifacts.id | 完整输出存 artifact |
| `timed_out` | BOOLEAN | NOT NULL DEFAULT false | |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**索引**：`idx_tests_task_iter` ON (`task_id`, `iteration`)

**设计取舍**：不追求精确解析所有测试框架的输出。Phase 1 只解析 pytest 的标准输出（`N passed, M failed` + `FAILED node_id - msg`）；解析失败时 `total/passed/failed` 留 NULL，只保留 `exit_code` 与原始输出——**exit_code 是判定测试是否通过的权威依据**，解析出的数字只用于展示与反馈给模型。

---

### 3.8 `workspaces` — 工作空间

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `task_id` | UUID | NOT NULL, FK | |
| `type` | TEXT | NOT NULL | `local` / `docker` |
| `root_path` | TEXT | NOT NULL | 宿主机侧工作目录（容器场景为挂载源） |
| `container_id` | TEXT | NULL | docker 容器 ID |
| `image` | TEXT | NULL | 使用的镜像 |
| `status` | TEXT | NOT NULL | `creating` / `ready` / `running` / `destroyed` / `error` |
| `resource_limits` | JSONB | NOT NULL DEFAULT '{}' | `{cpu: "1.0", memory: "2g", pids: 256, wall_clock_s: 900}` |
| `network_mode` | TEXT | NOT NULL DEFAULT 'none' | 默认无外网 |
| `created_at` | TIMESTAMPTZ | NOT NULL | |
| `destroyed_at` | TIMESTAMPTZ | NULL | |

**索引**：`idx_ws_task` ON (`task_id`)，`idx_ws_status` ON (`status`) — 用于启动时扫描孤儿容器（服务异常退出后清理）

**关键约束**：`root_path` 必须位于配置指定的 `WORKSPACE_ROOT` 之下，由 Workspace 层强制校验，数据库层不作为唯一防线（数据库约束无法表达路径规范化）。

---

### 3.9 `artifacts` — 产出物

大文本内容（完整测试日志、最终 diff、修复报告、执行轨迹导出）的统一存储。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `task_id` | UUID | NOT NULL, FK | |
| `run_id` | UUID | NULL, FK | |
| `kind` | TEXT | NOT NULL | `test_output` / `final_diff` / `report_md` / `trajectory_json` |
| `content_type` | TEXT | NOT NULL | `text/plain` / `text/x-diff` / `text/markdown` / `application/json` |
| `size_bytes` | INT | NOT NULL | |
| `storage` | TEXT | NOT NULL | `inline` / `file` |
| `content` | TEXT | NULL | `storage=inline` 时有值 |
| `file_path` | TEXT | NULL | `storage=file` 时有值 |
| `sha256` | TEXT | NOT NULL | 内容指纹，用于去重与完整性校验 |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**阈值规则**：`size_bytes ≤ 256KB` 走 inline；超过走文件（落在 `ARTIFACT_ROOT`）。避免大文本撑爆数据库，也避免小内容散落成大量小文件。

---

### 3.10 `prompt_versions` — Prompt 版本登记

Prompt 是代码，必须版本化。此表登记每个 prompt 版本的元数据，实际内容存文件系统 `prompts/<name>/<version>.md`。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | UUID | PK | |
| `name` | TEXT | NOT NULL | 如 `explore` / `plan` / `fix-loop` |
| `version` | TEXT | NOT NULL | 语义化版本 `v1.2.0` |
| `content_sha256` | TEXT | NOT NULL | 内容指纹 |
| `change_note` | TEXT | NOT NULL | 变更说明 |
| `target_models` | TEXT[] | NOT NULL DEFAULT '{}' | 适用模型 |
| `eval_baseline` | JSONB | NULL | 该版本评测基线结果 |
| `is_active` | BOOLEAN | NOT NULL DEFAULT false | |
| `created_at` | TIMESTAMPTZ | NOT NULL | |

**唯一约束**：`uq_prompt_name_version` UNIQUE (`name`, `version`)

---

## 四、状态机

### 4.1 任务状态流转

```mermaid
stateDiagram-v2
    [*] --> pending: POST /tasks
    pending --> queued: 入队成功
    pending --> failed: 仓库地址非法 / 参数校验失败
    queued --> running: Worker 认领（条件更新）
    queued --> cancelled: 用户取消
    running --> reviewing: 产出 diff + 报告，等待人工审核
    running --> failed: 异常终止 / 超出预算 / 迭代耗尽
    running --> cancelled: 用户取消（协作式中断）
    reviewing --> completed: 人工 approve
    reviewing --> running: 人工 reject 并要求重跑（产生新 attempt）
    reviewing --> cancelled: 人工放弃
    failed --> queued: 自动重试（retryable 且未超次数）
    completed --> [*]
    cancelled --> [*]
```

**关键约束**：
- `queued → running` 用条件更新 + 影响行数判断认领成功，不依赖 Redis 锁（Redis 只做唤醒，不做互斥的唯一保障）。
- `running → cancelled` 是**协作式**的：Worker 在每步循环开头检查取消标志（Redis key + 内存标志），不是强杀进程。强杀会留下不一致的 workspace 状态。
- 终态：`completed` / `failed`（重试耗尽后）/ `cancelled`。`reviewing` 不是终态，必须有人工动作才能离开——这是"高风险操作必须人工确认"的落地点。

### 4.2 取消标志设计

取消不靠 kill -9，靠两处标志：

1. Redis key `repopilot:task:{id}:cancel`（跨进程可见）
2. Worker 进程内 `asyncio.Event`（同进程内快速响应）

每步循环开始时检查。工具执行中（如 `run_tests`）通过 `asyncio.timeout` 配合取消信号中断子进程。

---

## 五、迁移与事务

1. **迁移工具**：Alembic。Phase 3 引入 PostgreSQL 时启用。

> **⚠️ Phase 1 实际实现与本文档的偏离（有意为之）**
>
> Phase 1 **没有落地任何数据库**：没有 `schema.sql`、没有 `db/` 模块、
> 没有 SQLite。任务状态用 `api/store.py` 的 `InMemoryTaskStore`，
> 事件用 `runtime/events.py` 的 `InMemoryEventRecorder`。
>
> **为什么**：Phase 1 的目标是验证核心假设「LLM 能否可靠定位并修复问题」。
> 引入数据库会让「进程重启丢任务」这类问题混进模型能力评估——一旦评测失败，
> 很难分清是模型不行还是持久化有 bug。**先排除变量，再加复杂度。**
>
> **为什么仍然保留本文档**：本文档定义的是 Phase 3 的目标 schema，
> Phase 1 的内存实现已经按它的**语义**设计（append-only 事件、`TaskStore`
> 与 `EventRecorder` 都是 Protocol，可替换实现），因此迁移时不需要改业务代码，
> 只需新增一个实现。
>
> **Phase 3 需要注意**：`InMemoryEventRecorder.events()` 用 `UUID(str(...))`
> 做**值比较**而非字符串比较——pydantic 会把 UUID 规范成带连字符形式，
> 而 API 层用 `uuid4().hex`（无连字符），字符串比较会恒返回空。
> 换 DB 实现时必须保持这个语义，否则 `/events` 会静默返回空列表。

2. **事务边界**：
   - 一次 `apply_patch` 的"写文件 + 记 patches 行 + 记 run_events 行"必须在**同一事务**内。否则进程在中间崩溃会出现"文件改了但没记录"的不一致。
   - 事件写入与业务写入同事务，保证"改了代码必有事件"。
   - 任务状态流转独立小事务，避免长事务持有锁。

3. **并发**：
   - 同一 task 同一时刻只允许一个 run 在执行：`UPDATE task_runs SET status='running' WHERE task_id=$1 AND status='running'` 抢不到则拒绝。
   - 事件 `seq` 由 `(run_id, seq)` 唯一约束 + 应用层自增保证，冲突时重试。

4. **保留期**：`run_events` 与 `llm_calls` 按月分区（Phase 6 视数据量决定是否真的分区）。`artifacts` 内容 90 天后清理，保留 `sha256` 与元数据。

---

## 六、Phase 0 未决问题

| 问题 | 影响 | 计划决策时点 |
|---|---|---|
| 是否引入多租户 / 用户表 | 表结构 | 明确不做。Phase 0 定位单用户本地运行 |
| SQLite（Phase 1）→ PostgreSQL（Phase 3）的字段类型差异 | `JSONB` / `UUID` / `TIMESTAMPTZ` | Phase 1 用 SQLAlchemy 2.0 抽象类型，JSON 用 `JSON`、UUID 用 `String(36)`，避免迁移时重写 |
| 事件是否双写 OTel | 可观测性 | Phase 5 决策，当前设计不阻塞 |
| 是否需要 `task_comments` 记录人工审核意见 | 审核流程 | Phase 5 人工审核入口时补 |

---

## 七、待核实清单

- ~~SQLAlchemy 2.0 对 `JSONB` 在 SQLite 上的兼容写法~~ → Phase 3 直接使用 PostgreSQL，
  不再需要 SQLite 兼容层，此项作废
- ~~Alembic 对已有 `schema.sql` 的 autogenerate 行为~~ → Phase 3 实测：全新库
  autogenerate 生成 10 张表迁移，`upgrade head` 一次通过，无手写 DDL

---

## 八、Phase 3 落地备注

1. **状态列用 `VARCHAR(32)` 而非 PG ENUM**：新增状态（如 `retrying`）不需
   `ALTER TYPE`（那会锁表），迁移成本为零。代价是失去数据库层枚举校验，
   校验由 `infra/state_machine.py` 在应用层做，并有测试覆盖非法流转。
2. **`workspaces` 表由 Worker 写入**：执行前 `register_workspace()`（含
   `root_path`/`container_id`/`image`/`network_mode`），`finally` 里
   `destroy_workspace()`。服务重启时 `sweep_stale_workspaces()` 扫
   `status != destroyed` 的行删目录——**只删 workspace root 之下的路径**，
   用户本地仓库即使登记过也不删（与 Phase 1 的 `owns_directory` 同一条红线）。
3. **`patches` 与 `run_events` 同事务**：`DbEventRecorder.flush()` 在单事务里
   写两张表。分两个事务会在进程崩溃时留下「有补丁没事件」或反之的不一致，
   事后无法判断代码到底改没改。有约束冲突整批回滚的测试。
4. **事件 `seq` 按 run 递增且唯一**（`uq_run_seq`）：服务重启后由
   `start_seq = max(seq)+1` 续上，避免撞唯一约束。
5. **测试库隔离**：集成测试连 `repopilot_test`，测试会 `TRUNCATE` 全表，
   与开发库 `repopilot` 物理隔离。
