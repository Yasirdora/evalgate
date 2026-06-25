"""Async OpenAI-compatible HTTP provider with exponential backoff, jitter, and cost telemetry."""

from __future__ import annotations

import asyncio
import random
import time
from decimal import Decimal

import httpx

from evalgate.domain.models import BenchmarkCase, ProviderResponse
from evalgate.providers.base import (
    SYSTEM_PROMPT,
    ProviderFatalError,
    ProviderTransientError,
    build_extraction_prompt,
    build_repair_prompt,
)

# Approximate blended USD pricing per 1M tokens (input, output) for common models.
_MODEL_PRICING_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("1.60")),
    "gemini-2.5-flash": (Decimal("0.15"), Decimal("0.60")),
}


def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    input_rate, output_rate = _MODEL_PRICING_PER_1M.get(
        model, (Decimal("0.50"), Decimal("1.50"))
    )
    million = Decimal("1000000")
    total_cost = (
        Decimal(prompt_tokens) * input_rate + Decimal(completion_tokens) * output_rate
    ) / million
    return total_cost.quantize(Decimal("0.000001"))


def _parse_completion(response: httpx.Response) -> tuple[str, int, int]:
    """Read (content, prompt_tokens, completion_tokens), raising ProviderFatalError if malformed."""
    try:
        data = response.json()
        content = data["choices"][0]["message"].get("content")
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ProviderFatalError(
            f"Malformed completion response ({type(exc).__name__}): {response.text[:200]}"
        ) from exc
    if not isinstance(content, str):
        raise ProviderFatalError(
            "Completion response has no text content (refusal or tool call?)"
        )
    return content, max(0, prompt_tokens), max(0, completion_tokens)


class OpenAICompatibleProvider:
    """Async REST client for OpenAI-compatible chat completions endpoints."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        max_retries: int = 3,
        base_retry_delay_s: float = 0.5,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("api_key is required for OpenAICompatibleProvider")
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._max_retries = max(0, max_retries)
        self._base_retry_delay_s = max(0.0, base_retry_delay_s)
        self._timeout_s = timeout_s
        self._external_client = client

    @property
    def name(self) -> str:
        return "openai-compatible"

    @property
    def model_profile(self) -> str:
        return self._model

    async def extract(
        self,
        raw_text: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        del case
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_extraction_prompt(raw_text)},
        ]
        return await self._chat_completion(messages)

    async def repair(
        self,
        raw_text: str,
        previous_output: str,
        feedback: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        del case
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_repair_prompt(raw_text, previous_output, feedback)},
        ]
        return await self._chat_completion(messages)

    async def _chat_completion(self, messages: list[dict[str, str]]) -> ProviderResponse:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._model,
            "temperature": 0,
            "messages": messages,
        }

        if self._external_client is not None:
            return await self._execute_with_retries(self._external_client, headers, payload)

        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            return await self._execute_with_retries(client, headers, payload)

    async def _execute_with_retries(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        payload: dict[str, object],
    ) -> ProviderResponse:
        url = f"{self._base_url}/chat/completions"
        start = time.perf_counter()
        retries = 0
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    raise ProviderTransientError(
                        f"Network error after {retries} retries: {exc}"
                    ) from exc
                retries += 1
                await asyncio.sleep(self._compute_backoff(attempt, retry_after=None))
                continue

            if response.status_code == 200:
                content, prompt_tokens, completion_tokens = _parse_completion(response)
                latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                return ProviderResponse(
                    raw_output=content,
                    model_name=self._model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms,
                    cost_usd=_estimate_cost(self._model, prompt_tokens, completion_tokens),
                    retries=retries,
                )

            if response.status_code in {429, 500, 502, 503, 504}:
                last_error = ProviderTransientError(
                    f"HTTP {response.status_code}: {response.text[:200]}"
                )
                if attempt >= self._max_retries:
                    raise last_error
                retries += 1
                retry_after = response.headers.get("Retry-After")
                await asyncio.sleep(self._compute_backoff(attempt, retry_after=retry_after))
                continue

            raise ProviderFatalError(
                f"Non-retryable HTTP {response.status_code}: {response.text[:300]}"
            )

        raise ProviderTransientError(f"Exhausted retries: {last_error}")

    def _compute_backoff(self, attempt: int, *, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return max(0.0, min(float(retry_after), 10.0))
            except ValueError:
                pass
        jitter = random.uniform(0.0, self._base_retry_delay_s * 0.25)
        return (self._base_retry_delay_s * (2**attempt)) + jitter
