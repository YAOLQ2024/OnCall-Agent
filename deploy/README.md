# Pi Agent Harness 生产部署隔离与数据源契约指南

## 1. 三层纵深防御模型（Defense in Depth）

本地开发与离线评测为了调试效率，直接在宿主机以子进程方式启动 `pi --mode rpc`，依赖应用层 Hook 与环境变量裁剪。**生产上线必须叠加上第 3 层 OS 级隔离**，不把应用层正则当成唯一安全边界：

| 防御层 | 实现位置 | 负责拦截什么 |
| :--- | :--- | :--- |
| **Layer 1 · 应用层 Harness Hook** | `.pi/extensions/oncall-harness.ts` + `.pi/lib/harness_policy.ts` | 只读 Bash 白名单、高危命令/工具拦截、三维预算（步数/Token/超时）、重复调用熔断、大日志落盘卸载 |
| **Layer 2 · 进程环境与工作区隔离** | `app/agent/pi_harness/sandbox.py` | 每会话 SHA-256 独立工作区、裁剪宿主机无关密钥（Tavily/LangSmith/JWT）、会话级联清理、Web 端仅管理员可写经批准远程 HTTP MCP |
| **Layer 3 · OS / 容器级隔离（生产）** | `deploy/Dockerfile.pi-sandbox` + K8s `securityContext` / gVisor | 非 `root`（UID `10001`）、只读根文件系统（`--read-only`）、`--cap-drop=ALL`、`no-new-privileges`、CPU/内存/PID 配额、出口防火墙仅放行 LLM API 与经批准内网 MCP |

### 生产容器启动示例

```bash
docker build -f deploy/Dockerfile.pi-sandbox -t oncall-pi-sandbox:1.6.1 .

docker run --rm -i \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --pids-limit=128 \
  --memory=1g \
  --cpus=1 \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  -v /srv/oncall/sandboxes/<session_key>:/var/lib/oncall/sandbox:rw \
  -e LLM_API_KEY="$LLM_API_KEY" \
  -e ONCALL_REQUIRE_LIVE_DATA=true \
  oncall-pi-sandbox:1.6.1 \
  --mode rpc --approve --offline --no-extensions -e builtin:mcp -e /app/.pi/extensions/oncall-harness.ts
```

---

## 2. 数据源模式与生产 Fail-Closed 契约

内置 `mcp_servers/monitor_server.py` 与 `mcp_servers/cls_server.py` 会在所有数据返回中显式标记 `data_source_mode`：

- **`eval_fixture`**：离线评测模式（设置 `ONCALL_EVAL_FIXTURE_DIR`），加载真实开源故障数据（`RCAEval` / `Loghub` / `InjecAgent`）。
- **`mock_demo`**：本地演示模式（默认 `ONCALL_REQUIRE_LIVE_DATA=false`），返回内置 5 套故障演示场景，且后端 `render_diagnosis()` 会在报告头部显式声明“内置演示模拟数据，非生产实时数据源”。
- **`live_unavailable`（Fail-Closed）**：生产环境将 `.env` 设为 **`ONCALL_REQUIRE_LIVE_DATA=true`** 后，若未接入真实生产监控/日志后端，内置模拟服务直接返回 `LIVE_DATA_REQUIRED` 错误并被后端证据校验器拒绝入证，**严禁拿模拟数据伪装成生产排障报告**。
