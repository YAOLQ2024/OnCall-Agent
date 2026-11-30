"""Bounded single-host pool of resident Pi SDK processes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from collections import deque
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from loguru import logger

_FRAME_LIMIT = 4 * 1024 * 1024
_TRANSPORT_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT")


class WorkerRun:
    def __init__(self, worker: _Worker, process: asyncio.subprocess.Process, run_id: str, params: dict):
        self.worker = worker
        self.process = process
        self.run_id = run_id
        self.params = params
        self._lines: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
        self.done: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self.sent = False
        self.overflow = False

    async def send(self, command: dict[str, Any]) -> None:
        if self.done.done():
            return
        writer = self.process.stdin
        assert writer is not None
        payload = {"run_id": self.run_id, "type": command["type"]}
        if command["type"] == "prompt":
            payload.update(type="run", params=self.params, prompt=command)
            self.sent = True
        writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        await writer.drain()

    def receive(self, line: bytes) -> None:
        if self.overflow:
            return
        try:
            self._lines.put_nowait(line)
        except asyncio.QueueFull:
            self.overflow = True
            while not self._lines.empty():
                self._lines.get_nowait()
            self._lines.put_nowait(b'{"type":"response","success":false,"error":"Pi Worker output queue overflow"}\n')

    def finish(self, code: int) -> None:
        if not self.done.done():
            self.done.set_result(code)
            self.receive(b"")

    async def readline(self) -> bytes:
        if self.overflow:
            raise OSError("Pi Worker output queue overflow.")
        return await self._lines.get()

    async def close(self, settled: bool) -> int:
        try:
            if not self.sent:
                return 1
            if not settled and not self.done.done():
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.wait_for(self.send({"type": "abort"}), 0.25)
            try:
                code = await asyncio.wait_for(asyncio.shield(self.done), 2.0)
            except TimeoutError:
                await self.worker.stop(expected=self.process, force=True)
                code = 1
            return code if not self.overflow else 1
        finally:
            self.worker.runs.pop(self.run_id, None)


class _Worker:
    def __init__(self, command: list[str], cwd: Path, agent_dir: str):
        self.command = command
        self.cwd = cwd
        self.agent_dir = agent_dir
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()
        self.runs: dict[str, WorkerRun] = {}
        self.in_use = 0
        self.idle_timer: asyncio.TimerHandle | None = None

    async def start(self) -> asyncio.subprocess.Process:
        async with self.lock:
            if self.process and self.process.returncode is None and self.reader and not self.reader.done():
                return self.process
            if self.reader:
                await self.reader
            env = {key: os.environ[key] for key in _TRANSPORT_ENV if key in os.environ}
            env.update(PI_CODING_AGENT_DIR=self.agent_dir, PI_OFFLINE="1", PI_SKIP_VERSION_CHECK="1", PI_TELEMETRY="0")
            proc = await asyncio.create_subprocess_exec(
                *self.command, cwd=self.cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=_FRAME_LIMIT,
            )
            assert proc.stdout is not None
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), 30)
                if not line or json.loads(line).get("type") != "_worker_ready":
                    raise OSError("Pi Worker did not start. Check the pinned Pi SDK installation.")
            except BaseException:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                await proc.wait()
                raise
            self.process = proc
            self.reader = asyncio.create_task(self._read(proc))
            return proc

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while line := await proc.stdout.readline():
                record = json.loads(line)
                run = self.runs.get(record.get("run_id"))
                if run is None or run.process is not proc:
                    continue
                if record.get("type") == "_worker_end":
                    run.finish(int(record["code"]))
                else:
                    run.receive(line)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            logger.error("Pi Worker {} sent an invalid JSONL frame", proc.pid)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        finally:
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            for run in self.runs.values():
                if run.process is proc:
                    run.finish(1)

    async def stop(self, *, expected: asyncio.subprocess.Process | None = None, force: bool = False) -> None:
        async with self.lock:
            proc = self.process
            if proc is None or (expected is not None and proc is not expected):
                return
            if proc.stdin is not None:
                proc.stdin.close()
            if not force:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 3)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            if self.reader:
                await self.reader
            self.process = self.reader = None


class PiWorkerPool:
    def __init__(
        self, repo_root: Path, pi_binary: str, count: int, slots: int,
        *, min_workers: int | None = None, idle_seconds: float = 300,
    ):
        self._min_workers = count if min_workers is None else min_workers
        if not 1 <= self._min_workers <= count or slots < 1 or idle_seconds <= 0:
            raise ValueError("Invalid Pi Worker pool capacity or idle timeout.")
        # Pi's npm launcher can be a symlink or a .js CLI under dist/bundle.
        cli = Path(pi_binary).resolve()
        sdk = next((parent / "dist/index.js" for parent in cli.parents
                    if parent.name == "pi-coding-agent" and (parent / "dist/index.js").is_file()), None)
        node = shutil.which("node")
        if node is None or sdk is None:
            raise FileNotFoundError("Pi Worker requires Node.js and the pinned Pi npm installation.")
        command = [node, str(repo_root / "pi_runtime/worker.mjs"), str(sdk), str(slots)]
        self._isolated_agent_dir = tempfile.TemporaryDirectory(prefix="oncall-pi-worker-")
        self._workers = [_Worker(command, repo_root, self._isolated_agent_dir.name) for _ in range(count)]
        self._base_workers = self._workers[:self._min_workers]
        self._slots = slots
        self._idle_seconds = idle_seconds
        self._ready: list[_Worker] = []
        self._starting: set[_Worker] = set()
        self._stopping: set[_Worker] = set()
        self._waiters: deque[asyncio.Future[_Worker]] = deque()
        self._tasks: set[asyncio.Task[None]] = set()
        self._retry: asyncio.TimerHandle | None = None
        self._closing = False

    @property
    def worker_pids(self) -> tuple[int, ...]:
        return tuple(
            worker.process.pid for worker in self._workers
            if worker.process is not None and worker.process.returncode is None
        )

    async def start(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                for worker in self._base_workers:
                    group.create_task(worker.start())
        except BaseException:
            await self.close()
            raise
        self._ready.extend(self._base_workers)

    def _track(self, operation: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(operation)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_idle(self, worker: _Worker) -> None:
        if self._closing or worker in self._base_workers or worker.in_use or worker.idle_timer is not None:
            return
        worker.idle_timer = asyncio.get_running_loop().call_later(
            self._idle_seconds, self._retire_if_idle, worker,
        )

    def _retire_if_idle(self, worker: _Worker) -> None:
        worker.idle_timer = None
        if self._closing or worker.in_use:
            return
        self._ready.remove(worker)
        self._stopping.add(worker)
        self._track(self._stop_extra(worker))

    async def _stop_extra(self, worker: _Worker) -> None:
        try:
            pid = worker.process.pid if worker.process else None
            await worker.stop()
            logger.info("Idle Pi Worker {} retired", pid)
        finally:
            self._stopping.discard(worker)
            self._dispatch()

    def _retry_expansion(self) -> None:
        self._retry = None
        self._dispatch()

    async def _start_extra(self, worker: _Worker) -> None:
        try:
            process = await worker.start()
        except (OSError, ValueError, TimeoutError) as exc:
            logger.warning("Pi Worker expansion failed ({}), retrying while capacity is needed", type(exc).__name__)
            if not self._closing and self._retry is None:
                self._retry = asyncio.get_running_loop().call_later(1, self._retry_expansion)
        else:
            if not self._closing:
                self._ready.append(worker)
                self._schedule_idle(worker)
                logger.info("Pi Worker {} added to the pool", process.pid)
        finally:
            self._starting.discard(worker)
            self._dispatch()

    def _dispatch(self) -> None:
        # Reservation, release and retirement all run on the same event loop.
        if self._closing:
            return
        while self._waiters:
            if self._waiters[0].cancelled():
                self._waiters.popleft()
                continue
            worker = min(self._ready, key=lambda item: item.in_use, default=None)
            if worker is None or worker.in_use >= self._slots:
                break
            if worker.idle_timer is not None:
                worker.idle_timer.cancel()
                worker.idle_timer = None
            worker.in_use += 1
            self._waiters.popleft().set_result(worker)

        waiting = sum(not waiter.cancelled() for waiter in self._waiters)
        if not waiting or self._retry is not None:
            return
        needed = (waiting + self._slots - 1) // self._slots - len(self._starting)
        for worker in self._workers:
            if needed <= 0:
                break
            if worker not in self._ready and worker not in self._starting and worker not in self._stopping:
                self._starting.add(worker)
                self._track(self._start_extra(worker))
                needed -= 1

    async def close(self) -> None:
        self._closing = True
        if self._retry is not None:
            self._retry.cancel()
        for worker in self._workers:
            if worker.idle_timer is not None:
                worker.idle_timer.cancel()
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_exception(OSError("Pi Worker pool is closing."))
        try:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await asyncio.gather(*(worker.stop() for worker in self._workers))
        finally:
            self._isolated_agent_dir.cleanup()

    @contextlib.asynccontextmanager
    async def checkout(self, run_id: str, params: dict):
        if self._closing:
            raise OSError("Pi Worker pool is closing.")
        waiter: asyncio.Future[_Worker] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        self._dispatch()
        worker = None
        try:
            worker = await waiter
            if self._closing:
                raise OSError("Pi Worker pool is closing.")
            process = await worker.start()
            if self._closing:
                raise OSError("Pi Worker pool is closing.")
            run = WorkerRun(worker, process, run_id, params)
            worker.runs[run_id] = run
            yield run
        finally:
            # Cancellation can race with a successful reservation.
            if worker is None and waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                worker = waiter.result()
            if worker is not None:
                worker.in_use -= 1
                self._schedule_idle(worker)
            else:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)
            self._dispatch()
