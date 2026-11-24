"""One Gemini quota per process, shared by every Gemini caller (vision now, text later).

Offline: every exchange goes through httpx.MockTransport. Each test injects its own
VisionRequestGuard (as production injects the shared one); the process singleton is
only compared by identity and never spent here. "Text" is simulated by a minimal
client that calls Gemini through the same guard, the way a future text adapter must.
"""

import threading

import httpx
import pytest

from backend.api.v1 import screenshot_extraction as api
from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.vision.gemini import API_BASE, GeminiError, _raise_for_status
from backend.vision.limits import (
    TRANSIENT_COOLDOWN,
    VisionCooldownError,
    VisionRequestGuard,
    VisionRequestLimitError,
    shared_gemini_guard,
)
from tests.test_vision_gemini import MODEL, Clock, Recorder, call, provider

JOIN_TIMEOUT = 5.0


class TextClient:
    """Stand-in for a future Gemini text adapter: its own transport, the injected guard,
    the same failure classification as the vision adapter, one request per call."""

    def __init__(self, handler, guard: VisionRequestGuard, *, cap: int):
        self.handler, self.guard, self.cap = handler, guard, cap

    def complete(self) -> httpx.Response:
        with httpx.Client(transport=httpx.MockTransport(self.handler)) as client:
            with self.guard.request(self.cap):
                try:
                    response = client.post(f"{API_BASE}/models/{MODEL}:generateContent",
                                           json={"contents": []})
                except httpx.TransportError:
                    raise ConnectionError("Gemini request failed") from None
                _raise_for_status(response, response.content)
        return response


# --- one instance -------------------------------------------------------------------------

def test_shared_guard_is_one_instance():
    assert shared_gemini_guard() is shared_gemini_guard()
    assert isinstance(shared_gemini_guard(), VisionRequestGuard)


def test_vision_dependency_returns_the_shared_guard():
    assert api.get_vision_guard() is shared_gemini_guard()


def test_a_new_guard_has_its_own_process_local_count():
    # What a restart means: a new process builds a new guard with a zero count and no
    # cooldown. Nothing is persisted; Google's own quota is the only daily limit then.
    first = VisionRequestGuard()
    call(provider(Recorder(), guard=first, cap=5))
    assert first.used_today() == 1
    assert VisionRequestGuard().used_today() == 0
    assert first is not shared_gemini_guard()


# --- one total quota ----------------------------------------------------------------------

def test_vision_and_text_share_one_total_quota():
    guard = VisionRequestGuard()
    vision_http, text_http = Recorder(), Recorder()
    vision = provider(vision_http, guard=guard, cap=3)
    text = TextClient(text_http, guard, cap=3)

    call(vision)
    text.complete()
    call(vision)
    assert guard.used_today() == 3

    with pytest.raises(VisionRequestLimitError) as from_text:
        text.complete()
    with pytest.raises(VisionRequestLimitError) as from_vision:
        call(vision)
    assert from_text.value.code == from_vision.value.code == "vision_request_limit_reached"
    assert len(vision_http.requests) == 2 and len(text_http.requests) == 1  # nothing sent
    assert guard.used_today() == 3


@pytest.mark.parametrize("failure, raised", [
    (Recorder(status=400, body={}), GeminiError),          # 4xx: counted, no cooldown
    (Recorder(raises=httpx.ConnectError("c")), ConnectionError),
])
def test_a_failed_call_still_consumes_one_unit(failure, raised):
    guard = VisionRequestGuard()
    with pytest.raises(raised):
        TextClient(failure, guard, cap=2).complete()
    assert guard.used_today() == 1
    assert len(failure.requests) == 1


def test_a_failed_text_call_leaves_one_unit_for_vision():
    guard = VisionRequestGuard()
    with pytest.raises(GeminiError):
        TextClient(Recorder(status=400, body={}), guard, cap=2).complete()
    call(provider(Recorder(), guard=guard, cap=2))
    with pytest.raises(VisionRequestLimitError):
        call(provider(Recorder(), guard=guard, cap=2))
    assert guard.used_today() == 2


# --- one cooldown -------------------------------------------------------------------------

def test_text_rate_limit_pauses_vision():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    with pytest.raises(RateLimitedError):
        TextClient(Recorder(status=429, headers={"Retry-After": "20"}, body={}), guard,
                   cap=10).complete()
    vision_http = Recorder()
    with pytest.raises(VisionCooldownError) as error:
        call(provider(vision_http, guard=guard, cap=10))
    assert error.value.code == "vision_rate_limited" and error.value.retry_after == 20
    assert vision_http.requests == []
    mono.now += 21
    call(provider(vision_http, guard=guard, cap=10))
    assert len(vision_http.requests) == 1


def test_vision_outage_pauses_text():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    with pytest.raises(ExternalServiceError):
        call(provider(Recorder(status=502), guard=guard, cap=10))
    text_http = Recorder()
    with pytest.raises(VisionCooldownError) as error:
        TextClient(text_http, guard, cap=10).complete()
    assert error.value.code == "vision_upstream_unavailable"
    assert error.value.retry_after == TRANSIENT_COOLDOWN.total_seconds()
    assert text_http.requests == []


def test_a_client_error_on_one_side_does_not_pause_the_other():
    guard = VisionRequestGuard()
    with pytest.raises(GeminiError):
        TextClient(Recorder(status=403, body={}), guard, cap=10).complete()
    call(provider(Recorder(), guard=guard, cap=10))
    with pytest.raises(GeminiError):
        call(provider(Recorder(status=404, body={}), guard=guard, cap=10))
    TextClient(Recorder(), guard, cap=10).complete()
    assert guard.used_today() == 4


# --- the lock spans the HTTP exchange -------------------------------------------------------

class Gate:
    """A handler that holds the first request open until released, and records overlap."""

    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()
        self._lock = threading.Lock()
        self.active = self.max_active = self.requests = 0

    def __call__(self, request):
        with self._lock:
            self.active += 1
            self.requests += 1
            self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            assert self.release.wait(JOIN_TIMEOUT), "never released"
            return Recorder()(request)
        finally:
            with self._lock:
                self.active -= 1


def run(target):
    outcome = {}

    def body():
        try:
            outcome["value"] = target()
        except Exception as exc:  # noqa: BLE001 - recorded for the assertions
            outcome["error"] = exc

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread, outcome


@pytest.mark.parametrize("cap, second_admitted", [(1, False), (2, True)])
def test_concurrent_vision_and_text_are_serialised(cap, second_admitted):
    guard = VisionRequestGuard()
    gate = Gate()
    vision = provider(gate, guard=guard, cap=cap)
    text = TextClient(gate, guard, cap=cap)

    first, first_outcome = run(lambda: call(vision))
    assert gate.entered.wait(JOIN_TIMEOUT)           # vision is inside its HTTP exchange
    second, second_outcome = run(text.complete)
    second.join(0.2)
    assert second.is_alive() and gate.requests == 1  # text waits on the guard: no request yet
    gate.release.set()
    first.join(JOIN_TIMEOUT)
    second.join(JOIN_TIMEOUT)
    assert not first.is_alive() and not second.is_alive()  # no deadlock

    assert "error" not in first_outcome
    if second_admitted:
        assert "error" not in second_outcome and gate.requests == 2
    else:
        assert isinstance(second_outcome.get("error"), VisionRequestLimitError)
        assert gate.requests == 1
    assert gate.max_active == 1                      # HTTP exchanges never overlap
    assert guard.used_today() == gate.requests
