"""Command-line entry point: `invoice-agents <command>`.

invoice-agents serve orchestrator|files|extraction|ui [--host H] [--port P]
invoice-agents run --folder-id 123 [--json]
invoice-agents run --text "process folder 123"
invoice-agents box-tools           # list tools exposed by your Box MCP server
invoice-agents demo                # full system + UI with fake Box, no credentials
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from .config import Settings, get_settings
from .errors import InvoiceAgentsError
from .observability import configure_logging

ROLES = ("orchestrator", "files", "extraction", "ui")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invoice-agents", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run one agent (or the web UI) as an HTTP server")
    serve.add_argument("role", choices=ROLES)
    serve.add_argument("--host", default=None, help="bind address (default: HOST setting)")
    serve.add_argument(
        "--port", type=int, default=None, help="port (default: role-specific setting)"
    )

    run = sub.add_parser("run", help="request a folder report from a running orchestrator")
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--folder-id", help="Box folder id")
    target.add_argument("--text", help='free-text request, e.g. "summarize folder 123"')
    run.add_argument("--json", action="store_true", help="print the report as JSON")
    run.add_argument("--orchestrator-url", default=None)

    sub.add_parser("box-tools", help="list the tools your Box MCP server exposes")

    demo = sub.add_parser("demo", help="run everything locally with fake Box data (no credentials)")
    demo.add_argument("--ui-port", type=int, default=8080)
    return parser


def _serve(settings: Settings, role: str, host: str | None, port: int | None) -> None:
    import uvicorn

    from .server import create_app
    from .ui import create_ui_app

    if role == "ui":
        bind_port = port or settings.ui_port
        app = create_ui_app(settings)
    else:
        bind_port = port or settings.port_for(role)  # type: ignore[arg-type]
        app = create_app(role, settings, url=settings.advertised_url(role, bind_port))  # type: ignore[arg-type]
    uvicorn.run(
        app,
        host=host or settings.host,
        port=bind_port,
        log_config=None,  # keep our structured logging
        proxy_headers=True,
        timeout_graceful_shutdown=30,
    )


async def _run(settings: Settings, args: argparse.Namespace) -> int:
    from .client import ProgressEvent, stream_folder
    from .models import FolderReport
    from .protocol import RemoteAgent

    orchestrator = RemoteAgent(
        "InvoiceOrchestrator", args.orchestrator_url or settings.orchestrator_url, settings
    )
    try:
        async for item in stream_folder(orchestrator, folder_id=args.folder_id, text=args.text):
            if isinstance(item, ProgressEvent):
                print(f"... {item.label}", file=sys.stderr)
            elif isinstance(item, FolderReport):
                print(item.model_dump_json(indent=2) if args.json else item.render())
    finally:
        await orchestrator.aclose()
    return 0


async def _box_tools(settings: Settings) -> int:
    from .box_mcp import BoxMCPClient

    async with BoxMCPClient(settings) as box:
        tools = await box.list_tools()
    print("\n".join(tools))
    configured = {settings.box_mcp_list_tool, settings.box_mcp_text_tool}
    missing = configured - set(tools)
    if missing:
        print(
            f"\nConfigured tools not found: {sorted(missing)} (set BOX_MCP_LIST_TOOL / BOX_MCP_TEXT_TOOL)",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    service = f"invoice-agents-{args.role}" if args.command == "serve" else "invoice-agents"
    # Interactive commands log as text; servers log JSON for aggregation.
    fmt = settings.log_format if args.command == "serve" else "text"
    configure_logging(settings.log_level, fmt, service)
    try:
        if args.command == "serve":
            _serve(settings, args.role, args.host, args.port)
            return 0
        if args.command == "run":
            return asyncio.run(_run(settings, args))
        if args.command == "box-tools":
            return asyncio.run(_box_tools(settings))
        from .demo import demo_settings, run_demo

        asyncio.run(run_demo(demo_settings(settings, ui_port=args.ui_port)))
        return 0
    except InvoiceAgentsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
