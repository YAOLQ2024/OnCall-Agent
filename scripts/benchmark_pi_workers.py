"""Replay a fixed 50-alert burst against short-lived Pi or resident Pi Workers.

Use a private Linux network namespace with only loopback. The workload uses a
local SSE model stub, real Pi, both shared MCP servers and the real webhook DB.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
from contextlib import asynccontextmanager
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from loguru import logger

ROOT = Path(__file__).resolve().parents[1]
CLOCK = time.perf_counter
SECRET = "local-benchmark-only"
MODEL = "oncall-benchmark-local"
MARKER = re.compile(r"OfflineBurst_(\d+)")
CURRENT = contextvars.ContextVar("event_fingerprint")
END = int(time.time() * 1000)
TOOLS = [
    ("mcp__monitor__list_active_alerts", {"service_name": "payment-core-service"}),
    ("mcp__monitor__query_latency_metrics", {"service_name": "payment-core-service"}),
    ("mcp__cls__search_topic_by_service_name", {"service_name": "payment-core-service"}),
    ("mcp__cls__search_log", {
        "topic_id": "topic-006", "start_time": END - 3600000, "end_time": END,
        "query": "ERROR", "limit": 8,
    }),
    ("submit_diagnosis", {
        "level": "insufficient_evidence", "root_service": "", "fault_type": "",
        "alert_id": "", "evidence_ids": [], "explanation": "Offline timing benchmark.",
        "next_check": "None.",
    }),
]


def sse_response(index, cursor):
    frame = {
        "id": f"bench{index}-{cursor}", "object": "chat.completion.chunk",
        "created": int(time.time()), "model": MODEL,
    }
    name, args = TOOLS[cursor]
    delta = {"role": "assistant", "tool_calls": [{
        "index": 0, "id": f"call_bench{index}-{cursor}", "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }]}
    chunks = [
        {**frame, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**frame, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {**frame, "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
    ]
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def tree_resources(root_pid):
    """Sum active RSS and CPU ticks, including CPU of reaped children."""
    stats = {}
    children = {}
    for item in Path("/proc").iterdir():
        if not item.name.isdecimal():
            continue
        try:
            fields = (item / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        pid, ppid = int(item.name), int(fields[1])
        stats[pid] = (sum(map(int, fields[11:15])), max(0, int(fields[21])))
        children.setdefault(ppid, []).append(pid)
    pending = [root_pid]
    ticks = pages = 0
    while pending:
        pid = pending.pop()
        cpu, rss = stats[pid]
        ticks += cpu
        pages += rss
        pending.extend(children.get(pid, ()))
    return ticks / os.sysconf("SC_CLK_TCK"), pages * os.sysconf("SC_PAGE_SIZE") / 1024**2


class ResourceSampler:
    def __init__(self):
        self.pid = os.getpid()
        self.samples = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.record, daemon=True)

    def sample(self):
        self.samples.append((CLOCK(), *tree_resources(self.pid)))

    def record(self):
        while not self.done.wait(0.05):
            self.sample()

    def __enter__(self):
        self.sample()
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()
        self.sample()

    def summary(self):
        first, last = self.samples[0], self.samples[-1]
        window = 0
        peaks = []
        for end in self.samples[1:]:
            while window + 1 < len(self.samples) and end[0] - self.samples[window + 1][0] >= .25:
                window += 1
            start = self.samples[window]
            if end[0] - start[0] >= .25:
                peaks.append(100 * (end[1] - start[1]) / (end[0] - start[0]))
        return {
            "cpu_mean_pct_one_core": round(100 * (last[1] - first[1]) / (last[0] - first[0]), 1),
            "cpu_peak_250ms_pct_one_core": round(max(peaks, default=0), 1),
            "rss_idle_mib": round(first[2], 1),
            "rss_peak_mib": round(max(sample[2] for sample in self.samples), 1),
        }


def p95(values):
    ordered = sorted(values)
    return round(1000 * ordered[math.ceil(.95 * len(ordered)) - 1], 1)


async def run(args, scratch, home):
    model_app = FastAPI()
    calls = Counter()
    expected = {name for name, _ in TOOLS}
    mock_failures = []
    expected_transport = "subprocess" if args.mode == "subprocess" else "worker"

    @model_app.post("/v1/chat/completions")
    async def model(request: Request):
        body = await request.json()
        match = MARKER.search(json.dumps(body["messages"]))
        assert match and body["model"] == MODEL and body["stream"] is True
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        index = int(match.group(1))
        cursor = calls[index]
        calls[index] += 1
        visible = {tool["function"]["name"] for tool in body.get("tools", [])}
        if not expected <= visible or cursor >= len(TOOLS):
            mock_failures.append({"alert": index, "turn": cursor, "missing": sorted(expected - visible)})
            return Response("Unexpected tools or number of model turns", status_code=400)
        if args.model_delay:
            await asyncio.sleep(args.model_delay)
        return Response(sse_response(index, cursor), media_type="text/event-stream")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
    os.environ.update({
        "HOME": str(home), "ONCALL_SESSION_DB_PATH": str(scratch / "sessions.db"),
        "PI_SANDBOXES_DIR": str(scratch / "sandboxes"), "PI_BIN_PATH": args.pi_bin,
        "LLM_API_BASE": base, "LLM_API_KEY": SECRET, "LLM_MODEL": MODEL,
        "QWEN_API_BASE": base, "QWEN_API_KEY": "", "DEEPSEEK_API_BASE": base, "DEEPSEEK_API_KEY": "",
        "PI_PROVIDER_NAME": "openai-compat", "PI_EXECUTION_MODE": args.mode,
        "PI_MAX_CONCURRENCY": str(args.slots if args.mode == "subprocess" else 4),
        "PI_WORKER_COUNT": str(args.workers), "PI_WORKER_SLOTS": str(min(args.slots, 16)),
        "PI_WORKER_MIN_COUNT": "1", "PI_WORKER_IDLE_SECONDS": str(args.idle_seconds),
        "WEBHOOK_SHARED_SECRET": SECRET, "WEBHOOK_NOTIFY_URL": "",
        "ONCALL_REQUIRE_LIVE_DATA": "false", "MCP_APPROVED_REMOTE_URLS": "[]",
        "MCP_AUTO_START": "true", "MCP_CLS_TRANSPORT": "streamable-http",
        "MCP_MONITOR_TRANSPORT": "streamable-http", "MCP_SERVERS_CONFIG_PATH": str(scratch / "mcp.json"),
        "MCP_CLS_URL": "http://127.0.0.1:8003/mcp", "MCP_MONITOR_URL": "http://127.0.0.1:8004/mcp",
        "LANGSMITH_TRACING": "false", "LANGSMITH_TRACING_V2": "false", "LANGCHAIN_TRACING_V2": "false",
    })
    sys.path.insert(0, str(ROOT))
    from app.api.webhooks import router
    from app.config import config
    from app.services.builtin_mcp_service import builtin_mcp_service
    from app.services.webhook_service import webhook_service

    assert not config.pi_remote_mcp_servers() and not config.webhook_notify_url
    assert set(config.managed_builtin_mcp_ports) == {"cls", "monitor"}
    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    server = uvicorn.Server(uvicorn.Config(model_app, access_log=False, log_level="error", lifespan="off", ws="none"))
    mock_task = asyncio.create_task(server.serve(sockets=[sock]))
    gateway = FastAPI()
    gateway.include_router(router, prefix="/api")
    marks = {}
    activity = 0
    max_activity = 0

    class MeasuredSemaphore(asyncio.Semaphore):
        async def acquire(self):
            nonlocal activity, max_activity
            mark = marks[CURRENT.get()]
            mark["attempt"] = CLOCK()
            acquired = await super().acquire()
            mark["gate"] = CLOCK()
            if expected_transport == "subprocess":
                mark["slot"] = mark["gate"]
            activity += 1
            max_activity = max(max_activity, activity)
            return acquired

        def release(self):
            nonlocal activity
            activity -= 1
            super().release()

    original_run = webhook_service._run

    async def measured_run(event):
        mark = marks.setdefault(event.fingerprint, {})
        token = CURRENT.set(event.fingerprint)
        try:
            await original_run(event)
        finally:
            mark["complete"] = CLOCK()
            CURRENT.reset(token)

    service = webhook_service.aiops
    original_diagnose = service.diagnose

    async def measured_diagnose(*args, **kwargs):
        from contextlib import aclosing

        mark = marks[CURRENT.get()]
        async with aclosing(original_diagnose(*args, **kwargs)) as stream:
            async for event in stream:
                if (event.get("type") == "step_complete" and event.get("evidence_id")
                        and not event.get("is_error") and event.get("current_step") == TOOLS[0][0]):
                    mark.setdefault("evidence", CLOCK())
                if event.get("stage") == "pi_sandbox_ready":
                    mark["mode"] = event["data"]["execution_mode"]
                if event.get("type") == "error":
                    mark["error"] = event.get("message")
                yield event

    webhook_service._run = measured_run
    service.diagnose = measured_diagnose
    slots = args.slots if args.mode == "subprocess" else args.workers * args.slots
    while not server.started:
        await asyncio.sleep(.01)
    try:
        async with builtin_mcp_service, service.pi_runtime():
            service._pi_semaphore = MeasuredSemaphore(slots)
            pool = service.pi_runner.worker_pool
            initial_pids = pool.worker_pids if pool else ()
            seen_pids = set(initial_pids)
            last_released = {}
            pool_activity = max_pool_activity = 0
            if pool:
                original_checkout = pool.checkout

                @asynccontextmanager
                async def measured_checkout(*args, **kwargs):
                    nonlocal pool_activity, max_pool_activity
                    mark = marks[CURRENT.get()]
                    mark["pool_attempt"] = CLOCK()
                    pid = None
                    try:
                        async with original_checkout(*args, **kwargs) as run:
                            mark["slot"] = CLOCK()
                            pid = run.process.pid
                            seen_pids.add(pid)
                            pool_activity += 1
                            max_pool_activity = max(max_pool_activity, pool_activity)
                            yield run
                    finally:
                        if pid is not None:
                            pool_activity -= 1
                            last_released[pid] = CLOCK()

                pool.checkout = measured_checkout
            webhook_service.start()
            try:
                alerts = [{
                    "status": "firing", "fingerprint": f"benchmark-{i}",
                    "labels": {"alertname": f"OfflineBurst_{i}", "service_name": "payment-core-service",
                               "severity": "critical"}, "annotations": {"summary": "synthetic load"},
                } for i in range(args.alerts)]
                with ResourceSampler() as resources:
                    t0 = CLOCK()
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway),
                                                 base_url="http://bench", trust_env=False) as client:
                        response = await client.post("/api/webhooks/alert", json={"alerts": alerts},
                                                     headers={"Authorization": f"Bearer {SECRET}"})
                    ack = CLOCK() - t0
                    response.raise_for_status()
                    assert len(response.json()["accepted"]) == args.alerts
                    await asyncio.wait_for(asyncio.gather(*webhook_service._tasks), timeout=250)

                rows = webhook_service.database.list_webhook_events()
                completed = sum(row["status"] == "completed" and row["notify_status"] == "skipped_unconfigured"
                                for row in rows)
                output = {
                    "mode": args.mode, "workers": args.workers if pool else 0,
                    "initial_worker_pids": initial_pids, "used_worker_pids": sorted(seen_pids),
                    "model_delay_ms": args.model_delay * 1000,
                    "slots_per_worker": args.slots if pool else 0, "slots_total": slots,
                    "completed": completed, "alerts": args.alerts, "max_active_slots": max_pool_activity if pool else max_activity,
                    "calls": sum(calls.values()), "webhook_ack_ms": round(ack * 1000, 1), **resources.summary(),
                }
                modes = Counter(mark.get("mode") for mark in marks.values())
                if (completed != args.alerts or Counter(calls.values()) != {len(TOOLS): args.alerts}
                        or mock_failures or modes != {expected_transport: args.alerts}):
                    output.update(errors=[mark["error"] for mark in marks.values() if "error" in mark][:4],
                                  mock_failures=mock_failures[:4], execution_modes=dict(modes))
                    print(json.dumps(output, ensure_ascii=False), flush=True)
                    raise RuntimeError("Benchmark cohort incomplete")
                output.update(
                    p95_queue_ms=p95(mark["slot"] - t0 for mark in marks.values()),
                    p95_pre_slot_ms=p95(mark.get("pool_attempt", mark["attempt"]) - t0 for mark in marks.values()),
                    p95_semaphore_ms=p95(mark["gate"] - mark["attempt"] for mark in marks.values()),
                    p95_pool_wait_ms=p95(mark["slot"] - mark.get("pool_attempt", mark["slot"]) for mark in marks.values()),
                    p95_first_evidence_ms=p95(mark["evidence"] - t0 for mark in marks.values()),
                    p95_slot_to_evidence_ms=p95(mark["evidence"] - mark["slot"] for mark in marks.values()),
                    p95_completion_ms=p95(mark["complete"] - t0 for mark in marks.values()),
                )
                print(json.dumps(output, ensure_ascii=False), flush=True)
                if args.verify_shrink:
                    assert pool and len(initial_pids) == 1 and len(seen_pids) == args.workers
                    extra_pids = seen_pids.difference(initial_pids)
                    deadline = CLOCK() + args.idle_seconds + 10
                    retired = {}
                    while extra_pids - retired.keys():
                        now = CLOCK()
                        for pid in extra_pids - retired.keys() - set(pool.worker_pids):
                            retired[pid] = now - last_released[pid]
                        if CLOCK() > deadline:
                            raise RuntimeError("Elastic Pi Worker pool did not shrink")
                        await asyncio.sleep(min(.1, args.idle_seconds / 5))
                    assert pool.worker_pids == initial_pids
                    assert all(delay >= args.idle_seconds - .02 for delay in retired.values())
                    print(json.dumps({
                        "mode": args.mode, "idle_seconds_configured": args.idle_seconds,
                        "retired_after_idle_s": {pid: round(delay, 2) for pid, delay in retired.items()},
                        "remaining_worker_pids": pool.worker_pids,
                    }), flush=True)
            finally:
                await webhook_service.close()
    finally:
        server.should_exit = True
        await mock_task


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--mode", choices=("subprocess", "worker", "elastic"), required=True)
    cli.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    cli.add_argument("--slots", type=int, choices=range(1, 33), default=4)
    cli.add_argument("--verify-shrink", action="store_true")
    cli.add_argument("--idle-seconds", type=float, default=300)
    cli.add_argument("--model-delay", type=float, default=0)
    cli.add_argument("--alerts", type=int, choices=range(1, 51), default=50)
    cli.add_argument("--pi-bin", required=True, type=lambda value: str(Path(value).resolve(strict=True)))
    cli.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    args = cli.parse_args()
    if sys.platform != "linux" or {name for _, name in socket.if_nameindex()} != {"lo"}:
        cli.error("Run in a private Linux network namespace with only loopback")
    if args.mode != "subprocess" and args.slots > 16:
        cli.error("Worker mode permits up to 16 slots per process")
    if args.verify_shrink and (args.mode != "elastic" or args.workers < 2):
        cli.error("--verify-shrink requires elastic mode with at least two workers")
    if args.model_delay < 0 or args.idle_seconds <= 0:
        cli.error("Model delay must be nonnegative and the idle timeout must be positive")
    with tempfile.TemporaryDirectory(prefix="oncall-worker-home-") as home:
        os.chdir(home)
        with tempfile.TemporaryDirectory(prefix="oncall-worker-bench-", dir=args.scratch_parent) as scratch:
            asyncio.run(run(args, Path(scratch), Path(home)))
