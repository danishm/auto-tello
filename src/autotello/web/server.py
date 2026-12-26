"""Serves the control center page. Reachable from this computer only.

A page from another website can also open connections to 127.0.0.1, so both
WebSockets insist on our own Origin, and requests on our own Host name.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..app import ControlCenter
from ..control.loop import Refused

STATIC = Path(__file__).parent / "static"
STATUS_INTERVAL_S = 0.1
_client_ids = itertools.count(1)


def create_app(center: ControlCenter) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        await asyncio.to_thread(center.shutdown)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'"
        )
        return response

    async def accept(socket: WebSocket) -> bool:
        host = socket.headers.get("host", "")
        if socket.headers.get("origin") != f"http://{host}":
            await socket.close(code=1008)
            return False
        await socket.accept()
        return True

    @app.websocket("/ws")
    async def control(socket: WebSocket) -> None:
        if not await accept(socket):
            return
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict] = asyncio.Queue()
        source = f"browser-{next(_client_ids)}"
        unsubscribe = center.log.subscribe(
            lambda event: loop.call_soon_threadsafe(queue.put_nowait, {"type": "event", "event": event})
        )
        center.pilot_joined()
        tasks = [
            asyncio.create_task(_send(socket, queue, center)),
            asyncio.create_task(_receive(socket, center, source)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            center.pilot_left(source)
            unsubscribe()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @app.websocket("/video")
    async def video(socket: WebSocket) -> None:
        """Send one frame per request, so a slow page gets fewer frames, never older ones."""
        if not await accept(socket):
            return
        number = 0
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            while True:
                depth = await socket.receive_text() == "depth"
                number, data = await asyncio.to_thread(center.next_jpeg, number, depth=depth)
                await socket.send_bytes(data)

    app.mount("/", StaticFiles(directory=STATIC, html=True))
    return app


async def _send(socket: WebSocket, queue: asyncio.Queue, center: ControlCenter) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        await socket.send_json({"type": "history", "events": center.log.recent()[-200:]})
        while True:
            while not queue.empty():
                await socket.send_json(queue.get_nowait())
            await socket.send_json({"type": "status", **center.snapshot()})
            with contextlib.suppress(TimeoutError):
                await socket.send_json(await asyncio.wait_for(queue.get(), STATUS_INTERVAL_S))


async def _receive(socket: WebSocket, center: ControlCenter, source: str) -> None:
    quick = {"takeoff": center.take_off, "land": center.land, "emergency": center.emergency}
    quick |= {"photo": center.photo, "guard": center.toggle_guard}
    slow = {"connect": center.connect, "disconnect": center.disconnect}
    running: set[asyncio.Task] = set()

    async def in_background(action) -> None:
        with _reported(center):
            await asyncio.to_thread(action)

    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            try:
                message = await socket.receive_json()
                do = message["do"]
            except (ValueError, KeyError, TypeError):
                continue
            with _reported(center):
                if do == "sticks":
                    axes = [float(message.get(k, 0)) for k in ("side", "ahead", "up", "turn")]
                    center.sticks(source, *axes, boost=bool(message.get("boost")))
                elif do in quick:
                    quick[do]()
                elif do in slow:
                    task = asyncio.create_task(in_background(slow[do]))
                    running.add(task)  # keeps going even if this page is closed
                    task.add_done_callback(running.discard)


@contextlib.contextmanager
def _reported(center: ControlCenter):
    try:
        yield
    except Refused as error:
        center.log.emit("refused", text=str(error))
    except Exception as error:
        center.log.emit("warning", text=str(error) or type(error).__name__)
