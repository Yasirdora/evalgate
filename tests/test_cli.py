"""Tests for the CLI runner and CI regression gate exit codes."""

from __future__ import annotations

import json
from pathlib import Path

from evalgate.cli import main


def test_cli_run_and_compare_outputs(capsys, tmp_path: Path) -> None:
    db_file = tmp_path / "cli.db"
    rc = main(["run", "--profile", "accurate-guard-v2", "--db", str(db_file), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert summary["model_profile"] == "accurate-guard-v2"
    assert summary["effective_pass_rate"] == 1.0

    rc_cmp = main(["compare"])
    assert rc_cmp == 0
    cmp_out = capsys.readouterr().out
    assert "accurate-guard-v2" in cmp_out
    assert "balanced-sonnet-sim" in cmp_out
    assert "fast-budget-mini" in cmp_out


def test_cli_gate_passes_and_fails_with_proper_exit_codes(capsys) -> None:
    rc_pass = main(
        [
            "gate",
            "--profile",
            "accurate-guard-v2",
            "--min-pass-rate",
            "0.95",
            "--min-field-accuracy",
            "0.95",
        ]
    )
    assert rc_pass == 0

    rc_fail = main(
        [
            "gate",
            "--profile",
            "fast-budget-mini",
            "--min-pass-rate",
            "0.95",
        ]
    )
    assert rc_fail == 1
    assert "GATE FAILED" in capsys.readouterr().err
