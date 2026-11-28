---
name: slow-response
description: >-
  Troubleshooting SOP for SlowResponse alerts (P99 latency > 3s), slow SQL queries, DB pool exhaustion, or downstream timeouts.
  Use when diagnosing 响应时间过长, 接口变慢, P99 飙高, HikariPool 阻塞, or 慢查询 on services like api-gateway-service.
---

# 服务响应时间过长 (SlowResponse) 排障手册

## 触发条件
- P99 响应时间持续超过 3 秒，请求出现堆积或超时，影响上游/下游调用方。

## 标准化只读排障流程
1. **核实延迟分布与资源水位**：
   - 若为集群级/多服务告警，优先调用 `mcp__monitor__query_all_services_metrics()` 定位 `latency_90`/`latency_50` 异常分最高的微服务，并调用 `mcp__monitor__list_active_alerts` 确认告警与 `trace_id`。
   - 调用 `mcp__monitor__query_latency_metrics(service_name=...)` 获取 P50/P95/P99 与慢请求占比，并结合 `query_cpu_metrics` / `query_memory_metrics` 判断是计算瓶颈还是 I/O 等待。
2. **检索慢请求与连接池日志**：
   - 调用 `mcp__cls__search_topic_by_service_name(service_name=...)` 获取主题 ID，再用 `mcp__cls__get_current_timestamp()` + `mcp__cls__search_log` 检查 `response_time`、`slow_query`、`HikariPool`、超时等关键词。
   - 若日志触发 `[ARTIFACT_OFFLOADED]`，务必用 `read` 或只读 `bash grep` 检查关键 `WARN`/`ERROR` 行。
3. **跨服务链路下钻**：
   - 对发现的 `trace_id` 调用 `mcp__cls__search_by_trace_id(trace_id=...)` 拆解网关到下游库表的每一跳耗时。
   - 首轮候选若只出现等待或超时，沿慢跳追查依赖服务，在同一个告警时间窗内核对该服务的指标和日志。

## 常见根因对照
- **数据库慢查询 + 连接池耗尽**：缺索引导致全表扫描，进而拖垮 `HikariPool` 出现等待超时。
- **下游外部 API 超时**：缺少合理超时与熔断降级。
- **缓存失效 / 穿透**：大量请求回源数据库。
- **单机 CPU / GC 停顿**。

## 安全约束与交付要求
- **严禁直接执行变更**：禁止直接修改连接池、删索引或调用 `execute_remediation_action` / `kubectl` 等写工具。
- 基于真实日志与 trace span 给出慢跳归因、SQL/索引优化与连接池调整建议（供 SRE/DBA 审批）及验收标准（P99 < 1000ms）。
