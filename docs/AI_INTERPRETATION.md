# Multi-source AI interpretation (Phase 2C)

Status: **implemented and tested offline only** (T11.5, TD-72). No Gemini request has been
made for it; Gemini stays off unless `GEMINI_ENABLED` and its key/model are set. **Not
production-ready until live validation (T11.7).** The on-demand technical interpretation
(`POST /api/v1/analysis-jobs/{id}/interpretation`, prompt `interpretation-v1`) is unchanged.

## Sequence

```
Robot (CompleteRun.xaml)                     Backend
POST /stage COLLECTING_INTELLIGENCE ───────► job must be SUCCEEDED
POST /intelligence {} (polled) ────────────► collection stored (Phase 2B)
POST /stage INTERPRETING ──────────────────►
POST /interpretation {} ───────────────────► evidence pack v2 from stored job result + stored
                       ◄── 202 RUNNING       sections; record RUNNING (run lock); one provider
(every 5 s, ≤ 600 s) POST /interpretation ─► request in a 1-thread pool; validated; stored
                       ◄── 200 COMPLETED     outcome available | unavailable | failed
POST /report {} ───────────────────────────► ai_interpretation from the stored record
                       ◄── 201               COMPLETED only after the report file is stored
```

## Evidence pack v2 (`backend/ai/multi_evidence.py`)

- Technical: the stored `EvidencePack` (F1, F2, ...; `stored_evidence()`, strict).
- Intelligence: the run's stored sections (P*, X*, N*, G*), ids checked against their
  section prefix and source ids; a section with unexpected ids is dropped as a gap.
- Per fact: statement (≤ 320 chars), numeric values, sources (id, publisher, host; no
  URLs), `observed_at`, age vs. the candles' `as_of`, `time_relevant_to_candles` (within
  72 h + one interval), kind (`observation`, `heuristic_inference`, `headline`,
  `headline_classification`).
- Gaps: unavailable/failed sections (with their stored reason), partial and cached
  sections, facts omitted for size, non-time-relevant facts.
- Bounds: ≤ 12/6/10/8 facts (project/X/news/geo), prompt JSON ≤ 30,000 chars.
- Fingerprint: SHA-256 of the canonical pack (`multi_evidence_sha256`).

## Interpretation schema (`backend/ai/schema_multi.py`)

Model output: `technical_assessment`, `project_assessment`, `social_assessment`,
`news_assessment`, `geopolitical_macro_assessment` (each `availability`, `summary`,
`supporting_fact_ids`), `cross_source_synthesis[]`, optional `bullish_scenario`,
`bearish_scenario`, `neutral_scenario` (conditional), `invalidation_conditions`,
`confidence`, `confidence_basis`, `uncertainties`. No recommendation field.

Added by the backend (never by the model): `evidence_references` (ids actually cited),
`data_availability_summary` (from the stored sections; includes the confidence ceiling),
`provenance` (provider, model, prompt version, evidence and schema hashes),
`generated_at`, `analysis_job_id`, `interpretation_schema: "multi_source_v1"`.

## Grounding (`backend/ai/grounding_multi.py`)

Extends the technical grounding (numbers, trend, indicators, patterns, RSI states,
certainty) to all texts over technical + intelligence facts, and adds: unknown or
cross-family ids; availability that differs from the stored sections; assessments of
sections without data; causal news/geopolitical claims; directions derived from
geopolitical headlines (and geopolitical facts in bullish/bearish scenarios); X keyword
indicator presented as measured sentiment, or sentiment without it; bot/manipulation
claims; fundamentals without project facts or with project unavailable; tokenomics,
investors, team, roadmap, revenue; synthesis/scenarios mixing candles with
non-time-relevant intelligence; confidence above the ceiling (high only with all four
sections, medium with one or two missing, low with three or four), synthesis above the
overall confidence, a basis that argues from the amount of evidence; trading
instructions; dates that are not evidence times. Limits: lexical rules (paraphrases can
slip through or be refused); inline ids such as "G7" are treated as fact ids.

## Persistence, retries, failures (`backend/workflows/ai_interpretation.py`, `ai_record.py`)

- `<run_id>.interpretation.json` (≤ 512 KiB), written atomically under the run lock.
- Trigger only in INTERPRETING, job SUCCEEDED, collection not RUNNING (409 otherwise).
- One record per run, tied to the evidence fingerprint and prompt version; concurrent or
  repeated triggers and lost responses return the same record; a finished outcome
  (including quota, rate limit, timeout, rejected answer) is final: no second request.
- Lease 240 s; an interrupted attempt is restarted by the next trigger, at most 2
  attempts, then COMPLETED `failed` `interpretation_abandoned`.
- Cancelled/failed run: ABANDONED, no request after cancellation.
- `unavailable` (Gemini off/not configured, paid provider) sends nothing; `failed` keeps
  only a code and a fixed safe message. The report is completed with the technical
  analysis in every case; `ai_interpretation` is `available`, `unavailable` or `failed`.
- While RUNNING, `POST /report` answers 409 `interpretation_running`; a robot-supplied
  `ai_interpretation` is refused (422 `robot_interpretation_not_accepted`) when a record
  exists. Without a record (package 1.0.1) the old behaviour is unchanged.
- Process-local reuse by fingerprint + provider + model + prompt + schema; the Gemini
  guard (daily cap, cooldowns) is shared with vision and on-demand interpretation.

## Website

`unified-report.tsx` shows a stored multi-source interpretation only if
`checkMultiInterpretation` accepts it (this job, the report's own ids per section,
availability consistent with the sections, references = citations, confidence within the
ceiling). Then the on-demand interpretation panel is not offered (no second AI request).

## Rejection diagnostics (Phase 2F.5)

When the answer fails schema or grounding checks, the record keeps `rejected_issues` (the count)
and `rejection_diagnostics`: at most 20 distinct `{code, field}` entries from
`backend/ai/diagnostics.py`. `code` is from a fixed vocabulary (`causal_claim`,
`unsupported_number`, `confidence_above_ceiling`, `schema_invalid`, …, else `unclassified`);
`field` is an answer-schema path (`news_assessment`, `cross_source_synthesis[0]`, …) or null.
The validator's sentences and the model's text are never stored. Exposed on the robot's
`/interpretation` responses and summarised in the report's `ai_interpretation.limitations`.
Records written before (count only) remain valid.

## Optional DeepSeek text provider (Phase 2L.2)

`backend/ai/providers.py` picks the text provider per request from settings:
`AI_INTERPRETATION_PROVIDER=gemini` (default, unchanged behaviour) or `deepseek`
(`backend/ai/deepseek_text.py`, also needs `DEEPSEEK_ENABLED=true` and a key). The selected
provider is the primary: disabled or misconfigured means `unavailable` with nothing sent.
Without failover (the default) a failure is final. Screenshot vision always uses Gemini.

### Automatic failover (MA-18, opt-in)

`AI_INTERPRETATION_FAILOVER_ENABLED=true` lets a *workflow-run* interpretation
(`run_multi_interpretation`) ask the other provider (gemini ↔ deepseek) once when the
primary fails with an availability code (`providers.FAILOVER_CODES`):
`interpretation_rate_limited` (429 or rate-limit cooldown), `interpretation_quota_exhausted`
(provider quota; DeepSeek 402 balance), `interpretation_request_limit_reached` (the primary's
local daily cap), `interpretation_timeout` and `interpretation_upstream_unavailable` (5xx,
network failure, interrupted answer).

- Never for a schema or grounding rejection, unusable/blocked answers, refused credentials,
  a missing model, a rejected request, an unconfigured primary, invalid evidence or an
  unexpected error.
- The alternate must be enabled and configured (else `fallback_skipped:
  secondary_unavailable`, nothing sent) and passes its own guard: an exhausted
  DeepSeek or Gemini daily cap/cooldown refuses it locally (`request_sent: false`).
- At most one request per provider and two in total; no retry, no loop, never the same
  provider twice; both get the identical v3 prompt and evidence (same fingerprint).
- When the alternate actually answered or was asked, its outcome is final (available, or
  failed with its code/diagnostics); when it was skipped or refused locally, the primary's
  failure stands. Both failing completes the report with `ai_interpretation.status: failed`.
- The record (`<run_id>.interpretation.json`) gains `provider_routing` (only with failover
  enabled): `primary_provider`, `final_provider`, `fallback_reason`, `fallback_skipped`,
  `requests_sent`, and per-attempt `provider`, `model`, `outcome`, `code`, `request_sent`,
  `cached`. The API responses are unchanged; the report adds one limitation line naming both
  providers. The interpretation lease is 300 s (two maximum provider timeouts).
- The on-demand job endpoint (`POST /analysis-jobs/{id}/interpretation`) does not fail over.

- One `POST https://api.deepseek.com/chat/completions` per interpretation: `deepseek-flash`,
  `response_format: json_object`, `thinking: disabled`, temperature 0, `max_tokens` ≤ 8192,
  no streaming, no retry, TLS verified, no redirects, no environment proxies, a deadline over the
  whole response (≤ 120 s), a 1 MiB cap. Any other base URL is refused, so the key only goes to
  DeepSeek.
- JSON mode has no schema parameter: the same schema is appended to the same system prompt. The
  answer must be a non-blank JSON object; then the same schema and grounding checks as for Gemini
  apply (nothing weakened or repaired).
- Process-local daily cap `DEEPSEEK_MAX_REQUESTS_PER_DAY` (default 2, UTC day; failures count),
  separate from the Gemini guard.
- Errors reuse the existing codes: 401/403 `interpretation_provider_auth_failed`, 402
  `interpretation_quota_exhausted` (balance), 429 `interpretation_rate_limited`, 404
  `interpretation_model_not_found`, 400/422 `interpretation_request_rejected`, 5xx and network
  `interpretation_upstream_unavailable`, timeout `interpretation_timeout`, blank/not JSON/truncated
  `interpretation_output_invalid`, content filter `interpretation_output_blocked`. Error bodies
  are never read into messages; the key is never logged.
- Provenance records `provider: deepseek`; the cache key includes the provider and model.
- Tests: `tests/test_ai_deepseek_text.py` (offline, MockTransport).
