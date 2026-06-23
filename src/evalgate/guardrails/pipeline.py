"""Composable deterministic guardrail pipeline and repair feedback formatting."""

from __future__ import annotations

from dataclasses import dataclass

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationSeverity,
)
from evalgate.guardrails.arithmetic_guard import check_arithmetic
from evalgate.guardrails.grounding_guard import check_source_grounding
from evalgate.guardrails.sanity_guard import check_sanity
from evalgate.guardrails.schema_validator import parse_and_validate_invoice


@dataclass(frozen=True, slots=True)
class GuardrailOutcome:
    """Result of validating one raw LLM output against all deterministic guardrails."""

    invoice: ExtractedInvoice | None
    violations: list[GuardrailViolation]
    extracted_json: str

    @property
    def passed_blocking(self) -> bool:
        """Return True when an invoice parsed cleanly and has zero ERROR violations."""
        return self.invoice is not None and not has_blocking_violations(self.violations)


def has_blocking_violations(violations: list[GuardrailViolation]) -> bool:
    """Return True if any violation has ERROR severity."""
    return any(v.severity == ViolationSeverity.ERROR for v in violations)


def evaluate_guardrails(raw_output: str, raw_text: str) -> GuardrailOutcome:
    """Run schema parsing followed by arithmetic, grounding, and sanity checks."""
    invoice, schema_violations, extracted_json = parse_and_validate_invoice(raw_output)
    if invoice is None:
        return GuardrailOutcome(
            invoice=None,
            violations=schema_violations,
            extracted_json=extracted_json,
        )

    violations: list[GuardrailViolation] = []
    violations.extend(check_arithmetic(invoice))
    violations.extend(check_source_grounding(invoice, raw_text))
    violations.extend(check_sanity(invoice))

    return GuardrailOutcome(
        invoice=invoice,
        violations=violations,
        extracted_json=extracted_json,
    )


def format_repair_feedback(violations: list[GuardrailViolation]) -> str:
    """Serialize guardrail failures into crisp, actionable feedback for repair prompts."""
    lines = ["Your previous JSON output failed deterministic validation checks:"]
    for idx, violation in enumerate(violations, start=1):
        lines.append(
            f"{idx}. [{violation.code.value}] field={violation.field}: {violation.message}"
        )
    lines.append("Return ONLY a corrected valid JSON object matching the invoice schema.")
    return "\n".join(lines)
