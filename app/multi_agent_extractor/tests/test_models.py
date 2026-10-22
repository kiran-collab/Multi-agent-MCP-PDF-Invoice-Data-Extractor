from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from invoice_agents.models import (
    ExtractionResult,
    FolderReport,
    Invoice,
    LineItem,
    build_client_reports,
    client_key,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1250.5, Decimal("1250.5")),
        ("$1,250.50", Decimal("1250.50")),
        ("(12.00)", Decimal("-12.00")),
        ("", Decimal(0)),
        (None, Decimal(0)),
        ("EUR 99", Decimal("99")),
    ],
)
def test_money_coercion(raw: object, expected: Decimal) -> None:
    assert Invoice(total_amount=raw).total_amount == expected  # type: ignore[arg-type]


def test_money_rejects_garbage() -> None:
    with pytest.raises(ValidationError):
        Invoice(total_amount="1.2.3")  # type: ignore[arg-type]


def test_money_serialises_as_json_number() -> None:
    dumped = Invoice(total_amount=Decimal("10.10")).model_dump(mode="json")
    assert dumped["total_amount"] == 10.1


@pytest.mark.parametrize(
    ("raw", "expected"), [("usd", "USD"), ("€", "EUR"), ("", "USD"), (" gbp ", "GBP")]
)
def test_currency_normalisation(raw: str, expected: str) -> None:
    assert Invoice(currency=raw).currency == expected


def test_consistency_warnings() -> None:
    inv = Invoice(
        client_name="",
        total_amount=Decimal(100),
        line_items=[
            LineItem(description="a", amount=Decimal(80)),
            LineItem(description="b", amount=Decimal(30)),
        ],
    ).with_consistency_warnings()
    assert "client_name missing" in inv.warnings
    assert any("exceeds total" in w for w in inv.warnings)


def test_no_warning_when_total_includes_tax() -> None:
    inv = Invoice(
        client_name="Acme",
        total_amount=Decimal(110),
        line_items=[LineItem(description="a", amount=Decimal(100))],
    ).with_consistency_warnings()
    assert inv.warnings == []


def test_client_key_is_case_and_punctuation_insensitive() -> None:
    assert client_key("ACME  Corp.") == client_key("acme corp") == "acme corp"
    assert client_key("") == "unknown"


def test_build_client_reports_groups_and_keeps_currencies_separate() -> None:
    invoices = [
        Invoice(
            invoice_id="1",
            client_name="Acme Corp",
            currency="USD",
            total_amount=Decimal("100.10"),
            line_items=[LineItem(description="Hosting")],
        ),
        Invoice(
            invoice_id="2",
            client_name="ACME Corp",
            currency="USD",
            total_amount=Decimal("0.20"),
            line_items=[LineItem(description="Hosting")],
        ),
        Invoice(invoice_id="3", client_name="Acme Corp", currency="EUR", total_amount=Decimal(50)),
        Invoice(invoice_id="4", client_name="Beta", total_amount=Decimal(5)),
    ]
    reports = build_client_reports(invoices)
    assert [r.client_name for r in reports] == ["Acme Corp", "Beta"]
    acme = reports[0]
    assert acme.invoice_count == 3
    assert acme.totals_by_currency == {"USD": Decimal("100.30"), "EUR": Decimal(50)}
    assert acme.products == ["Hosting"]  # de-duplicated


def test_unnamed_clients_group_as_unknown() -> None:
    reports = build_client_reports(
        [Invoice(total_amount=Decimal(1)), Invoice(total_amount=Decimal(2))]
    )
    assert len(reports) == 1
    assert reports[0].client_name == "Unknown"


def test_folder_report_render() -> None:
    report = FolderReport(
        folder_id="9",
        files_found=2,
        invoices_extracted=1,
        clients=build_client_reports(
            [
                Invoice(
                    invoice_id="I-1",
                    client_name="Acme",
                    total_amount=Decimal("1250.5"),
                    warnings=["check me"],
                )
            ]
        ),
        failures=[
            ExtractionResult(file_id="2", file_name="x.png", status="empty", error="no text")
        ],
        truncated=True,
    )
    text = report.render()
    assert "Client Report: Acme" in text
    assert "1250.50 USD" in text
    assert "! check me" in text
    assert "x.png [empty]: no text" in text
    assert "exceeded the file limit" in text


def test_empty_folder_report_render() -> None:
    text = FolderReport(folder_id="1", files_found=0, invoices_extracted=0, clients=[]).render()
    assert "No invoices were extracted." in text
