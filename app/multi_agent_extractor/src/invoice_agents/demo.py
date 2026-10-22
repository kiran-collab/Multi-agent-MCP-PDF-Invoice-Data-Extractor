"""Offline demo: the full system with a fake Box MCP server and a rule-based parser.

`invoice-agents demo` starts all four servers (orchestrator, files, extraction,
UI) on localhost in one process. No Box or Gemini credentials are needed, and
the A2A traffic between agents is real HTTP. Open the UI and request folder
`1001` (or `1002`, which is empty). The same fakes back the test suite.
"""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from typing import Any

from mcp.server.mcpserver import MCPServer

from .config import Settings
from .errors import LLMExtractionError
from .models import Invoice, LineItem

DEMO_FOLDER_ID = "1001"
EMPTY_FOLDER_ID = "1002"

SAMPLE_INVOICES: dict[str, tuple[str, str]] = {
    "5001": (
        "acme_2026_05.pdf",
        """\
NORTHWIND SUPPLY CO.
Invoice: INV-1042
Date: 2026-05-10
Bill To: Acme Corp
Currency: USD
Cloud hosting (May) | 1 | 1250.50 | 1250.50
Support plan | 1 | 300.00 | 300.00
Total: 1550.50
""",
    ),
    "5002": (
        "acme_2026_06.pdf",
        """\
NORTHWIND SUPPLY CO.
Invoice: INV-1107
Date: 2026-06-10
Bill To: ACME Corp
Currency: USD
Cloud hosting (June) | 1 | 1250.50 | 1250.50
Total: 1250.50
""",
    ),
    "5003": (
        "acme_emea_2026_06.pdf",
        """\
NORTHWIND SUPPLY CO.
Invoice: INV-1108
Date: 2026-06-12
Bill To: Acme Corp
Currency: EUR
Onsite training | 2 | 450.00 | 900.00
Total: 900.00
""",
    ),
    "5004": (
        "globex_q2.docx",
        """\
NORTHWIND SUPPLY CO.
Invoice: INV-1110
Date: 2026-06-30
Bill To: Globex Inc.
Currency: USD
Laptops | 4 | 1199.00 | 4796.00
Docking stations | 4 | 189.00 | 756.00
Total: 5552.00
""",
    ),
    "5005": (
        "initech_june.pdf",
        """\
NORTHWIND SUPPLY CO.
Invoice: INV-1111
Date: 2026-06-18
Bill To: Initech
Currency: USD
Consulting hours | 12 | 150.00 | 1800.00
Travel | 1 | 420.00 | 420.00
Total: 2000.00
""",
    ),
    "5006": ("scan_receipt.png", ""),  # an image with no extractable text
}
_FOLDERS: dict[str, list[dict[str, str]]] = {
    DEMO_FOLDER_ID: [
        *({"type": "file", "id": fid, "name": name} for fid, (name, _) in SAMPLE_INVOICES.items()),
        {"type": "file", "id": "5999", "name": "meeting-notes.txt"},  # not an invoice type: skipped
        {"type": "folder", "id": "6000", "name": "Archive"},
    ],
    EMPTY_FOLDER_ID: [],
}


def build_fake_box_server() -> MCPServer:
    """An in-process MCP server exposing the default Box tool names."""
    server = MCPServer("fake-box")

    @server.tool()
    def list_folder(folder_id: str) -> list[dict[str, str]]:
        """List the items in a Box folder."""
        if folder_id not in _FOLDERS:
            raise ValueError(f"folder {folder_id} not found")
        return _FOLDERS[folder_id]

    @server.tool()
    def extract_text(file_id: str) -> str:
        """Return the text content of a Box file."""
        if file_id not in SAMPLE_INVOICES:
            raise ValueError(f"file {file_id} not found")
        return SAMPLE_INVOICES[file_id][1]

    return server


class RuleBasedExtractor:
    """Parses the demo invoice layout without an LLM."""

    async def extract(
        self, text: str, *, source_file: str = "", source_file_id: str = ""
    ) -> Invoice:
        def field(label: str) -> str:
            match = re.search(rf"^{label}:\s*(.+)$", text, flags=re.MULTILINE)
            return match.group(1).strip() if match else ""

        if not field("Invoice"):
            raise LLMExtractionError("document does not look like an invoice")
        items = [
            LineItem(
                description=d.strip(), quantity=Decimal(q), unit_price=Decimal(u), amount=Decimal(a)
            )
            for d, q, u, a in re.findall(
                r"^(.+?)\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)$", text, re.MULTILINE
            )
        ]
        invoice = Invoice(
            invoice_id=field("Invoice"),
            client_name=field("Bill To"),
            invoice_date=field("Date"),
            currency=field("Currency") or "USD",
            total_amount=field("Total") or "0",  # str is coerced by the Money validator
            line_items=items,
            source_file=source_file,
            source_file_id=source_file_id,
        )
        return invoice.with_consistency_warnings()

    async def parse_folder_id(self, request_text: str) -> str | None:
        match = re.search(r"\b(\d{1,24})\b", request_text)
        return match.group(1) if match else None


def demo_settings(base: Settings, *, ui_port: int = 8080) -> Settings:
    overrides: dict[str, Any] = {
        "orchestrator_url": "http://127.0.0.1:8000",
        "files_agent_url": "http://127.0.0.1:8001",
        "extraction_agent_url": "http://127.0.0.1:8002",
        "ui_port": ui_port,
    }
    return base.model_copy(update=overrides)


async def run_demo(settings: Settings, *, host: str = "127.0.0.1") -> None:
    import uvicorn

    from .server import create_extraction_app, create_files_app, create_orchestrator_app
    from .ui import create_ui_app

    extractor = RuleBasedExtractor()
    apps = [
        (create_files_app(settings, box_server=build_fake_box_server()), 8001),
        (
            create_extraction_app(
                settings, box_server=build_fake_box_server(), extractor=extractor
            ),
            8002,
        ),
        (create_orchestrator_app(settings, extractor=extractor), 8000),
        (create_ui_app(settings), settings.ui_port),
    ]
    servers = [
        uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_config=None, lifespan="on"))
        for app, port in apps
    ]
    print(
        f"\n  Demo UI:  http://{host}:{settings.ui_port}   (try folder {DEMO_FOLDER_ID}; {EMPTY_FOLDER_ID} is empty)\n"
    )
    await asyncio.gather(*(s.serve() for s in servers))
