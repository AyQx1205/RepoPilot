# RepoPilot

仓库级代码理解、问题诊断与自动修复 Agent。

提交一个 Git 仓库地址和问题描述，RepoPilot 自主完成：定位问题 → 制定修复计划 → 修改代码 → 运行测试 → 生成修复报告，交由开发者审核。

> **状态**：Phase 1（最小可用 Agent）开发中。设计文档见 [`docs/`](docs/)。

---

## 快速开始

### 1. 环境要求

| 项 | 要求 |
|---|---|
| Python | 3.12+ |
| uv | 依赖管理 |
| Git | 2.x |
| ripgrep | 可选，缺失时自动降级为 Python 实现 |

### 2. 安装

```bash
uv sync --extra dev
```

### 3. 配置

```bash
cp .env.example .env
# 编辑 .env，填入 DASHSCOPE_API_KEY
```

**API Key 必须在阿里云百炼控制台创建，且与 Base URL 同地域**（默认华北2·北京）。地域不匹配会直接 401。

### 4. 运行

```bash
# 启动 API 服务
uv run uvicorn repopilot.api.app:app --reload

# 或使用 CLI
uv run repopilot --help
```

---

## 模型配置

模型信息全部在 [`config/models.yaml`](config/models.yaml)，**业务代码不含任何模型名字面量**。切换模型只改配置：

```yaml
default_model: qwen3.7-flash   # 可选 qwen3.8-flash / qwen4-max
```

### ⚠️ 阶梯计价：32k 是成本断崖

`qwen3.7-flash` 按**单次请求的输入 token 数**分档计价：

| 档位 | 输入 | 输出 | 缓存命中 |
|---|---|---|---|
| ≤ 32k | ¥0.2/M | ¥0.8/M | ¥0.04/M |
| 32k–256k | ¥0.6/M | ¥2.4/M | ¥0.12/M |
| 256k–1M | ¥1.2/M | ¥4.8/M | ¥0.24/M |

**输入从 32,000 涨到 33,000（+3%），成本涨 3.1 倍，且输出同步涨 3 倍。**

因此上下文预算的目标不是「避免超 1M 窗口」，而是**死守 32k**（决策 D19）。详见 [`docs/ARCHITECTURE.md` §10.2](docs/ARCHITECTURE.md)。

---

## 质量门禁

```bash
uv run pytest                      # 单元 + 集成测试
uv run ruff check .                # Lint
uv run ruff format --check .       # 格式
uv run mypy src                    # 类型检查
uv run lint-imports                # 分层依赖方向（防循环依赖）
```

**不允许**为通过检查而加 `# type: ignore` 掩盖真实错误、跳过失败测试、删测试或降低通过线。

---

## 架构

```
api → orchestrator → runtime → tools → context → workspace → llm → infra → domain
```

依赖方向严格单向，由 `import-linter` 在 CI 强制。详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

**阶段即权限边界**：`explore` 阶段拿不到 `apply_patch` 工具——这是防止「没看清问题就动手」的结构性保障，不依赖 prompt 约束。

---

## 安全边界

| 约束 | 实现 |
|---|---|
| 只支持公开仓库 | `repo_url` 仅接受 `https://` 公开地址或本地路径；拒绝 `ssh://` / `git@` / `file://` |
| 不接受 Git 凭据 | API 不提供 token / ssh_key 字段，出现即 422 |
| 路径不可逃逸 | `PathGuard` 规范化后必须在 workspace root 之内 |
| 不执行任意 shell | 工具层无 bash 工具；`run_tests` 走命令白名单模板 |
| 测试文件写保护 | `apply_patch` 工具层硬拦截，不依赖 prompt |
| 密钥只从环境变量 | 配置文件只存变量名；日志层统一脱敏 |
| 不 push 到远端 | 不提供 push 工具 |

---

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/PRD.md`](docs/PRD.md) | 需求、范围边界、成功指标、非功能需求 |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 架构、模块职责、决策记录、开源调研、API |
| [`docs/DATA_MODEL.md`](docs/DATA_MODEL.md) | 数据库表、状态机、事务与并发 |
| [`docs/DEVELOPMENT_PLAN.md`](docs/DEVELOPMENT_PLAN.md) | 分阶段计划与验收标准 |

---

## 许可

MIT
