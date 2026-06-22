"""Unit tests for strict domain models and monetary parsing."""

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from evalgate.domain.models import ExtractedInvoice, InvoiceLineItem


def _valid_payload() -> dict:
    return {
        "vendor_name": "Acme Cloud Services",
        "invoice_number": "INV-2026-0042",
        "invoice_date": "2026-10-01",
        "due_date": "2026-10-31",
        "currency": "usd",
        "line_items": [
            {
                "description": "Managed Compute Cluster",
                "quantity": 2,
                "unit_price": 19.99,
                "line_total": "39.98",
            }
        ],
        "subtotal": "39.98",
        "tax_amount": "3.20",
        "discount_amount": "0.00",
        "total": "43.18",
    }


def test_extracted_invoice_normalizes_currency_and_exact_decimals() -> None:
    invoice = ExtractedInvoice.model_validate(_valid_payload())

    assert invoice.currency == "USD"
    assert invoice.invoice_date == date(2026, 10, 1)
    assert invoice.line_items[0].unit_price == Decimal("19.99")
    assert invoice.total == Decimal("43.18")


def test_extracted_invoice_rejects_extra_hallucinated_keys() -> None:
    payload = _valid_payload()
    payload["confidence_score"] = 0.99

    with pytest.raises(ValidationError):
        ExtractedInvoice.model_validate(payload)


def test_line_item_rejects_boolean_or_non_finite_values() -> None:
    with pytest.raises(ValidationError):
        InvoiceLineItem(
            description="Support Plan",
            quantity=True,
            unit_price="10.00",
            line_total="10.00",
        )

    with pytest.raises(ValidationError):
        InvoiceLineItem(
            description="Support Plan",
            quantity="1",
            unit_price="NaN",
            line_total="10.00",
        )


def test_extracted_invoice_rejects_empty_line_items_and_bad_currency() -> None:
    payload = _valid_payload()
    payload["line_items"] = []
    with pytest.raises(ValidationError):
        ExtractedInvoice.model_validate(payload)

    payload = _valid_payload()
    payload["currency"] = "DOLLAR"
    with pytest.raises(ValidationError):
        ExtractedInvoice.model_validate(payload)
