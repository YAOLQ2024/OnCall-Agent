# CloudOps Nexus · OnCall Agent

面向 SRE 值班的排障与知识问答工作台。Pi Agent Harness 接收来自网页、Alertmanager 和值班群的故障请求，按需读取排障 SOP，查询监控、日志和调用链，并提交带证据编号的诊断结论。网页实时显示取证过程，值班员可以在同一会话里追问或复查恢复状态。

## 界面预览

![Pi 排障工作台，展示取证回合和报告](docs/images/pi-diagnosis.png)

支付服务 HTTP 503 演示。截图来自当前分支的网页，使用本地模拟模型和监控数据。

<details>
<summary>查看登录页和 Webhook 告警记录</summary>

![Pi 分支登录页](docs/images/pi-login.png)

![Webhook 自动排障记录](docs/images/pi-webhook.png)

</details>

## 排障如何运行

```mermaid
flowchart LR
    Web[网页对话] --> Router[Supervisor 路由]
    Router -->|排障| SRE[FastAPI 排障服务]
    Router -->|知识问答| RAG[知识检索]
    Hooks[Alertmanager / 值班群] -->|Webhook| SRE
    SRE <-->|执行事件与结构化诊断| Pi[Pi Agent Harness]
    Pi --> Skills[排障 Skills]
    Pi <-->|证据| MCP[Monitor / CLS MCP]
    SRE --> Verify[证据校验与报告]
    Verify --> Result[网页 SSE / Webhook 记录与通知]
```

1. **识别任务。** FastAPI 接收网页对话，Supervisor 判断请求属于排障、知识问答还是闲聊。排障入口也可直接接收已验签的告警和群消息。
2. **启动 Pi 会话。** 后端统一提供 SRE 系统提示词，按用户和会话分配工作区。Pi 加载匹配的 Skill，通过共享 MCP 服务查询 Monitor 指标、CLS 日志与调用链。
3. **约束和记录取证。** Harness 扩展限制工具和访问路径，跟踪步数、Token、运行时间及重复调用。过长的工具输出落盘，模型收到摘要和可回查的路径。网页通过 SSE 显示执行回合和调用结果。
4. **核验诊断。** Pi 通过 `submit_diagnosis` 提交结构化结论。后端将引用与本轮证据、告警时间窗及服务对应关系逐项核对，给出 **已确认**、**疑似** 或 **证据不足**。恢复追问使用本轮最新数据，直接返回状态。
5. **保存结果。** 网页支持回看执行轨迹和继续会话。Webhook 会对重复事件去重，工作台显示处理状态。配置通知地址后，服务可回推排障结果。

| 模块 | 职责 |
| --- | --- |
| [FastAPI 网关](app/main.py) | 鉴权、网页与 API、共享 MCP 和服务生命周期 |
| [排障服务](app/services/aiops_service.py) | SRE 提示词、排障模式、SSE 事件和报告 |
| [Pi Harness](app/agent/pi_harness/) | RPC 与 Worker 调度、会话工作区、证据校验 |
| [Pi 项目配置](.pi/) | 排障 Skills、MCP 配置和 Harness 扩展 |
| [Node 运行时](pi_runtime/) | 使用 Pi SDK 启动常驻 Worker |
| [Webhook](app/api/webhooks.py) | 告警和 IM 回调验签、入队和事件查询 |
| [知识检索](app/services/knowledge_retrieval_service.py) | 父子文档检索、按配置启用查询改写和精排 |
| [长期记忆](docs/long-term-memory-architecture.md) | 个人运维画像、事故经验审核和带权限的召回 |

## 快速开始

需要 Python 3.11–3.13、Node.js 22.19+ 和 Milvus。下面以 Linux 或 WSL 为例。

```bash
git clone --branch feat/pi-agent-harness --single-branch https://github.com/YAOLQ2024/OnCall-Agent.git
cd OnCall-Agent

uv venv
source .venv/bin/activate
uv pip install -e '.[dev]'
npm ci --prefix pi_runtime
cp .env.example .env
```

在 `.env` 中填写模型供应商的配置。`QWEN_API_*` 用于千问对话和向量检索，默认 Pi provider `openai-compat` 则读取 `LLM_API_*` 与 `LLM_MODEL`。配置远程 Milvus 时填写 `MILVUS_HOST` 和 `MILVUS_PORT`。完整配置见 [`.env.example`](.env.example)。

```dotenv
QWEN_API_BASE=https://maas.qianwenaiapi.com/compatible-mode/v1
QWEN_API_KEY=<千问 API Key>
LLM_API_BASE=<OpenAI 兼容端点，包含 /v1>
LLM_API_KEY=<排障模型 API Key>
LLM_MODEL=<端点上的排障模型 ID>
```

```bash
docker compose -f vector-database.yml up -d
python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
```

打开 [工作台](http://localhost:9900) 或 [API 文档](http://localhost:9900/docs)。本地演示内置 `alice`、`bob`、`admin`，密码均为 `123456`。登录后可输入「排查 payment-core-service 发布后出现的 HTTP 503，生成故障报告」。Windows 安装 `pi_runtime` 依赖并配置 `.env` 后，可运行 [start-windows.bat](start-windows.bat) 启动服务。

内置 Monitor 和 CLS 默认以本机 Streamable HTTP 运行，端口分别为 `8004` 和 `8003`。演示报告会标注模拟数据。部署时可设置 `ONCALL_REQUIRE_LIVE_DATA=true` 拒绝使用模拟数据。生产隔离配置见 [部署说明](deploy/README.md)。

## Pi 运行模式

| `PI_EXECUTION_MODE` | 进程和并发配置 |
| --- | --- |
| `subprocess`（默认） | 每轮启动一个 Pi RPC 子进程，`PI_MAX_CONCURRENCY` 控制并行数 |
| `worker` | 启动时预热 `PI_WORKER_COUNT` 个常驻 Node 进程，每进程 `PI_WORKER_SLOTS` 个槽位 |
| `elastic` | 启动 `PI_WORKER_MIN_COUNT` 个 Worker，槽位不足时扩到 `PI_WORKER_COUNT`，额外实例空闲 `PI_WORKER_IDLE_SECONDS` 后回收 |

常驻模式通过 Pi SDK 为每轮建立独立的 AgentSession，使用同一套工作区与 JSONL 会话历史。三种模式下，同一个会话的请求串行执行。常驻模式要求 Monitor 和 CLS 使用 Streamable HTTP。

```dotenv
PI_EXECUTION_MODE=elastic
PI_WORKER_MIN_COUNT=1
PI_WORKER_COUNT=4
PI_WORKER_SLOTS=16
PI_WORKER_IDLE_SECONDS=300
```

## 主要 API

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/chat_stream` · `/api/chat` | 对话路由及流式或同步应答 |
| POST | `/api/aiops` | 直接发起 Pi 排障，通过 SSE 接收事件 |
| POST | `/api/webhooks/alert` · `/api/webhooks/im` | 接收 Alertmanager 或通用告警，以及规范化群消息 |
| GET | `/api/webhooks/events` | 查询自动排障事件和处理状态 |
| GET | `/api/sessions` · `/api/sessions/{session_id}` | 获取会话列表、消息和执行轨迹 |
| GET | `/api/tools/status` | 查询 MCP 运行状态 |

Webhook 使用 `WEBHOOK_SHARED_SECRET` 验证原始请求体的 HMAC-SHA256 签名。将签名以 `sha256=<hex>` 格式放入 `X-Webhook-Signature` 请求头。网关对重复告警去重，并忽略已恢复的告警。通知配置见 [`.env.example`](.env.example)。

## 测试与评测

```bash
python -m pytest
node --test tests/*.test.cjs tests/test_oncall_harness_extension.test.mjs
```

- [evals/](evals/) 包含黄金集、对抗回归集和评测入口。
- [Worker 压测脚本](scripts/benchmark_pi_workers.py) 使用本地模拟模型对比短命、固定池和弹性池模式，记录排队、首条证据延迟与进程资源。`--verify-shrink` 可验证额外 Worker 回收。
- [Pi Harness 设计记录](docs/pi-harness-design.md) 记录 RPC、会话上下文、证据校验和运行隔离的实现过程。
