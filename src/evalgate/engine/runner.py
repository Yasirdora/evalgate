"""Async bounded-concurrency evaluation runner with self-healing repair loop."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from evalgate.domain.models import (
    BenchmarkCase,
    CaseEvaluationResult,
    CaseStatus,
    EvaluationRun,
    RunSummary,
)
from evalgate.engine.scorer import percentile, score_invoice
from evalgate.guardrails import (
    evaluate_guardrails,
    format_repair_feedback,
)
from evalgate.providers.base import LLMProvider, ProviderError


def _describe_provider_error(exc: Exception) -> str:
    if isinstance(exc, ProviderError):
        return str(exc)
    return f"Unexpected provider failure ({type(exc).__name__}): {exc}"


class EvaluationRunner:
    """Executes benchmark suites concurrently and aggregates accuracy & telemetry."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_concurrency: int = 4,
        repair_enabled: bool = True,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._provider = provider
        self._max_concurrency = max_concurrency
        self._repair_enabled = repair_enabled

    async def run_suite(
        self,
        cases: list[BenchmarkCase],
        *,
        dataset_name: str = "invoices_v1",
        run_id: str | None = None,
    ) -> EvaluationRun:
        """Evaluate every benchmark case concurrently and return aggregated run results."""
        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def _run_bounded(case: BenchmarkCase) -> CaseEvaluationResult:
            async with semaphore:
                return await self._evaluate_case(case)

        results = list(await asyncio.gather(*(_run_bounded(case) for case in cases)))
        summary = self._build_summary(
            run_id=run_id or f"run-{uuid.uuid4().hex[:10]}",
            dataset_name=dataset_name,
            results=results,
        )
        return EvaluationRun(summary=summary, cases=results)

    async def _evaluate_case(self, case: BenchmarkCase) -> CaseEvaluationResult:
        try:
            initial_resp = await self._provider.extract(case.raw_text, case=case)
        except Exception as exc:
            # Any provider failure, including a malformed reply a third-party provider did not
            # wrap in ProviderError, stays isolated to this case instead of aborting the run.
            return CaseEvaluationResult(
                case_id=case.case_id,
                category=case.category,
                status=CaseStatus.PROVIDER_ERROR,
                initial_raw_output="",
                final_raw_output="",
                extracted_invoice=None,
                expected_invoice=case.expected,
                field_accuracy=0.0,
                line_item_f1=0.0,
                latency_ms=0.0,
                total_tokens=0,
                cost_usd=Decimal("0"),
                retries=0,
                error_message=_describe_provider_error(exc),
            )

        initial_outcome = evaluate_guardrails(initial_resp.raw_output, case.raw_text)
        final_raw_output = initial_resp.raw_output
        final_outcome = initial_outcome

        total_tokens = initial_resp.prompt_tokens + initial_resp.completion_tokens
        total_latency_ms = initial_resp.latency_ms
        total_cost = initial_resp.cost_usd
        total_retries = initial_resp.retries

        repair_attempted = False
        repair_succeeded = False
        error_message: str | None = None

        if self._repair_enabled and not initial_outcome.passed_blocking:
            repair_attempted = True
            feedback = format_repair_feedback(initial_outcome.violations)
            try:
                repair_resp = await self._provider.repair(
                    case.raw_text,
                    initial_resp.raw_output,
                    feedback,
                    case=case,
                )
            except Exception as exc:
                error_message = f"Repair call failed: {_describe_provider_error(exc)}"
            else:
                final_raw_output = repair_resp.raw_output
                final_outcome = evaluate_guardrails(repair_resp.raw_output, case.raw_text)
                total_tokens += repair_resp.prompt_tokens + repair_resp.completion_tokens
                total_latency_ms = round(total_latency_ms + repair_resp.latency_ms, 2)
                total_cost = total_cost + repair_resp.cost_usd
                total_retries += repair_resp.retries

        field_accuracy, line_item_f1 = score_invoice(final_outcome.invoice, case.expected)

        if not final_outcome.passed_blocking:
            status = CaseStatus.FAILED_GUARDRAIL
        elif field_accuracy < 1.0 or line_item_f1 < 1.0:
            status = CaseStatus.FAILED_ACCURACY
        elif repair_attempted:
            repair_succeeded = True
            status = CaseStatus.REPAIRED
        else:
            status = CaseStatus.PASSED

        return CaseEvaluationResult(
            case_id=case.case_id,
            category=case.category,
            status=status,
            initial_raw_output=initial_resp.raw_output,
            final_raw_output=final_raw_output,
            extracted_invoice=final_outcome.invoice,
            expected_invoice=case.expected,
            initial_violations=initial_outcome.violations,
            final_violations=final_outcome.violations,
            repair_attempted=repair_attempted,
            repair_succeeded=repair_succeeded,
            field_accuracy=field_accuracy,
            line_item_f1=line_item_f1,
            latency_ms=total_latency_ms,
            total_tokens=total_tokens,
            cost_usd=total_cost,
            retries=total_retries,
            error_message=error_message,
        )

    def _build_summary(
        self,
        *,
        run_id: str,
        dataset_name: str,
        results: list[CaseEvaluationResult],
    ) -> RunSummary:
        total_cases = len(results)
        passed_cases = sum(1 for r in results if r.status == CaseStatus.PASSED)
        repaired_cases = sum(1 for r in results if r.status == CaseStatus.REPAIRED)
        failed_cases = total_cases - passed_cases - repaired_cases

        if total_cases > 0:
            first_pass_rate = round(passed_cases / total_cases, 4)
            effective_pass_rate = round((passed_cases + repaired_cases) / total_cases, 4)
            avg_field_accuracy = round(
                sum(r.field_accuracy for r in results) / total_cases, 4
            )
            avg_line_item_f1 = round(sum(r.line_item_f1 for r in results) / total_cases, 4)
        else:
            first_pass_rate = 0.0
            effective_pass_rate = 0.0
            avg_field_accuracy = 0.0
            avg_line_item_f1 = 0.0

        violation_counter: Counter[str] = Counter()
        guardrail_catch_count = 0
        for result in results:
            if result.initial_violations:
                guardrail_catch_count += 1
            for violation in result.initial_violations:
                violation_counter[violation.code.value] += 1

        latencies = [r.latency_ms for r in results if r.latency_ms > 0]
        total_cost = sum((r.cost_usd for r in results), Decimal("0"))
        total_tokens = sum(r.total_tokens for r in results)
        total_retries = sum(r.retries for r in results)

        return RunSummary(
            run_id=run_id,
            created_at=datetime.now(UTC),
            provider_name=self._provider.name,
            model_profile=self._provider.model_profile,
            dataset_name=dataset_name,
            repair_enabled=self._repair_enabled,
            total_cases=total_cases,
            passed_cases=passed_cases,
            repaired_cases=repaired_cases,
            failed_cases=failed_cases,
            first_pass_rate=first_pass_rate,
            effective_pass_rate=effective_pass_rate,
            avg_field_accuracy=avg_field_accuracy,
            avg_line_item_f1=avg_line_item_f1,
            guardrail_catch_count=guardrail_catch_count,
            p50_latency_ms=percentile(latencies, 50.0),
            p95_latency_ms=percentile(latencies, 95.0),
            total_cost_usd=total_cost,
            total_tokens=total_tokens,
            total_retries=total_retries,
            violation_counts=dict(violation_counter),
        )
