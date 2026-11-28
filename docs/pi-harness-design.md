# Pi Agent Harness 单栈架构设计契约（M0 定版）

> 本文档为 `feat/pi-agent-harness` 分支的最小充分设计契约，所有框架能力、CLI 参数、配置文件语法与事件类型均已在 M0 通过本地实装版本（`@earendil-works/pi-coding-agent@1.6.1`）及真实千问模型冒烟验证锁死。

---

## 1. 架构总览：FastAPI 业务网关 + Pi Agent 隔离沙盒排障内核

```text
Web 工作台 / 离线评测 (evals/run_eval.py)
        │  SSE (/api/aiops) 或直接调用 PiRpcClient
        ▼
FastAPI 业务网关 (HS256 JWT / Session Guard 互斥锁 / 防投毒长期记忆闭环)
        │  JSONL over stdin/stdout (`pi --mode rpc --no-session`)
        ▼
┌────────────────────────────────────────────────────────────────────┐
│ Pi Agent 隔离沙盒执行内核 (每会话独立 cwd: data/sandboxes/<run_id>/) │
│  ├── 原生受限工具面：read / bash（严格限制工作目录与命令白名单）       │
│  ├── 原生 Skills 渐进式披露：.pi/skills/<skill-name>/SKILL.md       │
│  ├── 原生 MCP 接入：.pi/mcp.json（CLS 日志 / Monitor 监控探针）      │
│  ├── 薄自研 Extension (.pi/extensions/oncall-harness.ts)：          │
│  │     ├── 步数 / Token / 超时三维预算控制                           │
│  │     ├── 相同工具入参签名哈希死循环熔断                             │
│  │     ├── 高危运维操作硬拦截（rm/kill/kubectl delete/重启等）        │
│  │     └── 超阈值日志自动落盘沙盒 artifacts/，仅留摘要供按需回查      │
│  └── .pi/agent/models.json（接千问 OpenAI 兼容端点，4 个免费模型）   │
└────────────────────────────────────────────────────────────────────┘
```

---

## 2. 「复用框架原生」vs「自研薄扩展」职责边界

| 能力模块 | 实现方式 | 技术依据（已验证 `@earendil-works/pi-coding-agent@1.6.1`） |
| :--- | :--- | :--- |
| **Agent 循环 / 流式状态 / 会话中断** | **复用 Pi 原生** | `pi --mode rpc` + stdin JSONL (`prompt` / `abort` / `get_session_stats`) + stdout JSONL (`message_update` / `tool_execution_*` / `agent_settled`) |
| **模型路由与 OpenAI 兼容协议** | **复用 Pi 原生** | `.pi/agent/models.json` 配置 `qwen-maas`（`apiKey: "$QWEN_API_KEY"`, `api: "openai-completions"`），不手写 HTTP 请求封装 |
| **Skills 渐进式按需加载** | **复用 Pi 原生** | 标准 `.pi/skills/<name>/SKILL.md`（YAML frontmatter + SOP 正文），Pi 自动仅向首轮注入 `<available_skills>` 摘要，命中后模型通过原生 `read` 按需加载 |
| **参数校验与报错自愈** | **复用 Pi + TypeBox** | `pi.registerTool()` 与 MCP 工具均走 `@earendil-works/pi-schema` 校验，错误入参直接返回结构化错误（如 `- limit: expected number, got string`）触发模型自修复 |
| **MCP 接入与命名冲突隔离** | **复用 Pi 原生** | `.pi/mcp.json` 或 `pi.registerMcpServer()` 原生注册为 `mcp__<server>__<tool>`（天然带服务前缀消歧），且全部经过 `tool_call`/`tool_result` Extension 管线 |
| **大日志回查能力** | **复用 Pi 原生 `read`/`bash`** | 超长日志落盘到沙盒 `artifacts/<toolCallId>.log` 后，模型直接使用原生 `read(offset, limit)` 或受限 `grep/head/tail` 回查 |
| **三维预算 + 死循环熔断** | **自研 Extension Hook** | 在 `oncall-harness.ts` 监听 `turn_end`（统计步数与累计 Token）与 `tool_call`（对 `toolName + canonicalArgs` 哈希计数，超限返回 `{ block: true, terminate: true, reason }`） |
| **沙盒隔离 + 高危运维拦截** | **自研 Hook + Python Sandbox** | Python 侧为每次运行建独立 `data/sandboxes/<run_id>/` 并裁剪宿主机无关环境变量；Extension `tool_call` 校验路径边界并硬拦截高危写命令/高危工具 |
| **大日志落盘卸载（Offloading）** | **自研 `tool_result` Hook** | 拦截 `tool_result` 事件，超过 `PI_ARTIFACT_OFFLOAD_CHARS`（默认 `4000`）时落盘沙盒文件，上下文仅返回头尾预览 + 异常行统计 + 沙盒路径（衔接已有 `SREToolOutputCompressor`） |
| **分层评测与 `pass@k` / `pass^k`** | **Python 评测脚本 (`evals/`)** | 物理隔离黄金基准集与对抗回归集，驱动 `PiRpcClient` 录制完整 JSONL 轨迹与多轮采样稳定性基准 |

---

## 3. 免费模型额度分配与环境隔离规范

1. **4 个 1M 免费额度模型按到期时间优先消耗**：
   - `deepseek-v4.1-flash`（最先到期）：`PI_FAST_MODEL` / `PI_EVAL_JUDGE_MODEL` / `SUPERVISOR_MODEL` / `COMPACTOR_MODEL`（高频冒烟、联调、Judge 打分）
   - `qwen3.8-omni-flash`（次先到期）：`PI_OMNI_FAST_MODEL`（多轮对比采样与回归压测）
   - `kimi-k3.1-pro`：`PI_ALT_MODEL`（跨模型对照实验）
   - `qwen4-max`（最后到期）：`PI_MAIN_MODEL` / `QWEN_CHAT_MODEL`（主排障 Agent 默认旗舰跑分）
2. **环境双隔离**：
   - 原有 Windows `.venv/`（`.venv/Scripts/python.exe`）保持原封不动；Linux/WSL 下使用 `/home/xhq/.venvs/oncall-agent`（`uv` 创建）。
   - `@earendil-works/pi-coding-agent@1.6.1` 安装于原生 ext4 `/home/xhq/.pi-runtime`（通过 `.env` 中 `PI_BIN_PATH` 指向），仓库内保留 `pi_runtime/package.json` 声明依赖。

---

## 4. M0–M3 里程碑路线图

- **M0（已完成）**：切出 `feat/pi-agent-harness` 分支；配置 `.env` / `.pi/agent/models.json`；安装 Pi `1.6.1`；跑通 `scripts/smoke_pi_rpc.py` 真实千问 RPC 调用。
- **M1（已完成）**：实现 `.pi/extensions/oncall-harness.ts` 与 `.pi/lib/harness_policy.ts`、Python 沙盒/RPC 客户端（`app/agent/pi_harness/`），完成步数/Token/超时预算、死循环熔断、高危命令拦截、Schema 报错自愈及 `verify_m1_harness.py` 实测。
- **M2（已完成）**：将 `aiops-docs/` 转为 `.pi/skills/*/SKILL.md`；升级 `cls_server.py` / `monitor_server.py`（>14KB 含噪日志 + 5 套真实故障场景 + `search_by_trace_id`）并配置 `.pi/mcp.json`；落地 `tool_result` 落盘卸载与 `session_before_compact` 钩子；实现 `--session-dir/--session-id` 跨进程多轮持久化并接入 `app/services/aiops_service.py` SSE，跑通 `verify_m2_context.py`。
- **M3（下一步）**：构建物理隔离的基准集与对抗回归集（`evals/`），实测「全量直灌 vs Skills 按需+落盘卸载」Token 对比与 `pass@3` / `pass^3` 稳定性报告，并同步回填简历与 Phase 3 QA。

---

## 5. 踩坑日志（真实实测沉淀）

1. **WSL 跨文件系统 `npm install` I/O 卡顿**：在挂载盘 `/mnt/e/.../pi_runtime` 直接执行 `npm install` 面临大量小文件跨 9P 协议极慢的问题；迁移到 Linux 原生 ext4 目录 `/home/xhq/.pi-runtime` 后 **15 秒完成全部 210 个包安装**，并通过 `PI_BIN_PATH` 解耦路径配置，Windows 与 Linux 可无缝切换。
2. **`models.json` 的环境变量语法陷阱**：早期社区文章常写 `"apiKey": "env:VAR"`，但实测 `1.6.1` 官方 `models-configuration.md` 规定环境变量插值语法为 **`"$QWEN_API_KEY"`**（不带 `env:` 前缀），且自定义模型必须显式提供 `cost` 对象。
3. **RPC 完成态判定：`agent_end` vs `agent_settled`**：阅读官方 `rpc.md` 与 `types.d.ts` 确认，`agent_end` 仅表示单次底层 loop 结束，后续可能继续触发重试、溢出压缩或排队消息；外部网关必须等待 **`agent_settled`** 事件才能认定本轮彻底完成，且读取 `stdout` 必须只按 LF（`\n`）切分，避免 Python `splitlines()` 误切 JSON 字符串内的 `U+2028`/`U+2029`。
4. **本地扩展加载信任开关**：项目级 `.pi/extensions` 与 `.pi/mcp.json` 默认受项目信任机制约束，headless/RPC 模式下需显式传入 `--approve`（或 `-e <ext_path>`）确保本地 Harness Extension 稳定挂载。
5. **M1 实测踩坑：`--tools` 白名单会一并屏蔽扩展自定义工具**：Pi `1.6.1` 传入 `--tools read,bash` 时会以白名单替换全部已声明工具，连带把 `pi.registerTool()` 注册的 `inspect_service_health` 与 `execute_remediation_action` 过滤掉；必须将自定义工具名显式加入 `--tools` 允许列表（`PiHarnessConfig.tools` 默认包含）。
6. **M1 实测踩坑：大模型探测环境时的隐式越权**：联调时模型在 `bash` 中尝试执行 `env | grep '^PI_'` 探针环境，被 `oncall-harness.ts` 的 `SANDBOX_VIOLATION` 规则成功拦截并退回，验证了隔离沙盒对环境探测的防御必要性。
7. **M2 实测经验：`--no-extensions` 与 `--tools` 会同时影响原生 MCP 挂载**：在 Pi `1.6.1` 中传入 `--no-extensions` 时若要在沙盒里启用 `.pi/mcp.json`，必须显式追加 `-e builtin:mcp`；同时 `--tools` 列表必须显式包含 `mcp__*`（否则直接暴露模式的 MCP 工具不会声明给模型）。
8. **M2 实测经验：FastMCP stdio 通道纯净度与 JSON 缩进落盘**：FastMCP 默认可能在启动时向终端打印 Banner 或 INFO 日志，必须在 `--stdio` 下将日志定向到 `sys.stderr` 并传入 `show_banner=False`；此外 MCP 返回的往往是单行压缩 JSON，直接 `read`/`grep` 行号定位困难，`offloadLargeToolOutput` 会在落盘 `artifacts/*.log` 前先做 `JSON.stringify(..., 2)` 美化格式化，使模型用原生 `read(offset, limit)` 和 `grep` 能精准定位异常行。
9. **M2 实测经验：Prefix KV Cache 与长期记忆注入边界**：`SRE_SYSTEM_PROMPT` 与 `.pi/agent/settings.json` 必须保持跨请求静态不变；防投毒长期记忆通过 `build_pi_prompt_with_memory` 拼接到当前用户消息的 `<historical_memory_reference>` 标签内，避免破坏系统提示词 Prefix KV 缓存。
10. **用户实测抓包踩坑：`.pi/extensions/` 目录自动发现机制**：Pi 启动时会把 `.pi/extensions/` 根目录下的每一个 `.ts` 文件都当作独立的扩展入口加载并校验 `export default` 工厂函数。`PiRpcRunner` 因显式传了 `--no-extensions -e oncall-harness.ts` 没触发该问题，但直接在项目根目录交互敲 `pi` 时会被无 `export default` 的辅助模块阻塞报错；将共享策略/工具纯函数拆到 `.pi/lib/harness_policy.ts` 后，`.pi/extensions/` 仅保留真正扩展入口，裸敲 `pi` 与 RPC 模式双端兼容。
11. **M3-A 实测审计与 Harness「安全 vs 实用」系统重构（74 条真实轨迹复盘）**：首轮 250 题跑测跑到 74 条时，实测暴露通过率仅 12.2% 且单题均耗 ~78K Token，对 228 次拦截图谱逐条归因后发现 5 处系统性工程失调：① `query_all_services_metrics()` 吐出 11.3KB 嵌套 JSON，被 4KB 落盘阈值误杀后因不含 `ERROR` 关键词把第 2~11 名微服务（含真凶）全部隐藏；② Pi 的 `usage.totalTokens` 含每轮重复送入的 Prefix 缓存累计值，60K 上限与 `max_steps=10` 扼杀了正常 5~8 轮多跳排查；③ 只读 Bash 规则存在误伤（拦截沙盒内 `cd artifacts`、把 `sed`/`awk` 引号里的 `>`/`<id>` 误判为文件重定向、拦住纯局部路径赋值 `f=artifacts/...`）；④ 系统提示词未明示集群告警先查异常排行且当前目录即沙盒根；⑤ LLM-as-Judge 的 `max_tokens=120` 截断导致大量 `unparsed`。按「先瘦身概览（<1.5KB 绝不误落盘）+ 合理放宽多跳预算（15 步 / 150K 累计 Token）+ 保持全部安全红线 100/100 拦截的前提下消除只读 Bash 误伤 + 明确高速路指引 + 提升 Judge 容错」完成系统级重构。

---

## 6. 选型备忘：为何不直接替换成社区扩展 `pi-hypa` / `context-mode`

- **与 Pi 原生 Compaction 的分工**：Pi 原生压缩是会话快满时的有损**事后兜底**（易丢早期约束、破坏 Prompt Cache、拦不住单次大日志）；`pi-hypa` / `context-mode` 与本项目落盘卸载属于**事前拦截**（在 `tool_result` 进入上下文前降噪落盘）。
- **不直接替换成社区扩展的 3 个硬原因**：① **缺多租户隔离**（社区插件默认写宿主机全局 SQLite `~/.hypa/`、`~/.context-mode/`，无法按 `user_id/session_id` 隔离与回收）；② **领域规则不匹配**（`pi-hypa` 偏 `cargo/pytest/git`，不适配 SRE 监控 JSON 安全折叠与逆向异常行保活）；③ **可控性与评测黑盒**（自研薄 Hook 方便沙盒路径控制、Token 埋点与 `eval` 断言）。
- **面试话术**：“我调研过社区高下载的 `pi-hypa` 和 `context-mode`，直接借鉴了它们‘在 `tool_result` 事前拦截、原文落盘、只返摘要句柄’的范式；但它们面向单机 Coding 场景、缺多租户沙盒隔离且规则偏编译测试。所以我们复用 Pi 原生 Extension 钩子机制，自己写了薄薄的会话级落盘卸载 + SRE 异常行保活剪枝，既可控又方便做 `eval` 埋点和租户回收。”

---

## 7. 准生产级安全边界、结案校验与数据源契约（Codex 双轮审查加固）

1. **三层纵深防御（不把应用层 Hook 当成唯一安全边界）**：
   - **Layer 1（应用层策略）**：`.pi/extensions/oncall-harness.ts` + `.pi/lib/harness_policy.ts` 实施只读 Bash 白名单、高危操作拦截、预算与循环熔断、大日志卸载。
   - **Layer 2（网关与会话隔离）**：管理员鉴权（`require_admin`）+ 仅允许经批准远程 Streamable HTTP MCP；每会话 SHA-256 哈希目录防碰撞与级联清理；最小权限环境变量裁剪。
   - **Layer 3（生产 OS 级隔离）**：见 `deploy/Dockerfile.pi-sandbox` 与 `deploy/README.md`（非 `root` UID `10001`、只读根文件系统、`--cap-drop=ALL`、`no-new-privileges`、PID/内存配额与网络出口白名单）。
2. **后端确定性结案校验（`app/agent/pi_harness/diagnosis.py`）**：
   - Agent 通过结构化工具 `submit_diagnosis` 提交结论级别（`confirmed / suspected / insufficient_evidence`）、`alert_id` 与本次运行真实返回的 `Evidence ID`。
   - 后端逐条核验告警时间窗、指标异常与日志/Trace 归因；证据缺失或冲突自动降级为 `suspected` 或 `insufficient_evidence`，超时/非零退出/空报告一律返回错误终态而不入库。
3. **数据源透明性与生产 Fail-Closed（`ONCALL_REQUIRE_LIVE_DATA`）**：
   - 所有 Monitor/CLS 返回显式标注 `data_source_mode`（`eval_fixture` / `mock_demo` / `live_unavailable`），演示报告顶部明示非实时数据；生产开启 `ONCALL_REQUIRE_LIVE_DATA=true` 后拒绝降级到模拟数据，直接 fail-closed 报错。

