"""Exact Decimal financial arithmetic verification for extracted invoices."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)

CENT = Decimal("0.01")

# A difference of a full cent or more is a mismatch. Smaller differences only come from
# rounding a fractional-cent product (e.g. 3 x 0.335 = 1.005 printed as 1.00 or 1.01),
# which either rounding convention may legitimately produce.
DEFAULT_TOLERANCE = CENT


def _differs(computed: Decimal, stated: Decimal, tolerance: Decimal) -> bool:
    return abs(computed - stated) >= tolerance


def _cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def check_arithmetic(
    invoice: ExtractedInvoice,
    tolerance: Decimal = DEFAULT_TOLERANCE,
) -> list[GuardrailViolation]:
    """Verify line-item products, subtotal summation, and grand total to the cent."""
    violations: list[GuardrailViolation] = []

    line_sum = Decimal("0.00")
    for idx, item in enumerate(invoice.line_items):
        product = item.quantity * item.unit_price
        if _differs(product, item.line_total, tolerance):
            expected_line = _cents(product)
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

    if _differs(line_sum, invoice.subtotal, tolerance):
        expected_subtotal = _cents(line_sum)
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

    computed_total = invoice.subtotal + invoice.tax_amount - invoice.discount_amount
    if _differs(computed_total, invoice.total, tolerance):
        expected_total = _cents(computed_total)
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
