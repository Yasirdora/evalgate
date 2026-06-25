"""Core domain contracts for structured invoice extraction and evaluation telemetry."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from evalgate.domain.currencies import ISO_4217_CODES

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

# Money and quantities must stay below this magnitude so that products and cent
# quantization stay inside Decimal's default 28-digit precision (1e12 * 1e12 = 1e24).
MAX_NUMERIC_MAGNITUDE = Decimal("1e12")

VIOLATION_FIELD_MAX = 120
VIOLATION_TEXT_MAX = 500


def _truncate(value: Any, limit: int) -> Any:
    """Cap model-derived text so a hostile output can never fail violation validation."""
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def _parse_decimal(value: Any) -> Decimal:
    """Parse monetary and quantity inputs into exact Decimal values without float drift."""
    if isinstance(value, bool):
        raise ValueError("Boolean values are not valid numeric quantities")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Decimal value must be finite")
        return value
    if isinstance(value, (int, float)):
        converted = str(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if cleaned.startswith("$"):
            cleaned = cleaned[1:].strip()
        converted = cleaned
    else:
        raise ValueError(f"Unsupported numeric type: {type(value).__name__}")

    try:
        dec = Decimal(converted)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric value: {value!r}") from exc

    if not dec.is_finite():
        raise ValueError("Numeric value must be finite")
    if abs(dec) >= MAX_NUMERIC_MAGNITUDE:
        raise ValueError(f"Numeric value must be below {MAX_NUMERIC_MAGNITUDE:,.0f} in magnitude")
    return dec


class ViolationSeverity(StrEnum):
    """Severity level of a deterministic guardrail finding."""

    ERROR = "error"
    WARNING = "warning"


class ViolationCode(StrEnum):
    """Machine-readable codes for guardrail check failures."""

    INVALID_JSON = "invalid_json"
    SCHEMA_VALIDATION_ERROR = "schema_validation_error"
    LINE_ITEM_ARITHMETIC_MISMATCH = "line_item_arithmetic_mismatch"
    SUBTOTAL_MISMATCH = "subtotal_mismatch"
    TOTAL_MISMATCH = "total_mismatch"
    UNGROUNDED_VENDOR = "ungrounded_vendor"
    UNGROUNDED_INVOICE_NUMBER = "ungrounded_invoice_number"
    UNGROUNDED_AMOUNT = "ungrounded_amount"
    UNGROUNDED_CURRENCY = "ungrounded_currency"
    HALLUCINATED_LINE_ITEM = "hallucinated_line_item"
    INVALID_DATE_ORDER = "invalid_date_order"
    SUSPICIOUS_INJECTION_CONTENT = "suspicious_injection_content"
    NEGATIVE_MONETARY_VALUE = "negative_monetary_value"


class GuardrailViolation(BaseModel):
    """Structured finding emitted by a deterministic guardrail check."""

    model_config = ConfigDict(extra="forbid")

    code: ViolationCode
    severity: ViolationSeverity
    field: str = Field(min_length=1, max_length=VIOLATION_FIELD_MAX)
    message: str = Field(min_length=1, max_length=VIOLATION_TEXT_MAX)
    expected: str | None = Field(default=None, max_length=VIOLATION_TEXT_MAX)
    actual: str | None = Field(default=None, max_length=VIOLATION_TEXT_MAX)

    @field_validator("field", mode="before")
    @classmethod
    def _cap_field(cls, value: Any) -> Any:
        return _truncate(value, VIOLATION_FIELD_MAX)

    @field_validator("message", "expected", "actual", mode="before")
    @classmethod
    def _cap_text(cls, value: Any) -> Any:
        return _truncate(value, VIOLATION_TEXT_MAX)


class InvoiceLineItem(BaseModel):
    """Single billed line item on an invoice or receipt."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=240)
    quantity: Decimal = Field(gt=Decimal("0"))
    unit_price: Decimal = Field(ge=Decimal("0"))
    line_total: Decimal = Field(ge=Decimal("0"))

    @field_validator("description", mode="before")
    @classmethod
    def _clean_description(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Description must be a string")
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Description cannot be blank")
        return cleaned

    @field_validator("quantity", "unit_price", "line_total", mode="before")
    @classmethod
    def _coerce_decimal(cls, value: Any) -> Decimal:
        return _parse_decimal(value)


class ExtractedInvoice(BaseModel):
    """Strict canonical schema expected from an LLM extraction call."""

    model_config = ConfigDict(extra="forbid")

    vendor_name: str = Field(min_length=1, max_length=160)
    invoice_number: str = Field(min_length=1, max_length=80)
    invoice_date: date
    due_date: date | None = None
    currency: str = Field(min_length=3, max_length=3)
    line_items: list[InvoiceLineItem] = Field(min_length=1)
    subtotal: Decimal = Field(ge=Decimal("0"))
    tax_amount: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    discount_amount: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    total: Decimal = Field(ge=Decimal("0"))

    @field_validator("vendor_name", "invoice_number", mode="before")
    @classmethod
    def _clean_non_empty_text(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Field must be a string")
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Field cannot be blank")
        return cleaned

    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Currency must be a 3-letter ISO code")
        normalized = value.strip().upper()
        if not _CURRENCY_RE.match(normalized):
            raise ValueError(f"Currency must be a 3-letter uppercase ISO code, got {value!r}")
        if normalized not in ISO_4217_CODES:
            raise ValueError(f"Currency {normalized!r} is not an ISO 4217 currency code")
        return normalized

    @field_validator("subtotal", "tax_amount", "discount_amount", "total", mode="before")
    @classmethod
    def _coerce_money(cls, value: Any) -> Decimal:
        return _parse_decimal(value)


class BenchmarkCase(BaseModel):
    """Single golden benchmark sample containing raw source text and expected invoice."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=300)
    raw_text: str = Field(min_length=1)
    expected: ExtractedInvoice


class ProviderResponse(BaseModel):
    """Raw output and execution telemetry returned by an LLM provider call."""

    model_config = ConfigDict(extra="forbid")

    raw_output: str
    model_name: str
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(default=0.0, ge=0.0)
    cost_usd: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    retries: int = Field(default=0, ge=0)


class CaseStatus(StrEnum):
    """Outcome classification for a single benchmark evaluation case."""

    PASSED = "passed"
    REPAIRED = "repaired"
    FAILED_GUARDRAIL = "failed_guardrail"
    FAILED_ACCURACY = "failed_accuracy"
    PROVIDER_ERROR = "provider_error"


class CaseEvaluationResult(BaseModel):
    """Full trace and scoring details for one evaluated invoice case."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    category: str
    status: CaseStatus
    initial_raw_output: str
    final_raw_output: str
    extracted_invoice: ExtractedInvoice | None = None
    expected_invoice: ExtractedInvoice
    initial_violations: list[GuardrailViolation] = Field(default_factory=list)
    final_violations: list[GuardrailViolation] = Field(default_factory=list)
    repair_attempted: bool = False
    repair_succeeded: bool = False
    field_accuracy: float = Field(ge=0.0, le=1.0)
    line_item_f1: float = Field(ge=0.0, le=1.0)
    latency_ms: float = Field(ge=0.0)
    total_tokens: int = Field(ge=0)
    cost_usd: Decimal = Field(default=Decimal("0"))
    retries: int = Field(default=0, ge=0)
    error_message: str | None = None


class RunSummary(BaseModel):
    """Aggregated metrics summarizing an entire evaluation suite run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    provider_name: str
    model_profile: str
    dataset_name: str
    repair_enabled: bool
    total_cases: int = Field(ge=0)
    passed_cases: int = Field(ge=0)
    repaired_cases: int = Field(ge=0)
    failed_cases: int = Field(ge=0)
    first_pass_rate: float = Field(ge=0.0, le=1.0)
    effective_pass_rate: float = Field(ge=0.0, le=1.0)
    avg_field_accuracy: float = Field(ge=0.0, le=1.0)
    avg_line_item_f1: float = Field(ge=0.0, le=1.0)
    guardrail_catch_count: int = Field(ge=0)
    p50_latency_ms: float = Field(ge=0.0)
    p95_latency_ms: float = Field(ge=0.0)
    total_cost_usd: Decimal = Field(default=Decimal("0"))
    total_tokens: int = Field(ge=0)
    total_retries: int = Field(ge=0)
    violation_counts: dict[str, int] = Field(default_factory=dict)


class EvaluationRun(BaseModel):
    """Complete persisted evaluation run including summary and per-case traces."""

    model_config = ConfigDict(extra="forbid")

    summary: RunSummary
    cases: list[CaseEvaluationResult]
