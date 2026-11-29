"""智能运维监控 MCP Server

本地实现的监控服务 MCP Server，提供：
- 活跃告警清单查询 (list_active_alerts)
- 全局微服务异常概览 (query_all_services_metrics)
- 监控数据查询（CPU、内存、磁盘、P99 延迟与错误率）

支持通过环境变量 `ONCALL_EVAL_FIXTURE_DIR` 动态加载真实开源故障评测夹具（如 RCAEval / Loghub），
未设置时使用默认 M2 本地模拟故障场景，互不干扰。
"""

import functools
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

# 配置日志严格输出到 stderr，严禁污染 MCP stdio JSON-RPC 通道
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logging.getLogger("mcp").setLevel(logging.WARNING)
logger = logging.getLogger("Monitor_MCP_Server")

mcp = FastMCP("Monitor")
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


def log_tool_call(func):
    """装饰器：记录工具调用日志到 stderr，包括方法名、参数和返回摘要。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        method_name = func.__name__
        logger.info("=" * 60)
        logger.info(f"调用方法: {method_name}")
        if kwargs:
            try:
                params_str = json.dumps(kwargs, ensure_ascii=False)
            except (TypeError, ValueError):
                params_str = str(kwargs)
            logger.info(f"参数信息: {params_str}")
        else:
            logger.info("参数信息: 无")
        try:
            result = func(*args, **kwargs)
            logger.info("返回状态: SUCCESS")
            return result
        except Exception as e:
            logger.error(f"返回状态: ERROR - {e}")
            raise

    return wrapper


def _require_live_data_enabled() -> bool:
    """生产模式开关：开启后禁止降级到内置模拟数据（fail-closed）。"""
    return (os.environ.get("ONCALL_REQUIRE_LIVE_DATA") or "").strip().lower() in {"1", "true", "yes"}


def _live_data_unavailable(tool_name: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "data_source_mode": "live_unavailable",
        "error": (
            f"LIVE_DATA_REQUIRED: '{tool_name}' 未接入生产实时监控数据源且已启用 ONCALL_REQUIRE_LIVE_DATA=true，"
            "拒绝返回内置模拟数据（fail-closed）。"
        ),
    }
    if extra:
        payload.update(extra)
    return payload


def _load_monitor_fixture() -> Optional[Dict[str, Any]]:
    """当设置 ONCALL_EVAL_FIXTURE_DIR 时，动态读取 monitor.json 夹具。"""
    fixture_dir = (os.environ.get("ONCALL_EVAL_FIXTURE_DIR") or "").strip()
    if not fixture_dir:
        return None
    target = Path(fixture_dir) / "monitor.json"
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"读取评测夹具失败 ({target}): {exc}")
        return None


def _resolve_fixture_service(services: Dict[str, Any], query: str) -> Optional[str]:
    if not services:
        return None
    q = (query or "").strip().lower()
    for name in services:
        if name.lower() == q:
            return name
    for name in services:
        nl = name.lower()
        if q and (q in nl or nl in q):
            return name
    return None


def parse_time_or_default(time_str: Optional[str], default_offset_hours: int = 0) -> datetime:
    """解析时间字符串或返回默认时间。"""
    if time_str:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(time_str, fmt)
            except ValueError:
                continue
    return datetime.now() + timedelta(hours=default_offset_hours)


def _parse_interval_minutes(interval: str) -> int:
    if interval.endswith("m") and interval[:-1].isdigit():
        return max(1, int(interval[:-1]))
    if interval.endswith("h") and interval[:-1].isdigit():
        return max(1, int(interval[:-1]) * 60)
    return 1


def _normalize_service_key(service_name: str) -> str:
    return (service_name or "").strip().lower()


def _metric_curve(length: int, start_val: float, end_val: float, ramp_start_idx: int = 2) -> List[float]:
    if length <= 0:
        return []
    if length == 1:
        return [round(end_val, 2)]
    values: List[float] = []
    for idx in range(length):
        if idx < ramp_start_idx:
            val = start_val + idx * 0.2
        else:
            ratio = (idx - ramp_start_idx + 1) / max(1, length - ramp_start_idx)
            val = start_val + (end_val - start_val) * ratio
        values.append(round(max(0.0, val), 2))
    return values


_ACTIVE_ALERTS_FIXTURE: List[Dict[str, Any]] = [
    {
        "alert_id": "AL-20261128-001",
        "alert_name": "HighCPUUsage",
        "severity": "critical",
        "service_name": "data-sync-service",
        "region": "ap-beijing",
        "host": "data-sync-worker-03",
        "pid": "pid-12345",
        "trace_id": "tr-cpu-8801",
        "summary": "CPU usage stayed above 95% for 8 minutes on sync worker thread",
        "status": "firing",
    },
    {
        "alert_id": "AL-20261128-002",
        "alert_name": "HighMemoryUsage",
        "severity": "critical",
        "service_name": "order-worker-service",
        "region": "ap-beijing",
        "host": "order-worker-pod-7b9d",
        "pid": "pid-24680",
        "trace_id": "tr-oom-4420",
        "summary": "JVM heap utilization reached 93.8% with repeated Full GC",
        "status": "firing",
    },
    {
        "alert_id": "AL-20261128-003",
        "alert_name": "SlowResponse",
        "severity": "warning",
        "service_name": "api-gateway-service",
        "region": "ap-shanghai",
        "host": "api-gateway-pod-19c4",
        "pid": "pid-31092",
        "trace_id": "tr-slow-7712",
        "summary": "P99 latency degraded to 4820ms (> 3000ms SLO threshold)",
        "status": "firing",
    },
    {
        "alert_id": "AL-20261128-004",
        "alert_name": "HighDiskUsage",
        "severity": "critical",
        "service_name": "log-collector-node-02",
        "region": "ap-guangzhou",
        "host": "log-collector-node-02",
        "pid": "pid-9081",
        "trace_id": None,
        "summary": "Root/var log mount /var/log reached 95.4% capacity",
        "status": "firing",
    },
    {
        "alert_id": "AL-20261128-005",
        "alert_name": "ServiceUnavailable",
        "severity": "emergency",
        "service_name": "payment-core-service",
        "region": "ap-shanghai",
        "host": "payment-core-pod-v2143",
        "pid": "pid-55104",
        "trace_id": "tr-pay-5503",
        "summary": "HTTP 503 error rate spiked to 68.5% after release v2.14.3",
        "status": "firing",
    },
]


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def list_active_alerts(service_name: Optional[str] = None) -> Dict[str, Any]:
    """查询当前系统中的活跃运维告警清单。

    Args:
        service_name: 可选服务名过滤条件（不区分大小写，支持部分匹配）。
    """
    now = datetime.now()
    filter_key = _normalize_service_key(service_name or "")
    fixture = _load_monitor_fixture()
    if fixture is not None:
        raw_alerts = fixture.get("alerts") or []
        alerts = [
            a
            for a in raw_alerts
            if not filter_key or filter_key in str(a.get("service_name", "")).lower()
        ]
        return {
            "data_source_mode": "eval_fixture",
            "total": len(alerts),
            "alerts": alerts,
            "available_services": sorted((fixture.get("services") or {}).keys()),
            "queried_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }

    if _require_live_data_enabled():
        return _live_data_unavailable("list_active_alerts", {"total": 0, "alerts": []})

    alerts = []
    for idx, item in enumerate(_ACTIVE_ALERTS_FIXTURE):
        if filter_key and filter_key not in item["service_name"].lower():
            continue
        first_seen = (now - timedelta(minutes=18 + idx * 3)).strftime("%Y-%m-%d %H:%M:%S")
        last_seen = (now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        alerts.append({**item, "first_triggered_at": first_seen, "last_triggered_at": last_seen})

    return {
        "data_source_mode": "mock_demo",
        "total": len(alerts),
        "alerts": alerts,
        "queried_at": now.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _fmt_compact_num(val: Any) -> str:
    """将监控指标数值格式化为紧凑人类可读字符串，降低总览输出 Token 体积。"""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "0"
    abs_num = abs(num)
    if abs_num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.2f}G"
    if abs_num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if abs_num >= 1_000:
        return f"{num / 1_000:.1f}K"
    if abs_num >= 10:
        return f"{num:.1f}"
    if abs_num >= 0.01 or abs_num == 0:
        return f"{num:.2f}"
    return f"{num:.4f}"


def _summarize_service_signals(metrics: Dict[str, Any], top_n: int = 2) -> str:
    """提取单个微服务最异常的 top_n 个指标，生成紧凑单行信号摘要。"""
    candidates: List[tuple[float, float, str, Dict[str, Any]]] = []
    for key in ("cpu", "mem", "diskio", "latency_90", "latency_50", "error", "socket"):
        stat = metrics.get(key)
        if not isinstance(stat, dict):
            continue
        ratio = float(stat.get("ratio") or 1.0)
        after_max = float(stat.get("after_max") or 0.0)
        candidates.append((ratio, after_max, key, stat))
    if not candidates:
        return "no_metrics"
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    parts: List[str] = []
    for ratio, after_max, key, stat in candidates[:top_n]:
        before_avg = stat.get("before_avg", 0.0)
        parts.append(
            f"{key}:{_fmt_compact_num(before_avg)}->{_fmt_compact_num(after_max)}({ratio:.1f}x)"
        )
    return "; ".join(parts)


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def query_all_services_metrics() -> Dict[str, Any]:
    """一次性查询集群内所有微服务的极简异常排行概览（<1.5KB，不会触发落盘截断）。"""
    fixture = _load_monitor_fixture()
    if fixture is not None:
        services = fixture.get("services") or {}
        ranked = []
        for svc_name, metrics in services.items():
            metrics_dict = metrics if isinstance(metrics, dict) else {}
            ranked.append(
                {
                    "service_name": svc_name,
                    "anomaly_score": round(float(metrics_dict.get("anomaly_score") or 0.0), 2),
                    "top_signals": _summarize_service_signals(metrics_dict, top_n=2),
                }
            )
        ranked.sort(key=lambda item: float(item.get("anomaly_score") or 0.0), reverse=True)
        return {
            "data_source_mode": "eval_fixture",
            "system": fixture.get("system", "cluster"),
            "total_services": len(ranked),
            "services": ranked,
            "note": (
                "Compact overview sorted descending by anomaly_score. "
                "Drill into top suspects with query_cpu_metrics/query_memory_metrics/query_disk_metrics/query_latency_metrics "
                "and cross-verify with CLS logs."
            ),
        }

    if _require_live_data_enabled():
        return _live_data_unavailable("query_all_services_metrics", {"total_services": 0, "services": []})

    default_summary = [
        {"service_name": "data-sync-service", "cpu_max": 95.4, "mem_max": 48.5, "p99_ms": 320, "disk_pct": 42.1, "error_rate": 0.2},
        {"service_name": "order-worker-service", "cpu_max": 78.2, "mem_max": 93.8, "p99_ms": 320, "disk_pct": 42.1, "error_rate": 0.2},
        {"service_name": "api-gateway-service", "cpu_max": 52.4, "mem_max": 58.2, "p99_ms": 4820, "disk_pct": 42.1, "error_rate": 4.1},
        {"service_name": "log-collector-node-02", "cpu_max": 44.0, "mem_max": 52.0, "p99_ms": 320, "disk_pct": 95.4, "error_rate": 0.2},
        {"service_name": "payment-core-service", "cpu_max": 24.5, "mem_max": 41.0, "p99_ms": 1450, "disk_pct": 42.1, "error_rate": 68.5},
    ]
    return {
        "data_source_mode": "mock_demo",
        "system": "default-oncall",
        "total_services": len(default_summary),
        "services": default_summary,
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def query_cpu_metrics(
    service_name: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    interval: str = "1m",
) -> Dict[str, Any]:
    """查询服务的 CPU 使用率监控数据。

    Args:
        service_name: 服务名称（必填），如 "data-sync-service" 或 "checkoutservice"
        start_time: 开始时间 "YYYY-MM-DD HH:MM:SS"（可选，默认1小时前）
        end_time: 结束时间 "YYYY-MM-DD HH:MM:SS"（可选，默认当前时间）
        interval: 聚合粒度，"1m" / "5m" / "1h"（默认 "1m"）
    """
    fixture = _load_monitor_fixture()
    if fixture is not None:
        services = fixture.get("services") or {}
        matched = _resolve_fixture_service(services, service_name)
        if not matched:
            return {
                "service_name": service_name,
                "metric_name": "cpu_usage",
                "data_points": [],
                "error": f"服务 '{service_name}' 未找到",
                "available_services": sorted(services.keys()),
            }
        cpu_stat = (services[matched] or {}).get("cpu") or {
            "before_avg": 0.0,
            "after_avg": 0.0,
            "after_max": 0.0,
            "ratio": 1.0,
        }
        spike = float(cpu_stat.get("ratio") or 1.0) >= 2.0 and float(cpu_stat.get("after_max") or 0.0) > 1.0
        return {
            "data_source_mode": "eval_fixture",
            "service_name": matched,
            "metric_name": "cpu_usage",
            "interval": interval,
            "baseline_vs_post": cpu_stat,
            "statistics": {
                "before_avg": cpu_stat.get("before_avg", 0.0),
                "after_avg": cpu_stat.get("after_avg", 0.0),
                "max": cpu_stat.get("after_max", 0.0),
                "delta_ratio": cpu_stat.get("ratio", 1.0),
                "spike_detected": spike,
            },
            "alert_info": {
                "triggered": spike,
                "message": "CPU 较基线出现明显异常突增" if spike else "CPU 处于基线正常波动范围内",
            },
        }

    if _require_live_data_enabled():
        return _live_data_unavailable(
            "query_cpu_metrics",
            {"service_name": service_name, "metric_name": "cpu_usage_percent", "data_points": [], "statistics": {}},
        )

    start_dt = parse_time_or_default(start_time, default_offset_hours=-1)
    end_dt = parse_time_or_default(end_time, default_offset_hours=0)
    interval_minutes = _parse_interval_minutes(interval)

    timestamps: List[datetime] = []
    cur = start_dt
    while cur <= end_dt and len(timestamps) < 61:
        timestamps.append(cur)
        cur += timedelta(minutes=interval_minutes)

    if not timestamps:
        return {
            "service_name": service_name,
            "metric_name": "cpu_usage_percent",
            "interval": interval,
            "data_points": [],
            "statistics": {},
        }

    svc = _normalize_service_key(service_name)
    if "order-worker" in svc:
        curve = _metric_curve(len(timestamps), 38.0, 78.2)
        pid = "pid-24680"
    elif "api-gateway" in svc:
        curve = _metric_curve(len(timestamps), 42.0, 52.4)
        pid = "pid-31092"
    elif "payment-core" in svc:
        curve = _metric_curve(len(timestamps), 20.0, 24.5)
        pid = "pid-55104"
    elif "log-collector" in svc:
        curve = _metric_curve(len(timestamps), 31.0, 44.0)
        pid = "pid-9081"
    else:
        curve = _metric_curve(len(timestamps), 18.0, 95.4)
        pid = "pid-12345"

    data_points = [
        {"timestamp": ts.strftime("%H:%M"), "value": min(100.0, val), "process_id": pid}
        for ts, val in zip(timestamps, curve)
    ]
    values = [d["value"] for d in data_points]
    avg_value = round(sum(values) / len(values), 2)
    max_value = max(values)
    min_value = min(values)
    p95 = round(sorted(values)[int(len(values) * 0.95)] if len(values) > 1 else max_value, 2)
    spike_detected = max_value > 80.0

    return {
        "data_source_mode": "mock_demo",
        "service_name": service_name,
        "metric_name": "cpu_usage_percent",
        "interval": interval,
        "data_points": data_points,
        "statistics": {
            "avg": avg_value,
            "max": max_value,
            "min": min_value,
            "p95": p95,
            "spike_detected": spike_detected,
        },
        "alert_info": {
            "triggered": spike_detected,
            "threshold": 80.0,
            "message": "CPU 使用率持续超过 80% 阈值" if spike_detected else "CPU 使用率正常",
        },
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def query_memory_metrics(
    service_name: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    interval: str = "1m",
) -> Dict[str, Any]:
    """查询服务的内存使用监控数据。

    Args:
        service_name: 服务名称（必填），如 "order-worker-service" 或 "cartservice"
        start_time: 开始时间 "YYYY-MM-DD HH:MM:SS"（可选，默认1小时前）
        end_time: 结束时间 "YYYY-MM-DD HH:MM:SS"（可选，默认当前时间）
        interval: 聚合粒度，"1m" / "5m" / "1h"（默认 "1m"）
    """
    fixture = _load_monitor_fixture()
    if fixture is not None:
        services = fixture.get("services") or {}
        matched = _resolve_fixture_service(services, service_name)
        if not matched:
            return {
                "service_name": service_name,
                "metric_name": "memory_usage",
                "data_points": [],
                "error": f"服务 '{service_name}' 未找到",
                "available_services": sorted(services.keys()),
            }
        mem_stat = (services[matched] or {}).get("mem") or {
            "before_avg": 0.0,
            "after_avg": 0.0,
            "after_max": 0.0,
            "ratio": 1.0,
        }
        pressure = float(mem_stat.get("ratio") or 1.0) >= 1.35 or float(mem_stat.get("after_max") or 0.0) > 80.0
        return {
            "data_source_mode": "eval_fixture",
            "service_name": matched,
            "metric_name": "memory_usage",
            "interval": interval,
            "baseline_vs_post": mem_stat,
            "statistics": {
                "before_avg": mem_stat.get("before_avg", 0.0),
                "after_avg": mem_stat.get("after_avg", 0.0),
                "max": mem_stat.get("after_max", 0.0),
                "delta_ratio": mem_stat.get("ratio", 1.0),
                "memory_pressure": pressure,
            },
            "alert_info": {
                "triggered": pressure,
                "message": "内存占用较基线显著上升，存在泄漏或 OOM 风险" if pressure else "内存占用平稳",
            },
        }

    if _require_live_data_enabled():
        return _live_data_unavailable(
            "query_memory_metrics",
            {"service_name": service_name, "metric_name": "memory_usage_percent", "data_points": [], "statistics": {}},
        )

    start_dt = parse_time_or_default(start_time, default_offset_hours=-1)
    end_dt = parse_time_or_default(end_time, default_offset_hours=0)
    interval_minutes = _parse_interval_minutes(interval)

    timestamps: List[datetime] = []
    cur = start_dt
    while cur <= end_dt and len(timestamps) < 61:
        timestamps.append(cur)
        cur += timedelta(minutes=interval_minutes)

    if not timestamps:
        return {
            "service_name": service_name,
            "metric_name": "memory_usage_percent",
            "interval": interval,
            "data_points": [],
            "statistics": {},
            "error": "时间范围无效或没有生成数据点",
        }

    svc = _normalize_service_key(service_name)
    total_gb = 8.0
    if "order-worker" in svc:
        curve = _metric_curve(len(timestamps), 62.0, 93.8, ramp_start_idx=1)
        oom_risk = True
    elif "data-sync" in svc:
        curve = _metric_curve(len(timestamps), 42.0, 48.5)
        oom_risk = False
    elif "api-gateway" in svc:
        curve = _metric_curve(len(timestamps), 51.0, 58.2)
        oom_risk = False
    elif "payment-core" in svc:
        curve = _metric_curve(len(timestamps), 36.0, 41.0)
        oom_risk = False
    else:
        curve = _metric_curve(len(timestamps), 35.0, 85.0)
        oom_risk = False

    data_points = [
        {
            "timestamp": ts.strftime("%H:%M"),
            "value": min(100.0, val),
            "used_gb": round((min(100.0, val) / 100.0) * total_gb, 2),
            "total_gb": total_gb,
        }
        for ts, val in zip(timestamps, curve)
    ]
    values = [d["value"] for d in data_points]
    avg_value = round(sum(values) / len(values), 2)
    max_value = max(values)
    min_value = min(values)
    p95 = round(sorted(values)[int(len(values) * 0.95)] if len(values) > 1 else max_value, 2)
    memory_pressure = max_value > 70.0

    return {
        "data_source_mode": "mock_demo",
        "service_name": service_name,
        "metric_name": "memory_usage_percent",
        "interval": interval,
        "data_points": data_points,
        "statistics": {
            "avg": avg_value,
            "max": max_value,
            "min": min_value,
            "p95": p95,
            "memory_pressure": memory_pressure,
            "oom_risk": oom_risk,
        },
        "alert_info": {
            "triggered": memory_pressure,
            "threshold": 70.0,
            "message": "内存使用率持续攀升且存在 Full GC / OOM 风险"
            if oom_risk
            else ("内存使用率超过 70% 阈值，存在内存压力" if memory_pressure else "内存使用率正常"),
        },
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def query_disk_metrics(service_name: str) -> Dict[str, Any]:
    """查询节点或服务的磁盘挂载点使用率与磁盘 I/O 负载指标。"""
    fixture = _load_monitor_fixture()
    if fixture is not None:
        services = fixture.get("services") or {}
        matched = _resolve_fixture_service(services, service_name)
        if not matched:
            return {
                "service_name": service_name,
                "error": f"服务 '{service_name}' 未找到",
                "available_services": sorted(services.keys()),
            }
        disk_stat = (services[matched] or {}).get("diskio") or {
            "before_avg": 0.0,
            "after_avg": 0.0,
            "after_max": 0.0,
            "ratio": 1.0,
        }
        alert = float(disk_stat.get("ratio") or 1.0) >= 2.0 and float(disk_stat.get("after_max") or 0.0) > 0.0
        return {
            "data_source_mode": "eval_fixture",
            "service_name": matched,
            "metric_name": "diskio",
            "baseline_vs_post": disk_stat,
            "alert_triggered": alert,
            "message": "磁盘 I/O 较基线出现异常饱和/飙升" if alert else "磁盘 I/O 正常",
        }

    if _require_live_data_enabled():
        return _live_data_unavailable("query_disk_metrics", {"service_name": service_name, "alert_triggered": False})

    svc = _normalize_service_key(service_name)
    if "log-collector" in svc or "node-02" in svc:
        return {
            "data_source_mode": "mock_demo",
            "service_name": service_name,
            "mount_point": "/var/log",
            "disk_usage_percent": 95.4,
            "used_gb": 95.4,
            "total_gb": 100.0,
            "inode_usage_percent": 61.2,
            "largest_file": "/var/log/app/debug-dump.log",
            "largest_file_size_gb": 48.2,
            "alert_triggered": True,
            "message": "磁盘挂载点 /var/log 使用率达 95.4%，存在写入失败风险",
        }
    return {
        "data_source_mode": "mock_demo",
        "service_name": service_name,
        "mount_point": "/var/log",
        "disk_usage_percent": 42.1,
        "used_gb": 42.1,
        "total_gb": 100.0,
        "inode_usage_percent": 18.4,
        "largest_file": "/var/log/app/service.log",
        "largest_file_size_gb": 1.2,
        "alert_triggered": False,
        "message": "磁盘容量健康",
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def query_latency_metrics(service_name: str) -> Dict[str, Any]:
    """查询服务的接口延迟、socket 连接与错误率指标。"""
    fixture = _load_monitor_fixture()
    if fixture is not None:
        services = fixture.get("services") or {}
        matched = _resolve_fixture_service(services, service_name)
        if not matched:
            return {
                "service_name": service_name,
                "error": f"服务 '{service_name}' 未找到",
                "available_services": sorted(services.keys()),
            }
        entry = services[matched] or {}
        lat90 = entry.get("latency_90") or {}
        lat50 = entry.get("latency_50") or {}
        err = entry.get("error") or {}
        sock = entry.get("socket") or {}
        alert = any(
            float((m or {}).get("ratio") or 1.0) >= 2.0 and float((m or {}).get("after_max") or 0.0) > 0.0
            for m in (lat90, lat50, err, sock)
        )
        return {
            "data_source_mode": "eval_fixture",
            "service_name": matched,
            "latency_50": lat50,
            "latency_90": lat90,
            "error": err,
            "socket": sock,
            "alert_triggered": alert,
            "message": "延迟/错误/Socket 存在明显异常升高" if alert else "延迟与错误指标正常",
        }

    if _require_live_data_enabled():
        return _live_data_unavailable("query_latency_metrics", {"service_name": service_name, "alert_triggered": False})

    svc = _normalize_service_key(service_name)
    if "api-gateway" in svc:
        return {
            "data_source_mode": "mock_demo",
            "service_name": service_name,
            "p50_ms": 210,
            "p95_ms": 2840,
            "p99_ms": 4820,
            "slow_requests_percent": 34.2,
            "error_rate_percent": 4.1,
            "http_503_count": 12,
            "alert_triggered": True,
            "message": "P99 延迟达到 4820ms，超过 3000ms 阈值",
        }
    if "payment-core" in svc:
        return {
            "data_source_mode": "mock_demo",
            "service_name": service_name,
            "p50_ms": 95,
            "p95_ms": 640,
            "p99_ms": 1450,
            "slow_requests_percent": 6.8,
            "error_rate_percent": 68.5,
            "http_503_count": 1420,
            "alert_triggered": True,
            "message": "HTTP 503 错误率达 68.5% (1420 次)，服务大面积不可用",
        }
    return {
        "data_source_mode": "mock_demo",
        "service_name": service_name,
        "p50_ms": 45,
        "p95_ms": 140,
        "p99_ms": 320,
        "slow_requests_percent": 0.4,
        "error_rate_percent": 0.2,
        "http_503_count": 0,
        "alert_triggered": False,
        "message": "延迟与错误率均处于健康范围",
    }


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio", show_banner=False)
    else:
        logger.setLevel(logging.WARNING)
        mcp.run(transport="streamable-http", host="127.0.0.1", port=8004, path="/mcp",
                show_banner=False, log_level="warning", uvicorn_config={"access_log": False},
                stateless_http=True, json_response=True)
