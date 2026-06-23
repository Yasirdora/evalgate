"""Golden benchmark dataset loading utilities."""

from __future__ import annotations

from pathlib import Path

from evalgate.domain.models import BenchmarkCase

DATASET_DIR = Path(__file__).resolve().parent


def list_datasets() -> list[str]:
    """Return available benchmark dataset stems."""
    return sorted(path.stem for path in DATASET_DIR.glob("*.jsonl"))


def load_dataset(name: str = "invoices_v1") -> list[BenchmarkCase]:
    """Load and validate a JSONL benchmark dataset by name."""
    dataset_path = DATASET_DIR / f"{name}.jsonl"
    if not dataset_path.exists():
        available = ", ".join(list_datasets()) or "none"
        raise FileNotFoundError(
            f"Unknown dataset '{name}'. Available datasets: {available}"
        )

    cases: list[BenchmarkCase] = []
    with dataset_path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                cases.append(BenchmarkCase.model_validate_json(stripped))
            except Exception as exc:
                raise ValueError(
                    f"Invalid benchmark case in {dataset_path.name}:{line_no}: {exc}"
                ) from exc

    if not cases:
        raise ValueError(f"Dataset '{name}' contains no benchmark cases")
    return cases
