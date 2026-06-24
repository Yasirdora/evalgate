"""FastAPI application factory and REST endpoints for EvalGate."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from evalgate import __version__
from evalgate.datasets import list_datasets, load_dataset
from evalgate.domain.models import EvaluationRun, GuardrailViolation, RunSummary
from evalgate.engine import EvaluationRunner, SQLiteRunStore
from evalgate.guardrails import evaluate_guardrails, format_repair_feedback
from evalgate.providers import (
    SIMULATOR_PROFILES,
    LLMProvider,
    OpenAICompatibleProvider,
    SimulatedLLMProvider,
)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class EvaluateRequest(BaseModel):
    """Request payload to execute an evaluation suite for a model profile."""

    provider: str = Field(default="simulator", pattern="^(simulator|openai-compatible)$")
    model_profile: str = Field(default="balanced-sonnet-sim", min_length=1, max_length=100)
    dataset_name: str = Field(default="invoices_v1", min_length=1, max_length=64)
    repair_enabled: bool = True
    max_concurrency: int = Field(default=4, ge=1, le=16)


class CompareRequest(BaseModel):
    """Request payload to benchmark multiple simulator profiles side by side."""

    dataset_name: str = Field(default="invoices_v1", min_length=1, max_length=64)
    profiles: list[str] = Field(
        default_factory=lambda: [
            "accurate-guard-v2",
            "balanced-sonnet-sim",
            "fast-budget-mini",
        ]
    )
    repair_enabled: bool = True
    max_concurrency: int = Field(default=4, ge=1, le=16)


class CompareResponse(BaseModel):
    """Side-by-side comparison payload of multiple completed evaluation runs."""

    runs: list[EvaluationRun]


class GuardrailCheckRequest(BaseModel):
    """Request payload for interactive guardrail verification of raw model JSON."""

    raw_text: str = Field(min_length=1)
    raw_output: str = Field(min_length=1)


class GuardrailCheckResponse(BaseModel):
    """Result of running deterministic guardrails on ad-hoc input."""

    passed_blocking: bool
    violations: list[GuardrailViolation]
    extracted_json: str
    repair_prompt: str | None = None


def _build_provider(provider_name: str, model_profile: str) -> LLMProvider:
    if provider_name == "simulator":
        if model_profile not in SIMULATOR_PROFILES:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown simulator profile '{model_profile}'.",
            )
        return SimulatedLLMProvider(model_profile)

    api_key = os.getenv("EVALGATE_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail=(
                "EVALGATE_API_KEY is not configured. "
                "Use provider='simulator' or set EVALGATE_API_KEY in the environment."
            ),
        )
    base_url = os.getenv("EVALGATE_BASE_URL", "https://api.openai.com/v1")
    return OpenAICompatibleProvider(api_key=api_key, model=model_profile, base_url=base_url)


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """Create and configure the EvalGate FastAPI application."""
    resolved_db = db_path or os.getenv("EVALGATE_DB_PATH", "evalgate.db")
    store = SQLiteRunStore(resolved_db)

    app = FastAPI(
        title="EvalGate",
        version=__version__,
        description="Deterministic evaluation and guardrail harness for structured LLM extraction",
    )
    app.state.store = store

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> FileResponse:
        index_path = WEB_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Dashboard UI not found")
        return FileResponse(index_path)

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "datasets": list_datasets(),
            "live_provider_configured": bool(os.getenv("EVALGATE_API_KEY", "").strip()),
        }

    @app.get("/api/profiles")
    async def profiles() -> dict[str, object]:
        return {
            "simulator_profiles": [
                {
                    "name": p.name,
                    "base_latency_ms": p.base_latency_ms,
                    "cost_per_1k_tokens": str(p.cost_per_1k_tokens),
                    "description": p.description,
                }
                for p in SIMULATOR_PROFILES.values()
            ],
            "live_provider_configured": bool(os.getenv("EVALGATE_API_KEY", "").strip()),
            "default_live_model": os.getenv("EVALGATE_MODEL", "gpt-4o-mini"),
        }

    @app.get("/api/datasets/{name}")
    async def dataset_detail(name: str) -> dict[str, object]:
        try:
            cases = load_dataset(name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "name": name,
            "count": len(cases),
            "cases": [
                {
                    "case_id": c.case_id,
                    "category": c.category,
                    "description": c.description,
                }
                for c in cases
            ],
        }

    @app.post("/api/evaluate", response_model=EvaluationRun)
    async def evaluate(payload: EvaluateRequest, request: Request) -> EvaluationRun:
        try:
            cases = load_dataset(payload.dataset_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        provider = _build_provider(payload.provider, payload.model_profile)
        runner = EvaluationRunner(
            provider,
            max_concurrency=payload.max_concurrency,
            repair_enabled=payload.repair_enabled,
        )
        run = await runner.run_suite(cases, dataset_name=payload.dataset_name)
        request.app.state.store.save_run(run)
        return run

    @app.post("/api/compare", response_model=CompareResponse)
    async def compare(payload: CompareRequest, request: Request) -> CompareResponse:
        if not payload.profiles:
            raise HTTPException(status_code=400, detail="At least one profile is required")
        try:
            cases = load_dataset(payload.dataset_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        runs: list[EvaluationRun] = []
        for profile in payload.profiles:
            provider = _build_provider("simulator", profile)
            runner = EvaluationRunner(
                provider,
                max_concurrency=payload.max_concurrency,
                repair_enabled=payload.repair_enabled,
            )
            run = await runner.run_suite(cases, dataset_name=payload.dataset_name)
            request.app.state.store.save_run(run)
            runs.append(run)

        return CompareResponse(runs=runs)

    @app.post("/api/guardrail-check", response_model=GuardrailCheckResponse)
    async def guardrail_check(payload: GuardrailCheckRequest) -> GuardrailCheckResponse:
        outcome = evaluate_guardrails(payload.raw_output, payload.raw_text)
        repair_prompt = (
            format_repair_feedback(outcome.violations)
            if outcome.violations
            else None
        )
        return GuardrailCheckResponse(
            passed_blocking=outcome.passed_blocking,
            violations=outcome.violations,
            extracted_json=outcome.extracted_json,
            repair_prompt=repair_prompt,
        )

    @app.get("/api/runs", response_model=list[RunSummary])
    async def list_runs(request: Request, limit: int = 30) -> list[RunSummary]:
        return request.app.state.store.list_runs(limit=max(1, min(limit, 100)))

    @app.get("/api/runs/{run_id}", response_model=EvaluationRun)
    async def get_run(run_id: str, request: Request) -> EvaluationRun:
        run = request.app.state.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return run

    @app.delete("/api/runs/{run_id}")
    async def delete_run(run_id: str, request: Request) -> dict[str, str]:
        deleted = request.app.state.store.delete_run(run_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return {"deleted": run_id}

    return app


app = create_app()
