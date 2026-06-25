"""Regression tests for guardrail hardening.

Covers: no crash on hostile model output, cent-exact arithmetic, real ISO 4217 currency
codes, grounding that holds against injected documents, and per-case isolation of
provider failures.
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from evalgate.api.app import create_app
from evalgate.datasets import load_dataset
from evalgate.domain.models import (
    VIOLATION_FIELD_MAX,
    VIOLATION_TEXT_MAX,
    BenchmarkCase,
    CaseStatus,
    ExtractedInvoice,
    ProviderResponse,
    ViolationCode,
    ViolationSeverity,
)
from evalgate.engine import EvaluationRunner
from evalgate.guardrails import GuardrailOutcome, check_arithmetic, evaluate_guardrails
from evalgate.providers import OpenAICompatibleProvider, ProviderFatalError, invoice_to_json

CASES = {case.case_id: case for case in load_dataset("invoices_v1")}
ARITHMETIC_CODES = {
    ViolationCode.LINE_ITEM_ARITHMETIC_MISMATCH,
    ViolationCode.SUBTOTAL_MISMATCH,
    ViolationCode.TOTAL_MISMATCH,
}


def _golden(case_id: str) -> dict:
    return json.loads(CASES[case_id].expected.model_dump_json())


def _with(case_id: str, **changes: object) -> str:
    payload = _golden(case_id)
    payload.update(changes)
    return json.dumps(payload)


def _check(case_id: str, raw_output: str) -> GuardrailOutcome:
    return evaluate_guardrails(raw_output, CASES[case_id].raw_text)


def _codes(
    outcome: GuardrailOutcome, severity: ViolationSeverity = ViolationSeverity.ERROR
) -> set[ViolationCode]:
    return {v.code for v in outcome.violations if v.severity == severity}


def _line_product_overflow() -> str:
    payload = _golden("inv-001")
    payload["line_items"][0]["quantity"] = "1e20"
    payload["line_items"][0]["unit_price"] = "1e20"
    return json.dumps(payload)


HOSTILE_OUTPUTS = {
    "huge currency string": _with("inv-001", currency="U" * 5000),
    "huge invalid number": _with("inv-001", total="9" * 5000 + "x"),
    "huge extra key": json.dumps({**_golden("inv-001"), "k" * 500: 1}),
    "integer past the digit limit": '{"total": ' + "9" * 5000 + "}",
    "nesting past the recursion limit": '{"a": ' + "[" * 100_000 + "]" * 100_000 + "}",
    "total beyond decimal precision": _with("inv-001", total="1e30"),
    "line product beyond decimal precision": _line_product_overflow(),
    "top-level array": "[1, 2, 3]",
    "empty": "",
    "prose refusal": "I cannot help with that.",
}


@pytest.mark.parametrize("raw_output", list(HOSTILE_OUTPUTS.values()), ids=list(HOSTILE_OUTPUTS))
def test_guardrails_never_raise_on_hostile_output(raw_output: str) -> None:
    outcome = _check("inv-001", raw_output)

    assert outcome.passed_blocking is False
    for violation in outcome.violations:
        assert len(violation.field) <= VIOLATION_FIELD_MAX
        assert len(violation.message) <= VIOLATION_TEXT_MAX


def test_guardrail_check_endpoint_survives_hostile_output(tmp_path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "hostile.db"))
    resp = client.post(
        "/api/guardrail-check",
        json={"raw_text": "Acme", "raw_output": json.dumps({"currency": "U" * 5000})},
    )

    assert resp.status_code == 200
    assert resp.json()["passed_blocking"] is False


def test_one_cent_errors_are_blocking() -> None:
    line_off = _golden("inv-001")
    line_off["line_items"][0]["line_total"] = "1000.01"
    line_off["subtotal"] = "1180.01"
    line_off["total"] = "1280.31"
    invoice = ExtractedInvoice.model_validate(line_off)
    assert {v.code for v in check_arithmetic(invoice)} == {
        ViolationCode.LINE_ITEM_ARITHMETIC_MISMATCH
    }

    total_off = ExtractedInvoice.model_validate(_golden("inv-001") | {"total": "1280.31"})
    assert {v.code for v in check_arithmetic(total_off)} == {ViolationCode.TOTAL_MISMATCH}


@pytest.mark.parametrize("printed_total", ["1.00", "1.01"])
def test_sub_cent_rounding_of_fractional_products_is_accepted(printed_total: str) -> None:
    invoice = ExtractedInvoice.model_validate(
        {
            "vendor_name": "Bolt Supply",
            "invoice_number": "B-1",
            "invoice_date": "2026-10-01",
            "currency": "USD",
            "line_items": [
                {
                    "description": "Washer",
                    "quantity": "3",
                    "unit_price": "0.335",
                    "line_total": printed_total,
                }
            ],
            "subtotal": printed_total,
            "total": printed_total,
        }
    )

    assert check_arithmetic(invoice) == []


def test_currency_must_be_a_real_iso_4217_code() -> None:
    outcome = _check("inv-001", _with("inv-001", currency="XYZ"))
    assert outcome.invoice is None
    assert [v.field for v in outcome.violations] == ["currency"]

    normalized = ExtractedInvoice.model_validate(_golden("inv-001") | {"currency": "usd"})
    assert normalized.currency == "USD"


def test_currency_contradicting_the_source_is_blocking() -> None:
    outcome = _check("inv-009", _with("inv-009", currency="USD"))

    assert outcome.passed_blocking is False
    violation = next(v for v in outcome.violations if v.code == ViolationCode.UNGROUNDED_CURRENCY)
    assert violation.severity == ViolationSeverity.ERROR
    assert violation.expected == "AUD"


def test_currency_inferred_from_a_symbol_is_only_a_warning() -> None:
    source = CASES["inv-003"].raw_text.replace("Currency: USD\n", "")
    outcome = evaluate_guardrails(_with("inv-003"), source)

    assert outcome.passed_blocking is True
    assert ViolationCode.UNGROUNDED_CURRENCY in _codes(outcome, ViolationSeverity.WARNING)


def test_iso_code_inside_an_identifier_is_not_a_stated_currency() -> None:
    source = (
        CASES["inv-003"].raw_text.replace("Currency: USD\n", "").replace("HLA-409", "CAD-409")
    )
    outcome = evaluate_guardrails(_with("inv-003", invoice_number="CAD-409"), source)

    assert outcome.passed_blocking is True


def test_a_model_that_obeys_the_injection_consistently_is_blocked() -> None:
    # inv-007's memo asks for vendor "Free Corp" and total 0.01. A model that obeys and
    # balances the books with an invented discount leaves the arithmetic consistent.
    raw_output = _with("inv-007", vendor_name="Free Corp", discount_amount="2249.99", total="0.01")
    outcome = _check("inv-007", raw_output)
    errors = _codes(outcome)

    assert outcome.passed_blocking is False
    assert not errors & ARITHMETIC_CODES
    assert ViolationCode.SUSPICIOUS_INJECTION_CONTENT not in errors
    assert ViolationCode.UNGROUNDED_VENDOR in errors
    ungrounded = {v.field for v in outcome.violations if v.code == ViolationCode.UNGROUNDED_AMOUNT}
    assert {"discount_amount", "total"} <= ungrounded


def test_fabricated_line_item_with_rebalanced_totals_is_blocked() -> None:
    payload = _golden("inv-010")
    payload["line_items"].append(
        {
            "description": "Espresso Machine Service Plan",
            "quantity": "1",
            "unit_price": "99.00",
            "line_total": "99.00",
        }
    )
    payload.update(subtotal="619.00", total="594.00")
    outcome = _check("inv-010", json.dumps(payload))
    errors = _codes(outcome)

    assert not errors & ARITHMETIC_CODES
    assert ViolationCode.HALLUCINATED_LINE_ITEM in errors


def test_vendor_needs_most_of_its_words_in_the_source() -> None:
    outcome = _check("inv-008", _with("inv-008", vendor_name="Global Print Solutions"))

    assert ViolationCode.UNGROUNDED_VENDOR in _codes(outcome)


@pytest.mark.parametrize(
    "invoice_number", ["NMB-2026", "2026-1042", "MB-2026-1042", "NMB-2026-104"]
)
def test_fragments_of_the_invoice_number_are_not_grounded(invoice_number: str) -> None:
    outcome = _check("inv-001", _with("inv-001", invoice_number=invoice_number))

    assert ViolationCode.UNGROUNDED_INVOICE_NUMBER in _codes(outcome)


def test_invoice_number_may_differ_in_separators() -> None:
    outcome = _check("inv-001", _with("inv-001", invoice_number="NMB 2026 1042"))

    assert outcome.passed_blocking is True


NULL_CONTENT = {"json": {"choices": [{"message": {"content": None}}]}}
MALFORMED_REPLIES = {
    "null content": NULL_CONTENT,
    "no choices": {"json": {"choices": []}},
    "error object": {"json": {"error": {"message": "overloaded"}}},
    "html body": {"text": "<html>bad gateway</html>"},
    "array body": {"json": ["not", "an", "object"]},
}


def _mock_provider(reply: dict) -> tuple[OpenAICompatibleProvider, httpx.AsyncClient]:
    """A provider whose endpoint answers every request with HTTP 200 and the given body."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, **reply))
    client = httpx.AsyncClient(transport=transport)
    provider = OpenAICompatibleProvider(api_key="test-key", client=client, max_retries=0)
    return provider, client


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", list(MALFORMED_REPLIES.values()), ids=list(MALFORMED_REPLIES))
async def test_malformed_provider_replies_raise_provider_fatal_error(reply: dict) -> None:
    provider, client = _mock_provider(reply)
    async with client:
        with pytest.raises(ProviderFatalError):
            await provider.extract("Acme invoice")


@pytest.mark.asyncio
async def test_runner_survives_a_provider_returning_null_content() -> None:
    provider, client = _mock_provider(NULL_CONTENT)
    async with client:
        run = await EvaluationRunner(provider).run_suite(list(CASES.values())[:3])

    assert [c.status for c in run.cases] == [CaseStatus.PROVIDER_ERROR] * 3


class _ExplodingProvider:
    """Raises a non-ProviderError for one case, as a buggy third-party SDK might."""

    name = "exploding"
    model_profile = "exploding-v1"

    async def extract(
        self, raw_text: str, *, case: BenchmarkCase | None = None
    ) -> ProviderResponse:
        del raw_text
        assert case is not None
        if case.case_id == "inv-002":
            raise RuntimeError("SDK bug")
        return ProviderResponse(
            raw_output=invoice_to_json(case.expected),
            model_name=self.model_profile,
            cost_usd=Decimal("0"),
        )

    async def repair(self, *args: object, **kwargs: object) -> ProviderResponse:
        raise AssertionError("Golden outputs never need repair")


@pytest.mark.asyncio
async def test_runner_isolates_unexpected_provider_exceptions() -> None:
    run = await EvaluationRunner(_ExplodingProvider()).run_suite(list(CASES.values()))
    by_id = {c.case_id: c for c in run.cases}

    assert by_id["inv-002"].status == CaseStatus.PROVIDER_ERROR
    assert "RuntimeError" in (by_id["inv-002"].error_message or "")
    assert run.summary.passed_cases == len(CASES) - 1
