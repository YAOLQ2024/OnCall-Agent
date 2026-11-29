"""腾讯云 CLS (Cloud Log Service) MCP Server

本地实现的 CLS 日志与链路追踪 MCP Server，提供：
- 主题检索与时间窗口获取
- 服务日志查询（生成 >14KB 含噪生产窗口日志，或从 ONCALL_EVAL_FIXTURE_DIR 加载真实开源数据集日志）
- 跨服务 TraceID 分布式链路查询 (search_by_trace_id)
"""

import functools
import json
import logging
import os
import sys
from datetime import datetime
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
logger = logging.getLogger("CLS_MCP_Server")

mcp = FastMCP("CLS")
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


def log_tool_call(func):
    """装饰器：记录工具调用日志到 stderr，包括方法名、参数和执行状态。"""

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
    """生产模式开关：开启后禁止降级到内置模拟日志数据（fail-closed）。"""
    return (os.environ.get("ONCALL_REQUIRE_LIVE_DATA") or "").strip().lower() in {"1", "true", "yes"}


def _live_data_unavailable(tool_name: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "data_source_mode": "live_unavailable",
        "error": (
            f"LIVE_DATA_REQUIRED: '{tool_name}' 未接入生产实时 CLS 日志数据源且已启用 ONCALL_REQUIRE_LIVE_DATA=true，"
            "拒绝返回内置模拟日志（fail-closed）。"
        ),
    }
    if extra:
        payload.update(extra)
    return payload


def _load_cls_fixture() -> Optional[Dict[str, Any]]:
    """当设置 ONCALL_EVAL_FIXTURE_DIR 时，动态读取 cls.json 评测夹具。"""
    fixture_dir = (os.environ.get("ONCALL_EVAL_FIXTURE_DIR") or "").strip()
    if not fixture_dir:
        return None
    target = Path(fixture_dir) / "cls.json"
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"读取 CLS 评测夹具失败 ({target}): {exc}")
        return None


_MOCK_TOPICS: List[Dict[str, Any]] = [
    {
        "topic_id": "topic-001",
        "topic_name": "数据同步服务日志",
        "service_name": "data-sync-service",
        "region_code": "ap-beijing",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 1280,
        "description": "data-sync-service 全量运行与应用流水日志",
    },
    {
        "topic_id": "topic-002",
        "topic_name": "数据同步服务错误日志",
        "service_name": "data-sync-service",
        "region_code": "ap-beijing",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 64,
        "description": "data-sync-service 错误汇总日志",
    },
    {
        "topic_id": "topic-003",
        "topic_name": "API网关服务日志",
        "service_name": "api-gateway-service",
        "region_code": "ap-shanghai",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 2140,
        "description": "api-gateway-service 访问、连接池与下游慢请求日志",
    },
    {
        "topic_id": "topic-004",
        "topic_name": "订单处理服务JVM日志",
        "service_name": "order-worker-service",
        "region_code": "ap-beijing",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 980,
        "description": "order-worker-service Heap、Full GC 与缓存运行时日志",
    },
    {
        "topic_id": "topic-005",
        "topic_name": "日志采集节点系统日志",
        "service_name": "log-collector-node-02",
        "region_code": "ap-guangzhou",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 760,
        "description": "log-collector-node-02 磁盘挂载、logrotate 与系统事件日志",
    },
    {
        "topic_id": "topic-006",
        "topic_name": "支付核心服务错误日志",
        "service_name": "payment-core-service",
        "region_code": "ap-shanghai",
        "create_time": "2025-06-01 10:00:00",
        "log_count": 1540,
        "description": "payment-core-service 上下游调用与发布配置报错日志",
    },
]


_TOPIC_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "topic-001": {
        "routine_prefix": "SyncHeartbeat batch_window=60s status=ok queue_depth=12 host=data-sync-worker-03",
        "critical_events": [
            {
                "level": "WARN",
                "message": "thread=sync-worker-7 batch_id=batch-20261127-99 CPU=96.4% slow payload parsing detected trace_id=tr-cpu-8801",
            },
            {
                "level": "ERROR",
                "message": "SyncBatchWorker RegexCatastrophicBacktracking on payload_parser rule='(a+)+$' batch_id=batch-20261127-99 trace_id=tr-cpu-8801",
            },
            {
                "level": "ERROR",
                "message": "SyncBatchWorker infinite retry loop triggered attempt=418 thread=sync-worker-7 CPU=99.2% trace_id=tr-cpu-8801",
            },
        ],
    },
    "topic-002": {
        "routine_prefix": "ErrorDigestAggregator polling window=60s shard=04 host=data-sync-worker-03",
        "critical_events": [
            {
                "level": "ERROR",
                "message": "Root cause summary: RegexCatastrophicBacktracking in SyncBatchWorker caused CPU=99.2% infinite retry trace_id=tr-cpu-8801",
            },
        ],
    },
    "topic-003": {
        "routine_prefix": "AccessLog path=/api/v2/inventory/check status=200 latency_ms=38 upstream=inventory-service",
        "critical_events": [
            {
                "level": "WARN",
                "message": "slow_query=true response_time=4820ms path=/api/v2/inventory/batch upstream=inventory-db-primary trace_id=tr-slow-7712",
            },
            {
                "level": "ERROR",
                "message": "HikariPool-1 - Connection is not available, request timed out after 3001ms trace_id=tr-slow-7712",
            },
            {
                "level": "ERROR",
                "message": "Full table scan detected on table=inventory_items (rows_examined=4200000, missing index idx_sku_warehouse) trace_id=tr-slow-7712",
            },
        ],
    },
    "topic-004": {
        "routine_prefix": "OrderWorkerHeartbeat consumer_lag=4 processed_orders=128 host=order-worker-pod-7b9d",
        "critical_events": [
            {
                "level": "WARN",
                "message": "GC pause Full GC (Ergonomics) 7980M->7976M(8192M) 2.91s heap utilization=93.8% trace_id=tr-oom-4420",
            },
            {
                "level": "ERROR",
                "message": "ExportReportCache ConcurrentHashMap entries=1840000 (unbounded cache with no TTL or maxSize eviction) trace_id=tr-oom-4420",
            },
            {
                "level": "FATAL",
                "message": "java.lang.OutOfMemoryError: Java heap space at ExportReportCache.put(ExportReportCache.java:142) trace_id=tr-oom-4420",
            },
        ],
    },
    "topic-005": {
        "routine_prefix": "LogCollectorAgent shipped_bytes=1048576 destination=cls-ap-guangzhou host=log-collector-node-02",
        "critical_events": [
            {
                "level": "WARN",
                "message": "logrotate skipped /var/log/app/debug-dump.log (size=48.2GB, open handle held by collector debug mode)",
            },
            {
                "level": "ERROR",
                "message": "IOException: No space left on device mount=/var/log usage=95.4% file=/var/log/app/debug-dump.log",
            },
        ],
    },
    "topic-006": {
        "routine_prefix": "PaymentHealthCheck instance=payment-core-pod-v2142 region=ap-shanghai result=ok",
        "critical_events": [
            {
                "level": "ERROR",
                "message": "Release v2.14.3 loaded REDIS_HOST=redis-session-cluster-typo:6379 from updated configMap trace_id=tr-pay-5503",
            },
            {
                "level": "ERROR",
                "message": "Connection refused to redis-session-cluster-typo:6379 (UnknownHost / ECONNREFUSED) trace_id=tr-pay-5503",
            },
            {
                "level": "FATAL",
                "message": "HTTP 503 Service Unavailable circuit_breaker=OPEN error_rate=68.5% release=v2.14.3 trace_id=tr-pay-5503",
            },
        ],
    },
}


_TRACE_FIXTURES: Dict[str, Dict[str, Any]] = {
    "tr-cpu-8801": {
        "trace_id": "tr-cpu-8801",
        "root_service": "data-sync-service",
        "status": "error",
        "total_duration_ms": 18420,
        "spans": [
            {"service": "scheduler-cron", "operation": "triggerBatch", "duration_ms": 14, "status": "ok"},
            {
                "service": "data-sync-service",
                "operation": "SyncBatchWorker.parsePayload",
                "duration_ms": 18406,
                "status": "error",
                "detail": "RegexCatastrophicBacktracking on malformed record in batch-20261127-99; sync-worker-7 pinned at CPU=99.2%",
            },
        ],
    },
    "tr-slow-7712": {
        "trace_id": "tr-slow-7712",
        "root_service": "api-gateway-service",
        "status": "timeout",
        "total_duration_ms": 4820,
        "spans": [
            {"service": "api-gateway-service", "operation": "POST /api/v2/inventory/batch", "duration_ms": 4820, "status": "slow"},
            {
                "service": "inventory-service",
                "operation": "HikariPool-1.getConnection",
                "duration_ms": 3001,
                "status": "error",
                "detail": "Connection is not available; upstream inventory-db-primary blocked by full table scan on inventory_items (missing idx_sku_warehouse)",
            },
        ],
    },
    "tr-oom-4420": {
        "trace_id": "tr-oom-4420",
        "root_service": "order-worker-service",
        "status": "error",
        "total_duration_ms": 9140,
        "spans": [
            {"service": "order-api", "operation": "enqueueExportReport", "duration_ms": 22, "status": "ok"},
            {
                "service": "order-worker-service",
                "operation": "ExportReportCache.put",
                "duration_ms": 9118,
                "status": "error",
                "detail": "java.lang.OutOfMemoryError: Java heap space; ConcurrentHashMap holds 1840000 unbounded entries",
            },
        ],
    },
    "tr-pay-5503": {
        "trace_id": "tr-pay-5503",
        "root_service": "payment-core-service",
        "status": "error",
        "total_duration_ms": 612,
        "spans": [
            {"service": "api-gateway-service", "operation": "POST /api/v1/pay/confirm", "duration_ms": 612, "status": "error_503"},
            {
                "service": "payment-core-service",
                "operation": "SessionCacheClient.connect",
                "duration_ms": 598,
                "status": "error",
                "detail": "Connection refused to redis-session-cluster-typo:6379 introduced in release=v2.14.3; circuit_breaker=OPEN",
            },
        ],
    },
}


def _matches_query(entry: Dict[str, Any], query: Optional[str]) -> bool:
    if not query or not query.strip():
        return True
    q = query.strip()
    if q == "*":
        return True
    if "OR" in q:
        return any(_matches_query(entry, part) for part in q.split("OR"))
    level = str(entry.get("level", "")).lower()
    msg = str(entry.get("message", "")).lower()
    container = str(entry.get("container_name", "")).lower()
    ql = q.lower()
    if ql.startswith("level:"):
        target = ql.split(":", 1)[1].strip()
        return level == target
    if ql.startswith("message:"):
        target = ql.split(":", 1)[1].strip()
        return target in msg
    return ql in level or ql in msg or ql in container


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def get_current_timestamp() -> int:
    """获取当前时间戳（以毫秒为单位），用于计算 search_log 的 start_time/end_time。"""
    fixture = _load_cls_fixture()
    if fixture is not None and fixture.get("end_time_ms"):
        return int(fixture["end_time_ms"])
    return int(datetime.now().timestamp() * 1000)


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def get_region_code_by_name(region_name: str) -> Dict[str, Any]:
    """根据地区名称搜索对应的地区参数（北京、上海、广州）。"""
    region_mapping = {
        "北京": {"region_code": "ap-beijing", "region_name": "北京", "available": True},
        "上海": {"region_code": "ap-shanghai", "region_name": "上海", "available": True},
        "广州": {"region_code": "ap-guangzhou", "region_name": "广州", "available": True},
    }
    result = region_mapping.get(region_name)
    if result:
        return result
    return {
        "region_code": None,
        "region_name": region_name,
        "available": False,
        "error": f"未找到地区: {region_name}",
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def get_topic_info_by_name(topic_name: str, region_code: Optional[str] = None) -> Dict[str, Any]:
    """根据主题名称搜索相关的主题信息。"""
    fixture = _load_cls_fixture()
    if fixture is None and _require_live_data_enabled():
        return _live_data_unavailable("get_topic_info_by_name", {"topic_id": None, "topic_name": topic_name})
    mode = "eval_fixture" if fixture is not None else "mock_demo"
    topics = (fixture.get("topics") or []) if fixture is not None else _MOCK_TOPICS
    for topic in topics:
        if topic.get("topic_name") == topic_name:
            if region_code is None or topic.get("region_code") == region_code:
                return {"data_source_mode": mode, **topic}
    return {
        "data_source_mode": mode,
        "topic_id": None,
        "topic_name": topic_name,
        "region_code": region_code,
        "error": f"未找到主题: {topic_name}",
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def search_topic_by_service_name(
    service_name: str,
    region_code: Optional[str] = None,
    fuzzy: bool = True,
) -> Dict[str, Any]:
    """根据服务名称搜索相关的日志主题信息，支持模糊搜索；传入 'cluster' 或空串可列出所有主题。"""
    fixture = _load_cls_fixture()
    if fixture is None and _require_live_data_enabled():
        return _live_data_unavailable("search_topic_by_service_name", {"total": 0, "topics": []})
    mode = "eval_fixture" if fixture is not None else "mock_demo"
    topics = (fixture.get("topics") or []) if fixture is not None else _MOCK_TOPICS
    matched_topics = []
    q = (service_name or "").strip().lower()
    for topic in topics:
        if region_code and topic.get("region_code") != region_code:
            continue
        topic_service_name = str(topic.get("service_name", ""))
        tsl = topic_service_name.lower()
        if not q or q in ("*", "all"):
            matched_topics.append(topic)
        elif fuzzy:
            if q in tsl or tsl in q or q in str(topic.get("topic_id", "")).lower():
                matched_topics.append(topic)
        elif topic_service_name == service_name:
            matched_topics.append(topic)

    available_topics = [
        {"topic_id": t.get("topic_id"), "service_name": t.get("service_name")}
        for t in topics
    ]
    return {
        "data_source_mode": mode,
        "total": len(matched_topics),
        "topics": matched_topics,
        "query": {"service_name": service_name, "region_code": region_code, "fuzzy": fuzzy},
        "available_topics": available_topics if not matched_topics else None,
        "message": (
            f"找到 {len(matched_topics)} 个匹配的日志主题"
            if matched_topics
            else f"未找到服务 '{service_name}' 的日志主题，可用主题见 available_topics"
        ),
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def search_log(
    topic_id: str,
    start_time: int,
    end_time: int,
    query: Optional[str] = None,
    limit: int = 120,
) -> Dict[str, Any]:
    """基于 topic_id 与毫秒时间范围检索服务日志。当未指定窄过滤条件时返回含噪生产窗口日志。"""
    fixture = _load_cls_fixture()
    if fixture is not None:
        logs_by_topic = fixture.get("logs_by_topic") or {}
        if topic_id not in logs_by_topic:
            return {
                "topic_id": topic_id,
                "start_time": start_time,
                "end_time": end_time,
                "query": query,
                "limit": limit,
                "total": 0,
                "logs": [],
                "took_ms": 0,
                "error": f"主题不存在: {topic_id}",
                "available_topic_ids": sorted(logs_by_topic.keys()),
                "message": f"错误: 未找到主题 {topic_id}，请参考 available_topic_ids",
            }
        raw_entries = logs_by_topic.get(topic_id) or []
        filtered = [entry for entry in raw_entries if _matches_query(entry, query)]
        sliced = filtered[: max(1, min(limit, 500))]
        return {
            "data_source_mode": "eval_fixture",
            "topic_id": topic_id,
            "start_time": start_time,
            "end_time": end_time,
            "query": query,
            "limit": limit,
            "total": len(sliced),
            "logs": sliced,
            "took_ms": 36,
            "message": f"成功查询 {len(sliced)} 条日志",
        }

    if _require_live_data_enabled():
        return _live_data_unavailable(
            "search_log",
            {"topic_id": topic_id, "start_time": start_time, "end_time": end_time, "total": 0, "logs": []},
        )

    scenario = _TOPIC_SCENARIOS.get(topic_id)
    if scenario is None:
        return {
            "topic_id": topic_id,
            "start_time": start_time,
            "end_time": end_time,
            "query": query,
            "limit": limit,
            "total": 0,
            "logs": [],
            "took_ms": 0,
            "error": f"主题不存在: {topic_id}",
            "message": f"错误: 未找到主题 {topic_id}，请检查 topic_id 是否正确",
        }

    target_count = 12 if topic_id == "topic-002" else max(12, min(limit, 118))
    base_ms = max(start_time, end_time - target_count * 10_000)
    critical_events: List[Dict[str, str]] = scenario["critical_events"]
    critical_start = max(1, target_count - len(critical_events) - 6)

    logs: List[Dict[str, str]] = []
    for idx in range(target_count):
        ts_str = datetime.fromtimestamp((base_ms + idx * 10_000) / 1000).strftime("%Y-%m-%d %H:%M:%S")
        crit_offset = idx - critical_start
        if 0 <= crit_offset < len(critical_events):
            ev = critical_events[crit_offset]
            entry = {"timestamp": ts_str, "level": ev["level"], "message": ev["message"]}
        else:
            entry = {
                "timestamp": ts_str,
                "level": "INFO",
                "message": f"{scenario['routine_prefix']} seq={idx:04d} elapsed_ms={11 + (idx % 17)}",
            }
        if _matches_query(entry, query):
            logs.append(entry)

    return {
        "data_source_mode": "mock_demo",
        "topic_id": topic_id,
        "start_time": start_time,
        "end_time": end_time,
        "query": query,
        "limit": limit,
        "total": len(logs),
        "logs": logs,
        "took_ms": 48,
        "message": f"成功查询 {len(logs)} 条应用日志",
    }


@mcp.tool(annotations=_READ_ONLY)
@log_tool_call
def search_by_trace_id(trace_id: str) -> Dict[str, Any]:
    """根据分布式链路 trace_id 查询跨服务调用耗时与异常根因细节。"""
    key = (trace_id or "").strip()
    fixture = _load_cls_fixture()
    if fixture is not None:
        traces = fixture.get("traces") or {}
        hit = traces.get(key)
        if hit is not None:
            return {"data_source_mode": "eval_fixture", "found": True, **hit}
        return {
            "data_source_mode": "eval_fixture",
            "found": False,
            "trace_id": key,
            "spans": [],
            "message": f"未找到 trace_id={key} 的链路记录",
        }

    if _require_live_data_enabled():
        return _live_data_unavailable("search_by_trace_id", {"found": False, "trace_id": key, "spans": []})

    default_hit = _TRACE_FIXTURES.get(key)
    if default_hit is None:
        return {
            "data_source_mode": "mock_demo",
            "found": False,
            "trace_id": key,
            "spans": [],
            "message": f"未找到 trace_id={key} 的链路记录",
        }
    return {"data_source_mode": "mock_demo", "found": True, **default_hit}


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio", show_banner=False)
    else:
        logger.setLevel(logging.WARNING)
        mcp.run(transport="streamable-http", host="127.0.0.1", port=8003, path="/mcp",
                show_banner=False, log_level="warning", uvicorn_config={"access_log": False},
                stateless_http=True, json_response=True)
