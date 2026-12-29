# SWE-Compass

**面向代码修复的轻量级软件工程 Coding Agent。**

维护者：[cangnai](https://github.com/cangnai)。

SWE-Compass 从问题描述出发，在任务启动时自动构建仓库系统画像并部署代码检索工具，在受风控治理的沙箱循环中完成规划、定位、修改与测试修复，在提交前通过验证门禁校验 Patch 质量与安全风险，并记录全链路运行轨迹与验证证据。

Compass 意为「指南针」：用系统画像与代码检索确定位置，用任务规划与上下文记忆保持方向，用风控治理守住安全边界，用验证门禁与测试反馈校正每一次修复。

![SWE-Compass 整体架构与执行流程](docs/assets/swe-compass-pipeline.jpg)

## 核心能力

| 能力 | 解决的问题 | 实现方式 |
| --- | --- | --- |
| 仓库系统画像与代码定位 | 仅靠 Issue 描述难以快速把握项目依赖、服务拓扑与关键符号 | `RepoProfile` 启动扫描目录、依赖清单与 Compose 服务并写入静态前缀；`RepoSearch` 结合路径、关键词、Traceback 与 Python AST 返回带行号的代码片段 |
| 显式任务规划与 Cache 友好上下文 | 长任务容易跑偏，过早改写历史又会破坏 LLM API 前缀缓存 | `TaskState` 解析 `<plan>` / Checklist 并随执行自动推进阶段；`ContextManager` 支持 `preserve_prefix_cache` 模式，窗口宽裕时延迟历史清理，逼近阈值再按需压缩 |
| 反馈驱动自我修复 | 重复尝试同一失效方案，缺乏结构化失败归因 | `FeedbackManager` 解析测试输出、归一化错误指纹并追踪状态变化，在连续失败或回归时注入反思提示 |
| 命令权限与风控治理 | 自动执行 Bash 存在高危命令与越界操作风险 | `PolicyGuard` 将命令分为 `read / write / high_risk` 三级，支持 `audit / enforce / confirm` 模式拦截或人工审批，并记录全量审计日志 |
| 提交前验证门禁 | 提交内容可能出现非 unified diff 格式、语法错误或安全隐患 | `VerificationGate` 在提交前自动执行 Diff 格式校验、变更 Python 文件 AST 语法检查、新增代码安全扫描与可选 Lint，未通过则阻断并打回自修 |
| 全链路观测与基准评测 | 黑盒运行难以复盘耗时、费用、缓存命中与修复质量 | 通过包装器将 Span、Token、费用与审计事件写入 SQLite，提供 `mini-observe` 看板、失败诊断及 SWE-bench Docker 自动化评测支持 |

项目基于 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 构建，保留其清晰的 `Agent / Model / Environment` 轻量分层。所有增强模块均通过配置开关挂载至 `EnhancedAgent`，不侵入原版 `DefaultAgent` 与执行环境。

## 快速开始

需要 **Python 3.10+、Git** 和可用的模型接口。推荐在 Linux、macOS 或 Windows 的 WSL / Ubuntu 中运行；SWE-bench 批量评测还需要 Docker 环境。

### 安装

以下步骤从源码安装 `swe-compass` Python 包和观测面板所需的依赖。

```bash
git clone https://github.com/cangnai/swe-compass.git
cd swe-compass
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[observability]'
cp mini-api.example.yaml mini-api.yaml
export OPENAI_API_KEY='你的 API Key'
```

在本地 `mini-api.yaml` 中选择模型。示例默认使用 `openai/gpt-4o`；兼容 OpenAI 的服务可设置 `model.model_kwargs.api_base`，Responses API 可选择 `model_class: litellm_response`。API Key 通过环境变量或 `mini-extra config` 管理，本地配置不会提交到仓库。

### 运行修复任务

在安装目录执行下面的命令，将目标路径替换为需要处理的代码仓库：

```bash
swe-compass -c mini.yaml -c compass.yaml -c mini-api.yaml \
  -c environment.cwd=/absolute/path/to/target-repo \
  -t '请复现并修复这个项目的问题，运行相关测试，并说明修改内容和验证结果。' \
  -o runs/compass.traj.json
```

`compass.yaml` 默认启用 **系统画像、仓库检索、Cache 友好上下文、测试反馈、命令风控治理与提交前验证门禁**，默认最多调用模型 100 步、费用上限 3 美元。费用与步数在下一次请求前检查。

需要逐条确认命令时，使用交互模式：

```bash
swe-compass -c mini.yaml -c mini-api.yaml \
  -c environment.cwd=/absolute/path/to/target-repo \
  -t '请检查项目并修复问题。' \
  -o runs/interactive.traj.json --exit-immediately
```

交互模式使用 `InteractiveAgent`，支持 `human / confirm / yolo` 三种人机协作模式及运行中断介入。`swe-compass` 与兼容命令 `mini`、`mini-swe-agent` 使用同一个入口。辅助工具使用 `mini-extra` 和 `mini-observe`，Python 模块通过 `minisweagent` 导入。

## 模块设计

### 1. 系统画像与仓库级检索（`RepoProfile` & `RepoSearch`）

- **静态系统画像（`repo_profile.py`）**：任务启动时在执行环境内探测项目顶层目录、主要语言分布、依赖清单（`pyproject.toml` / `requirements.txt` / `package.json` / `go.mod` 等）、容器与数据库配置（`Dockerfile` / `docker-compose.yml` / `migrations` 等）及测试标记，生成紧凑的 `<repository_profile>` 注入首轮 System Prompt，保持前缀静态可缓存。
- **按需代码定位（`repo_search.py` / `repo_retriever.py`）**：部署纯标准库检索脚本，融合路径、模块名、关键词、测试引用与 Traceback 信号对候选文件排序，对 Python 文件使用 AST 定位类、函数与方法行号片段，非 Python 或语法异常时平滑回退文本检索。

[阅读仓库检索设计 →](docs/repository_retrieval.md)

### 2. 显式任务规划与 Cache 友好上下文（`TaskState` & `ContextManager`）

- **结构化任务规划（`task_state.py`）**：支持解析模型输出的 `<plan>` 与 Markdown Checklist，跟踪 `reproduce / localize / edit / verify` 等阶段步骤，并根据检索、修改与测试观测自动更新 `pending / in_progress / done / blocked` 状态。
- **前缀缓存保护（`context_manager.py`）**：原始完整轨迹与模型可见视图分离。开启 `preserve_prefix_cache: true` 后，当上下文仍处于预算安全区内时延迟就地清理旧工具输出，避免不必要地改写历史前缀导致大模型 API Prefix Cache 失效；仅当估算输入逼近窗口阈值时再触发重复结果清理与确定性检查点压缩。

[阅读上下文管理设计 →](docs/context_engineering.md)

### 3. 反馈驱动自修复（`FeedbackManager`）

`FeedbackManager` 在命令执行后解析真实输出，区分普通非零退出、测试失败、明确通过、不确定结果与执行器异常。失败记忆会归一化路径/行号/临时目录噪声并记录错误指纹，在连续同组失败、通过后回归或结论冲突时向下一轮注入结构化反思提示。

[阅读反馈驱动修复设计 →](docs/feedback_guided_repair.md)

### 4. 命令权限与风控治理（`PolicyGuard`）

`PolicyGuard` 挂载于 `EnhancedAgent.execute_actions()` 执行命令之前：

- **三级风险分类**：自动区分只读排查/测试（`read`）、工作区文件与 Git 变更（`write`）及高危操作（`high_risk`，覆盖破坏性递归删除、外网管道脚本执行、敏感凭据路径访问、强制 Git 覆盖与系统目录写入等）。
- **三种执行模式**：支持仅审计（`audit`）、强制拦截（`enforce`）与人工审批回调（`confirm`），并支持自定义 `allow_patterns` / `deny_patterns` 正则规则。
- **全量审计落盘**：每条命令的风险等级、命中规则与决策结果均写入 `policy_governance` 轨迹字段，与 `step_limit / cost_limit / wall_time_limit` 共同构成执行治理闭环。

### 5. 提交前验证门禁（`VerificationGate`）

`VerificationGate` 在 Agent 触发 `COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` 时自动介入：

- **Unified Diff 格式校验（可选 `require_valid_diff`）**：拦截非 diff 说明文本或空 Patch 提交，避免提交协议冲突。
- **Python AST 语法校验**：基于 `git diff --name-only` 检查所有变更 `.py` 文件，拦截语法错误。
- **新增代码轻量安全扫描**：针对 diff 新增行检查硬编码 API Key/私钥、`subprocess(..., shell=True)`、动态 `eval/exec` 与不安全 `yaml.load`（默认忽略测试文件以减少误报）。
- **可选静态 Lint 与有界阻断**：支持可选 `ruff` 检查；未通过时拦截提交并把结构化诊断回灌给模型自修，通过 `max_gate_blocks` 防止死循环。

### 6. 运行观测与评测（`Observability`）

观测层通过包装器采集真实模型与工具调用，使用 SQLite 保存任务、运行、Span、事件和评测记录。`mini-observe` 看板提供四个视角：

| 页面 | 查看内容 |
| --- | --- |
| 执行轨迹 | 每一步的模型决策、Action、Observation 与关联证据 |
| 运行监控 | 调用链、耗时、已记录 Token 与费用 |
| 失败分析 | 执行异常、人工干预与疑似无进展行为的规则诊断 |
| 任务与对比 | 任务运行、独立验证、配置差异与多次运行对比 |

[阅读观测与评测使用说明 →](docs/observability_usage.md)

## 查看一次运行

导入轨迹并启动观测看板：

```bash
mini-observe import runs/compass.traj.json --db .mini-observe/traces.db
mini-observe serve --db .mini-observe/traces.db
```

浏览器访问 <http://127.0.0.1:8501>。也可以运行无需 API Key 的离线演示：

```bash
python -m pip install pytest
mini-observe demo
mini-observe serve --db .mini-observe/demo/traces.db
```

## 核心配置项

`compass.yaml` 与 `enhanced.yaml` 均为叠加配置，需配合基础配置（如 `mini.yaml` / `swebench.yaml`）使用：

| 配置项 | 默认值（`compass.yaml`） | 用途 |
| --- | --- | --- |
| `agent.step_limit` | `100` | 模型调用步数上限 |
| `agent.cost_limit` | `3` | 费用上限（美元）；`0` 为不限制 |
| `agent.context.preserve_prefix_cache` | `true` | 窗口充足时延迟历史改写，保护前缀缓存命中率 |
| `agent.context.compaction_threshold` | `0.85` | 达到可用输入预算比例时触发清理与压缩 |
| `agent.profile.enabled` | `true` | 启动时自动收集仓库结构、依赖与服务画像 |
| `agent.retrieval.enabled` | `true` | 部署仓库级 AST 检索脚本 |
| `agent.feedback.enabled` | `true` | 分析测试反馈并维护失败记忆 |
| `agent.policy.enabled` / `mode` | `true` / `enforce` | 启用命令权限分级风控（支持 `audit / enforce / confirm`） |
| `agent.verification.enabled` | `true` | 启用提交前语法/安全/Diff 验证门禁 |
| `agent.verification.require_valid_diff` | `false` | 基准测试（如 SWE-bench）可设为 `true` 强制校验 unified diff |

例如，为较大的上下文窗口指定预算：

```bash
swe-compass -c mini.yaml -c compass.yaml -c mini-api.yaml \
  -c agent.context.context_window=128000 \
  -c environment.cwd=/absolute/path/to/target-repo \
  -t '请定位并修复问题。' -o runs/compass.traj.json
```

## SWE-bench 与基准实验

准备好 Docker 环境后，可直接通过 benchmark 入口运行并叠加验证门禁：

```bash
mini-extra swebench --subset verified --split test \
  -c swebench.yaml -c compass.yaml -c mini-api.yaml \
  -c agent.verification.require_valid_diff=true \
  -o runs/swebench-compass
```

仓库同时提供固定种子的分层抽样与嵌套扩样脚本（`scripts/sample_verified50.py`、`scripts/sample_verified100.py`），便于在固定任务集上做可复现的对照实验与单模块消融。

## 项目结构

```text
src/minisweagent/
├── agents/          # DefaultAgent、InteractiveAgent、EnhancedAgent 主循环
├── environments/    # Local、Docker、Singularity、Bubblewrap 等沙箱环境
├── models/          # 模型适配器、消息协议与动作解析
├── optimization/    # 上下文、任务规划、系统画像、AST 检索、测试反馈、风控治理与验证门禁
├── observability/   # Span 采集、SQLite 存储、失败诊断、独立评测与 Web 看板
├── config/          # 基础配置、compass.yaml 与 enhanced.yaml
└── run/             # CLI、SWE-bench 批量运行与观测入口
docs/                # 设计文档、使用说明与架构图（docs/assets/）
scripts/             # 分层抽样脚本与 Jinja 模板
tests/               # 核心流程、增强模块、风控门禁与可观测单元测试
```

## 开发与验证

```bash
python -m pip install -e '.[dev,observability]'
python -m pytest tests/agents tests/observability -q
python -m pytest tests/test_verified50_sampling.py tests/test_verified100_sampling.py -q
```

## 致谢与许可

SWE-Compass 基于 [SWE-agent/mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)，感谢原作者提供简洁、可扩展的执行框架。本仓库保留原作者信息与 [MIT 许可证](LICENSE.md)。

相关论文：[SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering](https://arxiv.org/abs/2405.15793)。
