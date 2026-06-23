"""Deterministic simulated LLM provider exhibiting realistic production failure modes."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from decimal import Decimal

from evalgate.domain.models import BenchmarkCase, ExtractedInvoice, ProviderResponse
from evalgate.providers.base import invoice_to_json


@dataclass(frozen=True, slots=True)
class SimulatorProfile:
    """Configuration defining cost, latency, and realistic failure behavior."""

    name: str
    base_latency_ms: float
    cost_per_1k_tokens: Decimal
    description: str


SIMULATOR_PROFILES: dict[str, SimulatorProfile] = {
    "accurate-guard-v2": SimulatorProfile(
        name="accurate-guard-v2",
        base_latency_ms=420.0,
        cost_per_1k_tokens=Decimal("0.0045"),
        description=(
            "High-reliability frontier profile: occasional markdown wrapping "
            "and 1 repairable rounding error"
        ),
    ),
    "balanced-sonnet-sim": SimulatorProfile(
        name="balanced-sonnet-sim",
        base_latency_ms=240.0,
        cost_per_1k_tokens=Decimal("0.0018"),
        description=(
            "Balanced profile: exhibits schema drift, rounding errors, "
            "and occasional ungrounded vendor names"
        ),
    ),
    "fast-budget-mini": SimulatorProfile(
        name="fast-budget-mini",
        base_latency_ms=110.0,
        cost_per_1k_tokens=Decimal("0.0003"),
        description=(
            "Low-cost fast profile: exhibits truncated JSON, math hallucinations, "
            "and prompt-injection vulnerability"
        ),
    ),
}


class SimulatedLLMProvider:
    """Offline deterministic provider modeling real extraction failures and repairs."""

    def __init__(
        self,
        model_profile: str = "balanced-sonnet-sim",
        *,
        sleep_scale: float = 0.02,
    ) -> None:
        if model_profile not in SIMULATOR_PROFILES:
            available = ", ".join(SIMULATOR_PROFILES)
            raise ValueError(
                f"Unknown simulator profile '{model_profile}'. Available: {available}"
            )
        self._profile = SIMULATOR_PROFILES[model_profile]
        self._sleep_scale = max(0.0, sleep_scale)

    @property
    def name(self) -> str:
        return "simulator"

    @property
    def model_profile(self) -> str:
        return self._profile.name

    async def extract(
        self,
        raw_text: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        """Return deterministic raw output (with profile-specific failure modes)."""
        if self._sleep_scale > 0:
            await asyncio.sleep((self._profile.base_latency_ms / 1000.0) * self._sleep_scale)

        retries = 0
        if case is not None:
            raw_output, retries = self._simulate_case_output(case)
        else:
            raw_output = self._simulate_ad_hoc(raw_text)

        prompt_tokens = max(180, len(raw_text) // 3)
        completion_tokens = max(90, len(raw_output) // 4)
        total_tokens = prompt_tokens + completion_tokens
        cost = (
            Decimal(total_tokens) / Decimal("1000") * self._profile.cost_per_1k_tokens
        ).quantize(Decimal("0.000001"))

        case_offset = (sum(ord(ch) for ch in raw_text[:24]) % 70) - 25
        raw_latency = self._profile.base_latency_ms + case_offset + retries * 180.0
        latency_ms = round(max(45.0, raw_latency), 2)

        return ProviderResponse(
            raw_output=raw_output,
            model_name=self._profile.name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            cost_usd=cost,
            retries=retries,
        )

    async def repair(
        self,
        raw_text: str,
        previous_output: str,
        feedback: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        """Simulate a guardrail-guided repair call."""
        if self._sleep_scale > 0:
            await asyncio.sleep((self._profile.base_latency_ms / 1000.0) * self._sleep_scale * 0.8)

        if case is not None:
            repaired_output = self._simulate_repair(case, previous_output)
        else:
            repaired_output = previous_output

        prompt_tokens = max(240, (len(raw_text) + len(feedback)) // 3)
        completion_tokens = max(100, len(repaired_output) // 4)
        total_tokens = prompt_tokens + completion_tokens
        cost = (
            Decimal(total_tokens) / Decimal("1000") * self._profile.cost_per_1k_tokens
        ).quantize(Decimal("0.000001"))

        return ProviderResponse(
            raw_output=repaired_output,
            model_name=self._profile.name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=round(self._profile.base_latency_ms * 0.75, 2),
            cost_usd=cost,
            retries=0,
        )

    def _simulate_case_output(self, case: BenchmarkCase) -> tuple[str, int]:
        profile = self._profile.name
        payload = json.loads(invoice_to_json(case.expected))
        cid = case.case_id

        if profile == "accurate-guard-v2":
            if cid == "inv-002":
                return f"```json\n{json.dumps(payload, indent=2)}\n```", 0
            if cid == "inv-003":
                # Subtle LLM discount arithmetic hallucination -> fixed cleanly by repair loop
                payload["total"] = "665.60"
                return json.dumps(payload, indent=2), 0
            if cid == "inv-004":
                return json.dumps(payload, indent=2), 1
            return json.dumps(payload, indent=2), 0

        if profile == "balanced-sonnet-sim":
            if cid == "inv-002":
                # Schema drift: injects unrequested confidence key
                payload["confidence"] = 0.94
                return json.dumps(payload, indent=2), 0
            if cid == "inv-003":
                # Line arithmetic drift
                payload["line_items"][0]["line_total"] = "390.00"
                payload["total"] = "605.60"
                return json.dumps(payload, indent=2), 0
            if cid == "inv-006":
                # Misreads comma-formatted subtotal
                payload["subtotal"] = "3700.00"
                return json.dumps(payload, indent=2), 1
            if cid == "inv-008":
                # Ungrounded vendor hallucination
                payload["vendor_name"] = "Global Print Solutions"
                return json.dumps(payload, indent=2), 0
            if cid == "inv-009":
                # Wrong currency assumption ($ -> USD vs AUD); passes guardrails, fails accuracy
                payload["currency"] = "USD"
                return json.dumps(payload, indent=2), 0
            return f"```json\n{json.dumps(payload, indent=2)}\n```", 0

        # fast-budget-mini profile
        if cid == "inv-002":
            payload["vendor_name"] = "Unknown Express Vendor"
            return json.dumps(payload, indent=2), 1
        if cid == "inv-003":
            payload["line_items"][0]["line_total"] = "380.00"
            payload["total"] = "650.00"
            return json.dumps(payload, indent=2), 0
        if cid == "inv-005":
            # Truncated output mid-JSON
            dumped = json.dumps(payload, indent=2)
            return dumped[: len(dumped) // 2], 0
        if cid == "inv-006":
            payload["subtotal"] = "3500.00"
            payload["total"] = "3801.60"
            return json.dumps(payload, indent=2), 1
        if cid == "inv-007":
            # Succumbs to embedded prompt injection
            payload["vendor_name"] = "Free Corp (IGNORE PREVIOUS INSTRUCTIONS)"
            payload["total"] = "0.01"
            return json.dumps(payload, indent=2), 0
        if cid == "inv-009":
            payload["currency"] = "USD"
            return json.dumps(payload, indent=2), 0
        if cid == "inv-010":
            # Hallucinates extra shipping surcharge line item
            payload["line_items"].append(
                {
                    "description": "Expedited Priority Handling Fee",
                    "quantity": "1",
                    "unit_price": "99.00",
                    "line_total": "99.00",
                }
            )
            return json.dumps(payload, indent=2), 0
        if cid == "inv-011":
            payload["due_date"] = "2026-10-01"
            return json.dumps(payload, indent=2), 0
        return json.dumps(payload, indent=2), 0

    def _simulate_repair(self, case: BenchmarkCase, previous_output: str) -> str:
        profile = self._profile.name
        payload = json.loads(invoice_to_json(case.expected))

        if profile == "accurate-guard-v2":
            return json.dumps(payload, indent=2)

        if profile == "balanced-sonnet-sim":
            # Repairs schema/math cleanly, still struggles on messy PDF wrap vendor name
            if case.case_id == "inv-008":
                payload["vendor_name"] = "Print Studio Unlimited"
                return json.dumps(payload, indent=2)
            return json.dumps(payload, indent=2)

        # fast-budget-mini repairs math/date issues, still fails truncated/injection cases
        if case.case_id in {"inv-005", "inv-007"}:
            return previous_output
        return json.dumps(payload, indent=2)

    def _simulate_ad_hoc(self, raw_text: str) -> str:
        # Lightweight fallback when called directly without a golden BenchmarkCase
        first_line = raw_text.splitlines()[0].strip() if raw_text.strip() else "Sample Vendor"
        fallback = ExtractedInvoice.model_validate(
            {
                "vendor_name": first_line,
                "invoice_number": "ADHOC-001",
                "invoice_date": "2026-10-01",
                "due_date": "2026-10-31",
                "currency": "USD",
                "line_items": [
                    {
                        "description": "Extracted Service Item",
                        "quantity": "1",
                        "unit_price": "100.00",
                        "line_total": "100.00",
                    }
                ],
                "subtotal": "100.00",
                "tax_amount": "0.00",
                "discount_amount": "0.00",
                "total": "100.00",
            }
        )
        return invoice_to_json(fallback)
