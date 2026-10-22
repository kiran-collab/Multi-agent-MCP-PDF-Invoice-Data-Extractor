from __future__ import annotations

import io
import json
import logging

import pytest

from invoice_agents import cli
from invoice_agents.config import Settings
from invoice_agents.observability import JsonFormatter, bind, configure_logging

from .conftest import make_settings


def test_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOX_MCP_ARGS", '--token-file "/run/secrets/box token"')
    monkeypatch.setenv("INVOICE_EXTENSIONS", "pdf, .PNG")
    monkeypatch.setenv("INVOICE_LLM_MODEL", "gemini-test")
    monkeypatch.setenv("FILES_AGENT_URL", "http://files:8001/")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.box_mcp_args == ["--token-file", "/run/secrets/box token"]
    assert s.invoice_extensions == [".pdf", ".png"]
    assert s.llm_model == "gemini-test"
    assert s.files_agent_url == "http://files:8001"


def test_advertised_url() -> None:
    assert make_settings().advertised_url("files") == "http://localhost:8001"
    assert (
        make_settings(public_url="https://files.example.com").advertised_url("files")
        == "https://files.example.com"
    )


def test_secrets_are_not_printed() -> None:
    s = make_settings(google_api_key="AIza-secret", a2a_api_key="k")
    assert "AIza-secret" not in repr(s)


def test_json_logging_includes_bound_context() -> None:
    stream = io.StringIO()
    configure_logging("INFO", "json", "test-svc")
    handler = logging.getLogger().handlers[0]
    handler.setStream(stream)  # type: ignore[attr-defined]
    with bind(task_id="t-1", file_id="f-9"):
        logging.getLogger("x").info("hello", extra={"count": 3})
    record = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert record["msg"] == "hello"
    assert record["service"] == "test-svc"
    assert (record["task_id"], record["file_id"], record["count"]) == ("t-1", "f-9", 3)


def test_json_formatter_includes_exceptions() -> None:
    error = ValueError("boom")
    record = logging.LogRecord(
        "x", logging.ERROR, __file__, 1, "failed", None, (ValueError, error, error.__traceback__)
    )
    assert "ValueError: boom" in json.loads(JsonFormatter("s").format(record))["exc"]


def test_cli_requires_a_target() -> None:
    with pytest.raises(SystemExit):
        cli.main(["run"])


def test_cli_rejects_unknown_role() -> None:
    with pytest.raises(SystemExit):
        cli.main(["serve", "billing"])


def test_cli_run_reports_unreachable_orchestrator(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("A2A_MAX_ATTEMPTS", "1")
    cli.get_settings.cache_clear()
    try:
        code = cli.main(["run", "--folder-id", "1", "--orchestrator-url", "http://127.0.0.1:9"])
    finally:
        cli.get_settings.cache_clear()
    assert code == 1
    assert "unreachable" in capsys.readouterr().err
