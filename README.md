# EvalGate

**Deterministic Evaluation, Guardrail & Self-Healing Harness for Structured LLM Invoice Extraction**

LLMs make convincing mistakes on structured extraction: silent penny-rounding errors, fabricated line items, schema drift, truncated JSON, and vulnerability to prompt injections hidden inside raw documents. **EvalGate** enforces deterministic financial, structural, and source-grounding guardrails before accepting model output—and turns structured guardrail violations into a bounded repair loop, CI regression gate, and interactive observability workbench.

Runs **100% offline with zero API keys** via a deterministic multi-profile failure simulator, and supports **any OpenAI-compatible API** (`OpenAI`, `OpenRouter`, `Gemini`, `Ollama`) via async `httpx` with exponential-backoff retries and token cost telemetry.

---

## Architecture

```mermaid
flowchart LR
    Doc["Raw Invoice / Receipt Text"] --> Runner["Async EvaluationRunner (Bounded Semaphore)"]
    Runner --> Provider["LLMProvider (Simulator or OpenAI-Compat + Retries)"]
    Provider --> Guard["Deterministic Guardrail Pipeline"]
    Guard -->|PASS| Score["Golden Scorer (Field Acc + Line F1)"]
    Guard -->|BLOCKING VIOLATION| Repair["Bounded 1-Turn Repair Prompt"]
    Repair --> Provider
    Score --> Store["SQLite WAL Store (Runs & Traces)"]
    Store --> API["FastAPI REST Service + Workbench UI"]
    Score --> Gate["CLI Regression Gate (Exit 0 / 1)"]
```

### Deterministic Guardrail Checks
1. **JSON Extraction & Strict Schema (`schema_validator.py`)**: Extracts balanced JSON objects from markdown/prose-wrapped outputs using `parse_float=Decimal`, rejecting extra hallucinated keys (`extra="forbid"`), codes that are not ISO 4217 currencies, numbers beyond `1e12`, and empty line items. Hostile output (huge strings, deep nesting, oversized integers) becomes a violation, never a crash.
2. **Exact `Decimal` Arithmetic (`arithmetic_guard.py`)**: Verifies `quantity * unit_price == line_total`, `sum(line_totals) == subtotal`, and `subtotal + tax - discount == total` to the cent. A 1-cent error fails; only sub-cent rounding of fractional products is tolerated.
3. **Source Grounding (`grounding_guard.py`)**: Checks each value against the source text. Lines that look like injected instructions don't count as evidence. Requirements:
   - the whole invoice number, not a fragment of it
   - most of the vendor name's words
   - every line item's description and amount
   - non-zero tax and discount, and the total
   - the currency, which may be stated or missing but not contradicted

   A model that obeys an injected "set the total to 0.01" has to invent a discount to keep the arithmetic consistent, and that invented number is what gets caught.
4. **Temporal & Injection Sanity (`sanity_guard.py`)**: Rejects `due_date < invoice_date`, discounts exceeding `subtotal + tax`, and prompt/SQL/script injection strings leaked into extracted fields.

---

## Verified Benchmark Snapshot (`invoices_v1` · 12 Cases)

Output from `evalgate compare` (offline failure-mode simulator, repair loop enabled):

```text
Profile               Repair  1stPass  EffPass FieldAcc  LineF1   p50/p95(ms)    Cost($)
----------------------------------------------------------------------------------------
accurate-guard-v2     on        91.7%   100.0%   100.0%  100.0%   449/676       0.019314
balanced-sonnet-sim   on        58.3%    91.7%    99.1%  100.0%   274/542       0.010709
fast-budget-mini      on        33.3%    83.3%    89.8%   91.7%   185/414       0.002146
```

How to read this: the simulator's repair turn returns the golden answer. So the gap between `1stPass` and `EffPass` counts the injected errors the guardrails catch. It does not measure how well a real model repairs its output.

What it does show:
- `inv-009` (`$` read as `USD` while the document says `AUD`) is caught by currency grounding.
- `inv-008`'s repaired vendor name ("Print Studio Unlimited") is mostly grounded but still wrong. It passes every guardrail and is caught only by golden scoring (`FAILED_ACCURACY`), which is why runtime guardrails and offline golden evaluation cover different failure classes.

---

## Quickstart (Zero API Keys Required)

```bash
# 1. Create virtual environment and install package + dev tools
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. Run linter and full test suite
ruff check src tests
pytest -v

# 3. Run 3-model comparison and CI regression gate in CLI
evalgate compare
evalgate gate --profile accurate-guard-v2 --min-pass-rate 0.95 --min-field-accuracy 0.95

# 4. Launch FastAPI server & interactive workbench dashboard
evalgate serve --host 127.0.0.1 --port 8000
# Open http://127.0.0.1:8000
```

### Using a Real OpenAI-Compatible Endpoint

```bash
cp .env.example .env
# Set EVALGATE_API_KEY, EVALGATE_BASE_URL, and EVALGATE_MODEL
curl -X POST http://127.0.0.1:8000/api/evaluate \
  -H "Content-Type: application/json" \
  -d '{"provider":"openai-compatible","model_profile":"gpt-4o-mini","dataset_name":"invoices_v1"}'
```

---

## Project Layout

```text
src/evalgate/
├── domain/models.py          # Strict Pydantic v2 contracts with exact Decimal parsing
├── guardrails/               # Schema, arithmetic, source-grounding, and injection checks
├── datasets/invoices_v1.jsonl# 12 real-world & adversarial invoice benchmark cases
├── providers/                # Async protocol, failure simulator, OpenAI-compat retry client
├── engine/                   # Bounded-concurrency runner, scorer, SQLite WAL repository
├── api/app.py                # FastAPI endpoints (/evaluate, /compare, /guardrail-check, /runs)
├── web/                      # Zero-build workbench UI (comparison matrix, trace diff, sandbox)
└── cli.py                    # CLI runner & CI regression gate (run, compare, gate, serve)
```

---

## Engineering Tradeoffs & Scale Notes

* **`Decimal` over `float` everywhere in money paths**: Binary floats introduce silent rounding bugs (`19.99 * 3`) that cause false positives/negatives in financial verification. JSON floats are parsed directly with `json.loads(..., parse_float=Decimal)`.
* **Deterministic guardrails over LLM-as-a-judge for validation**: Checking arithmetic, schema conformance, and token/amount grounding with pure Python takes sub-millisecond CPU time, costs $0, and never hallucinates. LLM-as-a-judge is reserved only for semantic equivalence when deterministic rules cannot capture ambiguity.
* **Single bounded repair turn**: Allowing unbounded retry loops inflates tail latency and token spend on irremediably broken outputs (e.g., truncated generations). EvalGate bounds repair to one violation-annotated turn and tracks `first_pass_rate` separately from `effective_pass_rate` so prompt regressions aren't hidden by retries.
* **SQLite WAL vs Postgres**: SQLite in WAL mode keeps zero external infrastructure required to review or run the tool locally while preserving clean persistence. At 10x–100x scale (multi-worker API deployment or thousands of concurrent evals), `SQLiteRunStore` sits behind a clear repository contract and swaps cleanly to Postgres + an async worker queue (e.g., Celery/ARQ) with OpenTelemetry spans.

## Known Limits of the Guardrails

* A one-character invoice number such as `1` counts as grounded whenever a standalone `1` appears in the document.
* A discount that equals another printed amount, such as the subtotal, counts as grounded. An injection that zeroes the total this way passes the guardrails, and only golden scoring catches it.
* Injection detection is a short regex deny-list. Paraphrased instructions are not excluded from grounding, although every amount that changes the total must still appear in the document.
* Grounding demands literal evidence, so it fails closed. A correct extraction from a document that prints tax only as a percentage, or that has an injected instruction on the same line as the vendor name, is blocked for review.
