"""Web UI: a browser front end that requests folder reports from the orchestrator.

The browser only talks to this server. It calls the orchestrator over A2A on
the server side, so the inter-agent API key never reaches the browser, and
relays progress to the page as Server-Sent Events:

    GET /api/reports/stream?folder_id=123   ->  event: progress | report | failed
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any

import httpx
from sse_starlette import EventSourceResponse, ServerSentEvent
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .agents.validation import require_box_id
from .client import ProgressEvent, stream_folder
from .config import Settings
from .errors import InvalidRequestError, RemoteAgentError
from .models import FolderReport
from .protocol import RemoteAgent

logger = logging.getLogger(__name__)

_STATIC = files("invoice_agents") / "static"
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_SECURITY_HEADERS = [
    (b"content-security-policy", _CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
]


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"].extend(_SECURITY_HEADERS)
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


class BasicAuthMiddleware:
    def __init__(self, app: ASGIApp, credentials: str) -> None:
        self.app = app
        self._expected = b"Basic " + base64.b64encode(credentials.encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != "/healthz":
            supplied = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self._expected):
                response = Response(
                    "Authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Invoice reports"'},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _sse(event: str, data: dict[str, Any]) -> ServerSentEvent:
    return ServerSentEvent(data=json.dumps(data), event=event)


def create_ui_app(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> Starlette:
    orchestrator = RemoteAgent(
        "InvoiceOrchestrator", settings.orchestrator_url, settings, transport=transport
    )
    slots = asyncio.Semaphore(settings.ui_max_concurrent_runs)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await orchestrator.aclose()

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse((_STATIC / "index.html").read_text(encoding="utf-8"))

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    async def status(_: Request) -> JSONResponse:
        return JSONResponse({"orchestrator": await orchestrator.healthy()})

    async def stream_report(request: Request) -> Response:
        try:
            folder_id = require_box_id(request.query_params.get("folder_id", ""), "folder_id")
        except InvalidRequestError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if slots.locked():
            return JSONResponse(
                {"error": "Too many reports running; try again shortly."}, status_code=429
            )

        async def events() -> AsyncIterator[ServerSentEvent]:
            async with slots:
                logger.info("UI report requested", extra={"folder_id": folder_id})
                try:
                    async for item in stream_folder(orchestrator, folder_id=folder_id):
                        if isinstance(item, ProgressEvent):
                            yield _sse(
                                "progress",
                                {
                                    "stage": item.stage,
                                    "done": item.done,
                                    "total": item.total,
                                    "label": item.label,
                                },
                            )
                        elif isinstance(item, FolderReport):
                            yield _sse(
                                "report",
                                {"report": item.model_dump(mode="json"), "text": item.render()},
                            )
                except RemoteAgentError as exc:
                    logger.warning("UI report failed: %s", exc, extra={"folder_id": folder_id})
                    yield _sse("failed", {"message": str(exc)})
                except Exception:
                    logger.exception("UI report crashed", extra={"folder_id": folder_id})
                    yield _sse(
                        "failed", {"message": "Unexpected error while generating the report."}
                    )

        return EventSourceResponse(events(), ping=15, headers={"Cache-Control": "no-store"})

    app = Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
            Route("/api/status", status, methods=["GET"]),
            Route("/api/reports/stream", stream_report, methods=["GET"]),
            Mount("/static", StaticFiles(directory=str(_STATIC)), name="static"),
        ],
        lifespan=lifespan,
    )
    app.state.run_slots = slots
    if settings.ui_basic_auth is not None:
        app.add_middleware(
            BasicAuthMiddleware, credentials=settings.ui_basic_auth.get_secret_value()
        )
    app.add_middleware(SecurityHeadersMiddleware)
    return app
