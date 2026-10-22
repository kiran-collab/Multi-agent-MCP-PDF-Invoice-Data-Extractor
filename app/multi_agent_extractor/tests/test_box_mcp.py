from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from invoice_agents.box_mcp import BoxMCPClient, _parse_listing
from invoice_agents.config import Settings
from invoice_agents.demo import DEMO_FOLDER_ID, build_fake_box_server
from invoice_agents.errors import BoxMCPError, ConfigurationError

from .conftest import make_settings


def _block(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text)


async def test_lists_only_invoice_files(settings: Settings) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        files = await box.list_invoice_files(DEMO_FOLDER_ID)
    names = [f.name for f in files]
    assert "meeting-notes.txt" not in names  # wrong extension
    assert "Archive" not in names  # folder
    assert names == sorted(names, key=str.casefold)
    assert len(files) == 6


async def test_extract_text(settings: Settings) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        text = await box.extract_text("5001")
    assert "Bill To: Acme Corp" in text


async def test_tool_error_becomes_box_error(settings: Settings) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        with pytest.raises(BoxMCPError, match="returned an error"):
            await box.list_invoice_files("424242")


async def test_verify_tools_reports_missing_names() -> None:
    settings = make_settings(box_mcp_list_tool="box_list_items")
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        with pytest.raises(ConfigurationError, match="box_list_items"):
            await box.verify_tools()


async def test_custom_argument_names() -> None:
    server = MCPServer("custom")

    @server.tool()
    def ls(id: str) -> dict[str, Any]:
        return {"entries": [{"type": "file", "id": "1", "name": f"{id}.PDF"}]}

    settings = make_settings(box_mcp_list_tool="ls", box_mcp_list_folder_arg="id")
    async with BoxMCPClient(settings, server=server) as box:
        files = await box.list_invoice_files("77")
    assert [(f.id, f.name) for f in files] == [("1", "77.PDF")]


async def test_concurrent_calls_share_one_session(settings: Settings) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        texts = await asyncio.gather(*(box.extract_text("5004") for _ in range(20)))
    assert all("Globex" in t for t in texts)


async def test_call_after_close_errors_clearly(settings: Settings) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        await box._stop_owner()
        assert not box.connected
        box._client = None
        with pytest.raises(BoxMCPError, match="not connected"):
            await box.extract_text("5001")


async def test_transport_failure_triggers_reconnect(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with BoxMCPClient(settings, server=build_fake_box_server()) as box:
        assert box._client is not None
        original = box._client.call_tool
        calls = {"n": 0}

        async def flaky(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("pipe closed")
            return await original(*args, **kwargs)

        monkeypatch.setattr(box._client, "call_tool", flaky)
        generation = box._generation
        text = await box.extract_text("5001")
        assert "Acme" in text
        assert box._generation == generation + 1


async def test_connect_failure_is_reported() -> None:
    settings = make_settings(box_mcp_command="/nonexistent/box-mcp-server", box_mcp_timeout_s=5)
    with pytest.raises(BoxMCPError, match="could not connect"):
        async with BoxMCPClient(settings):
            pass


@pytest.mark.parametrize(
    "result",
    [
        SimpleNamespace(structured_content={"result": [{"id": "1"}]}, content=[]),
        SimpleNamespace(structured_content={"result": {"entries": [{"id": "1"}]}}, content=[]),
        SimpleNamespace(structured_content=None, content=[_block('[{"id": "1"}]')]),
        SimpleNamespace(structured_content=None, content=[_block('{"id": "1"}')]),
        SimpleNamespace(
            structured_content=None, content=[_block('{"id": "1"}'), _block('{"id": "2"}')]
        ),
    ],
)
def test_parse_listing_shapes(result: Any) -> None:
    assert _parse_listing(result)[0] == {"id": "1"}


def test_parse_listing_empty_text_is_empty_folder() -> None:
    assert _parse_listing(SimpleNamespace(structured_content=None, content=[])) == []


def test_parse_listing_rejects_unparseable_output() -> None:
    with pytest.raises(BoxMCPError, match="could not parse"):
        _parse_listing(
            SimpleNamespace(structured_content=None, content=[_block("Folder: invoices (3 items)")])
        )


def test_parse_listing_rejects_object_without_list() -> None:
    with pytest.raises(BoxMCPError, match="did not contain"):
        _parse_listing(SimpleNamespace(structured_content=None, content=[_block('{"total": 3}')]))
