# Chart screenshot uploads (T-SS1, T-SS2, T8.6)

Backend ingestion of chart screenshots: upload, validation, content-addressed
storage, metadata lookup (T-SS1), and an optional screenshot reference on
analysis jobs (T-SS2), and Gemini extraction of candidate chart metadata
that the user must confirm (T8.6, [below](#extracting-chart-metadata-t86)). A
screenshot never changes the analysis itself: only the confirmed market
parameters do.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SCREENSHOT_STORAGE_DIR` | `/mnt/d/AnalysinData/screenshots` (Windows: `D:\AnalysinData\screenshots`) | Where files are stored. Must be an **existing absolute directory outside the repository** that the API process can read and write. |
| `SCREENSHOT_MAX_BYTES` | `16777216` (16 MiB) | Maximum file size. Must be 1 to 67108864 (64 MiB); uploads are buffered in memory while being validated. |
| `SCREENSHOT_MAX_PIXELS` | `25000000` (25 MP) | Maximum width × height. Must be 1 to 89478485 (Pillow's decompression-bomb threshold, which is never weakened). |

The storage directory is **never created automatically**. Create it once:

```bash
mkdir -p /mnt/d/AnalysinData/screenshots
```

Use the WSL path form (`/mnt/d/...`) when the API runs in WSL; a Windows path
such as `D:\...` is not absolute there and is refused. The API fails closed
with `503 screenshot_storage_unavailable` if the setting is empty, relative,
missing, not a directory, not readable and writable, or inside the repository
(checked after resolving symlinks). Error messages name the setting, never the path.

## API

Both endpoints require `Authorization: Bearer <SERVICE_TOKEN>`, like the job
endpoints. Errors use the standard envelope
`{"error": {"code", "message", "request_id", "details"}}`.

### `POST /api/v1/screenshots`

`multipart/form-data` with exactly one field named `file`. The filename and the
part's Content-Type are ignored.

| Status | Body / code | When |
|---|---|---|
| 201 | `{screenshot_id, media_type, width, height, size_bytes, created: true}` and a `Location` header | Stored now |
| 200 | same body, `created: false` | Identical bytes were already stored |
| 401 | `unauthorized` | Missing or invalid token |
| 413 | `screenshot_too_large` | File above `SCREENSHOT_MAX_BYTES` (or body above it plus 64 KiB of multipart overhead) |
| 415 | `unsupported_media_type` | Body not multipart, or the file is not PNG/JPEG/WebP |
| 422 | `invalid_image` | Empty, truncated, corrupt, animated, or above `SCREENSHOT_MAX_PIXELS`; `details[0].reason` is `empty_file`, `decode_failed`, `pixel_limit_exceeded`, `animated_image` or `empty_image` |
| 422 | `invalid_request` | No `file` field, more than one, or malformed multipart |
| 503 | `screenshot_storage_unavailable` / `service_auth_not_configured` | Storage or token not usable |

`screenshot_id` is the lowercase hex SHA-256 of the uploaded bytes.
`media_type` is `image/png`, `image/jpeg` or `image/webp`.

```bash
curl -s -H "Authorization: Bearer $SERVICE_TOKEN" -F file=@chart.png \
  http://127.0.0.1:8000/api/v1/screenshots
```

### `GET /api/v1/screenshots/{screenshot_id}`

`200 {screenshot_id, media_type, width, height, size_bytes}`,
`404 screenshot_not_found`, or `422 invalid_screenshot_id` when the id is not
exactly 64 lowercase hex characters. An invalid id never touches the filesystem.

## Validation

- Accepted formats are PNG, JPEG and WebP, decided by the file signature and
  confirmed by Pillow with only that decoder enabled. GIF, TIFF, BMP, SVG, PDF,
  MPO and anything else are rejected with 415.
- The byte limit is enforced while the body streams in: a too-large
  `Content-Length` is refused before reading, and received bytes are counted
  per chunk.
- The pixel limit is checked from the image header before any pixel data is decoded.
- `verify()` (structure, PNG CRCs) and a full decode of all pixels must succeed.
  Animated images are rejected.

## Storage

Files are stored as `<SCREENSHOT_STORAGE_DIR>/<sha256>.<png|jpg|webp>`. Each
write goes to `.upload-*.tmp` in the same directory, is fsynced, and is
published with a hard link that cannot overwrite. Concurrent identical
uploads therefore produce one file and exactly one `201`. Where the filesystem
cannot hard-link, the code falls back to an atomic `os.replace` under a
process-wide lock. Temporary files are always removed, and screenshot contents
are never logged.

## Attaching a screenshot to an analysis job (T-SS2)

`POST /api/v1/analysis-jobs` accepts an optional `screenshot_id` next to the
market parameters:

```json
{"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h",
 "screenshot_id": "<64 lowercase hex characters from POST /api/v1/screenshots>"}
```

| Status | Code | When |
|---|---|---|
| 422 | `invalid_request` | `screenshot_id` is not a string of exactly 64 lowercase hex characters |
| 404 | `screenshot_not_found` | The id is well formed but no such screenshot is stored |
| 503 | `screenshot_storage_unavailable` | `SCREENSHOT_STORAGE_DIR` is not usable (only checked when a screenshot is given) |

The check uses the same storage code as `GET /api/v1/screenshots/{id}`. It
runs after authentication and body validation and before the job is created
or an idempotent replay is looked up, so a rejected request creates no job.
Without `screenshot_id` (or with `"screenshot_id": null`) the request behaves
exactly as before and screenshot storage is not touched.

**Job payload (`jobs.payload`).** Without a screenshot the payload is the
unchanged `schema_version: 1` object. With a screenshot it is
`schema_version: 2`: the same fields plus `"screenshot_id"`. The worker accepts
both; a v1 payload containing `screenshot_id`, or a v2 payload without a valid
one, fails the job with `invalid_payload`. No column or migration was added.

**Idempotency.** The screenshot is part of the compared payload. With the same
`Idempotency-Key`, the same parameters and the same `screenshot_id` give a
replay (200, `Idempotent-Replayed: true`). A different `screenshot_id`, or
adding or removing one, gives `409 idempotency_conflict`.

**Worker and result.** The worker passes only the market parameters to the
analysis and the market-data refresh; the screenshot id never reaches them and
the image is not read. A job without a screenshot gets the unchanged
`result_schema_version: 1` result. A job with one gets `result_schema_version: 2`:
the same fields with the same values, plus

```json
"screenshot": {"screenshot_id": "<the payload's id>"}
```

No asset, timeframe, exchange or other chart metadata is extracted.

## Extracting chart metadata (T8.6)

### Workflow (frontend / UiPath)

1. `POST /api/v1/screenshots` (multipart, field `file`) → `screenshot_id`.
2. `POST /api/v1/screenshots/{screenshot_id}/extraction` → candidate values.
   On **any** failure, go to step 3 with empty fields (manual entry).
3. Show the candidate to the user. The user confirms or corrects **exchange,
   market_type, symbol, interval**. Unknown values (`null`) stay empty until
   the user fills them; never submit a value the user has not confirmed.
4. `POST /api/v1/analysis-jobs` with the confirmed values and `screenshot_id`
   (contract below), then poll `GET /api/v1/analysis-jobs/{job_id}` and read
   `GET /api/v1/analysis-jobs/{job_id}/result`.

The extraction endpoint never creates a job, and there is no other way to
submit one.

### `POST /api/v1/screenshots/{screenshot_id}/extraction`

Headers: `Authorization: Bearer <SERVICE_TOKEN>`. No body. Optional query
`refresh=true` calls Gemini even when a stored extraction exists.

The stored original bytes are read back and checked against their SHA-256 id,
size and file signature before anything is sent (a mismatch is `500
internal_error`, nothing is sent). The image goes only to Gemini.

`200` example (values illustrative):

```json
{
  "screenshot_id": "3f0c…64 hex…",
  "extraction_schema_version": 1,
  "extraction": {
    "status": "chart_detected",
    "symbol": {"displayed": "BINANCE:BTCUSDT", "normalized": "BTC/USDT", "confidence": 0.9},
    "exchange": {"value": "Binance", "confidence": 0.8},
    "market_type": {"value": null, "confidence": 0.0},
    "timeframe": {"value": "4h", "confidence": 0.9},
    "chart_title": {"value": null, "confidence": 0.0},
    "chart_type": {"value": "candlestick", "confidence": 0.95},
    "indicators": [{"name": "RSI 14", "confidence": 0.7}],
    "uncertainties": ["market type not shown"],
    "unreadable_fields": []
  },
  "candidate": {
    "exchange": "BINANCE", "market_type": null, "symbol": "BTCUSDT",
    "base": null, "quote": null, "interval": "4h",
    "confidence": {"symbol": 0.9, "exchange": 0.8, "market_type": 0.0, "timeframe": 0.9},
    "issues": ["market_type_unknown"], "is_complete": false, "confirmed": false
  },
  "provider": "gemini", "model": "<GEMINI_MODEL>", "prompt_version": "chart-extraction-v1",
  "extracted_at": "2026-11-20T09:00:00+00:00", "cached": false, "stored": true,
  "requires_confirmation": true,
  "confirmation": {"required": true, "submit_to": "/api/v1/analysis-jobs",
                   "fields": ["exchange", "market_type", "symbol", "interval"],
                   "note": "Candidate values only. …"}
}
```

- `extraction` is the authoritative `VisionExtraction` (`backend/vision/schema.py`):
  text as displayed, never prices, indicator values or levels.
- `candidate` is the deterministic normalization (`backend/vision/normalize.py`)
  into job-API values. It never guesses: no exchange → no symbol; `BTCUSDT`
  without a separator is not split into base/quote; SPOT is never assumed;
  `1M` or a bare `15` stays unknown. `issues` lists every reason a value is
  missing. `is_complete` only means all four job fields have a value.
- Use `candidate` values to pre-fill the form, `confidence` to highlight
  uncertain fields, and `extraction.uncertainties` as hints for the user.

Errors use the standard error body. Every vision failure has
`details` containing `{"fallback": "manual_entry"}` (schema issues are added
as `{"issue": "…"}`, without the model's text):

| Status | Code | Meaning / client action |
|---|---|---|
| 401 | `unauthorized` | Bad or missing token |
| 404 | `screenshot_not_found` | Upload first |
| 422 | `invalid_screenshot_id` | Not 64 lowercase hex |
| 422 | `invalid_vision_input` | Stored image above `SCREENSHOT_MAX_BYTES` or Gemini's inline limit (15 MiB) / unsupported type → manual entry |
| 429 | `vision_request_limit_reached` | Local daily cap used up (`Retry-After`: until next UTC midnight) → manual entry |
| 500 | `internal_error` | Stored file does not match its id |
| 502 | `vision_output_invalid` | Empty, truncated, not JSON, or not matching the schema → manual entry |
| 502 | `vision_output_blocked` | Gemini safety/other block → manual entry |
| 502 | `vision_provider_auth_failed` | Gemini rejected the key (operator: check `GEMINI_API_KEY`) |
| 502 | `vision_model_not_found` | Operator: check `GEMINI_MODEL` |
| 502 | `vision_request_rejected` | Other Gemini 4xx |
| 502 | `vision_upstream_unavailable` | Gemini 5xx or network failure (30 s cooldown) |
| 502 | `vision_provider_error` | Unexpected adapter failure (type name logged only) |
| 503 | `vision_provider_unavailable` | Gemini disabled or not configured, or cap 0 → manual entry |
| 503 | `vision_rate_limited` | Gemini 429, or its cooldown is running (`Retry-After`) |
| 503 | `vision_quota_exhausted` | Gemini daily quota exhausted, or its cooldown (`Retry-After`) |
| 503 | `vision_upstream_unavailable` | Transient-failure cooldown running |
| 503 | `screenshot_storage_unavailable` | Storage directory unusable |
| 504 | `vision_timeout` | Gemini did not answer within `GEMINI_TIMEOUT_SECONDS` |

No error is retried by the server and no other provider (in particular no
OpenAI/Anthropic) is ever tried. Clients should not retry automatically
either; offer manual entry, and at most let the user retry after `Retry-After`.

**Persistence.** A successful extraction is saved next to the image as
`<screenshot_id>.extraction.json` (atomic write; the image is never touched;
no database change). A later request for the same screenshot, provider, model
and prompt version returns it with `cached: true` and no Gemini call; use
`refresh=true` to force a new call. If saving fails the response says
`stored: false`. Extractions run one at a time per process.

### Confirmed analysis-job request

`POST /api/v1/analysis-jobs`, headers `Authorization: Bearer <SERVICE_TOKEN>`,
`Idempotency-Key: <required, 1–100 of A-Z a-z 0-9 . _ : -; a new one per user confirmation>`,
`Content-Type: application/json`:

```json
{
  "exchange": "BINANCE",
  "market_type": "SPOT",
  "symbol": "BTCUSDT",
  "interval": "4h",
  "screenshot_id": "3f0c…64 hex…"
}
```

| Field | Rule |
|---|---|
| `exchange` | `BINANCE`, `BYBIT` or `OKX` |
| `market_type` | `SPOT` only (default). Futures/perpetual charts are **not supported** by the job API; a candidate with `unsupported_market_type` cannot be submitted |
| `symbol` | Exchange-native: Binance/Bybit `BTCUSDT`, OKX `BTC-USDT` |
| `interval` | One of the exchange's supported intervals (`1m` … `1w`) |
| `lookback`, `until` | Optional, as before |
| `screenshot_id` | The uploaded id; links the job (payload/result schema v2) |

Responses: `202` (created, `Location` header), `200` (idempotent replay),
`404 screenshot_not_found`, `409 idempotency_conflict`, `422 invalid_request` |
`idempotency_key_required` | `invalid_idempotency_key`.

### Gemini configuration

In `.env` (never commit it, never paste the key into chat or logs):

```bash
GEMINI_ENABLED=true
GEMINI_API_KEY=<key from a Google AI Studio project with billing disabled>
GEMINI_MODEL=<a vision-capable model id, e.g. from the AI Studio model list>
GEMINI_TIMEOUT_SECONDS=30          # each phase and the whole response, max 120
GEMINI_MAX_REQUESTS_PER_DAY=100    # local cap; 0 = no calls
```

Gemini stays off (`503 vision_provider_unavailable`) until all of these are
set. The key is sent only in the `x-goog-api-key` header over verified TLS,
never in the URL, and never logged; there are no redirects and no proxies
from the environment.

**Request cap and quota.** `GEMINI_MAX_REQUESTS_PER_DAY` counts outbound
requests (failed attempts included) per UTC day **in this process only**: it
resets on restart and is not shared between processes, and Google resets its
free-tier quota at midnight Pacific time. It is a local budget guard, **not a
guarantee** of staying within Google's quota, which Google enforces itself
(its 429 becomes `vision_rate_limited` / `vision_quota_exhausted`). Cooldowns:
Gemini 429 → Retry-After / RetryInfo (60 s if absent, max 6 h); daily quota →
the same, 1 h if absent; 5xx/timeout/network → 30 s. Free-tier prompts may be
used by Google to improve its products; do not upload sensitive screenshots.

### Tests

Mocked only (`httpx.MockTransport`, no network, no database):

```bash
source .venv/bin/activate
pytest tests/test_vision.py tests/test_vision_gemini.py tests/test_screenshot_extraction.py
```

### Live smoke test (needs separate approval)

Not part of the test suite. Only after the operator approves it, with a key
from a billing-disabled project in `.env`:

1. Set the `GEMINI_*` values above, `GEMINI_MAX_REQUESTS_PER_DAY=5`, and start the API.
2. Upload one non-sensitive chart screenshot (`POST /api/v1/screenshots`).
3. Call `POST /api/v1/screenshots/<id>/extraction` **once**; expect `200`, or a
   classified error. Check that `responseJsonSchema` is accepted by the
   chosen model (a `vision_request_rejected` here means the schema or model
   must be adjusted).
4. Repeat the call: expect `cached: true` and no new Gemini request.
5. Record the result; do not loop or batch.

## Limitations

- There's no database record of a screenshot: `GET` reads the stored file's
  header, and a job holds only the id in its JSON payload (no foreign key).
- The screenshot's existence is checked when the job is submitted, not when the
  worker runs it. Because a replay is checked too, a replay would answer 404 if
  the file were removed by hand (nothing in the API removes screenshots).
- There's no deletion or retention policy, and no endpoint returns the image bytes.
- Extraction (T8.6) has not been run against the real Gemini API; the request
  format follows Google's REST documentation and is verified only with mocks.
- The Gemini request cap and cooldowns are per process (see above). Extraction
  sidecars are not cleaned up and are not listed by any endpoint.
- The confirmation step is a client responsibility: the server cannot tell a
  user-confirmed job request from one that copied the candidate unchanged.
- With the `os.replace` fallback and several API processes, two concurrent
  identical uploads can both answer `201`. The stored file is still correct.
- Data appended after a valid image's end (a "polyglot" file) is not detected.
  It is stored, and only ever handled as an image.
- If the process is killed between the temporary write and its cleanup, a
  `.upload-*.tmp` file can be left behind. It is never served.
