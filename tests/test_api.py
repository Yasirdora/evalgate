"""Integration tests for FastAPI evaluation endpoints and guardrail sandbox."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from evalgate.api import create_app


def test_health_profiles_and_dataset_endpoints(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api.db")
    client = TestClient(app)

    dashboard_resp = client.get("/")
    assert dashboard_resp.status_code == 200
    assert "EvalGate" in dashboard_resp.text

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert "invoices_v1" in health.json()["datasets"]

    profiles = client.get("/api/profiles")
    assert profiles.status_code == 200
    names = {p["name"] for p in profiles.json()["simulator_profiles"]}
    assert names == {"accurate-guard-v2", "balanced-sonnet-sim", "fast-budget-mini"}

    dataset = client.get("/api/datasets/invoices_v1")
    assert dataset.status_code == 200
    assert dataset.json()["count"] == 12

    assert client.get("/api/datasets/does_not_exist").status_code == 404


def test_evaluate_compare_and_run_crud_lifecycle(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api_crud.db")
    client = TestClient(app)

    compare_resp = client.post(
        "/api/compare",
        json={"dataset_name": "invoices_v1", "repair_enabled": True},
    )
    assert compare_resp.status_code == 200
    runs = compare_resp.json()["runs"]
    assert len(runs) == 3

    listed = client.get("/api/runs")
    assert listed.status_code == 200
    assert len(listed.json()) == 3

    target_id = runs[0]["summary"]["run_id"]
    fetched = client.get(f"/api/runs/{target_id}")
    assert fetched.status_code == 200
    assert len(fetched.json()["cases"]) == 12

    deleted = client.delete(f"/api/runs/{target_id}")
    assert deleted.status_code == 200
    assert client.get(f"/api/runs/{target_id}").status_code == 404


def test_guardrail_sandbox_endpoint_catches_errors_and_formats_repair(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "sandbox.db")
    client = TestClient(app)

    resp = client.post(
        "/api/guardrail-check",
        json={
            "raw_text": (
                "Acme Corp\nInvoice #A-10\nDate: 2026-10-01\n"
                "Item X 2 x 50.00 = 100.00\nTotal: 100.00"
            ),
            "raw_output": json.dumps(
                {
                    "vendor_name": "Acme Corp",
                    "invoice_number": "A-10",
                    "invoice_date": "2026-10-01",
                    "due_date": None,
                    "currency": "USD",
                    "line_items": [
                        {
                            "description": "Item X",
                            "quantity": "2",
                            "unit_price": "50.00",
                            "line_total": "90.00",
                        }
                    ],
                    "subtotal": "100.00",
                    "tax_amount": "0.00",
                    "discount_amount": "0.00",
                    "total": "100.00",
                }
            ),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["passed_blocking"] is False
    assert any(v["code"] == "line_item_arithmetic_mismatch" for v in body["violations"])
    assert body["repair_prompt"] is not None
