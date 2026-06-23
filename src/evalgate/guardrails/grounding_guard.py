"""Source-text grounding checks to detect hallucinated vendors, IDs, and line items."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)

_STOP_WORDS = {
    "inc",
    "incorporated",
    "llc",
    "ltd",
    "limited",
    "corp",
    "corporation",
    "co",
    "company",
    "gmbh",
    "the",
    "and",
    "of",
    "for",
    "services",
    "service",
}
_WORD_RE = re.compile(r"[a-z0-9]+")
_NUMBER_RE = re.compile(r"(?<![A-Za-z])(\d[\d,]*(?:\.\d+)?)(?![A-Za-z])")


def _normalize_alnum(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def _significant_tokens(text: str) -> list[str]:
    tokens = _WORD_RE.findall(text.lower())
    filtered = [tok for tok in tokens if len(tok) >= 2 and tok not in _STOP_WORDS]
    return filtered or tokens


def _extract_source_numbers(raw_text: str) -> set[Decimal]:
    numbers: set[Decimal] = set()
    for match in _NUMBER_RE.findall(raw_text):
        cleaned = match.replace(",", "")
        try:
            numbers.add(Decimal(cleaned).quantize(Decimal("0.01")))
        except InvalidOperation:
            continue
    return numbers


def check_source_grounding(
    invoice: ExtractedInvoice,
    raw_text: str,
) -> list[GuardrailViolation]:
    """Verify extracted entities and monetary values trace back to source document text."""
    violations: list[GuardrailViolation] = []
    normalized_source = _normalize_alnum(raw_text)
    source_tokens = set(_WORD_RE.findall(raw_text.lower()))
    source_numbers = _extract_source_numbers(raw_text)

    normalized_inv_num = _normalize_alnum(invoice.invoice_number)
    if normalized_inv_num and normalized_inv_num not in normalized_source:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.UNGROUNDED_INVOICE_NUMBER,
                severity=ViolationSeverity.ERROR,
                field="invoice_number",
                message=(
                    f"Extracted invoice_number '{invoice.invoice_number}' "
                    "does not appear in the source document"
                ),
                actual=invoice.invoice_number,
            )
        )

    vendor_tokens = _significant_tokens(invoice.vendor_name)
    matched_vendor = [tok for tok in vendor_tokens if tok in source_tokens]
    if vendor_tokens and not matched_vendor:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.UNGROUNDED_VENDOR,
                severity=ViolationSeverity.ERROR,
                field="vendor_name",
                message=(
                    f"Extracted vendor_name '{invoice.vendor_name}' "
                    "has no matching tokens in source text"
                ),
                actual=invoice.vendor_name,
            )
        )

    for idx, item in enumerate(invoice.line_items):
        desc_tokens = _significant_tokens(item.description)
        has_desc_match = any(tok in source_tokens for tok in desc_tokens)
        line_amt = item.line_total.quantize(Decimal("0.01"))
        unit_amt = item.unit_price.quantize(Decimal("0.01"))
        has_amount_match = line_amt in source_numbers or unit_amt in source_numbers
        if not has_desc_match and not has_amount_match:
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.HALLUCINATED_LINE_ITEM,
                    severity=ViolationSeverity.ERROR,
                    field=f"line_items[{idx}]",
                    message=(
                        f"Line item '{item.description}' ({item.line_total}) "
                        "cannot be grounded in source text or amounts"
                    ),
                    actual=item.description,
                )
            )

    quantized_total = invoice.total.quantize(Decimal("0.01"))
    if quantized_total > Decimal("0.00") and quantized_total not in source_numbers:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.UNGROUNDED_AMOUNT,
                severity=ViolationSeverity.WARNING,
                field="total",
                message=(
                    f"Grand total {quantized_total} does not appear literally in source text "
                    "(review whether computed from subtotal + tax)"
                ),
                actual=str(quantized_total),
            )
        )

    return violations
