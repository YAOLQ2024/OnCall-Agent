"""Test process reuse, multiplexing, cancellation, and crash recovery."""

import asyncio
import json
import sys

import pytest

from app.agent.pi_harness import worker_pool

_FAKE_WORKER = """
import json
import os
import sys

def send(run_id, **kwargs):
    print(json.dumps(dict(run_id=run_id, **kwargs)), flush=True)

send(None, type="_worker_ready")
for line in sys.stdin:
    request = json.loads(line)
    run_id = request["run_id"]
    if request["type"] == "abort":
        send(run_id, type="_worker_end", code=0)
    elif request["prompt"]["message"] == "crash":
        os._exit(1)
    else:
        send(run_id, type="agent_start", pid=os.getpid())
"""


@pytest.fixture
def pool_factory(tmp_path, monkeypatch):
    sdk = tmp_path / "pi-coding-agent" / "dist"
    sdk.mkdir(parents=True)
    (sdk / "index.js").touch()
    cli = sdk / "cli.js"
    cli.touch()
    worker = tmp_path / "pi_runtime" / "worker.mjs"
    worker.parent.mkdir()
    worker.write_text(_FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(worker_pool.shutil, "which", lambda command: sys.executable)
    return lambda count, slots, **kwargs: worker_pool.PiWorkerPool(tmp_path, str(cli), count, slots, **kwargs)


async def send_prompt(run, message="ok"):
    await run.send({"type": "prompt", "message": message})


@pytest.mark.asyncio
async def test_resident_slots_share_process_and_route_events(pool_factory):
    pool = pool_factory(2, 2)
    await pool.start()
    try:
        from contextlib import AsyncExitStack

        async with AsyncExitStack() as stack:
            runs = [await stack.enter_async_context(pool.checkout(str(i), {})) for i in range(4)]
            await asyncio.gather(*(send_prompt(run) for run in reversed(runs)))
            events = [json.loads(await asyncio.wait_for(run.readline(), 3)) for run in runs]
            assert [event["run_id"] for event in events] == ["0", "1", "2", "3"]
            assert events[0]["pid"] == events[2]["pid"]
            assert events[1]["pid"] == events[3]["pid"]
            assert events[0]["pid"] != events[1]["pid"]
            assert await asyncio.gather(*(run.close(settled=False) for run in runs)) == [0] * 4
            assert all(run.process.returncode is None for run in runs)
    finally:
        await pool.close()
    assert all(run.process.returncode == 0 for run in runs)


@pytest.mark.asyncio
async def test_worker_crash_fails_only_affected_runs_and_next_checkout_recovers(pool_factory):
    pool = pool_factory(2, 1)
    await pool.start()
    try:
        async with pool.checkout("crashed", {}) as first, pool.checkout("healthy", {}) as second:
            await send_prompt(second)
            await send_prompt(first, "crash")
            assert await asyncio.wait_for(first.readline(), 3) == b""
            assert await first.close(settled=False) != 0
            assert json.loads(await asyncio.wait_for(second.readline(), 3))["run_id"] == "healthy"
            assert await second.close(settled=False) == 0
        async with pool.checkout("recovered", {}) as run:
            await send_prompt(run)
            event = json.loads(await asyncio.wait_for(run.readline(), 3))
            assert event["pid"] != first.process.pid
            assert await run.close(settled=False) == 0
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_elastic_pool_expands_on_backlog_and_retires_only_idle_workers(pool_factory):
    pool = pool_factory(4, 1, min_workers=1, idle_seconds=.15)
    await pool.start()
    initial_pids = pool.worker_pids
    assert len(initial_pids) == 1
    gates = [asyncio.Event() for _ in range(4)]
    ready = asyncio.Queue()

    async def use_slot(index):
        async with pool.checkout(str(index), {}) as run:
            await send_prompt(run)
            event = json.loads(await run.readline())
            assert event["run_id"] == str(index)
            ready.put_nowait((index, run.process.pid))
            try:
                await gates[index].wait()
            finally:
                await run.close(settled=False)

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(use_slot(0))
            assert await asyncio.wait_for(ready.get(), 3) == (0, initial_pids[0])
            assert pool.worker_pids == initial_pids

            for index in range(1, 4):
                group.create_task(use_slot(index))
            launched = dict([await asyncio.wait_for(ready.get(), 3) for _ in range(3)])
            assert len(set(launched.values()) | set(initial_pids)) == 4

            gates[1].set()
            gates[2].set()
            async with asyncio.timeout(5):
                while set(pool.worker_pids) != {*initial_pids, launched[3]}:
                    await asyncio.sleep(.01)
            gates[3].set()
            async with asyncio.timeout(5):
                while pool.worker_pids != initial_pids:
                    await asyncio.sleep(.01)
            gates[0].set()
        async with pool.checkout("followup", {}) as run:
            await send_prompt(run)
            assert json.loads(await run.readline())["run_id"] == "followup"
            assert run.process.pid == initial_pids[0]
            assert await run.close(settled=False) == 0
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_worker_slot_survives_cancellation_after_queue_reservation(pool_factory):
    pool = pool_factory(1, 1)
    await pool.start()

    async def queued():
        async with pool.checkout("queued", {}):
            pytest.fail("cancelled request should never enter its worker slot")

    try:
        async with pool.checkout("first", {}):
            waiter = asyncio.create_task(queued())
            await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        async with asyncio.timeout(3):
            async with pool.checkout("next", {}) as run:
                await send_prompt(run)
                assert json.loads(await run.readline())["run_id"] == "next"
                assert await run.close(settled=False) == 0
    finally:
        await pool.close()
