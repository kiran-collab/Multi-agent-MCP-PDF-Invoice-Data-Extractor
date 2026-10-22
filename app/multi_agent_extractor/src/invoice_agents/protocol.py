"""A2A plumbing shared by every agent: cards, app factory, auth, executor base, client.

Agents exchange JSON payloads as A2A *data parts* (not prose), so a request is
`{"folder_id": "123"}` and a result is a task artifact holding a data part.
That keeps the contract between agents typed and testable while staying plain
A2A on the wire.
"""

from __future__ import annotations

import abc
import hmac
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx
from a2a.client import A2AClientError, Client, ClientConfig, ClientFactory
from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Role,
    SendMessageRequest,
    StreamResponse,
    StringList,
    Task,
    TaskState,
)
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import Settings
from .errors import InvalidRequestError, InvoiceAgentsError, RemoteAgentError
from .observability import bind
from .retry import retry_async

logger = logging.getLogger(__name__)

JSON_MODE = "application/json"
TEXT_MODE = "text/plain"
TERMINAL_FAILURES = {
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_REJECTED,
    TaskState.TASK_STATE_CANCELED,
}
_PUBLIC_PATHS = {"/healthz", "/readyz", "/.well-known/agent-card.json", "/.well-known/agent.json"}

Lifespan = Callable[[Starlette], AbstractAsyncContextManager[None]]


# --- messages ------------------------------------------------------------------
def data_message(payload: dict[str, Any]) -> Message:
    return ph.new_message([ph.new_data_part(payload)], role=Role.ROLE_USER)


def first_data(parts: Sequence[Any]) -> dict[str, Any] | None:
    for item in ph.get_data_parts(parts):
        if isinstance(item, dict):
            return item
    return None


def text_of(parts: Sequence[Any]) -> str:
    return "\n".join(t for t in ph.get_text_parts(parts) if t)


# --- agent card --------------------------------------------------------------------
def build_agent_card(
    *,
    name: str,
    description: str,
    url: str,
    skills: list[AgentSkill],
    settings: Settings,
    input_modes: Sequence[str] = (JSON_MODE,),
) -> AgentCard:
    card = AgentCard(
        name=name,
        description=description,
        version=__version__,
        supported_interfaces=[
            AgentInterface(url=f"{url}/", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=list(input_modes),
        default_output_modes=[JSON_MODE, TEXT_MODE],
        skills=skills,
    )
    if settings.a2a_api_key is not None:
        card.security_schemes["bearer"].http_auth_security_scheme.scheme = "bearer"
        card.security_requirements.add().schemes["bearer"].CopyFrom(StringList())
    return card


# --- auth ------------------------------------------------------------------------------
class BearerAuthMiddleware:
    """Require `Authorization: Bearer <key>` on everything except health and the agent card."""

    def __init__(self, app: ASGIApp, api_key: str) -> None:
        self.app = app
        self._expected = f"Bearer {api_key}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in _PUBLIC_PATHS:
            supplied = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self._expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def auth_headers(settings: Settings) -> dict[str, str]:
    key = settings.a2a_api_key
    return {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}


# --- app factory --------------------------------------------------------------------------
def create_a2a_app(
    *,
    card: AgentCard,
    executor: AgentExecutor,
    settings: Settings,
    ready: Callable[[], Awaitable[bool]],
    lifespan: Lifespan | None = None,
    extra_routes: Sequence[Route] = (),
) -> Starlette:
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card
    )

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "agent": card.name, "version": __version__})

    async def readyz(_: Request) -> JSONResponse:
        try:
            ok = await ready()
        except Exception:
            logger.exception("readiness check failed")
            ok = False
        return JSONResponse({"ready": ok}, status_code=200 if ok else 503)

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/readyz", readyz, methods=["GET"]),
            *extra_routes,
            *create_agent_card_routes(card),
            *create_jsonrpc_routes(handler, "/", enable_v0_3_compat=True),
        ],
        lifespan=lifespan,
    )
    if settings.a2a_api_key is not None:
        app.add_middleware(BearerAuthMiddleware, api_key=settings.a2a_api_key.get_secret_value())
    return app


# --- executor base ----------------------------------------------------------------------------
class JsonSkillExecutor(AgentExecutor, abc.ABC):
    """Runs one JSON-in / JSON-out skill as an A2A task.

    Subclasses implement `handle`. Outcomes map to task states:
      * success                -> artifact "result" (data part) + COMPLETED
      * InvalidRequestError    -> REJECTED (caller bug, don't retry)
      * any other exception    -> FAILED with a short message (no stack traces leak)
    """

    agent_name: str = "agent"

    @abc.abstractmethod
    async def handle(
        self, payload: dict[str, Any], text: str, updater: TaskUpdater
    ) -> dict[str, Any]: ...

    def extra_artifacts(self, result: dict[str, Any]) -> list[tuple[str, list[Any]]]:
        """Optional additional (name, parts) artifacts, e.g. a rendered text report."""
        return []

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        if message is None:  # pragma: no cover - the framework always supplies one
            return
        task_id, context_id = context.task_id or "", context.context_id or ""
        if context.current_task is None:
            await event_queue.enqueue_event(ph.new_task_from_user_message(message))
        updater = TaskUpdater(event_queue, task_id, context_id)
        with bind(agent=self.agent_name, task_id=task_id):
            await updater.start_work()
            try:
                result = await self.handle(
                    first_data(message.parts) or {}, text_of(message.parts), updater
                )
            except InvalidRequestError as exc:
                logger.info("rejected request: %s", exc)
                await updater.reject(updater.new_agent_message([ph.new_text_part(str(exc))]))
                return
            except InvoiceAgentsError as exc:
                logger.warning("task failed: %s", exc)
                await updater.failed(updater.new_agent_message([ph.new_text_part(str(exc))]))
                return
            except Exception:
                logger.exception("unexpected error")
                await updater.failed(
                    updater.new_agent_message([ph.new_text_part("internal error")])
                )
                return
            await updater.add_artifact([ph.new_data_part(result)], name="result")
            for name, parts in self.extra_artifacts(result):
                await updater.add_artifact(parts, name=name)
            await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()


# --- client ----------------------------------------------------------------------------------------
class RemoteAgent:
    """Calls another agent over A2A with retries, auth and a shared HTTP pool.

    Args:
        transport: optional httpx transport (tests route to in-process apps).
    """

    def __init__(
        self,
        name: str,
        url: str,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self.url = url
        self._settings = settings
        self._http = httpx.AsyncClient(
            headers=auth_headers(settings),
            timeout=httpx.Timeout(settings.a2a_timeout_s, connect=10.0),
            transport=transport,
        )
        self._clients: dict[bool, Client] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _client(self, streaming: bool) -> Client:
        if streaming not in self._clients:
            factory = ClientFactory(ClientConfig(httpx_client=self._http, streaming=streaming))
            self._clients[streaming] = await factory.create_from_url(self.url)
        return self._clients[streaming]

    async def healthy(self) -> bool:
        try:
            response = await self._http.get(f"{self.url}/healthz", timeout=5.0)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a data payload, wait for the task, return its "result" data artifact."""

        async def attempt() -> Task:
            client = await self._client(streaming=False)
            final: Task | None = None
            async for event in client.send_message(
                SendMessageRequest(message=data_message(payload))
            ):
                if event.HasField("task"):
                    final = event.task
            if final is None:
                raise RemoteAgentError(f"{self.name} returned no task")
            return final

        try:
            task = await retry_async(
                attempt,
                attempts=self._settings.a2a_max_attempts,
                retry_on=(A2AClientError, httpx.TransportError),
                description=f"A2A call to {self.name}",
            )
        except (A2AClientError, httpx.TransportError) as exc:
            raise RemoteAgentError(f"{self.name} unreachable: {exc}") from exc
        if task.status.state in TERMINAL_FAILURES:
            detail = text_of(task.status.message.parts) if task.status.HasField("message") else ""
            outcome = (
                "rejected the request"
                if task.status.state == TaskState.TASK_STATE_REJECTED
                else "failed"
            )
            raise RemoteAgentError(f"{self.name} {outcome}: {detail or 'no detail'}")
        for artifact in task.artifacts:
            if artifact.name == "result" and (data := first_data(artifact.parts)) is not None:
                return data
        raise RemoteAgentError(f"{self.name} task completed without a result artifact")

    async def stream(self, message: Message) -> AsyncIterator[StreamResponse]:
        """Send a message and yield raw streaming events (for user-facing progress)."""
        try:
            client = await self._client(streaming=True)
            async for event in client.send_message(SendMessageRequest(message=message)):
                yield event
        except (A2AClientError, httpx.TransportError) as exc:
            raise RemoteAgentError(f"{self.name} unreachable: {exc}") from exc


def to_dict(message: Any) -> dict[str, Any]:
    result: dict[str, Any] = MessageToDict(message)
    return result
