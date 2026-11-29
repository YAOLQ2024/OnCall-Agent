"""Own the loopback HTTP MCP processes for the gateway's lifetime."""

import asyncio
from contextlib import suppress
import os
from pathlib import Path
import sys

from loguru import logger

from app.config import Settings, config

_ROOT = Path(__file__).resolve().parents[2]


async def _listening(port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout=0.2)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()


class BuiltinMCPService:
    def __init__(self, settings: Settings = config):
        self.settings = settings
        self._tasks: list[asyncio.Task] = []

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def start(self) -> None:
        if self._tasks:
            return
        ports = self.settings.managed_builtin_mcp_ports
        if self.settings.oncall_require_live_data:
            occupied = [port for port in ports.values() if await _listening(port)]
            if occupied:
                raise RuntimeError(
                    f"严格实时模式下内置 MCP 端口已被占用：{occupied}。外部托管请配置 MCP_AUTO_START=false。"
                )
        ready = []
        for name, port in ports.items():
            listening = asyncio.Event()
            ready.append(listening)
            self._tasks.append(asyncio.create_task(self._supervise(name, port, listening), name=f"builtin-mcp-{name}"))
        if ready:
            try:
                await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready)),
                                       timeout=self.settings.mcp_discovery_timeout)
            except TimeoutError:
                logger.warning("内置共享 MCP 启动尚未就绪，后台继续重试。")
            except asyncio.CancelledError:
                await self.close()
                raise

    async def close(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _supervise(self, name: str, port: int, ready: asyncio.Event) -> None:
        environment = {
            key: value for key, value in os.environ.items()
            if key in {"PATH", "HOME", "USERPROFILE", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR"}
        }
        environment["ONCALL_REQUIRE_LIVE_DATA"] = str(self.settings.oncall_require_live_data).lower()
        while True:
            if await _listening(port):
                # An existing listener is operator-owned. Never terminate it.
                ready.set()
                await asyncio.sleep(1)
                continue
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-u", str(_ROOT / "mcp_servers" / f"{name}_server.py"),
                    env=environment, cwd=_ROOT, stdin=asyncio.subprocess.DEVNULL,
                )
            except OSError as error:
                logger.warning("共享 MCP 服务 {} 启动失败，将重试：{}", name, error)
                await asyncio.sleep(1)
                continue
            try:
                async with asyncio.timeout(self.settings.mcp_discovery_timeout):
                    while process.returncode is None:
                        if await _listening(port):
                            ready.set()
                            break
                        await asyncio.sleep(0.05)
                await process.wait()
                logger.warning("共享 MCP 服务 {} 已退出，将重启（exit={}）。", name, process.returncode)
            except TimeoutError:
                logger.warning("共享 MCP 服务 {} 启动超时，将重启。", name)
            finally:
                await _stop(process)
            await asyncio.sleep(1)


builtin_mcp_service = BuiltinMCPService()
