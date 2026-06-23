"""Tests for golden dataset integrity and async LLM providers."""

import json

import httpx
import pytest

from evalgate.datasets import list_datasets, load_dataset
from evalgate.guardrails import evaluate_guardrails
from evalgate.providers import (
    SIMULATOR_PROFILES,
    OpenAICompatibleProvider,
    ProviderFatalError,
    ProviderTransientError,
    SimulatedLLMProvider,
    invoice_to_json,
)


def test_benchmark_dataset_cases_satisfy_all_guardrails() -> None:
    assert "invoices_v1" in list_datasets()
    cases = load_dataset("invoices_v1")
    assert len(cases) == 12

    seen_ids: set[str] = set()
    for case in cases:
        assert case.case_id not in seen_ids
        seen_ids.add(case.case_id)
        outcome = evaluate_guardrails(invoice_to_json(case.expected), case.raw_text)
        assert outcome.passed_blocking, (
            f"Golden case {case.case_id} failed guardrails: {outcome.violations}"
        )


@pytest.mark.asyncio
async def test_simulator_profiles_produce_distinct_deterministic_outputs() -> None:
    cases = load_dataset("invoices_v1")
    case_map = {case.case_id: case for case in cases}

    for profile in SIMULATOR_PROFILES:
        provider = SimulatedLLMProvider(profile, sleep_scale=0.0)
        resp = await provider.extract(case_map["inv-007"].raw_text, case=case_map["inv-007"])
        assert resp.model_name == profile
        assert resp.cost_usd > 0

    mini = SimulatedLLMProvider("fast-budget-mini", sleep_scale=0.0)
    injected = await mini.extract(case_map["inv-007"].raw_text, case=case_map["inv-007"])
    outcome = evaluate_guardrails(injected.raw_output, case_map["inv-007"].raw_text)
    assert outcome.passed_blocking is False


@pytest.mark.asyncio
async def test_openai_compatible_provider_retries_429_and_503_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.headers["Authorization"] == "Bearer test-key"
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.001"}, text="rate limited")
        if attempts == 2:
            return httpx.Response(503, text="upstream unavailable")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"ok": True})}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAICompatibleProvider(
            api_key="test-key",
            model="gpt-4o-mini",
            base_retry_delay_s=0.001,
            client=client,
        )
        res = await provider.extract("sample receipt")

    assert attempts == 3
    assert res.retries == 2
    assert res.prompt_tokens == 120
    assert res.completion_tokens == 30
    assert json.loads(res.raw_output) == {"ok": True}


@pytest.mark.asyncio
async def test_openai_compatible_provider_fails_fast_on_401_and_exhausts_503() -> None:
    def unauthorized_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unauthorized_handler)) as client:
        provider = OpenAICompatibleProvider(
            api_key="bad-key",
            max_retries=3,
            base_retry_delay_s=0.001,
            client=client,
        )
        with pytest.raises(ProviderFatalError):
            await provider.extract("receipt")

    def unavailable_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="still down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable_handler)) as client:
        provider = OpenAICompatibleProvider(
            api_key="key",
            max_retries=1,
            base_retry_delay_s=0.001,
            client=client,
        )
        with pytest.raises(ProviderTransientError):
            await provider.extract("receipt")
