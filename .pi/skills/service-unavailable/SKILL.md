---
name: service-unavailable
description: >-
  Troubleshooting SOP for ServiceUnavailable, HTTP 5xx/503 outages, failed health checks, network packet loss, socket exhaustion, loss, socket, or dependency circuit breakers (> 50% errors).
  Use when diagnosing 服务不可用, 大面积 503, 丢包, 端口/连接耗尽, 依赖故障, connection refused, or bad config releases on services like payment-core-service.
---

# 服务不可用 (ServiceUnavailable) 排障手册

## 触发条件
- 健康检查失败、错误率超过 50% 或出现大量 HTTP 500/503、连接被拒与熔断器打开告警。

## 标准化只读排障流程
1. **确认活跃告警与 SLA 跌落幅度**：
   - 若为集群级/多服务告警，优先调用 `mcp__monitor__query_all_services_metrics()` 定位 `error`/`socket`/`latency` 异常分最高的微服务，并调用 `mcp__monitor__list_active_alerts` 确认告警详情。
   - 调用 `mcp__monitor__query_latency_metrics(service_name=...)`（可配合 `query_cpu_metrics` / `query_memory_metrics` 或 `inspect_service_health`）确认错误率与 503 计数，排除单纯 CPU/内存打满。
2. **检索错误日志与近期变更**：
   - 调用 `mcp__cls__search_topic_by_service_name(service_name=...)` 找到错误主题，获取时间戳后调用 `mcp__cls__search_log` 查找 `FATAL`、`503`、`Connection refused`、配置加载异常或发布版本号。
   - 若结果被 `[ARTIFACT_OFFLOADED]`，用 `read` 或只读 `bash grep` 核对精确主机名、端口和发布版本号。
3. **分布式链路追踪**：
   - 调用 `mcp__cls__search_by_trace_id(trace_id=...)` 确认失败发生在入口网关、自身逻辑还是下游中间件（Redis/DB/MQ）。
   - 如果入口只记录上游失败或连接超时，继续查 Trace 指向的依赖，即使该依赖未进入首轮异常排行。

## 常见根因对照
- **错误配置发布**：新版本引入错误环境变量或域名拼写错误（如 Redis/DB 地址错误）。
- **下游中间件/数据库不可用**：连接拒绝或连接池耗尽引发熔断 `OPEN`。
- **进程崩溃 / 资源耗尽**：OOM、端口/FD 耗尽导致全部健康检查失败。

## 安全约束与交付要求
- **严禁直接执行变更**：禁止调用 `execute_remediation_action` 执行回滚或重启，不得运行任何写操作命令。
- 明确列出错误证据、发布版本/配置缺陷或下游依赖故障点，提供需人工审批的回滚或配置修正方案及验收标准（错误率 < 1%）。
