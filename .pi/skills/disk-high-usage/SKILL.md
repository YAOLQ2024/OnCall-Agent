---
name: disk-high-usage
description: >-
  Troubleshooting SOP for HighDiskUsage alerts: covers both Disk Space Full (No space left on device, unrotated logs, inode exhaustion)
  and Disk I/O Saturation (diskio throughput/IOPS spikes, write storms, fsync contention).
  Use when diagnosing 磁盘使用率过高, 磁盘满, 磁盘 I/O 饱和, diskio 飙升, inode exhaustion, or oversized log files.
---

# 磁盘故障 (HighDiskUsage) 排障手册：空间满 vs I/O 饱和双分支

## 触发条件
- **分支 A（磁盘空间满 / Inode 耗尽）**：挂载点或 inode 使用率持续超过 80%（严重 > 90%），出现 `No space left on device` 或写入失败。
- **分支 B（磁盘 I/O 饱和 / 写入风暴）**：`diskio` 吞吐或 IOPS 较基线暴涨，伴随 fsync 阻塞、刷盘延迟或同宿主机邻居干扰。

## 标准化只读排障流程
1. **核实候选服务与专属磁盘指标**：
   - 若为集群级/多服务告警，先调用 `mcp__monitor__query_all_services_metrics()` 筛选候选服务（综合排行仅用于选候选，不能单独直接定根因）。
   - 必须调用 `mcp__monitor__list_active_alerts` 与对应候选服务的 `mcp__monitor__query_disk_metrics(service_name=...)` 核实挂载点使用率或 `diskio` 突增幅度。
2. **按分支查日志与归因关联**：
   - **分支 A（空间满）**：调用 `mcp__cls__search_log` 检查 `No space left on device`、`logrotate` 失败、未轮转 DEBUG 日志膨胀与最大占用文件路径。
   - **分支 B（I/O 饱和）**：调用 `mcp__cls__search_log` 检查报错服务的 I/O 超时、刷盘阻塞或将故障设备/卷/存储目录关联到该服务的证据。
   - **共享宿主机防误判规则**：若仅有某邻居容器（如 `session-db`）出现 `diskio` 尖峰，但日志/链路中缺少将该磁盘异常直接关联到该服务的证据（或同集群其他服务同时报无关错误），**必须报 `suspected`（如“发现 `session-db` 存在磁盘 I/O 尖峰，根因待核实”）并说明还需核查宿主机块设备/卷归属**，严禁强行提交 `confirmed`。
   - 若日志触发 `[ARTIFACT_OFFLOADED]`，优先按摘要中的 `Suggested read(...)` 行号直接分段调用 `read(path=..., offset=..., limit=...)`，避免在 bash 中使用 `for` 循环或 `$()` 子命令。

## 常见根因对照
- **空间满**：应用未开启轮转或误开 DEBUG 日志导致单文件膨胀；`/tmp` 或悬空镜像占满空间。
- **I/O 饱和**：高频同步刷盘/持久化（如 Redis RDB/AOF、数据库 checkpoint）、大文件批量写入或同宿主机容器争抢磁盘带宽。

## 安全约束与交付要求
- **严禁在沙盒或系统内执行任何删文件命令**：严格禁止 `rm`、`truncate`、`>` 重定向、`execute_remediation_action` 等写操作。
- 仅提供定位证据（服务、指标、路径/I/O 幅度与归因等级）及需 SRE 审批的清理/`logrotate`/限速方案，并给出恢复验证指标（磁盘 < 70% 或 `diskio` 回落至基线）。
