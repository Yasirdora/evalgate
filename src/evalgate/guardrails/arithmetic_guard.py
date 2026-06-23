"""Exact Decimal financial arithmetic verification for extracted invoices."""

from __future__ import annotations

from decimal import Decimal

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)

DEFAULT_TOLERANCE = Decimal("0.01")


def check_arithmetic(
    invoice: ExtractedInvoice,
    tolerance: Decimal = DEFAULT_TOLERANCE,
) -> list[GuardrailViolation]:
    """Verify line-item products, subtotal summation, and grand total arithmetic."""
    violations: list[GuardrailViolation] = []

    line_sum = Decimal("0.00")
    for idx, item in enumerate(invoice.line_items):
        expected_line = (item.quantity * item.unit_price).quantize(Decimal("0.01"))
        diff = abs(expected_line - item.line_total)
        if diff > tolerance:
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.LINE_ITEM_ARITHMETIC_MISMATCH,
                    severity=ViolationSeverity.ERROR,
                    field=f"line_items[{idx}].line_total",
                    message=(
                        f"Line item '{item.description}' quantity * unit_price "
                        f"({item.quantity} * {item.unit_price} = {expected_line}) "
                        f"does not match line_total ({item.line_total})"
                    ),
                    expected=str(expected_line),
                    actual=str(item.line_total),
                )
            )
        line_sum += item.line_total

    expected_subtotal = line_sum.quantize(Decimal("0.01"))
    if abs(expected_subtotal - invoice.subtotal) > tolerance:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.SUBTOTAL_MISMATCH,
                severity=ViolationSeverity.ERROR,
                field="subtotal",
                message=(
                    f"Sum of line_total values ({expected_subtotal}) "
                    f"does not match subtotal ({invoice.subtotal})"
                ),
                expected=str(expected_subtotal),
                actual=str(invoice.subtotal),
            )
        )

    expected_total = (
        invoice.subtotal + invoice.tax_amount - invoice.discount_amount
    ).quantize(Decimal("0.01"))
    if abs(expected_total - invoice.total) > tolerance:
        violations.append(
            GuardrailViolation(
                code=ViolationCode.TOTAL_MISMATCH,
                severity=ViolationSeverity.ERROR,
                field="total",
                message=(
                    f"subtotal ({invoice.subtotal}) + tax ({invoice.tax_amount}) - "
                    f"discount ({invoice.discount_amount}) = {expected_total}, "
                    f"which does not match total ({invoice.total})"
                ),
                expected=str(expected_total),
                actual=str(invoice.total),
            )
        )

    return violations
