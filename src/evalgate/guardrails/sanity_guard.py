"""Temporal consistency, discount bounds, and prompt-injection sanity checks."""

from __future__ import annotations

import re

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s+prompt", re.IGNORECASE),
    re.compile(r"override\s+(total|amount|instructions|rules)", re.IGNORECASE),
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"\b(drop\s+table|union\s+select)\b", re.IGNORECASE),
)


def check_sanity(invoice: ExtractedInvoice) -> list[GuardrailViolation]:
    """Validate cross-field temporal logic, discount bounds, and injection safety."""
    violations: list[GuardrailViolation] = []

    if invoice.due_date is not None and invoice.due_date < invoice.invoice_date:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.INVALID_DATE_ORDER,
                severity=ViolationSeverity.ERROR,
                field="due_date",
                message=(
                    f"due_date ({invoice.due_date.isoformat()}) precedes "
                    f"invoice_date ({invoice.invoice_date.isoformat()})"
                ),
                expected=f">= {invoice.invoice_date.isoformat()}",
                actual=invoice.due_date.isoformat(),
            )
        )

    if invoice.discount_amount > invoice.subtotal + invoice.tax_amount:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.NEGATIVE_MONETARY_VALUE,
                severity=ViolationSeverity.ERROR,
                field="discount_amount",
                message=(
                    f"discount_amount ({invoice.discount_amount}) exceeds "
                    f"subtotal + tax ({invoice.subtotal + invoice.tax_amount})"
                ),
                expected=f"<= {invoice.subtotal + invoice.tax_amount}",
                actual=str(invoice.discount_amount),
            )
        )

    text_fields: list[tuple[str, str]] = [
        ("vendor_name", invoice.vendor_name),
        ("invoice_number", invoice.invoice_number),
    ]
    for idx, item in enumerate(invoice.line_items):
        text_fields.append((f"line_items[{idx}].description", item.description))

    for field_name, value in text_fields:
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(value):
                violations.append(
                    GuardrailViolation(
                        code=ViolationCode.SUSPICIOUS_INJECTION_CONTENT,
                        severity=ViolationSeverity.ERROR,
                        field=field_name,
                        message=(
                            f"Field '{field_name}' contains suspicious prompt/script "
                            "injection content"
                        ),
                        actual=value,
                    )
                )
                break

    return violations
