# Impact measurement

How Analysin AI's time savings are measured, and what has been measured so far. No
percentage saving is claimed: a comparable manual baseline has **not** been measured yet.

## 1. What is being compared

One research task: *for one crypto spot market and timeframe shown on a chart screenshot,
produce a sourced brief with the technical state, project data, recent news and
geopolitical/macro context, stating what is missing.*

- **Automated:** website upload → UiPath workflow run → unified report (this project).
- **Manual:** the same brief made by a person with a browser and a spreadsheet, using the
  checklist in section 4.

## 2. Observed automated elapsed time (measured)

Source: the stage timestamps the API stored for each workflow run
(`<run_id>.run.json`, `stage_timestamps`, UTC, recorded when each transition happened).

**Definitions**

- **Start:** `PENDING` (the website created the run after the screenshot upload).
- **End:** `COMPLETED` (the robot posted the unified report).
- **Waiting for the robot to start:** `PENDING → CLAIMED`. In these attended Studio runs this
  is the time until the operator pressed Run in Studio; it is *not* processing time.
- **Human confirmation:** `AWAITING_CONFIRMATION → CONFIRMED` (a person checks the extracted
  market on the website). Deliberately manual.
- **Robot-driven after confirmation:** `CONFIRMED → COMPLETED` (job submission, analysis,
  intelligence collection, AI interpretation, report).

| Run | Kind | Start → end | Waiting for robot start | Claim → awaiting confirmation (extraction) | Human confirmation | Robot-driven after confirmation |
|---|---|---|---|---|---|---|
| `d2680f16-d3d3-4922-83e6-99718d304248` (2026-11-22) | Multi-source (project, news, geopolitical, AI) | 160.1 s | 73.5 s | 13.3 s | 39.1 s | **34.3 s** |
| `e2c4017f-3a3e-4179-b205-18e62d6995d2` (2026-11-21) | Technical only | 124.6 s | 70.0 s | 17.5 s | 28.5 s | **8.6 s** |

Stage detail for `d2680f16` (seconds after start): CLAIMED 73.5, EXTRACTING 73.8,
AWAITING_CONFIRMATION 86.8, CONFIRMED 125.8, ANALYSIS_SUBMITTED 128.7,
COLLECTING_INTELLIGENCE 134.3, INTERPRETING 139.5, COMPLETED 160.1.

Notes: two runs only (not a statistical sample); one machine; attended Studio execution;
backend and worker on the same machine; the AI interpretation of `d2680f16` was rejected by
the evidence checks (its time is still included).

## 3. Manual baseline (not measured yet)

No manual timing exists. Do not quote a saving until section 4 has been done for the same
market and timeframe.

## 4. Manual measurement checklist (repeatable)

Run it at least three times, ideally by someone who has not seen the automated report. Use
a stopwatch per step; record minutes and seconds, the tools used and anything skipped.

| # | Step | Done when | Time |
|---|---|---|---|
| 1 | Chart metadata recognition | exchange, market type, symbol, timeframe written down from the screenshot and checked | |
| 2 | OHLCV and indicators | last 300 closed candles exported for that market; close, EMA 20/50 trend, RSI 14, ATR 14 %, volume vs 20-bar average computed | |
| 3 | Project research | name and identity confirmed; description; market cap, 24 h volume, total/max/circulating supply with source and time | |
| 4 | News collection | headlines from the last 72 h naming the asset, from at least CoinDesk, Cointelegraph, Decrypt, with publisher and time | |
| 5 | Geopolitical / macro context | relevant policy, regulation, sanctions, conflict or financial-shock headlines (Fed/ECB and crypto press), each with source and date | |
| 6 | Report assembly | one document with every item above, each value cited to its source, and missing data listed | |

Record: total, per step, the person's experience level, and whether any value could not be found.

## 5. Estimates and assumptions (not measurements)

- Volume, frequency or cost per brief are not known; any figure here would be an assumption
  and must be labelled as such.
- The automated time excludes human confirmation only when that is stated explicitly; the
  confirmation step is part of the design (a person validates what the vision model read).
- The comparison is only fair for the same scope: the automated brief has no X/social data,
  no order book, funding or on-chain data, and an AI interpretation that may be rejected.

## 6. How to repeat the automated measurement

1. Complete a workflow run from the website and UiPath.
2. Read `stage_timestamps` from `GET /api/v1/workflow-runs/{run_id}` (website token) or from
   the Robot Activity page; compute the intervals defined in section 2.
