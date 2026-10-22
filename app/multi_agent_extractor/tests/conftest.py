"""Shared fixtures: settings, the fake Box MCP server, and an in-process A2A system."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from invoice_agents.config import Settings
from invoice_agents.demo import RuleBasedExtractor, build_fake_box_server
from invoice_agents.protocol import RemoteAgent
from invoice_agents.server import create_extraction_app, create_files_app, create_orchestrator_app

FILES_URL = "http://files.test"
EXTRACTION_URL = "http://extraction.test"
ORCHESTRATOR_URL = "http://orchestrator.test"


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "files_agent_url": FILES_URL,
        "extraction_agent_url": EXTRACTION_URL,
        "orchestrator_url": ORCHESTRATOR_URL,
        "box_mcp_timeout_s": 5,
        "box_mcp_max_attempts": 2,
        "a2a_max_attempts": 1,
        "log_format": "text",
    }
    return Settings(_env_file=None, **{**base, **overrides})  # type: ignore[call-arg]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


class RouterTransport(httpx.AsyncBaseTransport):
    """Routes requests by host to in-process ASGI apps."""

    def __init__(self, apps: dict[str, Starlette]) -> None:
        self._transports = {
            httpx.URL(url).host: httpx.ASGITransport(app=app) for url, app in apps.items()
        }

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._transports.get(request.url.host)
        if transport is None:
            raise httpx.ConnectError(f"no route to {request.url.host}", request=request)
        return await transport.handle_async_request(request)


@dataclass
class System:
    settings: Settings
    transport: RouterTransport
    apps: dict[str, Starlette]

    def agent(self, name: str, url: str) -> RemoteAgent:
        return RemoteAgent(name, url, self.settings, transport=self.transport)


async def start_system(
    settings: Settings, *, extractor: Any | None = None, box_server: Any | None = None
) -> tuple[System, AsyncExitStack]:
    extractor = extractor or RuleBasedExtractor()
    apps: dict[str, Starlette] = {
        FILES_URL: create_files_app(
            settings, url=FILES_URL, box_server=box_server or build_fake_box_server()
        ),
        EXTRACTION_URL: create_extraction_app(
            settings,
            url=EXTRACTION_URL,
            box_server=box_server or build_fake_box_server(),
            extractor=extractor,
        ),
    }
    transport = RouterTransport(apps)  # the orchestrator needs routes to the two above
    apps[ORCHESTRATOR_URL] = create_orchestrator_app(
        settings, url=ORCHESTRATOR_URL, transport=transport, extractor=extractor
    )
    transport = RouterTransport(apps)
    stack = AsyncExitStack()
    for app in apps.values():
        await stack.enter_async_context(app.router.lifespan_context(app))
    return System(settings, transport, apps), stack


@pytest.fixture
async def system(settings: Settings) -> AsyncIterator[System]:
    sys_, stack = await start_system(settings)
    async with stack:
        yield sys_
