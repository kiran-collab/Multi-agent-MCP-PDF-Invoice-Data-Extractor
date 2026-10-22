"""Long-lived async client for the Box MCP server.

One MCP session is opened per agent process and shared by all requests (MCP
multiplexes concurrent calls over one connection). The session is owned by a
dedicated background task because the MCP SDK's anyio task groups must be
entered and exited by the same task; that lets any request task trigger a
reconnect after a transport failure without tripping cancel-scope errors.

Tool names and argument keys are configuration (see `Settings.box_mcp_*`)
because they differ between Box MCP server releases. `verify_tools()` checks
them at startup so a mismatch fails the readiness probe, not the first request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack
from pathlib import PurePosixPath
from types import TracebackType
from typing import Any

import anyio
from mcp import Client, StdioServerParameters

from .config import Settings
from .errors import BoxMCPError, ConfigurationError
from .models import FileRef
from .retry import retry_async

logger = logging.getLogger(__name__)

# Failures that mean "the connection is broken": reconnect and retry.
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    asyncio.TimeoutError,  # distinct from builtin TimeoutError on 3.10
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
)
# Keys under which MCP servers commonly nest a folder listing.
_LISTING_KEYS = ("result", "entries", "items", "files", "data", "content")
_NON_FILE_TYPES = {"folder", "web_link", "weblink"}


class BoxMCPClient:
    """Async context manager wrapping a persistent MCP session to Box.

    Args:
        settings: runtime settings.
        server: optional in-process MCP server (an `MCPServer`) — used by tests
            and local demos instead of launching / dialing the real server.
    """

    def __init__(self, settings: Settings, *, server: Any | None = None) -> None:
        self._settings = settings
        self._server_override = server
        self._client: Client | None = None
        self._owner: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._connect_error: BaseException | None = None
        self._lock = asyncio.Lock()
        self._generation = 0

    # --- lifecycle -----------------------------------------------------------
    async def __aenter__(self) -> BoxMCPClient:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        return self._client is not None and self._owner is not None and not self._owner.done()

    async def connect(self) -> None:
        async with self._lock:
            await self._start_owner()

    async def close(self) -> None:
        async with self._lock:
            await self._stop_owner()

    async def _start_owner(self) -> None:
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._connect_error = None
        self._owner = asyncio.create_task(self._own_connection(), name="box-mcp-connection")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=self._settings.box_mcp_timeout_s)
        except asyncio.TimeoutError as exc:
            await self._stop_owner()
            raise BoxMCPError("timed out connecting to the Box MCP server") from exc
        if (err := self._startup_error()) is not None:
            await self._stop_owner()
            raise BoxMCPError(f"could not connect to the Box MCP server: {err}") from err
        self._generation += 1
        logger.info("connected to Box MCP server", extra={"transport": self._transport_name()})

    def _startup_error(self) -> BaseException | None:
        # Set by the owner task while _start_owner awaits; a method call keeps
        # mypy from narrowing the attribute to None across that await.
        return self._connect_error

    async def _stop_owner(self) -> None:
        if self._owner is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(self._owner), timeout=10)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            self._owner.cancel()
        self._owner = None
        self._client = None

    async def _own_connection(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                self._client = await stack.enter_async_context(self._build_client(stack))
                self._ready.set()
                await self._stop.wait()
        except BaseException as exc:  # noqa: BLE001 - surfaced via _connect_error / next call
            self._connect_error = exc
            if self._ready.is_set():
                logger.warning("Box MCP connection dropped: %s", exc)
            self._ready.set()
        finally:
            self._client = None

    def _build_client(self, stack: AsyncExitStack) -> Client:
        s = self._settings
        timeout = s.box_mcp_timeout_s
        if self._server_override is not None:
            return Client(self._server_override, read_timeout_seconds=timeout)
        token = s.box_developer_token.get_secret_value() if s.box_developer_token else ""
        if s.box_mcp_transport == "http":
            if not s.box_mcp_url:
                raise ConfigurationError("BOX_MCP_TRANSPORT=http requires BOX_MCP_URL")
            import httpx2  # the HTTP client the MCP SDK's transport is built on
            from mcp.client.streamable_http import streamable_http_client

            headers = {"Authorization": f"Bearer {token}"} if token else {}
            http = httpx2.AsyncClient(headers=headers, timeout=timeout)
            stack.push_async_callback(http.aclose)
            return Client(
                streamable_http_client(s.box_mcp_url, http_client=http),
                read_timeout_seconds=timeout,
            )
        # stdio: the child gets a minimal default env, so pass Box settings explicitly.
        env = {k: v for k, v in os.environ.items() if k.startswith("BOX_")}
        if token:
            env["BOX_DEVELOPER_TOKEN"] = token
        params = StdioServerParameters(command=s.box_mcp_command, args=s.box_mcp_args, env=env)
        return Client(params, read_timeout_seconds=timeout)

    def _transport_name(self) -> str:
        return (
            "in-process" if self._server_override is not None else self._settings.box_mcp_transport
        )

    async def _reconnect(self, generation: int) -> None:
        async with self._lock:
            if generation != self._generation:
                return  # another task already reconnected
            await self._stop_owner()
            await self._start_owner()

    # --- calls -----------------------------------------------------------------
    async def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        generation = self._generation

        async def attempt() -> Any:
            if self._client is None:
                raise BoxMCPError("Box MCP client is not connected")
            return await asyncio.wait_for(
                self._client.call_tool(tool, arguments), timeout=self._settings.box_mcp_timeout_s
            )

        async def on_retry(_: BaseException) -> None:
            nonlocal generation
            try:
                await self._reconnect(generation)
            except BoxMCPError as exc:
                logger.warning("Box MCP reconnect failed: %s", exc)
            generation = self._generation

        try:
            result = await retry_async(
                attempt,
                attempts=self._settings.box_mcp_max_attempts,
                retry_on=_TRANSPORT_ERRORS,
                description=f"Box MCP tool {tool}",
                on_retry=on_retry,
            )
        except _TRANSPORT_ERRORS as exc:
            raise BoxMCPError(f"Box MCP tool {tool!r} failed: {exc or type(exc).__name__}") from exc
        except BoxMCPError:
            raise
        except Exception as exc:
            raise BoxMCPError(f"Box MCP tool {tool!r} failed: {exc}") from exc
        if getattr(result, "is_error", False):
            raise BoxMCPError(f"Box MCP tool {tool!r} returned an error: {_text_of(result)[:500]}")
        return result

    async def list_tools(self) -> list[str]:
        if self._client is None:
            raise BoxMCPError("Box MCP client is not connected")
        tools = await self._client.list_tools()
        return sorted(t.name for t in tools.tools)

    async def verify_tools(self) -> None:
        """Fail fast if the configured tool names don't exist on the server."""
        available = set(await self.list_tools())
        required = {self._settings.box_mcp_list_tool, self._settings.box_mcp_text_tool}
        missing = required - available
        if missing:
            raise ConfigurationError(
                f"Box MCP server does not expose {sorted(missing)}. "
                f"Available tools: {sorted(available)}. "
                "Set BOX_MCP_LIST_TOOL / BOX_MCP_TEXT_TOOL to match."
            )

    async def list_invoice_files(self, folder_id: str) -> list[FileRef]:
        s = self._settings
        result = await self._call(s.box_mcp_list_tool, {s.box_mcp_list_folder_arg: folder_id})
        entries = _parse_listing(result)
        files: dict[str, FileRef] = {}
        skipped = 0
        for entry in entries:
            if str(entry.get("type", "file")).lower() in _NON_FILE_TYPES:
                continue
            file_id, name = str(entry.get("id", "")).strip(), str(entry.get("name", "")).strip()
            if not file_id:
                continue
            if PurePosixPath(name).suffix.lower() not in s.invoice_extensions:
                skipped += 1
                continue
            files.setdefault(file_id, FileRef(id=file_id, name=name))
        logger.info(
            "listed Box folder",
            extra={"folder_id": folder_id, "invoice_files": len(files), "skipped_files": skipped},
        )
        return sorted(files.values(), key=lambda f: (f.name.casefold(), f.id))

    async def extract_text(self, file_id: str) -> str:
        s = self._settings
        result = await self._call(s.box_mcp_text_tool, {s.box_mcp_text_file_arg: file_id})
        text = _text_of(result)
        if not text:
            structured = getattr(result, "structured_content", None)
            if isinstance(structured, dict):
                for key in ("text", "content", "result"):
                    if isinstance(structured.get(key), str):
                        return str(structured[key])
            elif isinstance(structured, str):
                return structured
        return text


def _text_of(result: Any) -> str:
    blocks = getattr(result, "content", None) or []
    return "\n".join(t for b in blocks if (t := getattr(b, "text", None)))


def _find_list(value: Any, depth: int = 0) -> list[Any] | None:
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and depth < 3:
        for key in _LISTING_KEYS:
            if key in value and (found := _find_list(value[key], depth + 1)) is not None:
                return found
    return None


def _parse_listing(result: Any) -> list[dict[str, Any]]:
    """Normalise a folder-listing tool result into a list of dicts.

    Prefers `structured_content`; falls back to JSON in the text blocks (either
    one JSON document, or one JSON object per block). Unparseable output is an
    error — silently returning [] would make a broken integration look like an
    empty folder.
    """
    found = _find_list(getattr(result, "structured_content", None))
    if found is None:
        texts = [
            t for b in (getattr(result, "content", None) or []) if (t := getattr(b, "text", None))
        ]
        try:
            parsed = json.loads("\n".join(texts)) if texts else []
        except json.JSONDecodeError:
            try:
                found = [json.loads(t) for t in texts]
            except json.JSONDecodeError as exc:
                raise BoxMCPError(
                    f"could not parse folder listing as JSON: {texts[0][:200]!r}"
                ) from exc
        else:
            # A one-item folder arrives as a single object rather than a list.
            found = [parsed] if isinstance(parsed, dict) and "id" in parsed else _find_list(parsed)
        if found is None:
            raise BoxMCPError("folder listing did not contain a list of entries")
    return [e for e in found if isinstance(e, dict)]
