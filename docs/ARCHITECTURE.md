# Architecture Notes

## Execution Lifecycle (`EvaluationRunner._evaluate_case`)

1. **Bounded Extraction**: `asyncio.Semaphore(max_concurrency)` bounds in-flight requests to `LLMProvider.extract(...)`. Provider transient errors (`429`, `5xx`, network timeouts) are retried inside `OpenAICompatibleProvider` with `Retry-After` support and exponential backoff + jitter. Unrecoverable errors are isolated per case (`CaseStatus.PROVIDER_ERROR`) so one bad document does not abort the batch.
2. **Deterministic Guardrail Pipeline**:
   - `parse_and_validate_invoice`: balanced-brace JSON extraction + `json.loads(..., parse_float=Decimal)` + strict `ExtractedInvoice` validation (`extra="forbid"`).
   - `check_arithmetic`: per-line product, subtotal sum, and `subtotal + tax - discount == total` within `Decimal("0.01")`.
   - `check_source_grounding`: normalizes source text and extracted values to verify `invoice_number`, `vendor_name`, and line items trace back to the document.
   - `check_sanity`: enforces `due_date >= invoice_date`, bounded discounts, and injection pattern detection.
3. **Bounded Repair Pass**: If `repair_enabled=True` and any `ERROR` severity violation occurred, `format_repair_feedback` serializes exact field paths and violation codes into a single follow-up repair prompt (`LLMProvider.repair`). Telemetry (tokens, latency, cost, retries) accumulates across both turns.
4. **Outcome Classification**:
   - `FAILED_GUARDRAIL`: blocking guardrail violations remain after extraction/repair.
   - `FAILED_ACCURACY`: structurally and arithmetically valid, but diverges from golden `expected` (`field_accuracy < 1.0` or `line_item_f1 < 1.0`).
   - `REPAIRED`: initial guardrails failed, repair resolved all blocking violations and matched golden truth.
   - `PASSED`: clean first-pass extraction matching golden truth.
