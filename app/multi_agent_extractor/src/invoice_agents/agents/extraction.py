"""Extraction Agent: pulls one file's text from Box and parses invoice fields with the LLM."""

from __future__ import annotations

import logging
from typing import Any

from a2a.server.tasks import TaskUpdater
from a2a.types import AgentCard, AgentSkill

from ..box_mcp import BoxMCPClient
from ..config import Settings
from ..errors import BoxMCPError, LLMExtractionError
from ..llm import InvoiceExtractor
from ..models import ExtractionResult
from ..observability import bind
from ..protocol import JsonSkillExecutor, build_agent_card
from .validation import require_box_id

logger = logging.getLogger(__name__)


class ExtractionAgentExecutor(JsonSkillExecutor):
    """Input `{"file_id", "file_name"}` -> output an `ExtractionResult`.

    Per-file problems (no text, Box error, unparseable LLM output) are returned
    as a completed task with status "empty"/"error", so the orchestrator can
    report them per file instead of treating them as agent outages.
    """

    agent_name = "ExtractionAgent"

    def __init__(self, box: BoxMCPClient, extractor: InvoiceExtractor) -> None:
        self._box = box
        self._extractor = extractor

    async def handle(
        self, payload: dict[str, Any], text: str, updater: TaskUpdater
    ) -> dict[str, Any]:
        file_id = require_box_id(payload.get("file_id"), "file_id")
        file_name = str(payload.get("file_name") or "")
        with bind(file_id=file_id):
            return (await self._extract(file_id, file_name)).model_dump(mode="json")

    async def _extract(self, file_id: str, file_name: str) -> ExtractionResult:
        base = {"file_id": file_id, "file_name": file_name}
        try:
            text = await self._box.extract_text(file_id)
        except BoxMCPError as exc:
            logger.warning("text extraction failed: %s", exc)
            return ExtractionResult(**base, status="error", error=f"text extraction failed: {exc}")
        if not text.strip():
            return ExtractionResult(**base, status="empty", error="no text could be extracted")
        try:
            invoice = await self._extractor.extract(
                text, source_file=file_name, source_file_id=file_id
            )
        except LLMExtractionError as exc:
            logger.warning("field extraction failed: %s", exc)
            return ExtractionResult(**base, status="error", error=f"field extraction failed: {exc}")
        logger.info("invoice extracted", extra={"warnings": len(invoice.warnings)})
        return ExtractionResult(**base, status="ok", invoice=invoice)


def extraction_agent_card(settings: Settings, url: str) -> AgentCard:
    return build_agent_card(
        name="ExtractionAgent",
        description="Extracts structured invoice fields (client, date, total, line items) from one Box file.",
        url=url,
        settings=settings,
        skills=[
            AgentSkill(
                id="extract_invoice",
                name="Extract invoice",
                description='Input data part {"file_id": str, "file_name": str}; returns an ExtractionResult.',
                tags=["box", "llm", "extraction"],
            )
        ],
    )
