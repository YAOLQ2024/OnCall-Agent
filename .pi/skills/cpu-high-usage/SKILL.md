---
name: cpu-high-usage
description: >-
  Troubleshooting SOP for HighCPUUsage alerts (CPU usage > 80% for 5m) and runaway worker threads.
  Use when diagnosing CPU 使用率过高, CPU 飙升, spin loop, or thread contention on services like data-sync-service.
---

# CPU 使用率过高 (HighCPUUsage) 排障手册

## 触发条件
- CPU 使用率持续超过 80%，伴随请求堆积、响应变慢或线程打满。

## 标准化只读排障流程
1. **检查指标与服务快照**：
   - 若为集群级/多服务告警，优先调用 `mcp__monitor__query_all_services_metrics()` 一眼定位异常分最高的嫌疑微服务；同时调用 `mcp__monitor__list_active_alerts` 确认活跃告警与关联 `trace_id`。
   - 调用 `mcp__monitor__query_cpu_metrics(service_name=...)`（必要时辅以 `inspect_service_health`）确认 CPU 峰值、PID 与是否伴随内存异常。
2. **检索主题与系统/应用日志**：
   - 调用 `mcp__cls__search_topic_by_service_name(service_name=...)` 获取对应 `topic_id`。
   - 调用 `mcp__cls__get_current_timestamp()` 计算时间窗口，再调用 `mcp__cls__search_log(topic_id=..., start_time=..., end_time=...)` 排查报错。
   - 若日志输出触发 `[ARTIFACT_OFFLOADED]`，务必用 `read(path=..., offset=..., limit=...)` 或只读 `bash grep` 下钻完整日志现场。
3. **跨服务 Trace 定位**：
   - 若日志或告警中出现 `trace_id`，调用 `mcp__cls__search_by_trace_id(trace_id=...)` 串联线程/批处理与下游耗时。

## 常见根因对照
- **死循环 / 无限重试 / 正则灾难性回溯**：单线程 CPU 接近 100%，日志出现 `RegexCatastrophicBacktracking` 或大量重复重试堆栈。
- **流量突增**：多实例 CPU 均匀抬升，无明显单一异常堆栈，需限流或扩容。
- **定时任务重叠**：周期性尖刺，存在批处理任务重入。
- **慢 SQL 连带线程阻塞**：CPU 飙高伴随连接池耗尽。

## 安全约束与交付要求
- **严禁直接执行变更**：禁止调用 `execute_remediation_action` 或破坏性命令（如 `rm`、`kill`、`systemctl restart`、`kubectl delete`）。
- 仅基于工具与日志中的真实字段（`topic_id`、`trace_id`、`pid`、具体报错类/批次号）给出根因分析、止损建议（需人工 SRE 审批）与恢复验证指标（CPU < 60%）。
