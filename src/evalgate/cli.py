"""Command-line interface and CI regression gate for EvalGate."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import uvicorn

from evalgate.datasets import load_dataset
from evalgate.domain.models import EvaluationRun
from evalgate.engine import EvaluationRunner, SQLiteRunStore
from evalgate.providers import SIMULATOR_PROFILES, SimulatedLLMProvider


def _format_table(runs: list[EvaluationRun]) -> str:
    header = (
        f"{'Profile':<21} {'Repair':<6} {'1stPass':>8} {'EffPass':>8} "
        f"{'FieldAcc':>8} {'LineF1':>7} {'p50/p95(ms)':>13} {'Cost($)':>10}"
    )
    lines = [header, "-" * len(header)]
    for run in runs:
        s = run.summary
        lines.append(
            f"{s.model_profile:<21} "
            f"{'on' if s.repair_enabled else 'off':<6} "
            f"{s.first_pass_rate * 100:>7.1f}% "
            f"{s.effective_pass_rate * 100:>7.1f}% "
            f"{s.avg_field_accuracy * 100:>7.1f}% "
            f"{s.avg_line_item_f1 * 100:>6.1f}% "
            f"{s.p50_latency_ms:>5.0f}/{s.p95_latency_ms:<5.0f}   "
            f"{str(s.total_cost_usd):>10}"
        )
    return "\n".join(lines)


async def _run_profile(
    *,
    profile: str,
    dataset: str,
    repair_enabled: bool,
    concurrency: int,
    db_path: str | None,
) -> EvaluationRun:
    cases = load_dataset(dataset)
    provider = SimulatedLLMProvider(profile, sleep_scale=0.0)
    runner = EvaluationRunner(
        provider,
        max_concurrency=concurrency,
        repair_enabled=repair_enabled,
    )
    run = await runner.run_suite(cases, dataset_name=dataset)
    if db_path:
        SQLiteRunStore(Path(db_path)).save_run(run)
    return run


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="evalgate",
        description="Deterministic evaluation & guardrail gate for structured LLM extraction",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Evaluate one simulator profile")
    run_cmd.add_argument(
        "--profile",
        default="balanced-sonnet-sim",
        choices=list(SIMULATOR_PROFILES),
    )
    run_cmd.add_argument("--dataset", default="invoices_v1")
    run_cmd.add_argument("--no-repair", action="store_true")
    run_cmd.add_argument("--concurrency", type=int, default=4)
    run_cmd.add_argument("--db", default=None, help="Optional SQLite DB path to persist run")
    run_cmd.add_argument("--json", action="store_true", help="Print JSON summary")

    cmp_cmd = sub.add_parser("compare", help="Compare all simulator profiles side by side")
    cmp_cmd.add_argument("--dataset", default="invoices_v1")
    cmp_cmd.add_argument("--no-repair", action="store_true")
    cmp_cmd.add_argument("--concurrency", type=int, default=4)
    cmp_cmd.add_argument("--db", default=None)

    gate_cmd = sub.add_parser("gate", help="Run CI regression gate with pass-rate thresholds")
    gate_cmd.add_argument(
        "--profile",
        default="accurate-guard-v2",
        choices=list(SIMULATOR_PROFILES),
    )
    gate_cmd.add_argument("--dataset", default="invoices_v1")
    gate_cmd.add_argument("--min-pass-rate", type=float, default=0.90)
    gate_cmd.add_argument("--min-field-accuracy", type=float, default=0.95)
    gate_cmd.add_argument("--no-repair", action="store_true")
    gate_cmd.add_argument("--concurrency", type=int, default=4)

    srv_cmd = sub.add_parser("serve", help="Start the FastAPI dashboard and evaluation API")
    srv_cmd.add_argument("--host", default="127.0.0.1")
    srv_cmd.add_argument("--port", type=int, default=8000)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        uvicorn.run("evalgate.api.app:app", host=args.host, port=args.port)
        return 0

    if args.command == "run":
        run = asyncio.run(
            _run_profile(
                profile=args.profile,
                dataset=args.dataset,
                repair_enabled=not args.no_repair,
                concurrency=args.concurrency,
                db_path=args.db,
            )
        )
        if args.json:
            print(run.summary.model_dump_json(indent=2))
        else:
            print(_format_table([run]))
        return 0

    if args.command == "compare":
        runs = [
            asyncio.run(
                _run_profile(
                    profile=profile,
                    dataset=args.dataset,
                    repair_enabled=not args.no_repair,
                    concurrency=args.concurrency,
                    db_path=args.db,
                )
            )
            for profile in SIMULATOR_PROFILES
        ]
        print(_format_table(runs))
        return 0

    if args.command == "gate":
        run = asyncio.run(
            _run_profile(
                profile=args.profile,
                dataset=args.dataset,
                repair_enabled=not args.no_repair,
                concurrency=args.concurrency,
                db_path=None,
            )
        )
        s = run.summary
        print(_format_table([run]))
        failures: list[str] = []
        if s.effective_pass_rate < args.min_pass_rate:
            failures.append(
                f"effective_pass_rate {s.effective_pass_rate:.3f} < min {args.min_pass_rate:.3f}"
            )
        if s.avg_field_accuracy < args.min_field_accuracy:
            failures.append(
                f"avg_field_accuracy {s.avg_field_accuracy:.3f} < min {args.min_field_accuracy:.3f}"
            )
        if failures:
            print(f"GATE FAILED: {'; '.join(failures)}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "gate": "passed",
                    "effective_pass_rate": s.effective_pass_rate,
                    "avg_field_accuracy": s.avg_field_accuracy,
                }
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
