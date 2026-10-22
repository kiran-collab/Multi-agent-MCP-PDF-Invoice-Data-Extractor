from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from invoice_agents.config import Settings
from invoice_agents.demo import DEMO_FOLDER_ID
from invoice_agents.ui import create_ui_app

from .conftest import System, make_settings

UI = "http://ui.test"


def parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        name, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if data:
            events.append((name, json.loads("\n".join(data))))
    return events


async def ui_client(
    system: System, settings: Settings | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_ui_app(settings or system.settings, transport=system.transport)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=UI) as http,
    ):
        yield http


@pytest.fixture
async def ui(system: System) -> AsyncIterator[httpx.AsyncClient]:
    async for http in ui_client(system):
        yield http


async def test_index_and_static_assets(ui: httpx.AsyncClient) -> None:
    page = await ui.get("/")
    assert page.status_code == 200
    assert "Invoice Reports" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    for asset in ("/static/app.js", "/static/app.css"):
        assert (await ui.get(asset)).status_code == 200


async def test_status_reports_orchestrator_health(ui: httpx.AsyncClient) -> None:
    assert (await ui.get("/api/status")).json() == {"orchestrator": True}


async def test_stream_report(ui: httpx.AsyncClient) -> None:
    response = await ui.get("/api/reports/stream", params={"folder_id": DEMO_FOLDER_ID})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names[0] == "progress"
    assert names[-1] == "report"
    final = events[-1][1]
    assert final["report"]["invoices_extracted"] == 5
    assert "Client Report: Acme Corp" in final["text"]


async def test_stream_failure_is_an_event(ui: httpx.AsyncClient) -> None:
    response = await ui.get("/api/reports/stream", params={"folder_id": "424242"})
    events = parse_sse(response.text)
    assert events[-1][0] == "failed"
    assert "FilesAgent failed" in events[-1][1]["message"]


@pytest.mark.parametrize("folder_id", ["", "abc", "12 34", "1" * 30])
async def test_invalid_folder_id_is_400(ui: httpx.AsyncClient, folder_id: str) -> None:
    response = await ui.get("/api/reports/stream", params={"folder_id": folder_id})
    assert response.status_code == 400
    assert "numeric Box id" in response.json()["error"]


async def test_concurrency_limit(system: System) -> None:
    settings = make_settings(ui_max_concurrent_runs=1)
    app = create_ui_app(settings, transport=system.transport)
    semaphore = app.state.run_slots
    await semaphore.acquire()  # occupy the only slot, as a long-running report would
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=UI) as http:
        response = await http.get("/api/reports/stream", params={"folder_id": DEMO_FOLDER_ID})
    semaphore.release()
    assert response.status_code == 429


async def test_basic_auth(system: System) -> None:
    settings = make_settings(ui_basic_auth=SecretStr("finance:pa55"))
    async for http in ui_client(system, settings):
        assert (await http.get("/healthz")).status_code == 200
        denied = await http.get("/")
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"].startswith("Basic")
        token = base64.b64encode(b"finance:pa55").decode()
        assert (await http.get("/", headers={"Authorization": f"Basic {token}"})).status_code == 200
