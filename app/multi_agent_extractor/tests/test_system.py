"""End-to-end tests: three real A2A apps talking over (in-process) HTTP."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from invoice_agents.client import ProgressEvent, run_folder, stream_folder
from invoice_agents.demo import DEMO_FOLDER_ID, EMPTY_FOLDER_ID, RuleBasedExtractor
from invoice_agents.errors import LLMExtractionError, RemoteAgentError
from invoice_agents.models import FolderReport, Invoice

from .conftest import (
    EXTRACTION_URL,
    FILES_URL,
    ORCHESTRATOR_URL,
    System,
    make_settings,
    start_system,
)


async def test_files_agent_contract(system: System) -> None:
    files = system.agent("FilesAgent", FILES_URL)
    result = await files.call({"folder_id": DEMO_FOLDER_ID})
    assert result["folder_id"] == DEMO_FOLDER_ID
    assert len(result["files"]) == 6
    await files.aclose()


async def test_extraction_agent_contract(system: System) -> None:
    agent = system.agent("ExtractionAgent", EXTRACTION_URL)
    ok = await agent.call({"file_id": "5001", "file_name": "acme.pdf"})
    assert ok["status"] == "ok"
    assert ok["invoice"]["client_name"] == "Acme Corp"
    assert ok["invoice"]["total_amount"] == 1550.5
    empty = await agent.call({"file_id": "5006", "file_name": "scan.png"})
    assert empty["status"] == "empty"
    missing = await agent.call({"file_id": "999", "file_name": "gone.pdf"})
    assert missing["status"] == "error"
    assert "text extraction failed" in missing["error"]
    await agent.aclose()


@pytest.mark.parametrize("payload", [{}, {"folder_id": "abc"}, {"folder_id": "1; rm -rf /"}])
async def test_invalid_requests_are_rejected(system: System, payload: dict[str, Any]) -> None:
    files = system.agent("FilesAgent", FILES_URL)
    with pytest.raises(RemoteAgentError, match="rejected the request: folder_id must be a numeric"):
        await files.call(payload)
    await files.aclose()


async def test_full_pipeline_streams_progress_then_report(system: System) -> None:
    orchestrator = system.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
    events = [e async for e in stream_folder(orchestrator, folder_id=DEMO_FOLDER_ID)]
    await orchestrator.aclose()

    progress = [e for e in events if isinstance(e, ProgressEvent)]
    assert [p.stage for p in progress][:2] == ["listing", "extracting"]
    assert progress[-1].stage == "reporting"
    assert max(p.done for p in progress) == 6

    report = events[-1]
    assert isinstance(report, FolderReport)
    assert (report.files_found, report.invoices_extracted, len(report.failures)) == (6, 5, 1)
    by_name = {c.client_name: c for c in report.clients}
    assert set(by_name) == {"Acme Corp", "Globex Inc.", "Initech"}
    assert by_name["Acme Corp"].invoice_count == 3  # "ACME Corp" merged in
    assert {k: float(v) for k, v in by_name["Acme Corp"].totals_by_currency.items()} == {
        "USD": 2801.0,
        "EUR": 900.0,
    }
    assert by_name["Initech"].invoices[0].warnings  # line items exceed total


async def test_free_text_request(system: System) -> None:
    orchestrator = system.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
    report = await run_folder(
        orchestrator, text=f"Please summarize Box folder {DEMO_FOLDER_ID} by client"
    )
    assert report.folder_id == DEMO_FOLDER_ID
    await orchestrator.aclose()


async def test_text_without_folder_is_rejected(system: System) -> None:
    orchestrator = system.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
    with pytest.raises(RemoteAgentError, match="which Box folder"):
        await run_folder(orchestrator, text="summarize my invoices")
    await orchestrator.aclose()


async def test_empty_folder(system: System) -> None:
    orchestrator = system.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
    report = await run_folder(orchestrator, folder_id=EMPTY_FOLDER_ID)
    assert (report.files_found, report.clients, report.failures) == (0, [], [])
    await orchestrator.aclose()


async def test_unknown_folder_fails_task(system: System) -> None:
    orchestrator = system.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
    with pytest.raises(RemoteAgentError, match="FilesAgent failed"):
        await run_folder(orchestrator, folder_id="424242")
    await orchestrator.aclose()


async def test_max_files_truncates() -> None:
    sys_, stack = await start_system(make_settings(max_files=2))
    async with stack:
        orchestrator = sys_.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
        report = await run_folder(orchestrator, folder_id=DEMO_FOLDER_ID)
        await orchestrator.aclose()
    assert report.truncated
    assert report.files_found == 2


class FlakyExtractor(RuleBasedExtractor):
    async def extract(
        self, text: str, *, source_file: str = "", source_file_id: str = ""
    ) -> Invoice:
        if source_file_id == "5004":
            raise LLMExtractionError("model returned unparseable output")
        return await super().extract(text, source_file=source_file, source_file_id=source_file_id)


async def test_per_file_llm_failure_does_not_abort_run() -> None:
    sys_, stack = await start_system(make_settings(), extractor=FlakyExtractor())
    async with stack:
        orchestrator = sys_.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
        report = await run_folder(orchestrator, folder_id=DEMO_FOLDER_ID)
        await orchestrator.aclose()
    assert report.invoices_extracted == 4
    failed = {f.file_id: f for f in report.failures}
    assert failed["5004"].status == "error"
    assert "field extraction failed" in (failed["5004"].error or "")


async def test_unreachable_extraction_agent_is_reported_per_file() -> None:
    sys_, stack = await start_system(make_settings(extraction_agent_url="http://nowhere.test"))
    async with stack:
        orchestrator = sys_.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
        report = await run_folder(orchestrator, folder_id=DEMO_FOLDER_ID)
        await orchestrator.aclose()
    assert report.invoices_extracted == 0
    assert len(report.failures) == 6
    assert all("unreachable" in (f.error or "") for f in report.failures)


async def test_health_readiness_and_agent_card(system: System) -> None:
    async with httpx.AsyncClient(transport=system.transport) as http:
        for url in (FILES_URL, EXTRACTION_URL, ORCHESTRATOR_URL):
            assert (await http.get(f"{url}/healthz")).json()["status"] == "ok"
            assert (await http.get(f"{url}/readyz")).status_code == 200
        card = (await http.get(f"{ORCHESTRATOR_URL}/.well-known/agent-card.json")).json()
    assert card["name"] == "InvoiceOrchestrator"
    assert card["skills"][0]["id"] == "summarize_folder"
    assert "securitySchemes" not in card


async def test_orchestrator_not_ready_when_downstream_down() -> None:
    sys_, stack = await start_system(make_settings(files_agent_url="http://nowhere.test"))
    async with stack, httpx.AsyncClient(transport=sys_.transport) as http:
        response = await http.get(f"{ORCHESTRATOR_URL}/readyz")
    assert response.status_code == 503


async def test_api_key_is_enforced() -> None:
    settings = make_settings(a2a_api_key=SecretStr("s3cret"))
    sys_, stack = await start_system(settings)
    async with stack:
        async with httpx.AsyncClient(transport=sys_.transport) as http:
            # Public endpoints stay open; the card advertises the scheme.
            card = (await http.get(f"{FILES_URL}/.well-known/agent-card.json")).json()
            assert "bearer" in card["securitySchemes"]
            assert (await http.get(f"{FILES_URL}/healthz")).status_code == 200
            assert (await http.post(f"{FILES_URL}/", json={})).status_code == 401
            wrong = await http.post(
                f"{FILES_URL}/", json={}, headers={"Authorization": "Bearer nope"}
            )
            assert wrong.status_code == 401
        # Agents built from the same settings authenticate to each other.
        orchestrator = sys_.agent("InvoiceOrchestrator", ORCHESTRATOR_URL)
        report = await run_folder(orchestrator, folder_id=DEMO_FOLDER_ID)
        await orchestrator.aclose()
    assert report.invoices_extracted == 5
