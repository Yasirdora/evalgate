"""JSON extraction and strict Pydantic schema validation for raw LLM output."""

from __future__ import annotations

import json
from decimal import Decimal

from pydantic import ValidationError

from evalgate.domain.models import (
    ExtractedInvoice,
    GuardrailViolation,
    ViolationCode,
    ViolationSeverity,
)


def extract_json_block(raw_output: str) -> str:
    """Extract the first balanced top-level JSON object from raw model text."""
    text = raw_output.strip()
    if not text:
        return ""

    start = text.find("{")
    if start == -1:
        return text

    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]

    return text[start:]


def _format_error_loc(loc: tuple[str | int, ...]) -> str:
    parts: list[str] = []
    for segment in loc:
        if isinstance(segment, int):
            if parts:
                parts[-1] = f"{parts[-1]}[{segment}]"
            else:
                parts.append(f"[{segment}]")
        else:
            parts.append(str(segment))
    return ".".join(parts) if parts else "root"


def parse_and_validate_invoice(
    raw_output: str,
) -> tuple[ExtractedInvoice | None, list[GuardrailViolation], str]:
    """Parse raw model text as JSON and validate against ExtractedInvoice."""
    extracted = extract_json_block(raw_output)
    if not extracted:
        return (
            None,
            [
                GuardrailViolation(
                    code=ViolationCode.INVALID_JSON,
                    severity=ViolationSeverity.ERROR,
                    field="root",
                    message="Model returned an empty response instead of JSON",
                )
            ],
            "",
        )

    try:
        payload = json.loads(extracted, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        return (
            None,
            [
                GuardrailViolation(
                    code=ViolationCode.INVALID_JSON,
                    severity=ViolationSeverity.ERROR,
                    field="root",
                    message=f"Malformed JSON at line {exc.lineno}, col {exc.colno}: {exc.msg}",
                )
            ],
            extracted,
        )
    except (ValueError, RecursionError) as exc:
        # Valid-looking JSON the parser still refuses: integers past Python's digit limit,
        # or nesting deeper than the recursion limit. Treat it as unparseable, never crash.
        return (
            None,
            [
                GuardrailViolation(
                    code=ViolationCode.INVALID_JSON,
                    severity=ViolationSeverity.ERROR,
                    field="root",
                    message=f"Unparseable JSON ({type(exc).__name__}): {exc}",
                )
            ],
            extracted,
        )

    if not isinstance(payload, dict):
        return (
            None,
            [
                GuardrailViolation(
                    code=ViolationCode.SCHEMA_VALIDATION_ERROR,
                    severity=ViolationSeverity.ERROR,
                    field="root",
                    message=f"Expected a JSON object, got {type(payload).__name__}",
                )
            ],
            extracted,
        )

    try:
        invoice = ExtractedInvoice.model_validate(payload)
    except ValidationError as exc:
        violations: list[GuardrailViolation] = []
        for err in exc.errors():
            field_path = _format_error_loc(err["loc"])
            violations.append(
                GuardrailViolation(
                    code=ViolationCode.SCHEMA_VALIDATION_ERROR,
                    severity=ViolationSeverity.ERROR,
                    field=field_path,
                    message=err["msg"],
                )
            )
        return None, violations, extracted

    return invoice, [], extracted
