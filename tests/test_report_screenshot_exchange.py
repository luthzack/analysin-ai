"""The report names the exchange the uploaded chart showed (run 7e0faddb: KuCoin chart,
Binance Spot data selected), read from the run's own stored extraction sidecar.

Offline: the sidecar is written by the test; no vision provider is called. Reports without
the detail (no sidecar, a sidecar for another model, older reports) keep their exact shape.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import test_workflow_runs_api as api_helpers
from backend.vision.provider import ExtractionResult
from backend.vision.schema import VisionExtraction
from backend.vision.service import _record, save_sidecar
from backend.workflows.report import ScreenshotExchange, UnifiedReport
from test_vision_gemini import VALID
from test_workflow_ai import collecting, final_report, report, use
from test_workflow_intelligence import InlineRunner
from test_workflow_runs_api import harness  # noqa: F401  (fixture)

UNSUPPORTED = {"exchange": None, "market_type": None, "symbol": None, "base": None,
               "quote": None, "interval": "1d", "confidence": {"exchange": 1.0},
               "issues": ["unsupported_exchange", "market_type_unknown"]}


def write_sidecar(h, exchange_value, model="gemini-test"):
    extraction = VisionExtraction.model_validate(
        {**VALID, "exchange": {"value": exchange_value,
                               "confidence": 1.0 if exchange_value else 0.0}})
    result = ExtractionResult(extraction, "gemini", model, "chart-extraction-v1")
    path = Path(h.settings.SCREENSHOT_STORAGE_DIR) / f"{h.screenshot_id}.extraction.json"
    assert save_sidecar(path, _record(h.screenshot_id, result, datetime.now(UTC)))


def completed_report(h):
    use(InlineRunner())
    run_id, robot, _ = collecting(h)
    r = report(h, run_id, robot)
    assert r.status_code == 201, r.text
    return r.json(), final_report(h, run_id)


def test_unsupported_chart_exchange_is_kept_next_to_the_selected_exchange(harness,  # noqa: F811
                                                                          monkeypatch):
    monkeypatch.setattr(api_helpers, "CANDIDATE", UNSUPPORTED)
    write_sidecar(harness, "KuCoin")
    posted, stored = completed_report(harness)
    for body in (posted, stored):
        assert body["screenshot_exchange"] == {"label": "KuCoin", "normalized": None}
        assert body["market"]["exchange"] == "BINANCE"  # the OHLCV source is unchanged
        assert body["market"]["market_type"] == "SPOT"


def test_supported_chart_exchange_is_normalized(harness):  # noqa: F811
    write_sidecar(harness, "Binance")
    _, stored = completed_report(harness)
    assert stored["screenshot_exchange"] == {"label": "Binance", "normalized": "BINANCE"}


@pytest.mark.parametrize("setup", ["none", "other_model", "no_exchange"])
def test_unknown_chart_exchange_is_left_out(harness, setup):  # noqa: F811
    if setup == "other_model":
        write_sidecar(harness, "KuCoin", model="another-model")  # not this run's extraction
    elif setup == "no_exchange":
        write_sidecar(harness, None)
    _, stored = completed_report(harness)
    assert "screenshot_exchange" not in stored


def test_unreadable_sidecar_never_blocks_the_report(harness):  # noqa: F811
    path = f"{harness.settings.SCREENSHOT_STORAGE_DIR}/{harness.screenshot_id}.extraction.json"
    with open(path, "w") as handle:
        handle.write("{not json")
    _, stored = completed_report(harness)
    assert "screenshot_exchange" not in stored and stored["market"]["exchange"] == "BINANCE"


def test_label_whitespace_is_collapsed(harness):  # noqa: F811
    # control characters are already refused by the vision schema (no sidecar then)
    write_sidecar(harness, "  KuCoin   Global ")
    _, stored = completed_report(harness)
    assert stored["screenshot_exchange"]["label"] == "KuCoin Global"


def test_older_reports_without_the_field_stay_valid():
    sample = json.loads(json.dumps({"label": "KuCoin", "normalized": None}))
    assert ScreenshotExchange.model_validate(sample).label == "KuCoin"
    assert UnifiedReport.model_fields["screenshot_exchange"].default is None
