# Market intelligence collectors (Phase 2A foundation)

Status: collectors (T11.1, TD-69) and their workflow-run integration (T11.2, TD-70; see
`docs/WORKFLOW_RUNS.md` "Intelligence collection"). Every flag is off by default, so a
workflow run still produces a technical-only report until MA-13. **No live request has been
made to any source; every test uses mocked HTTP. Live collection is not verified.**

## Layout (`backend/intelligence/`)

| Module | Role |
|---|---|
| `identity.py` | exchange + market type + symbol → `AssetIdentity` (curated registry) |
| `http.py` | `SafeHttpClient`: the only outbound HTTP path |
| `models.py` | `CollectedFact` / `CollectedSource` / `CollectorResult` → report v1 `IntelligenceSection` |
| `project.py` | CoinGecko (`/coins/{id}`) + DefiLlama (`/tvl/{slug}`) |
| `articles.py` | GDELT DOC API + fixed RSS/Atom feeds, shared by news and geopolitical |
| `news.py` | coin-specific news (direct vs general market) |
| `geopolitical.py` | macro / geopolitical events (separate section) |
| `social.py` | X API v2 adapter behind an access gate |
| `cache.py` | TTL cache (results with data only), labelled as not real-time |
| `service.py` | `IntelligenceService.collect()` → `IntelligenceBundle.sections()` |
| `config.py` | `IntelligenceConfig` from Settings |

```
resolve_asset ──► project (CoinGecko, DefiLlama) ─┐
              ├─► social (X, gated) ──────────────┤  each isolated: exception/timeout
              └─► articles (RSS ×5, GDELT ×2) ─┬─► news            ├─► failed section only
                                               └─► geopolitical ───┘
                         CollectorResult.to_section() ─► IntelligenceSection (report v1)
```

## Asset identity rules

- Spot markets on BINANCE, BYBIT, OKX only; anything else is `unsupported`.
- OKX: split on `-`. Binance/Bybit: strip a known quote (`FDUSD USDT USDC BUSD TUSD USDE DAI
  USD EUR TRY BRL BTC ETH BNB`, longest first). A split counts only if the base is in the registry;
  more than one valid split → `ambiguous_symbol_split`.
- Registry: BTC, ETH, SOL, BNB, XRP, ADA, DOGE, LINK, AVAX, DOT, LTC, TRX, UNI, AAVE with
  hand-checked CoinGecko ids. DefiLlama slugs only for UNI (`uniswap-v3`) and AAVE (`aave-v3`).
- `LUNA`, `UST`, `BCC` are refused as `ambiguous_ticker`. Leveraged/multiplier tokens
  (`BTCUPUSDT`, `1000PEPEUSDT`) and unknown bases are `asset_not_in_verified_registry`.
- The CoinGecko answer must have the identity's `id` and `symbol`, else `identity_mismatch`.
- News/X search terms: the project name, plus the ticker only when it is not a common word
  (`BTC` yes; `SOL`, `LINK`, `DOT`, `UNI`, `ADA` no). Ticker matches are case-sensitive whole words.

## Fields per collector

**Project (CoinGecko):**
- identity check;
- description excerpt (HTML stripped);
- categories (≤8);
- market cap (USD);
- 24 h volume (USD);
- circulating, total and max supply (base units);
- official website (≤2, http(s) only);
- asset platform and contract platforms;
- hashing algorithm.

Timestamp: `market_data.last_updated`. Missing or malformed fields are omitted and named in a limitation. A null `max_supply` is not interpreted.

**Project (DefiLlama):** current TVL (USD) of the mapped protocol deployment. The answer has no timestamp, so the retrieval time is used and stated.

**News:** at most 15 articles, direct first. Each has title, publisher, original URL, timestamp (RSS publication time, or GDELT first-seen time, labelled as such), relevance (`direct`/`market`) and origin.
- Kept only with a verifiable timezone-aware timestamp within the last 72 h, not in the future (10 min skew allowed), and with a link on the publisher's domain.
- Duplicates are removed by canonical URL and by normalized title.

**Geopolitical:** at most 12 events, from news up to 72 h old and Federal Reserve/ECB items up to 14 days old, under precision-first rules (`geopolitical.py` docstring). Each states:
- themes: monetary policy, inflation, crypto regulation (needs a crypto term), sanctions, conflict, financial or liquidity shock, trade policy;
- scope (named institutions and places);
- a fixed *potential* mechanism text;
- `direction: unclear` (never inferred from headlines);
- `uncertainty: high`.

**X (only when `X_API_ACCESS_VERIFIED=true`):** one page each of recent counts and recent search, last 24 h, ≤100 posts.
- Observations: mention volume, sample size and interactions, top hashtags and cashtags, promotional-noise signals.
- Inference, labelled as such: a keyword sentiment indicator.
- No bot detection, and post texts are not copied.

Report v1 has no per-fact unit or limitation field. Units are therefore carried in value keys (`market_cap_usd`, `tvl_usd`, `posts_24h_count`, `*_share` ratios) and in the statement; uncertainty goes into section limitations.

## Unavailable, partial, failed

| Situation | Status | queried | reason |
|---|---|---|---|
| `INTELLIGENCE_ENABLED` false | unavailable | false | `collection_disabled` |
| identity not verified | unavailable | false | identity reason (e.g. `ambiguous_ticker`) |
| CoinGecko key missing (no DefiLlama) | unavailable | false | `credentials_not_configured` |
| X access not verified (default) | unavailable | false | `access_not_verified` |
| queried, nothing relevant | unavailable | true | `no_relevant_articles` / `no_relevant_events` |
| some sources failed, or core fields missing, or no direct news | partial | true | listed in limitations |
| reused from cache | partial | as stored | "Cached result collected at …; not real-time." |
| every source failed / collector crashed / timed out | failed | true | `*_failed`, `collector_error`, `collector_timeout` |
| output breaks report v1 rules | failed | true | `normalization_failed` |

A collector failure never affects the technical analysis or the other sections.

## Phase 2B.1 changes after the MA-13 live run (offline-tested, not live re-verified)

| Live finding | Root cause | Fix |
|---|---|---|
| CoinDesk 308 | feed URL had a trailing slash; redirects are refused | URL without the slash (`articles.FEEDS`) |
| Fed/ECB keep few items | one 72 h window for every feed; policy feeds publish rarely | `Feed.window`: 14 days for Federal Reserve/ECB, 72 h for news; age stated in every fact; news never uses policy-feed items or anything older than 72 h |
| GDELT 12-14 s answers vs 10 s timeout | one global timeout | `timeout_by_host` (GDELT 25 s); other hosts unchanged (10 s) |
| GDELT 429, retried | 429 was retried like other hosts | GDELT is a cooldown host: a 429 (or a "limit requests" notice) is not retried, GDELT is cooled down for Retry-After or 60 s, and further GDELT requests fail at once with `cooldown` (not sent) |
| 5 s spacing per client only | spacing state lived in each client | process-wide `HostGate` (spacing measured from the end of the previous request, cooldowns); not shared between API processes and lost on restart |
| Geopolitical false positives | single keywords were enough | precision-first rules: actor AND action per theme, policing/metaphor/noise exclusions, named-location scope, otherwise "Not identifiable from the headline" |

The collector deadline is now 120 s (still below the 180 s workflow lease).

## CoinPaprika provider (Phase 2D.1, TD-73; optional, offline-tested only)

Off by default (`COINPAPRIKA_ENABLED=false`). When enabled, project data for a registry asset
with a hand-checked `coinpaprika_id` (only BTC, `btc-bitcoin`) can come from the keyless
CoinPaprika public API:

| CoinGecko key | CoinGecko result | Provider used |
|---|---|---|
| set | data | CoinGecko only (CoinPaprika never asked) |
| set | timeout, network, 429/cooldown, 5xx, 401/403, other 4xx (e.g. 402), invalid/oversized | CoinPaprika (fallback) |
| set | identity mismatch or 404 | none: `failed` (the mapping is in doubt) |
| not set | — | CoinPaprika (if enabled and mapped), else `unavailable` as before |

- Requests: `GET https://api.coinpaprika.com/v1/coins/{id}` (profile) and
  `GET …/v1/tickers/{id}` (market figures), header `accept` only (no credential of any
  provider). 1 s spacing per host, 429 → cooldown without retry (the second request is
  then not sent), redirects refused, the usual size and timeout limits.
- Identity: each answer's `id`, `symbol` and `name` must equal the registry entry; any
  difference → `failed`, `coinpaprika_identity_mismatch`, nothing used.
- Facts: identity, description (provider's wording), up to 8 tags labelled "CoinPaprika
  tags (the provider's labels, not authoritative categories)", hashing algorithm /
  consensus type, official website(s), market cap, 24 h volume, total and max supply, and
  circulating supply only when CoinPaprika reports it. Market facts carry the ticker's
  `last_updated` (or retrieval time, with a limitation, when it is missing or invalid).
  Same value keys as CoinGecko (`market_cap_usd`, …), so grounding is unchanged.
- Not collected: team, whitepaper, org/development status, price, price changes, ATH,
  beta, rank.
- Circulating supply is never derived. When it is missing (as in the live BTC answer) the
  section is `partial` with "CoinPaprika did not report circulating supply; it is not
  derived …".
- Every fact cites a CoinPaprika source (profile page or ticker endpoint); limitations
  carry the attribution and "Public redistribution rights are not verified; development
  and test use only". DefiLlama TVL stays a separate DefiLlama-attributed fact.
- Public use needs MA-15 (terms and attribution) first.

## Controlled-demo request budget (Phase 2F.2, TD-74)

`INTELLIGENCE_CONTROLLED_DEMO=true` gives each collection (one `IntelligenceService`, i.e. one
`SafeHttpClient`) a `RequestBudget`: CoinPaprika 2 sends, RSS hosts 5 sends, all other hosts
0. A send is reserved before it goes out (after the cooldown check), so failed sends,
timeouts and refused redirects count, and nothing is sent once a group is used up
(`budget_exhausted`, a normal per-source failure: the section becomes partial/failed). With a
budget there are no retries. The collection's threads share the budget under a lock; other
collections get their own. Usage is logged per collection as counts only
("intelligence controlled-demo request budget"). Not covered: a re-run of the collection after
an API restart mid-collection (lease expiry, ≤ 3 attempts) gets a new budget each attempt.

## Safeguards

- **Allow-listed hosts only:** https, default port, no IP literals, no userinfo, no redirects, environment proxies ignored, TLS verified. RSS item links are only cited, never fetched.
- **Timeouts:** 10 s by default (`INTELLIGENCE_HTTP_TIMEOUT_SECONDS`), plus a deadline on the body read.
- **Body cap:** 2 MiB (`INTELLIGENCE_MAX_RESPONSE_BYTES`), applied after decompression.
- **Retries:** at most 3 attempts, with backoff of 0.5 s, then 1 s (capped at 8 s). Only timeouts, network failures, 429 and 5xx are retried; 401, 403, 404 and other 4xx are not.
- **Retry-After:** honoured up to 30 s; a longer or malformed value is raised at once.
- **Concurrency:** at most 4 requests in flight, with 5 s spacing for GDELT. The overall collection deadline is 90 s.
- **XML:** documents with a DTD or entity declaration are refused before parsing.
- **Secrets:** sent in headers only (`x-cg-*-api-key`, `Authorization: Bearer`), never in URLs. Error messages name the host and path only. `httpx` URL logging is kept at WARNING by `backend.core.logging`.
- **Cache:** TTL of 15 min for project and news, 30 min for geopolitical, 10 min for X. Bounded LRU, per process.

## Configuration (names only)

- `INTELLIGENCE_ENABLED` (default false)
- `INTELLIGENCE_HTTP_TIMEOUT_SECONDS`
- `INTELLIGENCE_MAX_RESPONSE_BYTES`
- `COINGECKO_API_KEY`
- `COINGECKO_API_PLAN` (`demo` | `pro`)
- `DEFILLAMA_ENABLED`
- `COINPAPRIKA_ENABLED` (default false; TD-73, MA-15)
- `INTELLIGENCE_CONTROLLED_DEMO` (default false; TD-74): hard per-collection request budget (CoinPaprika ≤ 2 sends, the five RSS feeds ≤ 5 sends, every other host 0), no retries; enables no source by itself
- `GDELT_ENABLED`
- `RSS_FEEDS_ENABLED`
- `X_API_BEARER_TOKEN`
- `X_API_ACCESS_VERIFIED` (default false)

## Integration status

| Point | State |
|---|---|
| Workflow-run backend | **Done (offline-tested):** `POST/GET /api/v1/workflow-runs/{run_id}/intelligence`, `<run_id>.intelligence.json`, report sections only from the stored collection (`backend/workflows/intelligence.py`, `collection.py`) |
| UiPath | **Generated, static checks only:** `WorkflowRunSteps/CompleteRun.xaml` triggers and polls; Studio validation + new package manual (MA-14) |
| Evidence aggregation | Unchanged and sufficient: `build_report` copies section facts/sources into `evidence.intelligence_facts` / `sources` with their section |
| AI interpretation | **Phase 2C implemented offline** (`docs/AI_INTERPRETATION.md`); not live-validated |
| Frontend unified report | Already renders the sections, safe links and limitations; cached/partial marking and X observation/inference styling are optional polish |

## Live verification plan (MA-13; each step needs explicit approval)

Run from a shell with the API stopped or idle, one request per source, outside the
workflow first, then once through a workflow run.

1. **CoinGecko:** set `COINGECKO_API_KEY`, `COINGECKO_API_PLAN`, `INTELLIGENCE_ENABLED=true`.
   Call `IntelligenceService().collect("BINANCE","SPOT","BTCUSDT")` once and check:
   - `project_intelligence` is available;
   - `market_cap_usd` matches the CoinGecko page within minutes;
   - the `x-cg-*` header was accepted (no 401);
   - nothing secret appears in logs.

   Repeat for ETHUSDT and AAVEUSDT.
2. **DefiLlama:** with AAVEUSDT and UNIUSDT, confirm `aave-v3` and `uniswap-v3` return a number and the TVL is plausible against defillama.com. If a slug 404s, fix the registry entry rather than guessing.
3. **RSS:** for each of the five feeds, check:
   - 200 with RSS/Atom content;
   - items have timezone-aware dates;
   - links are on the publisher's domain.

   Remove any feed that fails or redirects (redirects are refused by design).
4. **GDELT:** one coin query and one macro query, at least 5 s apart. Check the JSON shape (`articles[].url/title/domain/seendate`) and how it behaves when rate-limited.
5. **X:**
   - Confirm the account tier allows `GET /2/tweets/counts/recent` and `/2/tweets/search/recent` (developer portal), and check `-is:retweet lang:en` is accepted by the query.
   - Only then set `X_API_ACCESS_VERIFIED=true` and make one call.
   - Until then the section stays `access_not_verified`.
6. **One workflow run** with the new robot package (MA-14). Check:
   - the report's sections and sources;
   - `outcome`;
   - that the technical section is unchanged.

Record each result in `TASK_TRACKER.md` T11.3 before claiming live collection works.

## Phase 2C

Implemented offline; see `docs/AI_INTERPRETATION.md`.
