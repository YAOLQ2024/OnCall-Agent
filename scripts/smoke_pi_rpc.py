"""M0 真实 Pi Agent RPC 冒烟脚本。

用法：
    /home/xhq/.venvs/oncall-agent/bin/python scripts/smoke_pi_rpc.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]


def resolve_pi_binary(configured: str) -> str:
    candidates = [
        configured,
        str(REPO_ROOT / "pi_runtime" / "node_modules" / ".bin" / "pi"),
        "/home/xhq/.pi-runtime/node_modules/.bin/pi",
        shutil.which("pi") or "",
    ]
    for item in candidates:
        if item and Path(item).exists():
            return item
    raise FileNotFoundError("未找到 pi 可执行文件，请检查 PI_BIN_PATH 或 pi_runtime 安装状态。")


def main() -> int:
    load_dotenv(REPO_ROOT / ".env", override=False)

    provider = os.getenv("PI_PROVIDER_NAME", "qwen-maas")
    model = os.getenv("PI_FAST_MODEL", "deepseek-v4.1-flash")
    agent_dir = Path(os.getenv("PI_AGENT_DIR", ".pi/agent"))
    if not agent_dir.is_absolute():
        agent_dir = (REPO_ROOT / agent_dir).resolve()

    pi_bin = resolve_pi_binary(os.getenv("PI_BIN_PATH", ""))

    env = os.environ.copy()
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    if not env.get("QWEN_API_KEY"):
        print("ERROR: QWEN_API_KEY 未设置", file=sys.stderr)
        return 1

    cmd = [
        pi_bin,
        "--mode", "rpc",
        "--provider", provider,
        "--model", model,
        "--no-session",
        "--no-extensions",
        "--no-skills",
        "--no-mcp",
        "--no-tools",
        "--no-context-files",
        "--offline",
    ]

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    prompt_cmd = {
        "id": "smoke-1",
        "type": "prompt",
        "message": "Reply with exactly one token: PI_RPC_OK",
    }
    proc.stdin.write(json.dumps(prompt_cmd, ensure_ascii=False).encode("utf-8") + b"\n")
    proc.stdin.flush()

    event_types: list[str] = []
    text_chunks: list[str] = []
    prompt_ack = None
    settled = False
    error_messages: list[str] = []

    try:
        while True:
            if time.perf_counter() - t0 > 35:
                error_messages.append("Timeout waiting for agent_settled (35s)")
                break
            raw_line = proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace").strip()
            if not line:
                continue
            record = json.loads(line)
            rtype = record.get("type", "unknown")
            if rtype not in event_types:
                event_types.append(rtype)

            if rtype == "response":
                if record.get("id") == "smoke-1":
                    prompt_ack = record
                    if not record.get("success"):
                        error_messages.append(f"prompt failed: {record.get('error')}")
                        break
            elif rtype == "message_update":
                ev = record.get("assistantMessageEvent") or {}
                if ev.get("type") == "text_delta":
                    text_chunks.append(ev.get("delta", ""))
                elif ev.get("type") == "error":
                    error_messages.append(str(ev))
            elif rtype == "message_end":
                msg = record.get("message") or {}
                if msg.get("stopReason") == "error" or msg.get("errorMessage"):
                    error_messages.append(msg.get("errorMessage") or "message_end error")
            elif rtype == "agent_settled":
                settled = True
                break
    finally:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)

    stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    print(f"pi_bin={pi_bin}")
    print(f"provider={provider} model={model} elapsed_ms={elapsed_ms} settled={settled}")
    print(f"prompt_ack={json.dumps(prompt_ack, ensure_ascii=False)}")
    print(f"observed_event_types={event_types}")
    print(f"assistant_text={''.join(text_chunks).strip()!r}")
    if stderr_text:
        print(f"stderr={stderr_text}")
    if error_messages:
        print(f"errors={error_messages}", file=sys.stderr)
        return 1
    return 0 if settled and "".join(text_chunks).strip() else 1


if __name__ == "__main__":
    raise SystemExit(main())
