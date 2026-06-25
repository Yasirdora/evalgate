# Architecture Notes

## Execution Lifecycle (`EvaluationRunner._evaluate_case`)

1. **Bounded Extraction**: `asyncio.Semaphore(max_concurrency)` bounds in-flight requests to `LLMProvider.extract(...)`. Provider transient errors (`429`, `5xx`, network timeouts) are retried inside `OpenAICompatibleProvider` with `Retry-After` support and exponential backoff + jitter. Any other provider failure (a malformed or empty reply, or an exception a third-party provider did not wrap in `ProviderError`) is isolated per case (`CaseStatus.PROVIDER_ERROR`), so one bad document does not abort the batch.
2. **Deterministic Guardrail Pipeline**: never raises on model output. Unparseable JSON, oversized values and numbers beyond `1e12` become violations, and violation text derived from model output is truncated.
   - `parse_and_validate_invoice`: balanced-brace JSON extraction + `json.loads(..., parse_float=Decimal)` + strict `ExtractedInvoice` validation (`extra="forbid"`, ISO 4217 currency codes).
   - `check_arithmetic`: per-line product, subtotal sum, and `subtotal + tax - discount == total` to the cent. A 1-cent difference fails; only sub-cent rounding of a fractional product (3 × 0.335 printed as 1.00 or 1.01) passes.
   - `check_source_grounding`: verifies against the source text, ignoring lines that match an injection pattern:
     - `invoice_number` must appear as a whole identifier.
     - `vendor_name` needs at least half of its words in the source.
     - Each line item needs both a description word and its amount.
     - Non-zero tax and discount, and the total, must appear literally.
     - `currency` must be stated or not contradicted.
   - `check_sanity`: enforces `due_date >= invoice_date`, bounded discounts, and injection pattern detection.
3. **Bounded Repair Pass**: If `repair_enabled=True` and any `ERROR` severity violation occurred, `format_repair_feedback` serializes exact field paths and violation codes into a single follow-up repair prompt (`LLMProvider.repair`). Telemetry (tokens, latency, cost, retries) accumulates across both turns.
4. **Outcome Classification**:
   - `FAILED_GUARDRAIL`: blocking guardrail violations remain after extraction/repair.
   - `FAILED_ACCURACY`: structurally and arithmetically valid, but diverges from golden `expected` (`field_accuracy < 1.0` or `line_item_f1 < 1.0`).
   - `REPAIRED`: initial guardrails failed, repair resolved all blocking violations and matched golden truth.
   - `PASSED`: clean first-pass extraction matching golden truth.
