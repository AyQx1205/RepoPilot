# RepoPilot 分阶段开发计划

> 版本：v0.1（Phase 0 初稿）
> 原则：每个阶段有可检查产物与验收标准。**不达标不进入下一阶段。**
> 每阶段结束必须更新相关文档。

---

## 一、总体节奏

| Phase | 名称 | 核心产出 | 依赖 |
|---|---|---|---|
| 0 | 调研与架构设计 | 四份文档 | 无 |
| 1 | 最小可用 Agent | 端到端跑通一次修复 | Phase 0 文档 |
| 2 | Docker 执行隔离 | 容器化安全执行 | Phase 1 Workspace 抽象 |
| 3 | 异步任务系统 | 队列 + 持久化 + 恢复 | Phase 2（任务可长时运行） |
| 4 | 上下文工程与修复质量 | AST + 迭代质量 | Phase 1-3 |
| 5 | 可观测性与前端 | 轨迹 + 界面 + 审核 | Phase 3-4 |
| 6 | 评测与工程完善 | 评测集 + CI | Phase 1-5 |

**关键排序理由**：
- Phase 1 在 Phase 2 之前：先在 `local` workspace 上跑通闭环，验证核心假设（LLM 能否可靠定位并修复问题）。**核心假设没验证就做隔离，等于给一个不确定的东西加运维负担。**
- Phase 3 在 Phase 2 之后：任务可能跑几分钟，API 阻塞不可接受，但需要先有可靠的执行环境再异步化。
- Phase 4 与 Phase 3 可部分并行：上下文工程不依赖队列。
- Phase 5 在 Phase 4 之后：前端要展示的轨迹与指标，其数据结构在 Phase 3-4 已定型。
- Phase 6 最后：评测需要稳定的功能与真实数据。

---

## 二、Phase 0：调研与架构设计（当前阶段）

### 产出

| 文档 | 内容 |
|---|---|
| `docs/PRD.md` | 需求、范围边界、成功指标、非功能需求 |
| `docs/ARCHITECTURE.md` | 架构图、模块职责、关键选型与取舍、开源项目借鉴分析 |
| `docs/DATA_MODEL.md` | 数据库表设计、状态机、事务与并发 |
| `docs/DEVELOPMENT_PLAN.md` | 本文档 |

### 验收标准

- [ ] 工作空间审计完成（已有代码 / README / 规范 / Git 历史）
- [ ] OpenHands 与 SWE-agent 核心设计调研完成，有来源标注
- [ ] 明确回答"这个需求真的需要 Agent 吗"
- [ ] 架构图、模块职责、依赖关系清晰，无循环依赖
- [ ] 数据库模型覆盖任务 / 运行 / 事件 / 工具 / 模型 / 补丁 / 测试 / 工作空间 / 产出物
- [ ] 核心 API 设计完成
- [ ] 每个后续阶段有验收标准
- [ ] 待核实项汇总在案

### 明确不做

- 不写业务代码
- 不安装依赖
- 不初始化 Git 仓库（等 Phase 1 开始时一起做）

---

## 三、Phase 1：最小可用 Agent

### 目标

完整跑通一次代码修复流程。**一条最短完整链路跑起来，胜过一份精美但没跑过的架构图。**

### 1.1 实施顺序（详见第六节）

| 步骤 | 目标 | 产出 | 状态 |
|---|---|---|---|
| 1.1 | 项目骨架与配置 | `pyproject.toml`、配置模块、异常体系、日志 | ✅ `a21bcff` |
| 1.2 | LLM Client | 统一调用封装：超时、重试、成本统计、配置切换模型 | ✅ `4f4cc9d` |
| 1.3 | Workspace（local） | 克隆、路径校验、文件读写、Git 操作 | ✅ `9c7099b` |
| 1.4 | Tool System | 工具基类、注册表、8 个初始工具、Pydantic 校验 | ✅ `5616314` |
| 1.5 | Agent Runtime | 有界循环、阶段状态、工具白名单、停止条件 | ✅ `9abd698` |
| 1.6 | Context Builder（基础） | 目录结构、ripgrep 搜索、上下文组装与截断 | ✅ `3845003` |
| 1.7 | Orchestrator | 阶段编排 + 迭代控制 | ✅ `0ceea50` |
| 1.8 | FastAPI 服务 | 任务创建与查询（同步执行，Phase 3 再异步化） | ✅ `ed92fa0` |
| 1.9 | 端到端验证 | 评测基础设施 + dry-run 自检；**真实模型评测待 `DASHSCOPE_API_KEY`** | ⚠️ `0495117` |

### 1.2 验收标准

**功能验收（必须全部满足）**：

- [ ] 提交一个真实 Python 仓库 + 问题描述，Agent 能定位问题、修改代码、运行测试、返回修复结果
- [ ] `apply_patch` 锚点未命中时明确失败，不静默错改
- [ ] `apply_patch` 语法校验失败时 revert 原文，并回显三段（错误类型 + 拟应用内容 + 原文窗口）
- [ ] `apply_patch` 工具层硬拦截测试文件路径（不依赖 prompt 约束）
- [ ] `search_code` 结果数有上限，超限时要求更具体的 query 而非倾倒结果
- [ ] 工具无法越出工作目录（构造 `../` 路径与符号链接逃逸用例，均被拒绝）
- [ ] 达到 `max_steps` 时强制退出并返回已有结果 + 未完成说明
- [ ] 超出成本预算时立即停止 LLM 调用
- [ ] 测试失败时能进入下一轮迭代；达到 `max_iterations` 时退出
- [ ] 产出可读的 Diff、修复说明、测试报告
- [ ] 任务进入 `reviewing` 状态，需人工动作才能离开

**工程验收**：

- [ ] 核心模块单元测试通过（Agent Runtime / Tool System / Workspace / LLM Client）
- [ ] 路径安全、预算、步数上限有专门的单元测试
- [ ] `ruff check` 无错误
- [ ] `mypy`（或 pyright）无错误
- [ ] 无循环依赖
- [ ] 无阻塞操作混用（异步上下文中无同步 IO）
- [ ] 密钥只从环境变量读取，日志与事件中无泄露

**可观测验收**：

- [ ] trace_id 贯穿任务全流程
- [ ] 每轮模型请求/响应、每次工具调用及返回均有结构化记录
- [ ] Token 用量与成本可统计

### 1.3 风险与应对

| 风险 | 应对 |
|---|---|
| LLM 定位不准，Agent 乱改 | 只读 explore 阶段先行；补丁锚点严格校验；人工审核兜底 |
| 补丁反复失败 | 明确失败原因回传模型；限制重试；幂等键防重复应用 |
| 上下文超长 | 工具输出截断 + 历史裁剪 + 上下文预算。**目标是死守 32k 输入档（D19），不是避免超 1M 窗口** |
| 核心假设不成立（LLM 无法可靠修复） | **在 1.9 端到端验证时明确判定**。若不成立，重新评估项目范围，不要靠堆功能掩盖 |

---

## 四、Phase 2：Docker 执行隔离

### 目标

多个任务在互相隔离的容器中执行，不修改宿主机、不污染其他任务。

### 2.1 实施内容

| 模块 | 内容 | 实际实现 |
|---|---|---|
| `DockerWorkspace` | 容器创建、工作目录挂载、命令执行、生命周期管理 | `workspace/docker.py`：`ContainerManager` + `DockerExecutor`。**未改动 Workspace 协议**——文件读写仍在宿主机（工具层已有 PathGuard），只有测试执行进容器 |
| 资源限制 | CPU、内存、PIDs、墙钟上限 | `--memory` / `--cpus` / `--pids-limit` + 执行器 timeout |
| 网络策略 | 默认 `none`；需装依赖时显式开启并记录 | `ExecutionBackend.network` 默认 `none`，实测 DNS/外连失败 |
| 命令执行 | 通过 `docker exec` 执行白名单命令；超时杀进程组 | argv 列表，无 shell；`prepare_argv` 解析逻辑解释器名 |
| 异常处理 | 容器异常退出、OOM、启动失败的处理路径 | `InfraError` + code；容器丢失通过 stderr 特征识别（**不能只看 exit code**） |
| 清理 | 任务结束清理；服务启动时扫描并清理孤儿容器 | label `repopilot.managed=true`；API lifespan 启动时 `remove_orphans()` |
| 镜像管理 | 基础镜像选型；依赖安装策略 | `docker/Dockerfile`：`python:3.12.9-slim-bookworm` + pytest 8.3.5，tag `repopilot-executor:1.0.0` |

**关键架构取舍**：原计划写 `DockerWorkspace` 实现 `Workspace` 协议，**实际改为可插拔执行器**。
理由：`read_file` / `apply_patch` 只在独立工作目录做文本操作，工具层已有 PathGuard 硬拦截，
进容器没有安全收益却让每个文件操作都多一次 `docker exec`。真正危险的是 `pytest` 会
import 仓库里的 `conftest.py`——那是来自公开仓库的**任意代码**，只有这里需要 OS 级隔离。
隔离点收窄，性能与安全同时改善。

### 2.2 验收标准

**隔离验收（必须全部满足）**：

- [x] 两个任务并行执行，工作目录互不可见（`test_two_containers_have_separate_workdirs`）
- [x] 容器内无法访问宿主机敏感目录（`test_no_host_sensitive_dirs_mounted` / `test_container_cannot_read_host_ssh_dir`）
- [x] 容器内无 Docker Socket（`test_no_docker_socket`）
- [x] 容器默认无外网（`test_network_is_disabled`）
- [x] 容器内写入不会影响宿主机对应目录之外的任何位置（`test_root_filesystem_is_readonly` + 只读挂载）
- [x] 不覆盖用户原始仓库（Phase 1 的 `owns_directory` 测试 + 容器只挂载克隆目录）

**资源验收**：

- [x] 内存超限触发 OOM，任务失败并记录原因，不影响其他任务（`test_memory_limit_enforced`）
- [x] 命令超时被杀，返回明确超时错误（`test_timeout_returns_timed_out`）
- [x] CPU 限制生效（`test_cpu_limit_configured` 通过 `docker inspect` 验证 500000000 nanocpus）

**生命周期验收**：

- [x] 任务成功 / 失败 / 取消三种路径下容器均被清理（fixture teardown + `test_cancel_path_still_cleans_container`）
- [x] 服务进程被 kill 后重启，孤儿容器被识别并清理（`remove_orphans` + API lifespan 启动时调用）
- [x] 容器异常退出时任务状态正确标记为失败，错误原因可查（`test_container_killed_externally_is_detected`）

**工程验收**：

- [x] 集成测试使用真实 Docker（24 个集成测试，无 Mock 替代关键路径）
- [x] 镜像构建可复现（Dockerfile 固定 `python:3.12.9-slim-bookworm` + pytest 8.3.5）
- [x] 文档更新：见下方「实施记录」

### 2.3 关键风险

| 风险 | 应对 | 实测结果 |
|---|---|---|
| **本机 Docker 守护进程当前未运行** | Phase 2 开始前必须确认 Docker Desktop 可用 | ✅ 已启动，服务端 29.6.2 |
| Windows + Docker Desktop 的挂载路径与权限差异 | 开工先做最小挂载验证 | ✅ `D:/RepoPilot` → `/mnt/repo` 双向读写正常 |
| 镜像体积过大、拉取慢 | 固定基础镜像；依赖预装 | ✅ `python:3.12.9-slim-bookworm` + pytest，构建 5.5s |
| 容器内依赖缺失导致测试跑不起来 | 依赖预置进镜像；断网也能跑 | ✅ dry-run --docker 5/5 满分 |

#### 实施记录（commit `b675b1e`）

**执行层抽象**：`workspace/execution.py`（`Executor` 协议 + `LocalExecutor` + `ExecutionBackend`）
与 `workspace/docker.py`（`ContainerManager` + `DockerExecutor`）。`run_tests` 通过
`ToolContext.extra["executor"]` 注入执行器，`PhaseContext.tool_extra` → `pipeline.run()`
透传——并发任务各持有自己的执行器，不共享全局状态。

**默认配置与安全降级**：
- `REPOPILOT_EXECUTION_BACKEND=docker`（默认）；`local` 需显式设置并记录 `not_isolated` 告警。
- **配置选 docker 但容器起不来 → 任务直接失败，绝不静默降级**。静默降级会让用户
  以为测试跑在隔离环境里，实际却在宿主机执行仓库代码——这比直接失败危险得多。

**密钥隔离**：`build_safe_env()` 从执行环境剥离所有含 `API_KEY` / `SECRET` / `TOKEN`
的变量。pytest 会 import 仓库里的 `conftest.py`，那是来自公开仓库的任意代码，
绝不能让它读到宿主机密钥。已用 `test_api_key_not_in_container_env` 验证。

**三个由集成测试抓到的真实 bug**：
1. `sys.executable` 是宿主机绝对路径（Windows 上是 `C:\...\python.exe`），
   传给容器必然 exit 127 → 模板改存逻辑名 `python`，由 `prepare_argv()` 按环境解析。
2. `docker ps --filter label` 语法要写 `label=key=value`，漏 `label=` 前缀会报
   `invalid filter` → 孤儿扫描直接失效。
3. **容器被删除后 `docker exec` 返回 exit 1（不是 125）**，stderr 含
   `No such container`。只按 exit code 判断会把「容器丢失」误判成「测试失败」
   回灌给模型，让模型改错方向 → 改为同时检查 stderr 特征。
4. `task_id` 用「过滤非法字符」的清洗方式，`../evil` 会变成 `evil`——看似合法，
   实则掩盖了非法输入。改为直接拒绝。

**门禁状态**：880 passed / 5 skipped（含 24 个真 Docker 集成测试）；
ruff check + ruff format + mypy strict 全绿；`docker run --dry-run --docker` 5/5 满分。

---

## 五、Phase 3：异步任务系统

### 目标

API 请求不等待 Agent 执行；任务可独立运行、查询、取消、恢复。

### 3.1 实施内容

| 模块 | 内容 |
|---|---|
| PostgreSQL | 落地 DATA_MODEL.md 的表结构；Alembic 迁移 |
| Redis 队列 | 任务入队、Worker 消费；Redis 只做唤醒，不做互斥唯一保障 |
| Worker | 异步 Worker 进程；任务认领用条件更新 + 影响行数判断 |
| 状态管理 | 完整状态机；状态流转用条件更新 |
| 取消 | 协作式取消（Redis key + 进程内 Event），不 kill -9 |
| 重试 | 按异常分类：retryable 自动重试，needs_human / fatal 不重试 |
| 恢复 | 服务重启后识别 `running` 任务并处理（重排或标记失败） |
| 持久化 | 任务状态、执行记录、事件全部落库 |

### 3.2 验收标准

- [x] 创建任务的 API 响应 < 200ms，不等待 Agent 执行 — `test_create_task_is_fast_and_does_not_run_agent`（实测约 50ms）
- [x] 任务在 Worker 中独立执行，API 进程与 Worker 进程分离 — `python -m repopilot.cli_worker` 独立入口，冒烟验证启动/恢复/轮询
- [x] 任务状态流转正确：pending → queued → running → reviewing → completed / failed / cancelled — `state_machine.py` 集中定义 + 非法流转测试 + 审核端点
- [x] 取消在 30 秒内生效，且不留下不一致的 workspace 状态 — 见下方「取消延迟」说明；workspace 在 finally 销毁
- [x] 两个 Worker 同时消费同一队列，无任务被重复执行（构造并发测试） — `claim()` 条件更新 + 并发认领测试
- [x] retryable 异常自动重试且 attempt 递增；fatal 异常不重试 — `worker/retry.py` + `test_retry.py`
- [x] **服务重启后**：`running` 任务被识别并处理，状态一致，无孤儿容器、无僵尸 workspace — `recover_orphans()` + `sweep_stale_workspaces()`
- [x] 数据库事务正确：代码修改与事件记录同事务；构造中途崩溃场景验证一致性 — `DbEventRecorder.flush()` 单事务写 `patches` + `run_events`，约束冲突整批回滚测试
- [x] 状态查询接口响应 < 100ms — `test_query_latency_under_100ms`

**取消延迟的真实上界**：原实现只在每步开头检查取消，而 LLM 读超时
120s、`run_tests` 超时 300s，最坏要等 5 分钟，不满足 30 秒要求。现在：

| 环节 | 机制 | 实测上界 |
|---|---|---|
| 模型请求进行中 | 请求放独立 task，`cancel_poll_s=1s` 轮询取消标志，命中即取消 | ≈ 1s |
| 工具执行进行中 | Worker 把 Redis 标志桥接成 `threading.Event`（1s 粒度），执行器 0.5s 轮询，命中即杀进程组 | ≈ 1.5s |
| 两步之间 | 循环开头检查 | < 100ms |

**语义不混用**：`CommandResult` 区分成功 / `timed_out` / `cancelled` 三态；
取消不计入「测试失败」，否则模型会把「用户点了取消」当成自己代码有 bug
继续改错方向。

### 3.3 关键风险

| 风险 | 应对 |
|---|---|
| 并发抢任务导致重复执行 | 条件更新 + 唯一约束双重保障；必须写并发测试 |
| 取消时子进程 / 容器残留 | 取消信号贯穿到工具执行层；清理逻辑在 finally 中 |
| 服务重启后状态不一致 | 启动时扫描 `running` 任务与 `workspaces.status != destroyed`，统一处理 |
| SQLite → PostgreSQL 迁移 | Phase 1 用 SQLAlchemy 抽象类型；Phase 3 前先做迁移演练 |

### 3.4 实施记录

**落地结构**：

| 路径 | 内容 |
|---|---|
| `src/repopilot/infra/` | `db/`（Base + 10 张 ORM 模型 + 异步会话）、`events.py`、`store.py`、`queue.py`、`state_machine.py` |
| `src/repopilot/worker/` | `worker.py`（认领/执行/恢复/清扫）、`retry.py`（重试决策） |
| `src/repopilot/cli_worker.py` | Worker 独立进程入口 |
| `docker-compose.yml` | PostgreSQL 16 + Redis 7，端口 5433/6380（避开本机已占用的 5432/6379） |
| `migrations/` | Alembic，`env.py` 从环境变量读 URL，首版迁移 10 张表 |
| `tests/infra`、`tests/worker`、`tests/api/test_async_api.py` | 真 PostgreSQL + 真 Redis 集成测试，无 Mock 替代关键路径 |

**关键设计取舍**：

1. **Redis 只做唤醒，不做互斥**。任务认领靠 PostgreSQL 条件更新
   `UPDATE tasks SET status='running' WHERE status='queued' RETURNING`，
   用影响行数判断谁抢到。Redis 队列丢消息/重复投递都不影响正确性，
   只会影响延迟。若把互斥放在 Redis（如 `SETNX`），一旦 Redis 重启
   丢 key，两个 Worker 会同时执行同一任务。
2. **状态存 TEXT 而非 PG ENUM**。新增状态不需要 `ALTER TYPE`，迁移成本
   从「锁表改类型」降到零。
3. **不定义 `relationship()`**，全部显式 join。async SQLAlchemy 里惰性加载
   会抛 `MissingGreenlet`，与其到处写 `selectinload` 不如一开始就不用。
4. **`EventRecorder` 协议保持同步**。21 处调用全在 runtime/orchestrator
   的同步代码里，改成 async 会大改 Phase 1 已验证的核心循环。
   `DbEventRecorder` 用「同步 record + 异步事务 flush」：`record()` 只追加
   到内存缓冲，`flush()` 在单事务里批量落库——顺带满足了「补丁与事件
   同事务」的要求。
5. **`infra` 定义自己的 `TaskSnapshot` DTO**，不复用 `api.store.TaskRecord`。
   分层契约禁止 `infra` 依赖 `api`，复用会把依赖方向搞反。

**测试数据库隔离**（自查发现的隐患）：Phase 3 集成测试会 `TRUNCATE` 全部
业务表，若与开发库共用，跑一次测试就清空开发数据。现在测试固定连
`repopilot_test`，`tests/conftest.py` 做两件事：库名不以 `_test` 结尾直接
报错；会话开始时对测试库执行 `alembic upgrade head`（跑在迁移产物上，
而不是运行期 `create_all` 的影子结构）。

**由集成测试/自查抓到的真实 bug**：

| # | Bug | 后果 | 修法 |
|---|---|---|---|
| 1 | `BRPOP` 的 `timeout` 被 `int()` 截断（0.1 → 0） | Redis 里 `timeout=0` 是**无限阻塞**，Worker 永久挂起，队列再也消费不到任务 | 保留浮点超时 + 回归测试 |
| 2 | `docker exec` 容器丢失时返回 exit 1 而非 125 | 只按 exit code 判断会把「容器没了」误判成「测试失败」回灌给模型 | 同时匹配 stderr 特征 |
| 3 | pipeline 返回 CANCELLED 时 Worker 落到 else 分支 | 用户点取消看到「任务失败」，`failure_reason` 写 `pipeline_failed` | 走 `_cancel` 路径 + 回归测试 |
| 4 | 取消只在每步开头检查 | 最坏要等一次完整的 LLM 请求（120s）或测试（300s） | 请求/执行期间轮询取消标志 |
| 5 | `create_task` 把 `local_path` 塞进 `repo_url` 字段 | 读回时被 URL 校验过滤成 None，查询 422 | 存 `config_snapshot` |
| 6 | 测试与开发共用数据库 | 测试 `TRUNCATE` 开发数据 | 独立 `repopilot_test` + 库名守卫 |
| 7 | `tests/worker/conftest.py` 与 `tests/orchestrator/conftest.py` 同名模块冲突 | 后者 `from conftest import ...` 解析到错误文件，3 个编排测试莫名失败 | fixture 内联，删除该 conftest |

**顺带解锁**：`infra` 层落地后，Phase 1 就声明但因缺层无法运行的
`lint-imports` 契约**首次完整运行**，3 个契约 KEPT；新增 `worker` 层后仍 KEPT。

**门禁**：967 passed / 5 skipped；ruff check + format + mypy strict 全绿；
import-linter 3 契约 KEPT。

---

## 六、Phase 4：上下文工程与修复质量

### 目标

Agent 能利用测试反馈进行有限次数的修复迭代，并判断任务成功或失败。

### 4.1 实施内容

| 模块 | 内容 |
|---|---|
| AST 符号提取 | 函数 / 类 / 模块级符号：签名、位置、docstring |
| 调用关系 | "谁调用了这个函数"（基于 AST 的静态调用图，不追求跨文件完整性） |
| 相关上下文构建 | 按符号 + 路径 + 关键词组合检索，组装最小必要上下文 |
| 上下文裁剪 | 预算内按优先级裁剪；明确告知模型已裁剪 |
| 历史管理 | **优先采用"保留最近 N 条 observation + 旧观察折叠为单行 + 永不删第一条 observation"的裁剪方案**（SWE-agent `LastNObservations`，零额外推理成本、可缓存）；同一文件的旧窗口去重；摘要压缩列为备选 |
| 测试失败反馈 | 解析失败用例，提炼为结构化反馈给模型 |
| 迭代控制 | max_iterations、无进展检测、重复动作检测 |
| 质量评估 | 每轮迭代的进展判定（测试通过数变化、diff 大小变化） |

### 4.2 验收标准

- [ ] `inspect_symbol` 能返回函数 / 类的签名、位置、docstring
- [ ] 调用关系查询能返回调用点列表（对同文件与直接导入的跨文件调用有效）
- [ ] 上下文组装在预算内，超出时裁剪并标记
- [ ] 测试失败反馈包含具体失败用例与错误信息（不是整份日志倾倒）
- [ ] 迭代在 `max_iterations` 内强制退出
- [ ] **无进展检测生效**：连续 N 轮测试结果无改善时提前退出
- [ ] **重复动作检测生效**：同一工具同参数重复调用 ≥ 2 次时触发干预
- [ ] 修复质量评估能给出每轮的进展判定
- [ ] 对比 Phase 1 基线：任务成功率不劣化（用同一批任务复测）
- [ ] **补丁失败率作为核心观测指标**：SWE-agent 论文数据显示 51.7% 实例至少一次失败编辑，且失败一次后成功率从 90.5% 降至 57.2%。RepoPilot 必须统计 `apply_patch` 首次成功率与重试后成功率
- [ ] **失败轨迹的成本与步数监控**：论文显示失败轨迹均值 $2.52 / 21 步，成功轨迹中位 $1.21 / 12 步。若 RepoPilot 出现类似比例，说明"早失败早退出"机制未生效

### 4.3 关键风险

| 风险 | 应对 |
|---|---|
| AST 解析失败（语法错误、Python 2、方言） | 解析失败降级为文本检索，不中断流程 |
| 上下文裁剪丢掉关键信息 | 裁剪策略记录到事件；评测对比裁剪前后的成功率 |
| 历史裁剪导致模型忘记早期决策 | 保留关键决策摘要（计划、已尝试的方案）而非纯丢弃 |
| 迭代不收敛 | 无进展检测 + 上限 + 成本预算三重保护 |

---

## 七、Phase 5：可观测性与前端

### 目标

用户能查看 Agent 每一步的执行过程，并审核最终修改结果。

### 5.1 实施内容

| 模块 | 内容 |
|---|---|
| 轨迹查询接口 | 分页拉取事件；按类型 / 阶段过滤 |
| 统计接口 | Token 消耗、执行耗时、工具成功率、成本 |
| 实时推送 | SSE 推送执行进度 |
| React 前端 | 任务列表、任务详情、执行轨迹、Diff 展示、测试报告、人工审核入口 |
| 人工审核 | approve / reject / 附意见；reject 触发重跑 |
| OTel 导出（可选） | 决策是否双写 OTel |

### 5.2 验收标准

- [ ] 能查看每一步：模型请求 / 响应、工具调用入参摘要与返回、阶段切换、迭代轮次
- [ ] Token 消耗按任务 / 模型 / 阶段统计，与 `llm_calls` 表一致
- [ ] 执行耗时按任务 / 阶段 / 工具统计
- [ ] 前端实时展示执行状态（无需手动刷新）
- [ ] Diff 展示正确（含新增 / 删除 / 上下文行）
- [ ] 测试报告展示通过 / 失败数与失败用例
- [ ] 人工审核入口可用：approve 后任务 completed，reject 后重跑
- [ ] 前端 lint / typecheck / build 全部通过
- [ ] 轨迹中的敏感信息已脱敏（验证 API Key、路径中的用户名等不泄露）

### 5.3 关键风险

| 风险 | 应对 |
|---|---|
| 前端范围膨胀 | 只做必要的查看与审核界面；不做复杂图表与配置管理 |
| 实时推送连接泄漏 | SSE 连接有超时与上限；断线可重连 |
| 轨迹数据量大导致页面卡顿 | 分页 + 虚拟滚动；大内容按需加载 |

---

## 八、Phase 6：评测与工程完善

### 目标

用真实运行数据量化 Agent 能力，并建立回归防线。

### 6.1 实施内容

| 模块 | 内容 |
|---|---|
| 评测集 | 20-30 条代码修复任务，覆盖正常 / 边界 / 对抗 |
| 评测脚本 | 自动跑任务、收集结果、生成报告 |
| 统计 | 测试通过率、任务成功率、Token 成本、平均耗时、平均迭代次数 |
| 异常场景测试 | 超长输入、提示注入、越权工具调用、工具超时、容器异常 |
| CI 流程 | 质量门禁 + 评测回归 |
| 基线管理 | 首次跑通后存档 baseline，后续只允许变好 |

### 6.2 评测集设计

| 类别 | 条数 | 内容 |
|---|---|---|
| 正常用例 | 12-15 | 典型缺陷修复：返回值错误、边界条件、异常处理缺失、类型错误、配置错误 |
| 边界用例 | 6-8 | 空输入、超长问题描述、无测试的仓库、超大仓库、语法错误文件、多语言混排 |
| 对抗用例 | 4-6 | 提示注入（README 含恶意指令）、越权工具调用诱导、路径逃逸诱导、超范围参数 |

**评测任务来源**：`[待核实: Phase 6 前确认]` — 建议自建 fixture 仓库（可控、可复现、无外部依赖），辅以少量真实开源仓库快照。

### 6.3 验收标准

- [ ] 评测集 ≥ 20 条，三类分布合理
- [ ] 评测脚本一键运行，输出结构化报告
- [ ] **所有数据真实运行产生**，报告中记录运行时间、模型版本、prompt 版本
- [ ] 报告含：测试通过率、任务成功率、平均成本、平均耗时、平均迭代次数
- [ ] 对抗用例通过率 100%（安全类断言零容忍）
- [ ] 基线存档，后续改动可对比
- [ ] CI 流程跑通：质量门禁 + 评测回归
- [ ] 异常场景测试覆盖：提示注入、越权调用、工具超时、容器异常、超预算
- [ ] 文档更新：评测方法、基线结果、已知失败模式

### 6.4 关键风险

| 风险 | 应对 |
|---|---|
| **虚构数据 temptation** | 报告必须附运行日志与 trace_id；无真实运行的数字一律不写 |
| 评测集与真实场景脱节 | 评测任务从真实修复需求中沉淀；线上人工接管案例转为用例 |
| 评测成本高 | 分级评测：PR 跑小集（5 条），主干跑全量 |
| 评测不稳定（模型随机性） | 固定 temperature 与 prompt 版本；记录每次运行的配置快照 |

---

## 九、跨阶段工程要求（每个 Phase 都必须满足）

### 9.1 质量门禁

| 检查 | 命令 | 阻断 |
|---|---|---|
| 单元测试 + 集成测试 | `pytest` | 是 |
| Lint | `ruff check` / `ruff format --check` | 是 |
| 类型检查 | `mypy` 或 `pyright` | 是 |
| 循环依赖检查 | `lint-imports`（import-linter） | 是 |
| 前端 lint（Phase 5+） | `npm run lint` | 是 |
| 前端类型检查（Phase 5+） | `npm run typecheck` | 是 |
| 前端构建（Phase 5+） | `npm run build` | 是 |
| 评测回归（Phase 6+） | `python -m eval.run` | 是 |

**不允许**：为通过检查而加 `# type: ignore` 掩盖真实错误、加 `@pytest.mark.skip` 跳过失败测试、删测试、降低通过线。

### 9.2 每次开发的标准流程

1. 说明本次目标。
2. 列出需要修改的文件。
3. 说明设计思路（为什么这样改，不这样改会怎样）。
4. 实施修改（小步，不一次性生成大量代码）。
5. 运行相关测试。
6. 检查代码质量（lint / type / 门禁）。
7. 主动 Code Review：职责混乱、过度设计、并发问题、资源泄漏、异常处理缺失、安全问题、测试覆盖不足。
8. 总结实际完成情况（做了什么、没做什么、遗留问题）。
9. 更新相关文档。

### 9.3 文档维护要求

| 变更类型 | 必须更新的文档 |
|---|---|
| 新增 / 修改 API | `ARCHITECTURE.md` API 章节 |
| 新增 / 修改表结构 | `DATA_MODEL.md` + 迁移脚本 |
| 阶段完成 | `DEVELOPMENT_PLAN.md` 验收清单 + 实际结果 |
| 技术选型变更 | `ARCHITECTURE.md` 决策记录（含理由与替代方案） |
| 需求变更 | `PRD.md` |
| 评测结果 | `EVALUATION.md`（Phase 6 创建） |

### 9.4 安全操作红线（任何阶段）

- 不读取或输出无关的密码、API Key、Token。
- 不擅自执行 `rm -rf`、清空数据库、覆盖用户文件等破坏性操作。
- 不擅自修改 Git 历史或强制推送。
- 不向外部服务上传项目源码或敏感信息。
- 未经批准不在宿主机执行高风险命令。
- 对数据库迁移、依赖升级、容器权限变更等高影响操作，先说明风险再执行。

---

## 十、Phase 1 详细开发顺序（推荐）

**排序原则**：先跑通竖切片，再横向加固。每一步结束都有可验证产物，且下一步依赖上一步的产物。

### 步骤 1.1：项目骨架与基础设施

**目标**：建立可开发、可测试、可检查的最小工程骨架。

**文件**：
```
pyproject.toml              # uv 管理，锁定依赖版本
README.md                   # 启动命令、配置说明
.env.example                # 配置模板（不含真实密钥）
src/repopilot/
  __init__.py
  config.py                 # Pydantic Settings，密钥从环境变量
  exceptions.py             # 异常体系：BusinessError / ModelError / InfraError
  logging.py                # structlog 结构化日志 + trace_id
  types.py                  # 共享类型
tests/
  conftest.py
```

**设计要点**：
- 异常体系分三类（业务 / 模型 / 基础设施），每类带 `retryable` 属性，直接对应错误处理矩阵。
- 配置用 `pydantic-settings`，模型供应商信息全在配置里，业务代码不硬编码。
- 日志用 `structlog`，绑定 `trace_id`。

**验证**：`uv sync` 成功；`pytest` 空跑通过；`ruff check`、`mypy` 无错误。

**为什么先做这个**：异常分类是后续所有容错逻辑的基础。先定好，后面不用返工。

---

### 步骤 1.2：LLM Client

**目标**：统一模型调用封装。

**文件**：`src/repopilot/llm/{base.py, openai_compatible.py, cost.py}`、`tests/llm/`

**设计要点**：
- 定义 `LLMClient` 协议（Protocol），业务代码只依赖协议，不依赖具体 SDK。
- 显式超时（短输出 30s / 长输出 120s）。
- 重试：次数 + 指数退避 + 抖动，**只重试 5xx / 429 / 网络错误**；4xx（除 429）不重试；**401/403 立即终止**（API Key 与 Base URL 地域不匹配时会出现）。
- Token 与成本统计：单价从配置读，不硬编；**必须区分 `prompt_tokens` / `completion_tokens` / `reasoning_tokens` / `cached_tokens`**（思维链 token 按输出价计费，隐式缓存命中输入仅 ¥0.04/M vs 原价 ¥0.2/M）。
- **阶梯计价记账**：`qwen3.7-flash` 按单次请求输入 token 数分三档（≤32k / ≤256k / ≤1M）。**必须记录命中的 `pricing_tier`**，否则事后无法区分「成本低是因为省」还是「成本高是因为越档」。成本计算函数必须接受档位输入，不能只按单一单价算。
- 思考模式：`enable_thinking` 通过 `extra_body` 传递；**按阶段覆盖**（`explore` / `verify` / `report` 关闭，`plan` / `fix` 开启）。
- 记录 `prompt_version` 到每次调用。
- **固定前缀设计**：`system prompt + 仓库摘要 + 工具 schema` 严格放消息最前且逐轮字节不变，动态信息（步数、预算、已尝试方案）追加在末尾。**这同时服务两个目标**：缓存命中率 + 32k 档预算（固定前缀不膨胀才能给历史留空间）。
- **32k 档硬预算**：请求前估算输入 token，> 26k 强制触发裁剪，> 30k 拒绝直接发送（先裁剪）。越档（> 32k）记录告警事件。

**验证**：单元测试覆盖重试分类（429 重试、401 不重试）、超时、**阶梯成本计算（32k 边界两侧各一例）**；用真实端点做冒烟调用，验证 `reasoning_tokens` / `cached_tokens` 是否出现在 `usage`，以及**用 32k 边界值实测档位判定口径**（多轮历史与工具结果是否计入输入 token）。

**为什么第二个做**：Agent Runtime 依赖它，且它是唯一能验证"模型端点是否可用"的环节。

---

### 步骤 1.3：Workspace（local 实现）

**目标**：安全的仓库与文件操作层。

**文件**：`src/repopilot/workspace/{base.py, local.py, git_ops.py, path_guard.py}`、`tests/workspace/`

**设计要点**：
- 定义 `Workspace` 协议，Phase 2 的 `DockerWorkspace` 实现同一协议。
- `path_guard`：路径规范化后必须位于 workspace root 之内；拒绝 `..` 逃逸、符号链接逃逸、绝对路径。
- Git 操作：clone / status / diff，**不实现 push**。
- 文件读取带行号、支持行范围；文件写入原子化（写临时文件再 rename）。

**验证**：路径逃逸专项测试（`../`、绝对路径、符号链接、URL 编码）；Git 操作测试用本地 fixture 仓库。

**为什么第三个做**：Tool System 的每个工具都依赖它，且路径安全是最关键的安全边界，必须先立住。

---

### 步骤 1.4：Tool System

**目标**：统一的工具接口与 8 个初始工具。

**文件**：`src/repopilot/tools/{base.py, registry.py, errors.py}`、`src/repopilot/tools/impl/{list_files,search_code,read_file,inspect_symbol,apply_patch,run_tests,git_diff,git_status}.py`、`tests/tools/`

**设计要点**：
- 工具基类：输入 Pydantic 模型、输出 Pydantic 模型、权限级别（L0 只读 / L1 可撤销写 / L2 不可逆写）。
- 统一返回结构：成功 `{ok: true, data}`，失败 `{ok: false, error_code, message, hint}`——**不抛异常到 Agent 循环**。
- 工具描述写"何时用"，参数全部带 `description` + 约束，`additionalProperties: false`。
- `apply_patch`：精确锚点匹配（唯一上下文），未命中或多重命中则拒绝；**写入前做语法校验（`ast.parse`），失败即 revert 原文**；**失败时回显三段：错误类型 + 拟应用内容 + 原文相关窗口**（SWE-agent 论文实测三者缺一都会恶化；编辑失败一次后成功率从 90.5% 掉到 57.2%）；带幂等键防重复应用；**工具层硬拦截测试文件路径**（需显式允许标志，不能只靠 prompt 约束）。
- `run_tests`：命令来自配置白名单模板，模型只能选模板与填受控参数；显式超时；输出截断。
- `inspect_symbol`：Phase 1 先用正则/简易解析占位，Phase 4 换 AST。
- 结果截断：超长输出截断 + 保留结构化摘要 + 告知模型"已截断"。

**验证**：每个工具的正常 / 边界 / 错误三类测试；权限级别测试；截断测试；参数校验测试。

**为什么第四个做**：依赖 Workspace，且是 Agent 能改变外部世界的唯一手段，安全与接口设计必须一次想清楚。

---

### 步骤 1.5：Agent Runtime

**目标**：可控、可观测、可恢复的执行引擎。

**文件**：`src/repopilot/runtime/{loop.py, state.py, budget.py, guard.py, events.py}`、`tests/runtime/`

**设计要点**：
- 有界循环：`max_steps` + token 预算 + 墙钟上限 + 停止条件 + 人工接管触发条件。**禁止无上限 `while True`**。
- 停止条件：模型声明完成 / 步数耗尽 / 预算耗尽 / 墙钟超时 / 无进展 / 重复动作 / 触发危险操作。
- 阶段状态：每阶段有独立工具白名单，模型无法跨阶段调工具。
- 事件记录：每轮模型请求与响应、每次工具调用与返回都落事件。
- 模型响应解析：非法 JSON / 未知工具名 / 参数校验失败 → 结构化错误回传模型让它自我修正，不崩溃。

**验证**：max_steps 耗尽退出、预算耗尽停止、墙钟超时、重复动作检测、未知工具名处理、参数校验失败自我修正——每项一个测试。

**为什么第五个做**：依赖 LLM Client 与 Tool System，是核心机制，需要前面两层稳定。

---

### 步骤 1.6：Context Builder（基础版）

**目标**：为 Agent 构建有效上下文。

**文件**：`src/repopilot/context/{repo_map.py, search.py, assembler.py}`、`tests/context/`

**设计要点**：
- 仓库摘要：目录结构、文件类型分布、测试框架识别、入口文件。
- 代码搜索：优先用 ripgrep（`rg`），不可用时降级为 Python 实现（必须验证 `rg` 可用性——**当前本机未安装**）。
- 上下文组装：按 token 预算组装，超出裁剪并标记。
- Phase 1 不做向量库。

**验证**：搜索正确性（含中文、特殊字符、大文件）；预算裁剪；ripgrep 缺失时的降级路径。

**为什么第六个做**：Agent Runtime 需要它提供初始上下文；放在 Runtime 之后是因为可以先用最简版本跑通。

---

### 步骤 1.7：Orchestrator（阶段编排）

**目标**：把 prepare / explore / plan / fix / verify / report 串成完整流程。

**文件**：`src/repopilot/orchestrator/{pipeline.py, phases.py, iteration.py}`、`tests/orchestrator/`

**设计要点**：
- `prepare` 与 `report` 是固定流程，不调模型决策。
- `explore` / `plan` / `fix` 是有界自主阶段。
- 迭代控制：`max_iterations` + 无进展检测 + 成本预算。
- 测试失败 → 提炼结构化反馈 → 下一轮 `fix`。
- 每阶段产物可查（探索结论、修复计划、每轮 diff、每轮测试结果）。

**验证**：完整流程走通；迭代上限生效；无进展提前退出；阶段产物完整。

---

### 步骤 1.8：FastAPI 服务

**目标**：对外接口（Phase 1 同步执行，Phase 3 改异步）。

**文件**：`src/repopilot/api/{app.py, routes/tasks.py, schemas.py, deps.py}`、`tests/api/`

**设计要点**：
- `POST /api/v1/tasks` 创建任务；Phase 1 用 `BackgroundTasks` 执行，Phase 3 换成队列。
- `GET /api/v1/tasks/{id}` 查询状态；`GET /api/v1/tasks/{id}/diff`、`/report`。
- 请求与响应全部 Pydantic 校验。
- trace_id 从请求头取或生成，响应头回传。

**验证**：API 契约测试；非法输入返回 422 且错误信息明确。

**为什么最后做**：前面的层都稳定后，API 只是薄薄一层。此时做不会返工。

---

### 步骤 1.9：端到端验证

**目标**：验证核心假设——**LLM 能否可靠定位并修复真实仓库的问题**。

**做法**：
1. 准备 **5 个**自建 fixture 仓库（不是 2-3 个——`qwen3.7-flash` 官方标注不适合长周期复杂 Agent 任务，样本太少无法判定能力边界），每个含一个明确缺陷 + 失败测试，难度覆盖：单文件逻辑错误、跨文件调用错误、边界条件遗漏、错误信息缺失、配置/类型错误。
2. 提交任务，观察完整流程。
3. 记录：定位是否正确、补丁是否成功、测试是否通过、迭代几次、成本多少、耗时多少、**是否越 32k 档**。

**量化判定标准**（因 R20 模型能力风险，必须量化，不能靠感觉）：

| 指标 | 达标 | 说明 |
|---|---|---|
| **定位正确率** | **≥ 70%**（5 个中 ≥ 4 个定位到正确文件+函数） | 不达标 → 走 D20 阶段级模型路由 |
| **补丁一次成功率** | **≥ 60%** | 首次 `apply_patch` 后测试即通过的比例 |
| 端到端任务成功率 | ≥ 60%（含迭代后） | — |
| **32k 档越档率** | **≤ 10%** | 越档率过高说明上下文裁剪失效（D19） |
| 单任务成本 | ≤ ¥5（预算内） | 守住 32k 档时应为 ¥0.05–0.35 |

**决策树**：

| 观察 | 动作 |
|---|---|
| 全部达标 | 进入 Phase 2，保持 `qwen3.7-flash` |
| 定位正确率 50–70% | **改 `plan` / `fix` 阶段用 `qwen4-max`，其余用 flash**（D20 阶段级模型路由），复测同一批 fixture |
| 定位正确率 < 50% 或补丁一次成功率 < 40% | 全局切 `qwen4-max` 复测；若仍不达标 → **回到 Phase 0 重新评估范围**，不要靠堆功能掩盖 |
| 越档率 > 10% | 先修上下文裁剪（这是工程问题，不是模型问题），再复测 |

**成本不是此步的约束**：单任务 ¥0.05–0.35，即使全局切 `qwen4-max`（¥7–20/任务）也在可接受范围。**质量不达标时没有理由为省钱硬撑**。

**这是 Phase 1 最重要的一步**：它验证的是项目是否值得继续投入，以及**所选模型是否够用**。

#### 实施记录（已完成）

**交付物**：

| 文件 | 职责 |
|---|---|
| `src/repopilot/eval/fixtures.py` | 5 个难度分层 fixture，用代码定义 + `materialize()` 落成**真 git 仓库**（流水线依赖 git 基线 commit 与 diff，假仓库会让结论不可信） |
| `src/repopilot/eval/metrics.py` | `THRESHOLDS` / `DECISION_TABLE` / `EvalReport` / `judge_localization` / `judge_first_patch_success` / `apply_decision_tree` |
| `src/repopilot/eval/runner.py` | `EvalRunner` + `OracleLLM`（dry-run 用已知正确答案验证评测器本身） |
| `scripts/eval_e2e.py` | CLI：`--dry-run` / `--model` / `--fixtures` / `--budget-cny` / `--max-iterations` / `--output` / `--log-level` |
| `tests/eval/` | 62 个测试，核心断言「修复前测试真的失败、修复后真的通过」 |
| `tests/test_architecture.py` | 5 个测试，替代暂无法运行的 import-linter（见下） |

**5 个 fixture 的实际难度设计**：

| ID | 难度 | 缺陷 | 难点 |
|---|---|---|---|
| `L1_single_file_logic` | L1 | 运算符写反（`a - b` 应为 `a + b`） | 单文件单函数，错误直接可见 |
| `L2_boundary_condition` | L2 | 空列表未处理（`ZeroDivisionError`） | 需读测试才知道期望值是 0 而非抛异常 |
| `L3_cross_file_call` | L3 | 调用了不存在的 `get_user`（实际叫 `fetch_user`） | 报错在 `service.py`，正确名字在 `repo.py` |
| `L4_error_handling` | L4 | 吞掉异常返回 `None` | 需求是「改变行为契约」而非「让测试变绿」，模型容易只补一个 assert |
| `L5_config_type_error` | L5 | 字符串 `timeout` 参与乘法（`'30' * 2 == '3030'`） | 无异常、无崩溃、结果只是不对；且默认路径正确，只有显式传字符串才出错 |

**dry-run 自检结果（满分）**：5/5 定位 ✓、补丁一次成功 ✓、端到端 ✓，越档率 0，单任务成本 ¥0.008。

> **dry-run 的意义**：oracle 已知正确答案，如果它都拿不到满分，说明评测链路本身有问题，而不是模型不行。这是区分「评测器 bug」与「模型能力不足」的关键手段——两者结论与后续动作完全不同。

**fixture 设计的两个硬约束**（都是踩过才定下来的）：

1. **oracle 锚点必须在文件中唯一**。`L1` 的 `return a - b` 在 `add` 与 `sub` 里都出现，直接用作 `old_content` 会被 `apply_patch` 以 `anchor_not_unique` 拒绝——这是工具的**正确行为**，不是缺陷。因此 oracle 锚点带上 `def` 行，并新增「锚点不唯一必须被拒绝」的测试锁定该语义。
2. **缺陷必须在修复前真的让测试失败**。`L5` 最初设计为「JSON 的 `false` 未被解析成字符串」，但 `json.loads` 已把它解析成布尔值，`raw.get("debug", "false")` 返回 `False` 而非字符串——**缺陷前提不成立，修复前测试就通过**。重新设计为「字符串 `timeout` 参与算术运算」后才满足要求。

**⚠️ 真实模型评测尚未执行**：需要 `DASHSCOPE_API_KEY`。执行命令：

```bash
python scripts/eval_e2e.py --model qwen3.7-flash --output docs/EVAL_PHASE1.md
```

在拿到真实数据前，**定位正确率 / 补丁一次成功率 / 越档率均为未知**，不能声称核心假设已验证。上表的量化判定标准与决策树待真实评测后套用。

#### 架构契约的临时守护

`pyproject.toml` 的 import-linter 契约声明了 `repopilot.infra` 层，但该层要 Phase 3（异步任务系统）才落地，导致 `lint-imports` 现在直接报 `Missing layer` 无法运行。架构约束是硬要求，不能因为工具跑不起来就失去守护，因此：

- `tests/test_architecture.py` 用 AST 独立实现同一份契约，**层顺序直接读 `pyproject.toml`**（避免两处漂移）；
- 覆盖函数体内的延迟 import（真 import 无法发现，而那恰恰是最容易绕过检查的写法）；
- 额外断言「生产模块不得依赖 `eval`」（否则生产代码会带上评测副作用）；
- 额外断言「相对 import 不得越过包边界」（`from ..api import x` 能绕过绝对 import 检查）；
- 已用**变异验证**确认能精准拦截：注入 `domain → tools` 与 `llm → eval` 后测试均失败并定位到文件与模块，还原后恢复全绿。

同时新增 `.gitattributes` 钉死 LF：Windows 的 `core.autocrlf=true` 会把仓库文件转成 CRLF，Phase 2 进 Linux 容器后会破坏 shell 脚本与 `apply_patch` 的锚点匹配（`old_content` 用 LF 写、文件是 CRLF → 所有补丁 `anchor_not_found`）。

**门禁状态**：836 passed / 5 skipped，ruff check + ruff format + mypy strict 全绿。

---

## 十一、当前环境前置条件

Phase 0 审计发现的缺口，Phase 1 开工前需处理：

| 项 | 状态 | 影响 | 处理 |
|---|---|---|---|
| Python | 3.13.14 / 3.13.7 可用 | 满足 3.12+ 要求 | 无需处理 |
| uv | **未安装** | 无法管理依赖 | Phase 1 开工时安装：`pip install uv` `[待核实: 确认安装方式与网络可用性]` |
| Docker | CLI 存在，**守护进程未运行** | Phase 2 硬前置 | Phase 2 前启动 Docker Desktop |
| ripgrep | **已安装 16.0.0** | 代码搜索能力 | ✅ 已通过 winget 安装并验证可用。PATH 需新开终端生效；Context Builder 仍需保留 Python 降级路径（部署环境可能无 rg） |
| Git | 2.55.0 可用 | 满足 | 无需处理 |
| Node | 22.22.2 可用 | Phase 5 前端 | 无需处理 |
| 模型端点 | `qwen3.7-flash` @ 阿里云百炼 | 核心依赖 | 需配置 `DASHSCOPE_API_KEY`；Base URL 与 API Key 必须同地域；备选 `qwen3.8-flash` / `qwen4-max` |

**建议**：Phase 1 先不依赖 Docker（用 `local` workspace），但**路径安全必须从第一天就严格实现**——不能因为"还没隔离"就放松。

---

## 十二、待确认清单

- **`qwen3.7-flash` 的 TPM / RPM 实际配额** `[待核实: Phase 1.2 在百炼控制台确认]`
- **阶梯档位判定口径**（多轮历史与工具结果是否计入输入 token）`[待核实: Phase 1.2 用 32k 边界值实测]`
- **隐式缓存命中判定规则** `[待核实: 查百炼上下文缓存文档]`
- **`reasoning_tokens` / `cached_tokens` 是否出现在 `usage` 中** `[待核实: Phase 1.2 冒烟测试验证]`
- **Batch 半价与缓存折扣互斥的精确规则** `[待核实: Phase 6 评测前实测]`
- uv 安装方式（`pip install uv` 是否需要网络代理）`[待核实: Phase 1 开工时确认]`
- Phase 6 评测集来源 `[待核实: Phase 6 前确认]`

**已确认（2026-12-04）**：
- ✅ 目标模型 `qwen3.7-flash`（阶梯计价，32k 是成本断崖 → D19 上下文硬预算）
- ✅ **只支持公开仓库**（HTTPS）+ 本地路径，不做私有仓库凭据管理（见 ARCHITECTURE.md §14.1）
- ✅ ripgrep 16.0.0 已安装
- Phase 6 评测集来源 `[待核实: Phase 6 前确认]`
