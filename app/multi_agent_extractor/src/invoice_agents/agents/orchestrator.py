"""Orchestrator Agent: runs the folder pipeline across the Files and Extraction agents.

The workflow is deterministic code, not LLM-routed delegation: every listed
file is processed exactly once, extraction runs with bounded concurrency, and
per-file failures end up in the report instead of aborting the run. The LLM is
only used at the edge, to find a folder id in a free-text request.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from a2a.helpers import proto_helpers as ph
from a2a.server.tasks import TaskUpdater
from a2a.types import AgentCard, AgentSkill, TaskState

from ..config import Settings
from ..errors import InvalidRequestError, RemoteAgentError
from ..llm import InvoiceExtractor
from ..models import ExtractionResult, FileRef, FolderReport, build_client_reports
from ..observability import bind
from ..protocol import JSON_MODE, TEXT_MODE, JsonSkillExecutor, RemoteAgent, build_agent_card
from .validation import require_box_id

logger = logging.getLogger(__name__)

Progress = Callable[[str, int, int], Awaitable[None]]
_FOLDER_IN_TEXT = re.compile(r"folder\s*(?:id)?\s*[:#=]?\s*(\d{1,24})\b", re.IGNORECASE)


async def process_folder(
    folder_id: str,
    *,
    files_agent: RemoteAgent,
    extraction_agent: RemoteAgent,
    settings: Settings,
    progress: Progress | None = None,
) -> FolderReport:
    """List a folder's invoices, extract each one, and aggregate per-client reports."""

    async def report(stage: str, done: int, total: int) -> None:
        if progress is not None:
            await progress(stage, done, total)

    await report("listing", 0, 0)
    listing = await files_agent.call({"folder_id": folder_id})
    files = [FileRef.model_validate(f) for f in listing.get("files", [])]
    truncated = len(files) > settings.max_files
    if truncated:
        logger.warning(
            "folder exceeds MAX_FILES", extra={"files": len(files), "limit": settings.max_files}
        )
        files = files[: settings.max_files]

    total, done = len(files), 0
    await report("extracting", 0, total)
    semaphore = asyncio.Semaphore(settings.max_concurrency)

    async def extract_one(ref: FileRef) -> ExtractionResult:
        nonlocal done
        async with semaphore:
            with bind(file_id=ref.id):
                try:
                    raw = await extraction_agent.call({"file_id": ref.id, "file_name": ref.name})
                    result = ExtractionResult.model_validate(raw)
                except RemoteAgentError as exc:
                    result = ExtractionResult(
                        file_id=ref.id, file_name=ref.name, status="error", error=str(exc)
                    )
        done += 1
        await report("extracting", done, total)
        return result

    results = await asyncio.gather(*(extract_one(f) for f in files))
    invoices = [r.invoice for r in results if r.status == "ok" and r.invoice is not None]
    failures = [r for r in results if r.status != "ok"]
    await report("reporting", total, total)
    logger.info(
        "folder processed",
        extra={
            "folder_id": folder_id,
            "files": total,
            "extracted": len(invoices),
            "failed": len(failures),
        },
    )
    return FolderReport(
        folder_id=folder_id,
        files_found=total,
        invoices_extracted=len(invoices),
        clients=build_client_reports(invoices),
        failures=failures,
        truncated=truncated,
    )


class OrchestratorExecutor(JsonSkillExecutor):
    """Accepts `{"folder_id": "123"}` or free text ("process folder 123").

    Emits WORKING status updates carrying `{"stage", "done", "total"}` so
    clients can render progress, then a "result" artifact (FolderReport JSON)
    and a "report" artifact (rendered text).
    """

    agent_name = "OrchestratorAgent"

    def __init__(
        self,
        *,
        files_agent: RemoteAgent,
        extraction_agent: RemoteAgent,
        settings: Settings,
        extractor: InvoiceExtractor | None = None,
    ) -> None:
        self._files = files_agent
        self._extraction = extraction_agent
        self._settings = settings
        self._extractor = extractor

    async def resolve_folder_id(self, payload: dict[str, Any], text: str) -> str:
        if "folder_id" in payload:
            return require_box_id(payload["folder_id"], "folder_id")
        stripped = text.strip()
        if match := _FOLDER_IN_TEXT.search(stripped):
            return match.group(1)
        if stripped.isdigit():
            return require_box_id(stripped, "folder_id")
        if stripped and self._extractor is not None:
            found = await self._extractor.parse_folder_id(stripped)
            if found is not None:
                return require_box_id(found, "folder_id")
        raise InvalidRequestError(
            'Tell me which Box folder to process, e.g. "process folder 123456" or {"folder_id": "123456"}.'
        )

    async def handle(
        self, payload: dict[str, Any], text: str, updater: TaskUpdater
    ) -> dict[str, Any]:
        folder_id = await self.resolve_folder_id(payload, text)

        async def progress(stage: str, done: int, total: int) -> None:
            label = {
                "listing": "Listing invoices in the folder",
                "extracting": f"Extracted {done} of {total} invoices",
                "reporting": "Building client reports",
            }[stage]
            message = updater.new_agent_message(
                [
                    ph.new_text_part(label),
                    ph.new_data_part({"stage": stage, "done": done, "total": total}),
                ]
            )
            await updater.update_status(TaskState.TASK_STATE_WORKING, message=message)

        with bind(folder_id=folder_id):
            try:
                folder_report = await asyncio.wait_for(
                    process_folder(
                        folder_id,
                        files_agent=self._files,
                        extraction_agent=self._extraction,
                        settings=self._settings,
                        progress=progress,
                    ),
                    timeout=self._settings.pipeline_timeout_s,
                )
            except asyncio.TimeoutError as exc:
                raise RemoteAgentError(
                    f"processing exceeded the {self._settings.pipeline_timeout_s:.0f}s time limit"
                ) from exc
        return folder_report.model_dump(mode="json")

    def extra_artifacts(self, result: dict[str, Any]) -> list[tuple[str, list[Any]]]:
        text = FolderReport.model_validate(result).render()
        return [("report", [ph.new_text_part(text, media_type=TEXT_MODE)])]


def orchestrator_card(settings: Settings, url: str) -> AgentCard:
    return build_agent_card(
        name="InvoiceOrchestrator",
        description="Processes every invoice in a Box folder and returns per-client summary reports.",
        url=url,
        settings=settings,
        input_modes=(JSON_MODE, TEXT_MODE),
        skills=[
            AgentSkill(
                id="summarize_folder",
                name="Summarize invoice folder",
                description=(
                    'Input {"folder_id": str} or text such as "process folder 123". Returns a FolderReport '
                    '("result" artifact, JSON) and a rendered text report ("report" artifact).'
                ),
                tags=["invoices", "reports", "box"],
                examples=["Process all invoices in Box folder 123456 and summarize by client."],
            )
        ],
    )
