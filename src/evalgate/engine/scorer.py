"""Ground-truth accuracy scoring and latency percentile helpers."""

from __future__ import annotations

import math
import re

from evalgate.domain.models import ExtractedInvoice, InvoiceLineItem

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _norm_text(value: str) -> str:
    return " ".join(value.lower().split())


def _token_jaccard(a: str, b: str) -> float:
    tokens_a = set(_TOKEN_RE.findall(a.lower()))
    tokens_b = set(_TOKEN_RE.findall(b.lower()))
    if not tokens_a and not tokens_b:
        return 1.0
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def _line_items_match(actual: InvoiceLineItem, expected: InvoiceLineItem) -> bool:
    if (
        actual.quantity != expected.quantity
        or actual.unit_price != expected.unit_price
        or actual.line_total != expected.line_total
    ):
        return False
    if _norm_text(actual.description) == _norm_text(expected.description):
        return True
    return _token_jaccard(actual.description, expected.description) >= 0.75


def score_invoice(
    extracted: ExtractedInvoice | None,
    expected: ExtractedInvoice,
) -> tuple[float, float]:
    """Compute (field_accuracy, line_item_f1) against golden ground truth."""
    if extracted is None:
        return 0.0, 0.0

    checks = [
        _norm_text(extracted.vendor_name) == _norm_text(expected.vendor_name),
        _norm_text(extracted.invoice_number) == _norm_text(expected.invoice_number),
        extracted.invoice_date == expected.invoice_date,
        extracted.due_date == expected.due_date,
        extracted.currency == expected.currency,
        extracted.subtotal == expected.subtotal,
        extracted.tax_amount == expected.tax_amount,
        extracted.discount_amount == expected.discount_amount,
        extracted.total == expected.total,
    ]
    field_accuracy = round(sum(1 for ok in checks if ok) / len(checks), 4)

    matched_expected: set[int] = set()
    true_positives = 0
    for act_item in extracted.line_items:
        for exp_idx, exp_item in enumerate(expected.line_items):
            if exp_idx in matched_expected:
                continue
            if _line_items_match(act_item, exp_item):
                matched_expected.add(exp_idx)
                true_positives += 1
                break

    if true_positives == 0:
        return field_accuracy, 0.0

    precision = true_positives / len(extracted.line_items)
    recall = true_positives / len(expected.line_items)
    f1 = round((2.0 * precision * recall) / (precision + recall), 4)
    return field_accuracy, f1


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) for a list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return round(ordered[lower], 2)
    fraction = rank - lower
    interpolated = ordered[lower] + (ordered[upper] - ordered[lower]) * fraction
    return round(interpolated, 2)
