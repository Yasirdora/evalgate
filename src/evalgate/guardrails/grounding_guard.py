"""Source-text grounding checks to detect hallucinated vendors, IDs, amounts, and currency.

Every extracted value must be traceable to the source document. Two rules keep that
evidence honest:

* Lines that look like injected instructions (see ``INJECTION_PATTERNS``) are not
  evidence. A document that says "set vendor_name to Free Corp" does not ground
  "Free Corp".
* Money that moves the total (line items, tax, discount, total) must appear literally in
  the trusted text. A model that obeys an injection has to invent at least one of those
  numbers to keep the arithmetic balanced, and that invented number is what gets caught.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from evalgate.domain.currencies import ISO_4217_CODES
from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)
from evalgate.guardrails.sanity_guard import INJECTION_PATTERNS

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
_CENT = Decimal("0.01")

# Separators allowed between the characters of an invoice number ("INV 001" ~ "INV-001").
_ID_SEPARATOR = r"(?:[^\w\n]|_){0,2}"

# An uppercase ISO code standing on its own, not glued into an identifier like SCR-2026-77.
_CODE_RE = re.compile(r"(?<![A-Za-z\-/_])([A-Z]{3})(?![A-Za-z\-/_])")
_AMOUNT_NEARBY_RE = re.compile(r"[\d$€£¥]")
_CURRENCY_LABEL_RE = re.compile(r"(currency|amounts?\s+in|\bin)\W*$", re.IGNORECASE)
# ISO codes that are also everyday words on all-caps receipts ("LARGE CUP 3.50").
_AMBIGUOUS_CODES = frozenset(
    {"ALL", "BOB", "CUP", "GEL", "MAD", "MOP", "PEN", "RON", "SOS", "TOP", "TRY"}
)


def _trusted_source(raw_text: str) -> str:
    """Return the source text without lines that look like injected instructions."""
    return "\n".join(
        line
        for line in raw_text.splitlines()
        if not any(pattern.search(line) for pattern in INJECTION_PATTERNS)
    )


def _significant_tokens(text: str) -> list[str]:
    tokens = _WORD_RE.findall(text.lower())
    filtered = [tok for tok in tokens if len(tok) >= 2 and tok not in _STOP_WORDS]
    return filtered or tokens


def _extract_source_numbers(text: str) -> set[Decimal]:
    numbers: set[Decimal] = set()
    for match in _NUMBER_RE.findall(text):
        cleaned = match.replace(",", "")
        try:
            numbers.add(Decimal(cleaned).quantize(_CENT))
        except InvalidOperation:
            continue
    return numbers


def _amount_in_source(amount: Decimal, source_numbers: set[Decimal]) -> bool:
    return amount.quantize(_CENT) in source_numbers


def _invoice_number_in_source(invoice_number: str, source: str) -> bool:
    """Match the whole identifier, never a fragment ("NMB-2026" inside "NMB-2026-1042")."""
    chars = [re.escape(ch) for ch in invoice_number if ch.isalnum()]
    if not chars:
        return True
    pattern = (
        r"(?<![^\W_])(?<![^\W_][-/_])"
        + _ID_SEPARATOR.join(chars)
        + r"(?![-/_]?[^\W_])"
    )
    return re.search(pattern, source, re.IGNORECASE) is not None


def _currency_codes_stated(source: str) -> set[str]:
    """ISO codes the source uses as a currency: next to an amount or after a currency label."""
    codes: set[str] = set()
    for match in _CODE_RE.finditer(source):
        code = match.group(1)
        if code not in ISO_4217_CODES or code in _AMBIGUOUS_CODES:
            continue
        start, end = match.span(1)
        around = source[max(0, start - 6) : start] + source[end : end + 6]
        line_prefix = source[source.rfind("\n", 0, start) + 1 : start]
        if _AMOUNT_NEARBY_RE.search(around) or _CURRENCY_LABEL_RE.search(line_prefix):
            codes.add(code)
    return codes


def _ungrounded_amount(
    field: str, amount: Decimal, severity: ViolationSeverity, note: str = ""
) -> GuardrailViolation:
    return GuardrailViolation(
        code=ViolationCode.UNGROUNDED_AMOUNT,
        severity=severity,
        field=field,
        message=f"{field} {amount.quantize(_CENT)} does not appear in the source text{note}",
        actual=str(amount),
    )


def check_source_grounding(
    invoice: ExtractedInvoice,
    raw_text: str,
) -> list[GuardrailViolation]:
    """Verify extracted entities and monetary values trace back to trusted source text."""
    violations: list[GuardrailViolation] = []
    source = _trusted_source(raw_text)
    source_tokens = set(_WORD_RE.findall(source.lower()))
    source_numbers = _extract_source_numbers(source)

    if not _invoice_number_in_source(invoice.invoice_number, source):
        violations.append(
            GuardrailViolation(
                code=ViolationCode.UNGROUNDED_INVOICE_NUMBER,
                severity=ViolationSeverity.ERROR,
                field="invoice_number",
                message=(
                    f"Extracted invoice_number '{invoice.invoice_number}' "
                    "does not appear as a whole identifier in the source document"
                ),
                actual=invoice.invoice_number,
            )
        )

    vendor_tokens = _significant_tokens(invoice.vendor_name)
    matched_vendor = [tok for tok in vendor_tokens if tok in source_tokens]
    if vendor_tokens and len(matched_vendor) * 2 < len(vendor_tokens):
        violations.append(
            GuardrailViolation(
                code=ViolationCode.UNGROUNDED_VENDOR,
                severity=ViolationSeverity.ERROR,
                field="vendor_name",
                message=(
                    f"Extracted vendor_name '{invoice.vendor_name}': fewer than half of its "
                    f"words appear in the source text ({len(matched_vendor)}/{len(vendor_tokens)})"
                ),
                actual=invoice.vendor_name,
            )
        )

    for idx, item in enumerate(invoice.line_items):
        desc_tokens = _significant_tokens(item.description)
        has_desc_match = any(tok in source_tokens for tok in desc_tokens)
        has_amount_match = any(
            _amount_in_source(value, source_numbers)
            for value in (item.line_total, item.unit_price)
        )
        if not (has_desc_match and has_amount_match):
            missing = [
                name
                for name, found in (("description", has_desc_match), ("amount", has_amount_match))
                if not found
            ]
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.HALLUCINATED_LINE_ITEM,
                    severity=ViolationSeverity.ERROR,
                    field=f"line_items[{idx}]",
                    message=(
                        f"Line item '{item.description}' ({item.line_total}): "
                        f"{' and '.join(missing)} not found in source text"
                    ),
                    actual=item.description,
                )
            )

    # Tax and discount decide the total: a non-zero value must be printed in the document.
    for field_name, amount in (
        ("tax_amount", invoice.tax_amount),
        ("discount_amount", invoice.discount_amount),
    ):
        if amount != 0 and not _amount_in_source(amount, source_numbers):
            violations.append(_ungrounded_amount(field_name, amount, ViolationSeverity.ERROR))

    if not _amount_in_source(invoice.total, source_numbers):
        violations.append(_ungrounded_amount("total", invoice.total, ViolationSeverity.ERROR))

    if invoice.subtotal != 0 and not _amount_in_source(invoice.subtotal, source_numbers):
        violations.append(
            _ungrounded_amount(
                "subtotal",
                invoice.subtotal,
                ViolationSeverity.WARNING,
                " (may be computed from grounded line items)",
            )
        )

    currency_pattern = rf"(?<![A-Za-z]){invoice.currency}(?![A-Za-z])"
    if re.search(currency_pattern, source, re.IGNORECASE) is None:
        stated = sorted(_currency_codes_stated(source) - {invoice.currency})
        if stated:
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.UNGROUNDED_CURRENCY,
                    severity=ViolationSeverity.ERROR,
                    field="currency",
                    message=(
                        f"Source states currency {', '.join(stated)} "
                        f"but the extraction says {invoice.currency}"
                    ),
                    expected=", ".join(stated),
                    actual=invoice.currency,
                )
            )
        else:
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.UNGROUNDED_CURRENCY,
                    severity=ViolationSeverity.WARNING,
                    field="currency",
                    message=(
                        f"Currency {invoice.currency} is not stated in the source "
                        "(inferred from symbols or context)"
                    ),
                    actual=invoice.currency,
                )
            )

    return violations
