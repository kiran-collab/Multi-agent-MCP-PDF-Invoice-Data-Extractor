from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from invoice_agents.errors import ConfigurationError, LLMExtractionError
from invoice_agents.llm import GeminiInvoiceExtractor, _LLMInvoice, _strip_code_fences

from .conftest import make_settings

GOOD = {
    "invoice_id": "INV-1",
    "client_name": "Acme Corp",
    "invoice_date": "2026-05-10",
    "currency": "usd",
    "total_amount": 1250.5,
    "line_items": [
        {"description": "Hosting", "quantity": 1, "unit_price": 1250.5, "amount": 1250.5}
    ],
}


class FakeModels:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def fake_client(*responses: Any) -> tuple[Any, FakeModels]:
    models = FakeModels(list(responses))
    return SimpleNamespace(aio=SimpleNamespace(models=models)), models


def text_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(parsed=None, text=text)


async def test_uses_structured_output() -> None:
    client, models = fake_client(SimpleNamespace(parsed=_LLMInvoice.model_validate(GOOD), text=""))
    extractor = GeminiInvoiceExtractor(make_settings(), client=client)
    invoice = await extractor.extract("INVOICE...", source_file="a.pdf", source_file_id="7")
    assert invoice.client_name == "Acme Corp"
    assert invoice.currency == "USD"
    assert invoice.total_amount == Decimal("1250.5")
    assert (invoice.source_file, invoice.source_file_id) == ("a.pdf", "7")
    config = models.calls[0]["config"]
    assert config.response_schema is _LLMInvoice
    assert config.temperature == 0
    assert "<invoice>" in models.calls[0]["contents"]


async def test_falls_back_to_fenced_json_text() -> None:
    import json

    client, _ = fake_client(text_response("```json\n" + json.dumps(GOOD) + "\n```"))
    invoice = await GeminiInvoiceExtractor(make_settings(), client=client).extract("x")
    assert invoice.invoice_id == "INV-1"


async def test_retries_malformed_output_then_succeeds() -> None:
    import json

    client, models = fake_client(text_response("not json"), text_response(json.dumps(GOOD)))
    invoice = await GeminiInvoiceExtractor(make_settings(), client=client).extract("x")
    assert invoice.invoice_id == "INV-1"
    assert len(models.calls) == 2


async def test_gives_up_after_repeated_malformed_output() -> None:
    client, _ = fake_client(text_response("nope"), text_response("still nope"))
    with pytest.raises(LLMExtractionError, match="unparseable"):
        await GeminiInvoiceExtractor(make_settings(), client=client).extract("x")


async def test_sdk_errors_become_extraction_errors() -> None:
    client, _ = fake_client(RuntimeError("503"), RuntimeError("503"))
    with pytest.raises(LLMExtractionError, match="LLM request failed"):
        await GeminiInvoiceExtractor(make_settings(), client=client).extract("x")


async def test_truncates_long_invoices_with_warning() -> None:
    client, models = fake_client(SimpleNamespace(parsed=_LLMInvoice.model_validate(GOOD), text=""))
    settings = make_settings(max_invoice_chars=1000)
    invoice = await GeminiInvoiceExtractor(settings, client=client).extract("x" * 5000)
    assert any("truncated" in w for w in invoice.warnings)
    assert len(models.calls[0]["contents"]) < 1100


async def test_parse_folder_id() -> None:
    client, _ = fake_client(
        text_response('{"folder_id": " 12345 "}'), text_response('{"folder_id": null}')
    )
    extractor = GeminiInvoiceExtractor(make_settings(), client=client)
    assert (
        await extractor.parse_folder_id("the march invoices folder, id twelve three four five")
        == "12345"
    )
    assert await extractor.parse_folder_id("hello") is None


async def test_parse_folder_id_swallows_errors() -> None:
    client, _ = fake_client(RuntimeError("down"))
    assert await GeminiInvoiceExtractor(make_settings(), client=client).parse_folder_id("x") is None


def test_missing_credentials_is_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_CLOUD_PROJECT",
    ):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ConfigurationError):
        GeminiInvoiceExtractor(make_settings())


@pytest.mark.parametrize(
    ("raw", "expected"), [("```json\n{}\n```", "{}"), ("```\n[]\n```", "[]"), (" {} ", "{}")]
)
def test_strip_code_fences(raw: str, expected: str) -> None:
    assert _strip_code_fences(raw) == expected
