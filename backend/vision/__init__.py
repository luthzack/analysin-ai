"""Chart-screenshot vision extraction: foundation only (Phase 1).

Contract: a vision provider looks at an uploaded chart screenshot and returns
candidate metadata (symbol, exchange, market type, timeframe, title, chart
type, visible indicator names) as a strict `VisionExtraction`. Candidates are
never facts: `normalize.market_candidate()` turns them deterministically into
exchange-native values or explicit unknowns, and the user must confirm or
correct them before an analysis job is submitted. Nothing here produces
technical-analysis evidence; indicators, prices and levels are computed by
Python from exchange candles (backend/analysis, backend/ai/evidence.py).

Gemini is the only planned provider (settings in backend/core/config.py,
disabled by default); there is no HTTP transport yet. Paid providers are
refused by name (`provider.PAID_PROVIDER_NAMES`).
"""
