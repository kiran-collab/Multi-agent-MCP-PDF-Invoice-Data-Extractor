"""ASGI app factories for each agent role.

Each factory wires dependencies explicitly so tests can inject fakes (an
in-process MCP server, a fake LLM, an httpx transport that routes to other
in-process apps). Startup fails fast on misconfiguration, e.g. unknown Box MCP
tool names or missing LLM credentials, so a bad deploy never reports ready.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from starlette.applications import Starlette

from .agents.extraction import ExtractionAgentExecutor, extraction_agent_card
from .agents.files import FilesAgentExecutor, files_agent_card
from .agents.orchestrator import OrchestratorExecutor, orchestrator_card
from .box_mcp import BoxMCPClient
from .config import AgentRole, Settings
from .errors import ConfigurationError
from .llm import GeminiInvoiceExtractor, InvoiceExtractor
from .protocol import RemoteAgent, create_a2a_app

logger = logging.getLogger(__name__)


def _box_lifespan(box: BoxMCPClient) -> Any:
    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with box:
            await box.verify_tools()
            yield

    return lifespan


def create_files_app(
    settings: Settings, *, url: str | None = None, box_server: Any | None = None
) -> Starlette:
    box = BoxMCPClient(settings, server=box_server)

    async def ready() -> bool:
        return box.connected

    return create_a2a_app(
        card=files_agent_card(settings, url or settings.advertised_url("files")),
        executor=FilesAgentExecutor(box),
        settings=settings,
        ready=ready,
        lifespan=_box_lifespan(box),
    )


def create_extraction_app(
    settings: Settings,
    *,
    url: str | None = None,
    box_server: Any | None = None,
    extractor: InvoiceExtractor | None = None,
) -> Starlette:
    box = BoxMCPClient(settings, server=box_server)
    llm = extractor if extractor is not None else GeminiInvoiceExtractor(settings)

    async def ready() -> bool:
        return box.connected

    return create_a2a_app(
        card=extraction_agent_card(settings, url or settings.advertised_url("extraction")),
        executor=ExtractionAgentExecutor(box, llm),
        settings=settings,
        ready=ready,
        lifespan=_box_lifespan(box),
    )


def create_orchestrator_app(
    settings: Settings,
    *,
    url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    extractor: InvoiceExtractor | None = None,
) -> Starlette:
    files = RemoteAgent("FilesAgent", settings.files_agent_url, settings, transport=transport)
    extraction = RemoteAgent(
        "ExtractionAgent", settings.extraction_agent_url, settings, transport=transport
    )
    if extractor is None:
        try:
            extractor = GeminiInvoiceExtractor(settings)
        except ConfigurationError as exc:
            # Structured {"folder_id"} requests and "folder 123" text still work.
            logger.info("LLM request parsing disabled: %s", exc)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await files.aclose()
            await extraction.aclose()

    async def ready() -> bool:
        return await files.healthy() and await extraction.healthy()

    return create_a2a_app(
        card=orchestrator_card(settings, url or settings.advertised_url("orchestrator")),
        executor=OrchestratorExecutor(
            files_agent=files, extraction_agent=extraction, settings=settings, extractor=extractor
        ),
        settings=settings,
        ready=ready,
        lifespan=lifespan,
    )


def create_app(role: AgentRole, settings: Settings, **kwargs: Any) -> Starlette:
    if role == "files":
        return create_files_app(settings, **kwargs)
    if role == "extraction":
        return create_extraction_app(settings, **kwargs)
    return create_orchestrator_app(settings, **kwargs)
