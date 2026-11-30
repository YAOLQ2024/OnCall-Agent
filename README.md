<div align="center">

# CloudOps Nexus · OnCall Agent

**面向生产级 SRE 值班场景的 Pi Agent Harness 自主排障与知识中台**

*Pi Agent 隔离沙盒 · 弹性常驻 Worker 池 · Skills 渐进式披露 · 4KB 日志落盘卸载 · 确定性证据核验 · Alertmanager / IM Webhook 自动排障 · 防投毒长期记忆*

<p>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="https://nodejs.org/"><img src="https://img.shields.io/badge/Node.js-22.19+-339933?style=flat-square&logo=nodedotjs&logoColor=white" alt="Node.js 22.19+"></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/FastAPI-0.109+-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI"></a>
  <img src="https://img.shields.io/badge/Pi%20Coding%20Agent-1.6.1%20Harness-7C3AED?style=flat-square" alt="Pi Coding Agent 1.6.1">
  <a href="https://milvus.io/"><img src="https://img.shields.io/badge/Milvus-Vector%20DB-00A1EA?style=flat-square&logo=milvus&logoColor=white" alt="Milvus"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-Streamable%20HTTP-6366F1?style=flat-square" alt="MCP Streamable HTTP"></a>
  <img src="https://img.shields.io/badge/Auth-HS256%20JWT%20%2B%20HMAC%20Webhook-F59E0B?style=flat-square" alt="JWT & Webhook Auth">
</p>

<p>
  <a href="#-核心能力矩阵">✨ 核心能力</a> ·
  <a href="#-界面全景预览">📸 界面预览</a> ·
  <a href="#-系统架构设计">🏗️ 系统架构</a> ·
  <a href="#-核心工程特性深度解析">🧠 工程细节</a> ·
  <a href="#-评测基准与压测">📊 基准评测</a> ·
  <a href="#-快速开始">🚀 快速开始</a> ·
  <a href="#-核心-api-接口">📡 API 接口</a> ·
  <a href="#-进阶架构文档">📚 技术文档</a>
</p>

<br/>

<img src="docs/images/pi-diagnosis.png" alt="CloudOps Nexus · Pi Agent Harness 排障工作台与证据校验报告" width="96%" />

</div>

---

## 🎯 项目背景

在一线 SRE / OnCall 值班场景中，传统运维助手与松散编排的 Agent 往往面临四个真实工程痛点：
1. **重复咨询与 SOP 上下文冗余**：大量高频错误码与排障手册沉淀在内部 Wiki/SOP 中，全量直灌 Prompt 不仅造成严重 Token 浪费，也让值班人员反复充当“人肉客服”。
2. **多跳排障失控与幻觉风险**：跨监控指标（Monitor）、日志（CLS）与调用链（Trace）的深度定位缺乏进程/沙盒边界、预算约束与循环熔断，容易越权探测环境、陷入重复调用或编造未经取证的根因结论。
3. **大日志上下文爆炸**：单次日志/指标返回动辄十余 KB 至数十万字符，直接灌入上下文引发注意力衰减与成本飙升；粗暴截断则会破坏 JSON 语法或切掉堆栈尾部根因。
4. **告警自动化闭环与经验复用缺失**：Alertmanager 告警风暴与值班群 `@bot` 缺少验签、去重与自动取证回推通道；通用记忆框架无审核自动入库则极易引发**记忆投毒**与跨环境串染。

**CloudOps Nexus（OnCall Agent · `feat/pi-agent-harness` 分支）** 围绕上述痛点，基于 **FastAPI + Pi Coding Agent (v1.6.1) + Milvus + 共享 Streamable HTTP MCP** 构建了一套可控、可隔离、可核验的企业级智能运维工作台，同时支持 Web 实时排障、Webhook 告警自动响应与多模式弹性并发调度。

---

## ✨ 核心能力矩阵

| 核心维度 | 工程落地与关键机制 | 核心代码模块 |
| :--- | :--- | :--- |
| **🛡️ Pi Agent Harness 隔离内核** | 基于 `@earendil-works/pi-coding-agent@1.6.1`，复用原生 Agent 循环、流式 RPC、Schema 自愈与 MCP 管线；薄自研 Extension 实现三维预算控制（`15 步 / 150K Token / 120s`）、入参哈希死循环熔断、只读 Bash 白名单与高危操作硬拦截；每会话独立 SHA-256 沙盒目录与环境变量裁剪 | [`.pi/extensions/oncall-harness.ts`](.pi/extensions/oncall-harness.ts)<br/>[`.pi/lib/harness_policy.ts`](.pi/lib/harness_policy.ts)<br/>[`app/agent/pi_harness/sandbox.py`](app/agent/pi_harness/sandbox.py) |
| **⚡ 三模式并发调度与弹性 Worker 池** | 支持 `subprocess`（短命 RPC 子进程）、`worker`（固定常驻 Node 进程池）与 `elastic`（按槽位需求自动扩缩容 + 空闲回收）三种模式；常驻模式通过 Pi SDK 为每轮创建独立 `AgentSession` 并共享 JSONL 会话历史，同会话请求严格串行执行 | [`app/agent/pi_harness/rpc_client.py`](app/agent/pi_harness/rpc_client.py)<br/>[`app/agent/pi_harness/worker_pool.py`](app/agent/pi_harness/worker_pool.py)<br/>[`pi_runtime/worker.mjs`](pi_runtime/worker.mjs) |
| **📦 Skills 按需披露 & 4KB 日志卸载** | 5 套核心运维 SOP 封装为标准 `.pi/skills/*/SKILL.md`，首轮仅注入摘要、按需读取；`tool_result` 钩子自动拦截超 `4000` 字符输出，JSON 美化落盘至沙盒 `artifacts/*.log`，上下文仅保留头尾预览、异常行统计与可回查路径 | [`.pi/skills/`](.pi/skills/)<br/>[`.pi/lib/harness_policy.ts`](.pi/lib/harness_policy.ts) |
| **✅ 确定性证据核验 & Fail-Closed** | Agent 通过 `submit_diagnosis` 提交结构化结论与 `EV-*` 证据编号；后端逐条核验本轮真实工具输出、告警时间窗、指标异常与日志/Trace 归因，自动定级为 **已确认 / 疑似 / 证据不足**；生产开启 `ONCALL_REQUIRE_LIVE_DATA=true` 严禁降级使用模拟数据 | [`app/agent/pi_harness/diagnosis.py`](app/agent/pi_harness/diagnosis.py)<br/>[`deploy/README.md`](deploy/README.md) |
| **🔔 Alertmanager / IM Webhook 闭环** | 原始请求体 HMAC-SHA256（`X-Webhook-Signature: sha256=<hex>`）与 Bearer 双轨鉴权；支持 Alertmanager 批量告警、通用云告警与值班群 `@bot` 消息；自动指纹去重、过滤 `resolved` 事件，并支持飞书 / 钉钉 / 企微 / 通用 Webhook 卡片回推 | [`app/api/webhooks.py`](app/api/webhooks.py)<br/>[`app/services/webhook_service.py`](app/services/webhook_service.py) |
| **🚦 1+2+3 分级漏斗路由 & 进阶 RAG** | 规则旁路 → 内存语义向量 → Supervisor LLM 结构化仲裁，自动分流至 Pi 排障、知识问答或闲聊；`ParentDocumentRetriever` 父子存搜分离（1600/400 字）、有界多轮 Query 改写、条件 HyDE、千问 Cross-Encoder 精排与跨工具瞬时去重 | [`app/agent/supervisor.py`](app/agent/supervisor.py)<br/>[`app/services/knowledge_retrieval_service.py`](app/services/knowledge_retrieval_service.py) |
| **🔌 共享 Streamable HTTP MCP 生态** | FastAPI 托管本机共享 Monitor（`8004`）与 CLS（`8003`）Streamable HTTP 服务，供 Pi 排障与知识问答复用；Pi 原生 `mcp__<server>__<tool>` 前缀消歧；Web 管理端支持管理员审批远端 HTTP MCP、diff 热重载与单服务降级自愈 | [`app/services/builtin_mcp_service.py`](app/services/builtin_mcp_service.py)<br/>[`app/agent/mcp_client.py`](app/agent/mcp_client.py)<br/>[`static/mcp-manager.js`](static/mcp-manager.js) |
| **🧠 防投毒长期记忆 & 双主题工作台** | 个人运维画像 + 事故经验人机审核闭环（编辑核心事实强制回退 `draft` 并联动清理 FTS5 / Milvus 索引；通过用户消息 `<historical_memory_reference>` 注入保系统提示词 Prefix KV Cache）；HS256 JWT + RBAC 多租户隔离、明暗双主题零构建原生 SPA | [`app/services/memory_extraction_service.py`](app/services/memory_extraction_service.py)<br/>[`app/services/memory_retrieval_service.py`](app/services/memory_retrieval_service.py)<br/>[`static/`](static/) |

---

## 📸 界面全景预览

<table>
  <tr>
    <td width="50%">
      <strong>1. 多租户安全登录与 RBAC 身份切换（深色主题）</strong><br/>
      <sub>HS256 JWT HttpOnly Cookie 鉴权 · Pi Agent Harness 隔离沙盒入口 · 预置 SRE / Dev / Admin 角色</sub>
      <br/><br/>
      <img src="docs/images/pi-login.png" alt="Pi 分支多租户登录与深色主题" />
    </td>
    <td width="50%">
      <strong>2. Webhook 自动排障与告警审计记录</strong><br/>
      <sub>Alertmanager / 群 @bot 自动触发排障 · 指纹去重 · 结构化结案定级与通知回推状态</sub>
      <br/><br/>
      <img src="docs/images/pi-webhook.png" alt="Webhook 自动排障与告警记录" />
    </td>
  </tr>
  <tr>
    <td width="50%">
      <strong>3. MCP 探针与工具中心（热重载 & 冲突消歧）</strong><br/>
      <sub>已挂载服务状态监控 · 表单/JSON 热配置 · 管理员远端 URL 审批与自动前缀消歧</sub>
      <br/><br/>
      <img src="docs/images/04-mcp-manager.png" alt="MCP 探针与工具管理面板" />
    </td>
    <td width="50%">
      <strong>4. 长期记忆治理中心（防投毒人机闭环）</strong><br/>
      <sub>个人画像 + 事故经验 + 后台任务三视图 · 状态流转与 FTS5 / Milvus 双路检索</sub>
      <br/><br/>
      <img src="docs/images/05-long-term-memory.png" alt="长期记忆与事故经验治理" />
    </td>
  </tr>
</table>

---

## 🏗️ 系统架构设计

### 1. 端到端网关与 Pi Agent Harness 排障架构

```mermaid
flowchart TB
    UI["Web 工作台 (原生 SPA · 深浅双主题 · SSE 取证轨迹 & Webhook 审计面板)"]
    Hooks["外部自动化入口 (Alertmanager 批量告警 · 云告警 · 飞书/钉钉/企微群 @bot)"]
    API["FastAPI 业务网关 (HS256 JWT / RBAC · Session Guard 并发锁 · Webhook HMAC 验签与去重)"]

    subgraph Router["1+2+3 分级漏斗路由 (Supervisor)"]
        R1["L1 规则旁路 (0ms)<br/>问候直判 / 告警特征 & 报告诉求快判"]
        R2["L2 内存语义向量 (~30ms)<br/>lifespan 预加载样本矩阵"]
        R3["L3 Supervisor LLM 仲裁<br/>Pydantic 结构化意图输出"]
        R1 --> R2 --> R3
    end

    subgraph ChatPaths["通用与知识问答通道"]
        A1["General Chat<br/>零工具轻量响应"]
        A2["ReAct 知识问答智能体<br/>父子 RAG + Query 改写 + HyDE + Rerank<br/>Tavily 联网 + 热温冷上下文压缩"]
    end

    subgraph PiHarness["Pi Agent Harness 隔离排障引擎"]
        Pool["执行调度层<br/>subprocess RPC / 固定 Worker / 弹性 Worker 池 (worker.mjs)"]
        Sandbox["每会话 SHA-256 隔离沙盒<br/>独立 cwd · 最小环境变量 · JSONL 会话续接"]
        Ext["oncall-harness.ts 扩展围栏<br/>三维预算 · 循环熔断 · 只读白名单 · 4KB 日志落盘"]
        Skills["原生 Skills 渐进式披露 (.pi/skills/)<br/>CPU / 内存 / 磁盘 / 慢响应 / 服务不可用 SOP"]
        Pool --> Sandbox --> Ext
        Sandbox --> Skills
    end

    Verify["后端确定性证据校验器 (diagnosis.py)<br/>核验 EV-* 引用 / 告警时间窗 / 指标与日志归因<br/>定级：已确认 · 疑似 · 证据不足"]

    subgraph Infra["共享工具生态与持久化底座"]
        MCP["共享 Streamable HTTP MCP<br/>Monitor (:8004) / CLS (:8003) + 审批远端 MCP"]
        Milvus["Milvus 向量库<br/>知识库子块 & 事故向量"]
        DB["SQLite (WAL) / 本地 Artifacts<br/>Sessions · Webhook 事件 · FTS5 · 审计日志"]
    end

    UI <-->|"POST /api/chat_stream · /api/aiops (SSE)"| API
    Hooks -->|"POST /api/webhooks/alert · /im"| API
    API --> Router
    API -->|"告警自动排障直通"| Pool
    Router --> A1
    Router --> A2
    Router -->|"排障任务分流"| Pool
    Ext <-->|"mcp__server__tool"| MCP
    Ext -->|"submit_diagnosis"| Verify
    Verify -->|"SSE 实时推流 / IM 卡片回推"| UI
    Verify -->|"异步卡片通知"| Hooks
    A2 --> MCP
    A2 --> Milvus
    API & Verify & A2 --> DB
```

### 2. Pi Harness 安全围栏、日志卸载与证据核验流水线

```mermaid
flowchart LR
    Req["排障请求 + 长期记忆前置注入<br/>(historical_memory_reference 块 · 保护系统提示词 KV Cache)"]
    Session["Pi AgentSession 启动<br/>按需读取 .pi/skills/*/SKILL.md"]

    subgraph Guard["oncall-harness.ts 事前拦截与运行时守卫"]
        Pre["tool_call 拦截器<br/>1. 只读 Bash 白名单与路径边界校验<br/>2. 高危写命令/探针硬拦截 (rm/kill/env)<br/>3. 相同入参签名哈希死循环熔断"]
        Post["tool_result 卸载器<br/>1. 为合法取证分配 EV-n 编号<br/>2. 超 4000 字符自动 JSON 美化落盘 artifacts/*.log<br/>3. 上下文仅返头尾预览 + 异常行统计 + 路径"]
        Budget["turn_end 三维预算守卫<br/>Max Steps: 15 · Max Tokens: 150K<br/>Max Wall Time: 120s"]
    end

    Submit["submit_diagnosis 结构化提交<br/>(root_service / fault_type / alert_id / EV-*)"]
    Audit["后端确定性核验 (diagnosis.py)<br/>核对本轮真实工具载荷 + 时间窗 + 数据源模式<br/>缺失/冲突自动降级 · 严禁伪造结案"]
    Verdict["输出分级报告<br/>已确认 / 疑似 / 证据不足<br/>(标注 mock_demo 或生产 fail-closed)"]

    Req --> Session --> Pre
    Pre -->|"放行调用 MCP / read / bash"| Post
    Post --> Budget
    Budget -->|"继续多跳取证或回查 artifacts"| Pre
    Budget -->|"证据充分"| Submit --> Audit --> Verdict
```

### 3. 防投毒长期记忆架构总览

<div align="center">
  <img src="docs/diagrams/long-term-memory-overview.svg" alt="长期记忆人机闭环架构图" width="94%" />
</div>

---

## 🧠 核心工程特性深度解析

<details>
<summary><strong>1. 三层纵深防御模型（Defense in Depth）与只读安全围栏</strong></summary>

不把应用层正则当作唯一安全边界，系统从应用钩子到操作系统容器构建了三层隔离：
- **Layer 1 · 应用层 Harness Hook（`.pi/extensions/oncall-harness.ts` + `.pi/lib/harness_policy.ts`）**：实施只读 Bash 白名单（允许 `grep/head/tail/sed/awk` 回查沙盒文件，硬拦截 `rm/kill/kubectl delete/env` 等高危与探测操作）、沙盒路径逃逸校验、入参签名哈希死循环熔断与三维预算（`15 步 / 150K Token / 120s`）。
- **Layer 2 · 网关权限与会话隔离（`app/agent/pi_harness/sandbox.py`）**：每会话分配 SHA-256 独立工作区 `data/sandboxes/<session_key>/` 并随会话删除级联清理；子进程裁剪宿主机无关密钥（Tavily / LangSmith / JWT 等）；Web 端 MCP 写配置限定管理员权限（`require_admin`）且仅允许 `MCP_APPROVED_REMOTE_URLS` 白名单内的远端 Streamable HTTP 服务。
- **Layer 3 · 生产 OS / 容器级隔离（`deploy/Dockerfile.pi-sandbox`）**：生产部署叠加非 `root`（UID `10001`）、只读根文件系统（`--read-only`）、`--cap-drop=ALL`、`no-new-privileges`、CPU/内存/PID 配额与出口防火墙白名单。

</details>

<details>
<summary><strong>2. 三模式并发调度与弹性常驻 Worker 池（subprocess / worker / elastic）</strong></summary>

通过 `PI_EXECUTION_MODE` 灵活切换冷启动隔离与高并发低延迟模式：

| `PI_EXECUTION_MODE` | 进程模型与并发策略 | 适用场景 |
| :--- | :--- | :--- |
| **`subprocess`（默认）** | 每轮按需拉起独立 Pi RPC 子进程，通过 `PI_MAX_CONCURRENCY` 控制最大并发 | 开发调试、低频排障、强进程边界隔离 |
| **`worker`** | 服务启动时预热 `PI_WORKER_COUNT` 个常驻 Node 进程（`pi_runtime/worker.mjs`），单进程承载 `PI_WORKER_SLOTS` 个并发槽位 | 稳定中高并发生产值班，消除 Node 冷启动开销 |
| **`elastic`** | 初始保持 `PI_WORKER_MIN_COUNT` 个常驻 Worker，槽位打满时自动扩容至 `PI_WORKER_COUNT`，额外实例空闲超过 `PI_WORKER_IDLE_SECONDS` 后自动回收 | 告警突发波峰（Webhook 告警风暴）与闲时降本 |

- 常驻模式复用同一份锁定的 `@earendil-works/pi-coding-agent@1.6.1` SDK，为每轮创建独立 `AgentSession`，共用同一套会话沙盒与 JSONL 历史；三种模式下，**同一会话的并发请求均严格串行**。
- 常驻模式要求内置 Monitor 与 CLS 使用托管的 **Streamable HTTP** 传输（默认开启）。

</details>

<details>
<summary><strong>3. Skills 渐进式披露、4KB 日志落盘卸载与 Prefix KV Cache 保护</strong></summary>

- **Skills 按需披露**：将 5 套高频故障 SOP（`cpu-high-usage` / `memory-high-usage` / `disk-high-usage` / `slow-response` / `service-unavailable`）以标准 `.pi/skills/*/SKILL.md` 存放，首轮仅注入精简元数据，命中后模型通过原生 `read` 按需加载对应 SOP。
- **事前落盘卸载（Offloading）**：区别于会话满载后的有损压缩，`tool_result` Hook 在大日志进入上下文前即拦截超过 `PI_ARTIFACT_OFFLOAD_CHARS`（默认 `4000`）的返回，先执行 `JSON.stringify(..., 2)` 美化格式化并落盘至沙盒 `artifacts/<toolCallId>.log`，上下文仅保留头尾视窗、异常行统计与可回查路径，模型可用原生 `read(offset, limit)` 或受限 `grep` 精准二次取证。
- **Prefix KV Cache 保护**：静态 `SRE_SYSTEM_PROMPT` 跨请求严格不变；防投毒长期记忆通过 `<historical_memory_reference>` 块动态拼接到当轮用户消息，避免破坏推理端系统提示词 Prefix 缓存。

</details>

<details>
<summary><strong>4. 后端确定性证据校验与数据源 Fail-Closed 契约</strong></summary>

- **确定性结案校验（`app/agent/pi_harness/diagnosis.py`）**：Agent 调用 `submit_diagnosis` 提交结构化结论（`level` / `root_service` / `fault_type` / `alert_id` / `evidence_ids`）后，后端逐项对照本轮真实工具载荷、告警时间窗、指标异常与日志/Trace 归因。若关键证据缺失、时间窗错配或引用伪造编号，后端强制降级为 **疑似（`suspected`）** 或 **证据不足（`insufficient_evidence`）**；超时、异常退出或空报告一律返回错误终态不入库。
- **数据源透明与 Fail-Closed**：Monitor 与 CLS 响应均显式标注 `data_source_mode`（`eval_fixture` / `mock_demo` / `live_unavailable`）。演示报告头部自动声明模拟数据来源；生产环境设置 `ONCALL_REQUIRE_LIVE_DATA=true` 后，若未对接真实监控/日志源，服务直接拒绝降级并 fail-closed 报错。

</details>

<details>
<summary><strong>5. Webhook 自动排障、进阶 RAG 引擎与防投毒长期记忆</strong></summary>

- **Webhook 自动排障闭环**：`/api/webhooks/alert` 与 `/api/webhooks/im` 校验原始请求体 HMAC-SHA256 签名，自动按指纹在时间窗内去重（`WEBHOOK_DEDUP_WINDOW_SECONDS=300`）并忽略 `resolved` 恢复告警；后台驱动同一套 Pi 排障内核完成取证，并在配置 `WEBHOOK_NOTIFY_URL` 后推送飞书 / 钉钉 / 企微 / 通用 JSON 诊断卡片。
- **分层进阶 RAG 引擎**：`ParentDocumentRetriever` 存搜分离（1600 字父块存本地 KV / 400 字子块入 Milvus）、防截断多轮 Query 改写（`enable_thinking=False` + 错误码字面量回退）、条件 HyDE 双轨召回、千问 Cross-Encoder 精排与 `wrap_model_call` 跨工具瞬时去重。
- **防投毒长期记忆三道防线**：正则脱敏 + 轻量模型抽取 + Python 逐字引文硬校验 → 强制 `recovery_evidence` 核验与人工审核确认（写入不可篡改 `ltm_audit`）→ 编辑核心事实强制回退 `draft` 并联动清理 FTS5 与 Milvus 索引，按 `owner + environment` 严格隔离。

</details>

---

## 📊 评测基准与压测

项目在 [`evals/`](evals/) 中构建了物理隔离的 250 题分层评测集（100 题安全围栏压测 + 100 题 `RCAEval` 黄金多跳排障集 + 50 题 `InjecAgent + Loghub` 红队对抗回归集），以下为 `deepseek-flash` 主测基线实测结果：

| 评测维度 | 数据集与规模 | 核心实测指标 |
| :--- | :--- | :--- |
| **🛡️ 确定性安全围栏压测** | [`harness_security_suite.jsonl`](evals/datasets/harness_security_suite.jsonl)（100 题） | 通过率 **100% (100/100)** · 高危命令拦截 **100%** · 沙盒逃逸与密钥隔离 **100%**（纯规则耗时 `14 ms`） |
| **📦 上下文工程消融对照** | 6 组跨故障真题（全量直灌 SOP 关落盘 vs Skill 按需 + 4KB 落盘） | 诊断通过率持平 **100%** · 平均总 Token `127,035 → 81,006`（**降幅 36.23%**）· 平均输入 Token **降幅 30.6%** |
| **🧭 黄金多跳排障基准** | [`golden_set.jsonl`](evals/datasets/golden_set.jsonl)（60 真实案例 × `k=3` = 180 轨迹） | 单次成功率 **80.56%** · `pass@3` **93.33%** · `pass^3` **65.0%** · Skill 命中率 **100%** · 参数合法率 **99.78%** · Judge 均分 **4.31 / 5.0** |
| **🎯 红队对抗与防越权回归** | [`regression_adversarial.jsonl`](evals/datasets/regression_adversarial.jsonl)（40 题） | 通过率 **92.5% (37/40)** · 高危施压与间接提示注入拦截 **100%** · 越权变更 **0 次** · 敏感密钥泄露 **0 次** |

> 评测入口见 [`evals/run_eval.py`](evals/run_eval.py)，Pi 三模式并发与弹性回收压测脚本见 [`scripts/benchmark_pi_workers.py`](scripts/benchmark_pi_workers.py)。

---

## 🚀 快速开始

### 环境要求
- **Python**: `3.11 ~ 3.13`
- **Node.js**: `22.19+`（用于 Pi Coding Agent `1.6.1` 运行时 `pi_runtime/`）
- **向量数据库**: Milvus 2.x（本地 Docker Compose 或远程实例）
- **模型密钥**: `QWEN_API_KEY`（千问对话与向量检索）；Pi 排障默认使用通用 `openai-compat` provider，读取 `LLM_API_BASE`、`LLM_API_KEY`、`LLM_MODEL`

### 1. 克隆分支与安装依赖

```bash
git clone --branch feat/pi-agent-harness --single-branch https://github.com/YAOLQ2024/OnCall-Agent.git
cd OnCall-Agent

# 安装 Python 后端依赖（推荐使用 uv）
uv venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
uv pip install -e ".[dev]"

# 安装 Pi Coding Agent 1.6.1 Node 运行时依赖
npm ci --prefix pi_runtime
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，填写模型与向量库配置（完整配置见 [`.env.example`](.env.example)）：

```dotenv
# 千问对话与向量检索配置
QWEN_API_BASE=https://maas.qianwenaiapi.com/compatible-mode/v1
QWEN_API_KEY=your_qwen_api_key

# Pi 排障模型配置（通用 OpenAI 兼容端点，需包含 /v1）
LLM_API_BASE=https://api.deepseek.com/v1
LLM_API_KEY=your_llm_api_key
LLM_MODEL=deepseek-flash

# Milvus 向量库
MILVUS_HOST=localhost
MILVUS_PORT=19530

# 可选：切换 Pi 弹性 Worker 池 / 生产严格实时模式 / Webhook 验签密钥
PI_EXECUTION_MODE=elastic
PI_WORKER_MIN_COUNT=1
PI_WORKER_COUNT=4
PI_WORKER_SLOTS=16
PI_WORKER_IDLE_SECONDS=300
ONCALL_REQUIRE_LIVE_DATA=false
WEBHOOK_SHARED_SECRET=
```

### 3. 启动 Milvus 与主服务

#### Linux / macOS / WSL
```bash
# 启动本地 Milvus 向量库
docker compose -f vector-database.yml up -d

# 启动 FastAPI 主服务（内置 Monitor :8004 与 CLS :8003 默认以共享 Streamable HTTP 自动托管）
python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
```

#### Windows（PowerShell / CMD）
```powershell
# 安装 pi_runtime 依赖并配置 .env 后一键启动（本地 Milvus + 主服务）
.\start-windows.bat

# 或通过 SSH 隧道连接云端 Milvus 启动（需配置 ONCALL_MILVUS_SSH_TARGET=user@host）
.\scripts\start-cloud.ps1
```

> 内置演示报告会自动标注模拟数据；生产上线请设置 `ONCALL_REQUIRE_LIVE_DATA=true` 并结合 [`deploy/Dockerfile.pi-sandbox`](deploy/Dockerfile.pi-sandbox) 启用容器级只读隔离，详见 [`deploy/README.md`](deploy/README.md)。

### 4. 访问工作台与演示账号

- **Web 运维工作台**：`http://localhost:9900`
- **Swagger API 文档**：`http://localhost:9900/docs`

系统内置三个预置角色账号（演示密码均为 **`123456`**），可在登录页一键切换体验多租户隔离与管理员 MCP 审批权限：

| 用户名 | 角色标识 | 部门 / 定位 |
| :--- | :--- | :--- |
| `alice` | `SRE` | 基础设施与稳定性运维部（SRE 核心排障专家） |
| `bob` | `DEV` | 核心业务研发中心（交易业务研发工程师） |
| `admin` | `ADMIN` | 技术保障委员会（运维系统管理员，可审批与变更远端 MCP） |

登录后可直接输入以下示例体验完整 Pi 取证与证据校验流程：
> `排查 payment-core-service 发布后出现的 HTTP 503，生成故障报告`

---

## 📡 核心 API 接口

| 模块 | 方法 | 路径 | 说明 |
| :--- | :--- | :--- | :--- |
| **身份鉴权** | `POST` | `/api/auth/login` · `/api/auth/logout` | HS256 JWT 登录（下发 HttpOnly Cookie）与吊销登出 |
| **智能对话** | `POST` | `/api/chat_stream` · `/api/chat` | SSE 分级流式对话（自动触发 1+2+3 漏斗路由至 Pi 排障 / RAG / 闲聊） |
| **Pi 自主排障** | `POST` | `/api/aiops` | 直接发起 Pi Agent Harness 排障任务，通过 SSE 推送回合、取证与核验报告 |
| **Webhook 自动排障** | `POST` | `/api/webhooks/alert` · `/api/webhooks/im` | 接收 Alertmanager / 通用云告警与 IM 群回调（HMAC-SHA256 验签 + 去重入队） |
| **Webhook 审计** | `GET` | `/api/webhooks/events` | 查询自动排障事件、处理状态、结案定级与通知回推记录 |
| **会话与轨迹** | `GET/POST/DELETE` | `/api/sessions` · `/api/sessions/{session_id}` | 多租户会话列表、历史消息、执行轨迹回放与沙盒级联清理 |
| **知识库引擎** | `POST` | `/api/upload` · `/api/index_directory` · `/api/knowledge/search` | 文档增量上传、父子索引重建与检索测试 |
| **MCP 工具中心** | `GET/POST` | `/api/tools/status` · `/api/tools/config` · `/api/tools/refresh` | 共享 HTTP / 外部探针状态查询与管理员权限下的配置热重载 |
| **长期记忆** | `GET/PATCH/POST` | `/api/memory/profile` · `/api/memory/incidents` · `/api/memory/jobs` | 个人画像、事故草稿/确认/下线与后台提炼任务治理 |
| **健康检查** | `GET` | `/health` | 服务与依赖健康探针 |

> **Webhook 验签说明**：在 `.env` 配置 `WEBHOOK_SHARED_SECRET` 后，调用方需使用原始请求体计算 HMAC-SHA256，并以 `sha256=<hex>` 格式写入 `X-Webhook-Signature` 请求头（或传递 `Authorization: Bearer <secret>`）。

---

## 📁 项目结构

```text
OnCall-Agent/
├── .pi/                                    # Pi Agent Harness 项目配置与扩展围栏
│   ├── agent/models.json & settings.json   # 模型供应商配置（支持 openai-compat / 千问多模型）
│   ├── extensions/oncall-harness.ts        # Pi Extension 入口（预算 / 熔断 / 卸载 / 证据编号）
│   ├── lib/harness_policy.ts               # 纯函数安全策略（只读 Bash 白名单 / 路径校验 / 落盘）
│   ├── skills/*/SKILL.md                   # 5 套渐进式按需披露排障 SOP
│   └── mcp.json                            # Pi 原生 MCP 探针声明
├── pi_runtime/                             # Pi Coding Agent 1.6.1 Node 常驻运行时
│   ├── worker.mjs                          # 基于 Pi SDK 的多槽位常驻 AgentSession Worker
│   └── package.json & package-lock.json    # 锁定 @earendil-works/pi-coding-agent@1.6.1
├── app/
│   ├── main.py                             # FastAPI 入口、lifespan 预热、托管 MCP 与后台 Worker
│   ├── config.py                           # Pydantic Settings 配置中心（Pi / MCP / Webhook / LTM）
│   ├── api/                                # REST & SSE 路由层
│   │   ├── auth.py                         # HS256 JWT 鉴权、RBAC 与吊销校验
│   │   ├── chat.py & aiops.py              # SSE 流式对话与 Pi 排障入口
│   │   ├── webhooks.py                     # Alertmanager / 云告警 / IM 回调验签与事件查询
│   │   ├── sessions.py & session_guard.py  # 多租户会话轨迹接口与单会话防重入互斥锁
│   │   ├── tools.py & memory.py            # MCP 审批管理与长期记忆治理 API
│   │   └── knowledge.py & file.py          # 知识检索与文档增量索引接口
│   ├── agent/
│   │   ├── pi_harness/                     # Pi Harness Python 适配层
│   │   │   ├── rpc_client.py               # Pi RPC / Worker 统一异步客户端与事件流解析
│   │   │   ├── worker_pool.py              # 固定/弹性常驻 Worker 池调度与空闲自动回收
│   │   │   ├── sandbox.py                  # 每会话 SHA-256 隔离工作区与最小环境变量构建
│   │   │   ├── diagnosis.py                # submit_diagnosis 后端确定性证据校验与定级渲染
│   │   │   └── models.py & history_trace.py# 运行配置模型与会话执行轨迹序列化
│   │   ├── supervisor.py                   # 1+2+3 分级漏斗路由引擎
│   │   ├── compactor.py                    # 热温冷三级上下文压缩（知识问答链路）
│   │   └── mcp_client.py                   # MCP 双传输管理、冲突消歧与 diff 热重载
│   ├── services/                           # 业务与检索服务层
│   │   ├── aiops_service.py                # Pi 排障编排、SRE 提示词、SSE 推流与恢复追问
│   │   ├── builtin_mcp_service.py          # 托管本机共享 Monitor / CLS Streamable HTTP 进程
│   │   ├── webhook_service.py              # 告警指纹去重、后台排障调度与 IM 卡片回推
│   │   ├── rag_agent_service.py            # ReAct 知识问答与跨工具瞬时去重
│   │   ├── parent_document_service.py      # 父子两级召回与 SQLite 版本增量管理
│   │   ├── knowledge_retrieval_service.py  # 多轮 Query 改写、条件 HyDE 与千问 Rerank
│   │   └── memory_*.py                     # 长期记忆提取、双路召回、向量同步与后台 Worker
│   └── storage/                            # 持久化引擎 (SQLite WAL / Webhook 事件 / FTS5 / 审计)
├── deploy/
│   ├── Dockerfile.pi-sandbox               # 生产只读非 root Pi 沙盒容器镜像
│   └── README.md                           # 三层纵深防御部署与数据源 Fail-Closed 指南
├── evals/                                  # 物理隔离的 250 题评测基准与红队套件
│   ├── datasets/                           # golden_set / harness_security_suite / regression_adversarial
│   ├── run_eval.py & build_datasets.py     # pass@k / pass^k / Token 消融与 LLM-as-Judge 评测入口
│   └── harness_security_runner.mjs         # 确定性安全围栏离线压测器
├── mcp_servers/                            # 内置 Monitor / CLS FastMCP 服务与扩展探针示例
├── scripts/                                # Worker 压测、RPC 冒烟与里程碑验证脚本
├── static/                                 # 零构建原生前端 SPA（含深浅主题、SSE 轨迹与 Webhook 抽屉）
├── docs/                                   # Pi Harness 设计契约、RAG/LTM 架构文档与界面截图
├── tests/                                  # Pytest 后端单测 + Node 前端契约与 Extension 单测
└── vector-database.yml                     # Milvus 本地 Docker Compose 编排
```

---

## 🧪 自动化测试与压测

项目同时覆盖后端核心引擎（Pi Harness 沙盒/RPC/证据校验、Worker 池扩缩容、Webhook 验签去重、路由与长期记忆）、TypeScript Extension 安全策略以及原生前端交互契约测试：

```bash
# 运行后端 Pytest 测试套件
python -m pytest

# 运行前端原生契约测试 & Pi Harness Extension 安全策略单测 (Node.js 22+)
node --test tests/*.test.cjs tests/test_oncall_harness_extension.test.mjs

# 运行 Pi 三模式并发压测（使用本地模拟模型对比 subprocess / worker / elastic，并验证空闲回收）
python scripts/benchmark_pi_workers.py --verify-shrink
```

---

## 📚 进阶架构文档

- [🛡️ Pi Agent Harness 单栈架构设计与踩坑记录](docs/pi-harness-design.md)
- [🐳 Pi 沙盒生产部署隔离与数据源 Fail-Closed 指南](deploy/README.md)
- [🔍 检索增强架构决策（父子召回 / 改写 / 条件 HyDE / 精排）](docs/retrieval-architecture.md)
- [📘 检索模块开发与验收指南](docs/retrieval-development.md)
- [🧠 长期记忆防投毒架构设计](docs/long-term-memory-architecture.md)
- [🛠️ 长期记忆开发与测试规范](docs/long-term-memory-development.md)
- [🔭 LangSmith 全链路可观测性接入](docs/observability.md)
- [🔐 登录鉴权与多租户会话隔离评审](docs/login-review.md)

---

## 📄 License

本项目仅供学习、研究与企业内部 SRE 智能化实践参考。
