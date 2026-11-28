---
name: memory-high-usage
description: >-
  Troubleshooting SOP for HighMemoryUsage, JVM heap exhaustion, Full GC, OOMKilled, or memory leak alerts (> 85% memory).
  Use when diagnosing 内存使用率过高, 内存泄漏, OOM, GC overhead, or high heap growth on services like order-worker-service.
---

# 内存使用率过高 (HighMemoryUsage) 排障手册

## 触发条件
- 内存使用率持续超过 85%，伴随频繁 Full GC、`OutOfMemoryError` 或容器 `OOMKilled`。

## 标准化只读排障流程
1. **确认内存趋势与快照**：
   - 若为集群级/多服务告警，优先调用 `mcp__monitor__query_all_services_metrics()` 定位内存异常分最高的微服务；再调用 `mcp__monitor__list_active_alerts` 核实告警详情与 `trace_id`。
   - 调用 `mcp__monitor__query_memory_metrics(service_name=...)`（可配合 `inspect_service_health`）查看内存增长斜率、`used_gb`/`total_gb` 及 `memory_pressure`。
2. **定位异常日志与 GC 现场**：
   - 调用 `mcp__cls__search_topic_by_service_name(service_name=...)` 获取 `topic_id`。
   - 调用 `mcp__cls__get_current_timestamp()` 后，使用 `mcp__cls__search_log` 检索 `OutOfMemoryError`、`Full GC`、缓存膨胀记录。
   - 若工具返回 `[ARTIFACT_OFFLOADED]`，请用 `read` 或只读 `bash grep` 查阅落盘文件的上下文行。
3. **追踪关联链路**：
   - 对提取到的 `trace_id` 调用 `mcp__cls__search_by_trace_id(trace_id=...)` 定位大对象分配来源。

## 常见根因对照
- **内存泄漏 / 无界本地缓存**：内存呈单调缓慢爬升，Full GC 后回收率极低（如无 TTL/淘汰上限的 `ConcurrentHashMap` / 报表缓存）。
- **流量或批处理激增**：短时对象暴增但 GC 可回收。
- **大文件一次性加载**：上传或导出任务未流式分批处理。
- **JVM 堆或元空间参数过小**。

## 安全约束与交付要求
- **严禁直接执行变更**：禁止直接重启实例或调用 `execute_remediation_action` / `kill`。
- 给出清晰根因证据、`trace_id`、待 SRE 审批的堆转储/重启/限流与代码修复建议，以及验证标准（内存回落 < 70% 且无新 OOM）。
