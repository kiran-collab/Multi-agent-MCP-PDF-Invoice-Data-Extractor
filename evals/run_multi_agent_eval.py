"""
Evaluation runner for the multi-agent (A2A) system in app/multi_agent_extractor.

Requires the package: ``pip install -e app/multi_agent_extractor`` (not needed
for --mode mock). Pick a level with --mode:

  component  (default)  Evaluate the agents' real work functions in-process:
                          FilesAgent       -> BoxMCPClient.list_invoice_files
                          ExtractionAgent  -> BoxMCPClient.extract_text + GeminiInvoiceExtractor
                        Needs Box MCP + Gemini credentials, but no running servers.

  e2e                   Drive the deployed system through the orchestrator over A2A
                        (invoice_agents.client.stream_folder) and score the report.
                        Trace steps come from the orchestrator's real progress
                        events, so delegation order is actually checked.
                        Needs all three servers up + Box + Gemini; set --folder-id.

  mock                  Offline: score each case's `mock_predicted` (extraction)
                        and synthesize a report from `expected` to exercise the
                        report scorer. No external calls.

Usage:
    python evals/run_multi_agent_eval.py --mode component
    python evals/run_multi_agent_eval.py --mode e2e --folder-id 0
    python evals/run_multi_agent_eval.py --mode mock

Results -> evals/results/multi_agent_eval_results.json (+ multi_agent_traces.json).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from scorers import aggregate, score_invoice, score_report_text
from tracing import TraceLog

logger = logging.getLogger("evals.multi_agent")

# Orchestrator progress stage -> the agent doing the work at that stage.
STAGE_AGENT = {
    "listing": "FilesAgent",
    "extracting": "ExtractionAgent",
    "reporting": "OrchestratorAgent",
}


def _load_dataset() -> list:
    return json.loads((HERE / "golden_dataset.json").read_text())


def _require_package() -> None:
    try:
        import invoice_agents  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            "invoice_agents is not installed: pip install -e app/multi_agent_extractor"
        ) from exc


# --- component mode -------------------------------------------------------
async def run_component(dataset: list, traces: TraceLog) -> list:
    _require_package()
    from invoice_agents.box_mcp import BoxMCPClient
    from invoice_agents.config import get_settings
    from invoice_agents.errors import BoxMCPError, LLMExtractionError
    from invoice_agents.llm import GeminiInvoiceExtractor

    settings = get_settings()
    extractor = GeminiInvoiceExtractor(settings)
    results = []
    async with BoxMCPClient(settings) as box:
        for i, case in enumerate(dataset):
            name, file_id = case["file_name"], case["box_file_id"]
            logger.info("[%d/%d] extract %s (box_file_id=%s)", i + 1, len(dataset), name, file_id)
            tr = traces.new(f"multi_agent-comp-{i:03d}", file_name=name)
            record: dict = {"file_name": name, "expected": case["expected"]}
            try:
                text = await box.extract_text(file_id)
            except BoxMCPError as exc:
                tr.step("ExtractionAgent", "extract_text", "error", error=str(exc))
                record.update({"skipped": True, "reason": str(exc), "scores": None})
                results.append(record)
                continue
            if not text.strip():
                tr.step("ExtractionAgent", "extract_text", "empty")
                record.update({"skipped": True, "reason": "no text extracted", "scores": None})
                results.append(record)
                continue
            try:
                invoice = await extractor.extract(text, source_file=name, source_file_id=file_id)
            except LLMExtractionError as exc:
                tr.step("ExtractionAgent", "extract_invoice", "error", error=str(exc))
                record.update({"json_valid": False, "scores": None})
                results.append(record)
                continue
            tr.step("ExtractionAgent", "extract_invoice", "success", warnings=invoice.warnings)
            predicted = invoice.model_dump(mode="json")
            record.update({"json_valid": True, "predicted": predicted})
            record["scores"] = score_invoice(predicted, case["expected"], case.get("source_text"))
            results.append(record)
    return results


async def eval_file_discovery(folder_id: str, expected_names: list, traces: TraceLog) -> dict:
    """Files Agent: does discovery return exactly the expected file names?"""
    _require_package()
    from invoice_agents.box_mcp import BoxMCPClient
    from invoice_agents.config import get_settings

    tr = traces.new("multi_agent-files", folder_id=folder_id)
    async with BoxMCPClient(get_settings()) as box:
        found = [f.name for f in await box.list_invoice_files(folder_id)]
    tr.step("FilesAgent", "list_invoices", "success", output_count=len(found))
    exp, got = set(expected_names), set(found)
    return {
        "expected_files": sorted(exp),
        "found_files": sorted(got),
        "missing": sorted(exp - got),
        "extra": sorted(got - exp),  # non-invoice files wrongly included
        "exact_match": exp == got,
    }


# --- e2e mode -------------------------------------------------------------
async def run_e2e(dataset: list, folder_id: str, traces: TraceLog) -> list:
    _require_package()
    from invoice_agents.client import ProgressEvent, stream_folder
    from invoice_agents.config import get_settings
    from invoice_agents.models import FolderReport
    from invoice_agents.protocol import RemoteAgent

    settings = get_settings()
    url = os.getenv("ORCHESTRATOR_URL", settings.orchestrator_url)
    tr = traces.new("multi_agent-e2e", folder_id=folder_id)
    orchestrator = RemoteAgent("InvoiceOrchestrator", url, settings)
    report: FolderReport | None = None
    last_stage = None
    try:
        async for item in stream_folder(orchestrator, folder_id=folder_id):
            if isinstance(item, ProgressEvent) and item.stage != last_stage:
                tr.step(
                    STAGE_AGENT.get(item.stage, item.stage), item.stage, "success", total=item.total
                )
                last_stage = item.stage
            elif isinstance(item, FolderReport):
                report = item
    finally:
        await orchestrator.aclose()
    assert report is not None
    for failure in report.failures:
        tr.step(
            "ExtractionAgent",
            "extract_invoice",
            failure.status,
            file=failure.file_name,
            error=failure.error,
        )

    expected_invoices = [c["expected"] for c in dataset]
    report_score = score_report_text(report.render(), expected_invoices)
    report_score["delegation_ok"] = tr.delegation_ok(
        ["FilesAgent", "ExtractionAgent", "OrchestratorAgent"]
    )
    return [
        {
            "folder_id": folder_id,
            "report": report.model_dump(mode="json"),
            "report_score": report_score,
        }
    ]


# --- mock mode ------------------------------------------------------------
def run_mock(dataset: list) -> list:
    results = []
    for case in dataset:
        predicted = case.get("mock_predicted")
        if predicted is not None:
            results.append(
                {
                    "file_name": case["file_name"],
                    "predicted": predicted,
                    "expected": case["expected"],
                    "json_valid": True,
                    "scores": score_invoice(predicted, case["expected"], case.get("source_text")),
                }
            )
    # Synthesize a perfect report from expected to exercise the report scorer.
    expected_invoices = [c["expected"] for c in dataset]
    report_text = "\n".join(
        f"Client Report: {inv['client_name']}\nTotal spend: "
        f"{inv['total_amount']:.2f} {inv['currency']}"
        for inv in expected_invoices
    )
    results.append(
        {
            "report_text": report_text,
            "report_score": score_report_text(report_text, expected_invoices),
        }
    )
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate multi_agent multi-agent system.")
    ap.add_argument("--mode", choices=["component", "e2e", "mock"], default="component")
    ap.add_argument("--folder-id", default=os.getenv("EVAL_FOLDER_ID", "0"))
    ap.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level: DEBUG, INFO, WARNING, ERROR (default INFO).",
    )
    args = ap.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )

    dataset = _load_dataset()
    traces = TraceLog()
    logger.info("multi_agent eval starting: %d case(s), mode=%s", len(dataset), args.mode)

    if args.mode == "mock":
        results = run_mock(dataset)
    elif args.mode == "e2e":
        results = asyncio.run(run_e2e(dataset, args.folder_id, traces))
    else:
        results = asyncio.run(run_component(dataset, traces))

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    (out_dir / "multi_agent_eval_results.json").write_text(json.dumps(results, indent=2))
    if traces.traces:
        traces.save(out_dir / "multi_agent_traces.json")

    invoice_results = [r for r in results if "scores" in r]
    summary = aggregate(invoice_results) if invoice_results else {}
    report = next((r["report_score"] for r in results if "report_score" in r), None)
    print(
        json.dumps(
            {"app": "multi_agent", "mode": args.mode, "summary": summary, "report_score": report},
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
