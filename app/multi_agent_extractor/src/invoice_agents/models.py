"""Domain models shared by all three agents and their A2A payloads.

Money is held as `Decimal` (serialised to JSON numbers) so per-client totals do
not accumulate float error. Every model doubles as the wire contract between
agents: payloads are `model_dump(mode="json")` on one side and
`model_validate(...)` on the other.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, field_validator

AMOUNT_TOLERANCE = Decimal("0.01")
_CENT = Decimal("0.01")


def _coerce_decimal(value: Any) -> Any:
    """Accept numbers and human-formatted strings like "$1,250.50" or "(12.00)"."""
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, str):
        text = value.strip()
        negative = text.startswith("(") and text.endswith(")")
        text = re.sub(r"[^\d.\-]", "", text)
        try:
            number = Decimal(text) if text not in ("", "-", ".") else Decimal(0)
        except InvalidOperation:
            return value  # let pydantic report a proper validation error
        return -number if negative else number
    return value


Money = Annotated[
    Decimal,
    BeforeValidator(_coerce_decimal),
    PlainSerializer(float, return_type=float, when_used="json"),
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class FileRef(_Model):
    """A candidate invoice file in Box."""

    id: str = Field(min_length=1)
    name: str = ""


class LineItem(_Model):
    description: str = ""
    quantity: Money = Decimal(1)
    unit_price: Money = Decimal(0)
    amount: Money = Decimal(0)


class Invoice(_Model):
    invoice_id: str = ""
    client_name: str = ""
    invoice_date: str = ""
    currency: str = "USD"
    total_amount: Money = Decimal(0)
    line_items: list[LineItem] = Field(default_factory=list)
    source_file: str = ""
    source_file_id: str = ""
    warnings: list[str] = Field(default_factory=list)

    @field_validator("currency", mode="before")
    @classmethod
    def _normalise_currency(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().upper()
            return {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR"}.get(v, v) or "USD"
        return v

    def with_consistency_warnings(self) -> Invoice:
        """Return a copy annotated with data-quality warnings (never raises)."""
        warnings = list(self.warnings)
        if not self.client_name:
            warnings.append("client_name missing")
        if self.total_amount <= 0:
            warnings.append("total_amount is zero or negative")
        if self.line_items:
            items_sum = sum((li.amount for li in self.line_items), Decimal(0))
            # Tax/shipping often make total > items; only flag when items exceed total.
            if items_sum - self.total_amount > AMOUNT_TOLERANCE:
                warnings.append(f"line items sum {items_sum} exceeds total {self.total_amount}")
        return self.model_copy(update={"warnings": warnings})


ExtractionStatus = Literal["ok", "empty", "error"]


class ExtractionResult(_Model):
    """Outcome of processing one file. `invoice` is set iff status == "ok"."""

    file_id: str
    file_name: str = ""
    status: ExtractionStatus
    invoice: Invoice | None = None
    error: str | None = None


def client_key(name: str) -> str:
    """Grouping key: case-, whitespace- and punctuation-insensitive."""
    return re.sub(r"[\s.,]+", " ", name).strip().casefold() or "unknown"


class ClientReport(_Model):
    client_name: str
    invoice_count: int
    totals_by_currency: dict[str, Money]
    products: list[str]
    invoices: list[Invoice]

    def render(self) -> str:
        lines = [
            f"Client Report: {self.client_name}",
            "=" * 40,
            f"Invoices processed : {self.invoice_count}",
        ]
        for currency, total in sorted(self.totals_by_currency.items()):
            lines.append(f"Total spend        : {_fmt(total)} {currency}")
        lines += ["", "Products purchased:"]
        lines += [f"  - {p}" for p in self.products] or ["  (none)"]
        lines += ["", "Invoice breakdown:"]
        for inv in self.invoices:
            lines.append(
                f"  - {inv.invoice_id or '(no id)'} ({inv.invoice_date or 'n/a'}): "
                f"{_fmt(inv.total_amount)} {inv.currency}"
                + (f"  [{inv.source_file}]" if inv.source_file else "")
            )
            lines += [f"      ! {w}" for w in inv.warnings]
        return "\n".join(lines)


class FolderReport(_Model):
    """The orchestrator's final output for one Box folder."""

    folder_id: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    files_found: int
    invoices_extracted: int
    clients: list[ClientReport]
    failures: list[ExtractionResult] = Field(default_factory=list)
    truncated: bool = False  # True when the folder exceeded MAX_FILES

    def render(self) -> str:
        header = [
            f"Invoice summary for Box folder {self.folder_id}",
            f"Files found: {self.files_found} | extracted: {self.invoices_extracted} "
            f"| failed/skipped: {len(self.failures)}",
        ]
        if self.truncated:
            header.append(
                "WARNING: folder exceeded the file limit; only the first files were processed."
            )
        sections = ["\n".join(header)]
        sections += [c.render() for c in self.clients]
        if self.failures:
            sections.append(
                "Files not processed:\n"
                + "\n".join(
                    f"  - {f.file_name or f.file_id} [{f.status}]: {f.error or 'no detail'}"
                    for f in self.failures
                )
            )
        if not self.clients:
            sections.append("No invoices were extracted.")
        return "\n\n".join(sections)


def _fmt(amount: Decimal) -> str:
    return f"{amount.quantize(_CENT, rounding=ROUND_HALF_UP):.2f}"


def build_client_reports(invoices: list[Invoice]) -> list[ClientReport]:
    """Group invoices by client and aggregate totals per currency.

    Reports are sorted by client name; the display name is the most common
    spelling seen for that client.
    """
    groups: dict[str, list[Invoice]] = {}
    for inv in invoices:
        groups.setdefault(client_key(inv.client_name), []).append(inv)

    reports = []
    for invs in groups.values():
        names = Counter(i.client_name for i in invs if i.client_name)
        display = names.most_common(1)[0][0] if names else "Unknown"
        totals: dict[str, Decimal] = {}
        for inv in invs:
            totals[inv.currency] = totals.get(inv.currency, Decimal(0)) + inv.total_amount
        products = sorted(
            {li.description for inv in invs for li in inv.line_items if li.description}
        )
        reports.append(
            ClientReport(
                client_name=display,
                invoice_count=len(invs),
                totals_by_currency=totals,
                products=products,
                invoices=sorted(invs, key=lambda i: (i.invoice_date, i.invoice_id)),
            )
        )
    return sorted(reports, key=lambda r: r.client_name.casefold())
