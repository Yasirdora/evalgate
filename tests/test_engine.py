"""Integration and unit tests for async evaluation runner, scorer, and SQLite store."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from evalgate.datasets import load_dataset
from evalgate.domain.models import BenchmarkCase, CaseStatus, ProviderResponse, ViolationCode
from evalgate.engine import EvaluationRunner, SQLiteRunStore, percentile, score_invoice
from evalgate.providers import ProviderTransientError, SimulatedLLMProvider, invoice_to_json


class _ConcurrencyTrackingProvider:
    def __init__(self, *, fail_case_id: str | None = None) -> None:
        self.active = 0
        self.peak = 0
        self._fail_case_id = fail_case_id

    @property
    def name(self) -> str:
        return "mock-tracker"

    @property
    def model_profile(self) -> str:
        return "tracker-v1"

    async def extract(
        self,
        raw_text: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        del raw_text
        assert case is not None
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        if case.case_id == self._fail_case_id:
            raise ProviderTransientError("Simulated outage")
        return ProviderResponse(
            raw_output=invoice_to_json(case.expected),
            model_name=self.model_profile,
            prompt_tokens=100,
            completion_tokens=50,
            latency_ms=10.0,
            cost_usd=Decimal("0.001"),
            retries=0,
        )

    async def repair(
        self,
        raw_text: str,
        previous_output: str,
        feedback: str,
        *,
        case: BenchmarkCase | None = None,
    ) -> ProviderResponse:
        del raw_text, previous_output, feedback, case
        raise AssertionError("Repair should not be triggered for clean outputs")


def test_scorer_and_percentile_helpers() -> None:
    cases = load_dataset("invoices_v1")
    expected = cases[0].expected

    acc, f1 = score_invoice(expected, expected)
    assert acc == 1.0
    assert f1 == 1.0

    acc_none, f1_none = score_invoice(None, expected)
    assert acc_none == 0.0
    assert f1_none == 0.0

    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == 25.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 95.0) == 38.5


@pytest.mark.asyncio
async def test_runner_enforces_bounded_concurrency_and_isolates_provider_errors() -> None:
    cases = load_dataset("invoices_v1")[:6]
    provider = _ConcurrencyTrackingProvider(fail_case_id="inv-002")
    runner = EvaluationRunner(provider, max_concurrency=2, repair_enabled=True)

    run = await runner.run_suite(cases, dataset_name="invoices_v1")

    assert provider.peak <= 2
    assert run.summary.total_cases == 6
    assert run.summary.passed_cases == 5
    assert run.summary.failed_cases == 1
    failed = [c for c in run.cases if c.case_id == "inv-002"][0]
    assert failed.status == CaseStatus.PROVIDER_ERROR


@pytest.mark.asyncio
async def test_runner_repair_loop_lifts_pass_rate_and_tracks_accuracy_failures() -> None:
    cases = load_dataset("invoices_v1")

    accurate_with_repair = EvaluationRunner(
        SimulatedLLMProvider("accurate-guard-v2", sleep_scale=0.0),
        repair_enabled=True,
    )
    run_repaired = await accurate_with_repair.run_suite(cases)
    assert run_repaired.summary.first_pass_rate < run_repaired.summary.effective_pass_rate
    assert run_repaired.summary.repaired_cases == 1
    assert run_repaired.summary.effective_pass_rate == 1.0

    accurate_no_repair = EvaluationRunner(
        SimulatedLLMProvider("accurate-guard-v2", sleep_scale=0.0),
        repair_enabled=False,
    )
    run_unrepaired = await accurate_no_repair.run_suite(cases)
    assert run_unrepaired.summary.repaired_cases == 0
    assert run_unrepaired.summary.failed_cases == 1

    balanced_run = await EvaluationRunner(
        SimulatedLLMProvider("balanced-sonnet-sim", sleep_scale=0.0),
        repair_enabled=True,
    ).run_suite(cases)
    by_id = {c.case_id: c for c in balanced_run.cases}
    # inv-009 reads $ as USD although the document says AUD: currency grounding catches it.
    inv_009 = by_id["inv-009"]
    assert inv_009.status == CaseStatus.REPAIRED
    assert ViolationCode.UNGROUNDED_CURRENCY in {v.code for v in inv_009.initial_violations}
    # inv-008's repaired vendor name is mostly grounded but still wrong: only golden scoring
    # catches it, which is why runtime guardrails and offline evaluation are complementary.
    assert by_id["inv-008"].status == CaseStatus.FAILED_ACCURACY


@pytest.mark.asyncio
async def test_sqlite_store_round_trip(tmp_path: Path) -> None:
    db_file = tmp_path / "test_runs.db"
    store = SQLiteRunStore(db_file)

    cases = load_dataset("invoices_v1")[:4]
    runner = EvaluationRunner(SimulatedLLMProvider("fast-budget-mini", sleep_scale=0.0))
    run = await runner.run_suite(cases, run_id="run-test-123")

    store.save_run(run)
    summaries = store.list_runs()
    assert len(summaries) == 1
    assert summaries[0].run_id == "run-test-123"

    loaded = store.get_run("run-test-123")
    assert loaded is not None
    assert loaded.summary.total_cases == 4
    assert len(loaded.cases) == 4

    assert store.delete_run("run-test-123") is True
    assert store.get_run("run-test-123") is None
