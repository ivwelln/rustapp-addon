"""Optional URLSession transport for the macOS pilot collector."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2

from app.clients.rustapp.exceptions import RustAppTransportError


class MacOSTransport(httpx2.AsyncBaseTransport):
    def __init__(self, executable: Path, *, timeout: float) -> None:
        self.executable = executable
        self.timeout = timeout

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET":
            raise httpx2.UnsupportedProtocol("URLSession transport only supports GET")
        payload = json.dumps(
            {
                "url": str(request.url),
                "authorization": request.headers["authorization"],
                "projectID": request.headers["project-id"],
                "accept": request.headers["accept"],
                "timeout": self.timeout,
            }
        ).encode()
        try:
            process = await asyncio.create_subprocess_exec(
                self.executable,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise httpx2.TransportError("Не удалось запустить URLSession") from None
        try:
            output, _ = await process.communicate(payload)
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise

        header, separator, body = output.partition(b"\n")
        try:
            result = json.loads(header) if separator and process.returncode == 0 else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        if result.get("errorCode") == -1001:
            raise httpx2.ReadTimeout("URLSession timed out")
        status = result.get("status")
        if type(status) is not int:
            raise httpx2.TransportError("URLSession не вернул HTTP-ответ")
        headers = {}
        for key, name in (("retryAfter", "Retry-After"), ("contentType", "Content-Type")):
            if value := result.get(key):
                headers[name] = value
        return httpx2.Response(status, headers=headers, content=body)


@asynccontextmanager
async def open_macos_transport(*, request_timeout: float) -> AsyncIterator[MacOSTransport]:
    if sys.platform != "darwin":
        raise RustAppTransportError("Транспорт URLSession доступен в macOS.")
    with TemporaryDirectory(prefix="rustapp-urlsession-") as temporary:
        directory = Path(temporary)
        executable = directory / "urlsession"
        try:
            compiler = await asyncio.create_subprocess_exec(
                "/usr/bin/swiftc",
                "-module-cache-path",
                directory / "modules",
                "-o",
                executable,
                Path(__file__).with_suffix(".swift"),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise RustAppTransportError("Не удалось запустить компилятор Swift.") from None
        _, error = await compiler.communicate()
        if compiler.returncode != 0:
            detail = error.decode(errors="replace").splitlines()
            message = detail[0] if detail else "неизвестная ошибка"
            raise RustAppTransportError(f"Не удалось собрать клиент URLSession: {message}")
        yield MacOSTransport(executable, timeout=request_timeout)
