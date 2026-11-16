"""T6.5 steps 4-5: lease recovery scheduling and the heartbeat thread (no database).

Fakes stand in for sessions and repository functions; the heartbeat runs on a
real thread with a millisecond interval, synchronised on events (never on
sleeps). PostgreSQL behaviour (row locks, the database clock, real races) is
in tests/integration/test_job_lease_worker.py.
"""

import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

from backend.jobs import worker
from backend.jobs.policy import (
    HEARTBEAT_INTERVAL,
    LEASE_DURATION,
    RECOVERY_BATCH_MAX,
    RECOVERY_INTERVAL,
    RetryPolicy,
)
from backend.jobs.worker import Heartbeat, Outcome, RunResult

from test_job_worker_unit import DONE, IDLE, Analyzer, Harness, Stop, db_down, scripted

FAST = timedelta(milliseconds=5)
WAIT = 10.0  # upper bound for any event wait; never reached when the code is right


def heartbeat_threads():
    return [t for t in threading.enumerate() if t.name.startswith("heartbeat-") and t.is_alive()]


@pytest.fixture(autouse=True)
def no_leaked_heartbeats():
    yield
    assert heartbeat_threads() == []


class Session:
    def __init__(self, log, fail_commit=False):
        self.log, self.fail_commit = log, fail_commit

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("close")

    def execute(self, statement):
        compiled = statement.compile()
        self.log.append(("execute", str(compiled), dict(compiled.params)))

    def commit(self):
        if self.fail_commit:
            raise db_down()
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")


# --- recover(): batches -----------------------------------------------------------------

class Batches:
    """Fake recover_expired_jobs returning scripted batch sizes (or raising)."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, session, **kw):
        self.calls.append(kw)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return [type("R", (), dict(public_id=uuid.uuid4(), previous_holder="h", status="QUEUED",
                                   retry_count=1))() for _ in range(step)]


def test_recovery_drains_in_committed_batches_of_at_most_100(monkeypatch):
    log = []
    batches = Batches(100, 100, 3)
    monkeypatch.setattr(worker, "recover_expired_jobs", batches)
    recovered = worker.recover(lambda: Session(log))
    assert len(recovered) == 203 and len(batches.calls) == 3
    assert all(c["limit"] == RECOVERY_BATCH_MAX == 100 for c in batches.calls)
    assert all(c["lease"] == LEASE_DURATION for c in batches.calls)
    assert [e for e in log if isinstance(e, str)] == ["commit", "close"] * 3  # 1 tx per batch
    statements = [e for e in log if isinstance(e, tuple)]
    assert len(statements) == 3
    for _, sql, params in statements:  # bounded lock waits, transaction-local
        assert "set_config" in sql and list(params.values()) == ["lock_timeout", "5000ms", True]


def test_recovery_stops_after_a_short_batch(monkeypatch):
    batches = Batches(0)
    monkeypatch.setattr(worker, "recover_expired_jobs", batches)
    assert worker.recover(lambda: Session([])) == [] and len(batches.calls) == 1


def test_recovery_stops_between_batches_when_asked(monkeypatch):
    batches = Batches(100, 100)
    monkeypatch.setattr(worker, "recover_expired_jobs", batches)
    stop = threading.Event()
    stop.set()
    assert len(worker.recover(lambda: Session([]), stop=stop)) == 100
    assert len(batches.calls) == 1  # the committed batch is finished, no new one starts


def test_failed_recovery_batch_is_rolled_back_and_raised(monkeypatch):
    log = []
    monkeypatch.setattr(worker, "recover_expired_jobs", Batches(100, db_down()))
    with pytest.raises(OperationalError):
        worker.recover(lambda: Session(log))
    assert [e for e in log if isinstance(e, str)] == ["commit", "close", "rollback", "close"]


def test_recovery_passes_lease_limit_and_policy(monkeypatch):
    batches = Batches(1)
    monkeypatch.setattr(worker, "recover_expired_jobs", batches)
    policy, rng = RetryPolicy(jitter_ratio=0), lambda: 0.5
    worker.recover(lambda: Session([]), lease=timedelta(seconds=7), limit=5, policy=policy,
                   rng=rng)
    assert batches.calls == [dict(lease=timedelta(seconds=7), limit=5, policy=policy, rng=rng)]


# --- run_worker: recovery schedule ------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Recoveries:
    def __init__(self, events, *steps):
        self.events, self.steps, self.calls = events, list(steps), 0

    def __call__(self, session_factory, *, stop):
        self.calls += 1
        self.events.append("recover")
        step = self.steps.pop(0) if self.steps else []
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step()
        return []


def tracking_run(events, clock=None, advance=0.0, results=(DONE,), stop=None, stop_after=None):
    calls = []

    def run(session_factory, worker_id):
        calls.append(worker_id)
        events.append("claim")
        if clock is not None:
            clock.now += advance
        if stop is not None and len(calls) == stop_after:
            stop.set()
        return results[min(len(calls), len(results)) - 1]
    run.calls = calls
    return run


def test_startup_recovery_runs_before_the_first_claim():
    events = []
    stop = Stop()
    run = tracking_run(events, stop=stop, stop_after=2)
    worker.run_worker(object(), "w", stop=stop, run=run, recover=Recoveries(events),
                      clock=Clock())
    assert events == ["recover", "claim", "claim"]  # not again before 60 s


def test_recovery_repeats_every_recovery_interval():
    events, clock = [], Clock()
    stop = Stop()
    run = tracking_run(events, clock=clock, advance=25.0, stop=stop, stop_after=6)
    worker.run_worker(object(), "w", stop=stop, run=run, recover=Recoveries(events),
                      clock=clock)
    # each job takes 25 s: recovery at t=0, then before the claim at t=75 (>= 60 s)
    assert events == ["recover", "claim", "claim", "claim", "recover", "claim", "claim",
                      "claim"]
    assert RECOVERY_INTERVAL == timedelta(seconds=60)


def test_idle_worker_recovers_once_per_interval():
    events, clock = [], Clock()
    stop = Stop()

    def wait(timeout):  # idle poll advances the clock by the poll interval
        stop.waits.append(timeout)
        clock.now += timeout
        if len(stop.waits) >= 130:
            stop.set()
        return stop.is_set()
    stop.wait = wait
    run = tracking_run(events, results=(IDLE,))
    worker.run_worker(object(), "w", stop=stop, run=run, recover=Recoveries(events),
                      clock=clock, poll_interval=1.0)
    assert events.count("claim") == 130
    assert events.count("recover") == 3  # t = 0, 60, 120


def test_failed_recovery_is_logged_retried_after_backoff_and_never_stops_the_worker(caplog):
    events, clock = [], Clock()
    stop = Stop()
    run = tracking_run(events, clock=clock, advance=5.0, stop=stop, stop_after=3)
    recoveries = Recoveries(events, db_down(), [])
    worker.run_worker(object(), "w", stop=stop, run=run, recover=recoveries, clock=clock,
                      error_backoff=7.0)
    # t=0 recovery fails -> retried at t>=7: before the claim at t=10
    assert events == ["recover", "claim", "claim", "recover", "claim"]
    assert "lease recovery failed" in caplog.text


def test_once_runs_startup_recovery_then_one_job():
    events = []
    stop = Stop()
    run = tracking_run(events)
    assert worker.run_worker(object(), "w", stop=stop, once=True, run=run,
                             recover=Recoveries(events)) == DONE
    assert events == ["recover", "claim"]


def test_once_with_a_failed_recovery_still_processes_one_job():
    events = []
    run = tracking_run(events)
    assert worker.run_worker(object(), "w", stop=Stop(), once=True, run=run,
                             recover=Recoveries(events, db_down())) == DONE
    assert events == ["recover", "claim"]


def test_stop_during_recovery_claims_nothing():
    events = []
    stop = Stop()
    run = tracking_run(events)
    assert worker.run_worker(object(), "w", stop=stop, run=run,
                             recover=Recoveries(events, stop.set)) is None
    assert events == ["recover"]


def test_forced_stop_during_recovery_propagates():
    events = []
    with pytest.raises(KeyboardInterrupt):
        worker.run_worker(object(), "w", stop=Stop(), run=tracking_run(events),
                          recover=Recoveries(events, KeyboardInterrupt()))
    assert events == ["recover"]


def test_non_positive_recovery_interval_is_rejected():
    with pytest.raises(ValueError):
        worker.run_worker(object(), "w", stop=Stop(), recovery_interval=0,
                          run=scripted(IDLE), recover=Recoveries([]))


# --- Heartbeat --------------------------------------------------------------------------

class Beats:
    """Fake heartbeat_job: scripted results; `seen` fires after `after` calls."""

    def __init__(self, *steps, after=1, default=True):
        self.steps, self.default, self.calls = list(steps), default, []
        self.after, self.seen = after, threading.Event()

    def __call__(self, session, *, job_id, locked_by):
        self.calls.append((job_id, locked_by))
        step = self.steps.pop(0) if self.steps else self.default
        if len(self.calls) >= self.after:
            self.seen.set()
        if isinstance(step, BaseException):
            raise step
        return step


def test_approved_heartbeat_timing():
    assert (LEASE_DURATION, HEARTBEAT_INTERVAL) == (timedelta(seconds=120),
                                                    timedelta(seconds=30))
    assert worker.HEARTBEAT_LOCK_TIMEOUT < HEARTBEAT_INTERVAL


def test_heartbeat_renews_in_a_new_session_per_beat_with_a_lock_timeout(monkeypatch):
    log, sessions = [], []
    beats = Beats(after=3)
    monkeypatch.setattr(worker, "heartbeat_job", beats)

    def factory():
        session = Session(log)
        sessions.append(session)
        return session

    heartbeat = Heartbeat(factory, 11, "w:tok", interval=FAST).start()
    assert beats.seen.wait(WAIT)
    assert heartbeat.stop()
    assert len(sessions) >= 3 and len(set(map(id, sessions))) == len(sessions)
    assert all(call == (11, "w:tok") for call in beats.calls)  # the claim's fencing token
    assert heartbeat.beats >= 3 and not heartbeat.lost.is_set()
    executed = [e for e in log if isinstance(e, tuple)]
    assert len(executed) == len(sessions)  # 5 ms interval -> 2 ms lock_timeout, local
    assert all(list(e[2].values()) == ["lock_timeout", "2ms", True] for e in executed)
    assert log.count("commit") == len(sessions)  # each beat committed on its own


def test_lock_timeout_never_exceeds_half_the_interval(monkeypatch):
    log = []
    beats = Beats()
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    heartbeat = Heartbeat(lambda: Session(log), 1, "t", interval=timedelta(milliseconds=10))
    heartbeat.start()
    assert beats.seen.wait(WAIT)
    heartbeat.stop()
    params = next(e[2] for e in log if isinstance(e, tuple))
    assert list(params.values()) == ["lock_timeout", "5ms", True]
    log.clear()
    default = Heartbeat(lambda: Session(log), 1, "t")
    assert default._lock_timeout == timedelta(seconds=5)


def test_heartbeat_that_matches_nothing_signals_lease_lost_and_ends(monkeypatch):
    beats = Beats(True, False, True)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    heartbeat = Heartbeat(lambda: Session([]), 1, "t", interval=FAST).start()
    assert heartbeat.lost.wait(WAIT)
    heartbeat._thread.join(WAIT)
    assert not heartbeat._thread.is_alive()  # ended by itself: no more beats
    assert len(beats.calls) == 2 and heartbeat.beats == 1
    assert heartbeat.stop()


def test_heartbeat_database_errors_are_retried_not_fatal(monkeypatch, caplog):
    beats = Beats(db_down(), db_down(), True, after=3)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    heartbeat = Heartbeat(lambda: Session([]), 1, "t", interval=FAST).start()
    assert beats.seen.wait(WAIT)
    heartbeat.stop()
    assert heartbeat.errors == 2 and heartbeat.beats >= 1 and not heartbeat.lost.is_set()
    assert "heartbeat failed" in caplog.text


def test_failed_heartbeat_commit_is_an_error_not_a_lost_lease(monkeypatch):
    beats = Beats(after=2)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    heartbeat = Heartbeat(lambda: Session([], fail_commit=True), 1, "t", interval=FAST).start()
    assert beats.seen.wait(WAIT)
    heartbeat.stop()
    assert heartbeat.errors >= 1 and heartbeat.beats == 0 and not heartbeat.lost.is_set()


@pytest.mark.parametrize("interval", [timedelta(0), timedelta(seconds=-1), LEASE_DURATION,
                                      LEASE_DURATION + timedelta(seconds=1)])
def test_heartbeat_interval_must_be_below_the_lease(interval):
    with pytest.raises(ValueError):
        Heartbeat(lambda: Session([]), 1, "t", interval=interval)


def test_heartbeat_can_be_stopped_before_it_started():
    assert Heartbeat(lambda: Session([]), 1, "t").stop()


def test_stop_waits_for_an_in_flight_beat(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    done = []

    def slow(session, **kw):
        entered.set()
        release.wait(WAIT)
        done.append(True)
        return True
    monkeypatch.setattr(worker, "heartbeat_job", slow)
    heartbeat = Heartbeat(lambda: Session([]), 1, "t", interval=FAST).start()
    assert entered.wait(WAIT)
    assert heartbeat.stop(timeout=0.01) is False  # still inside the beat
    release.set()
    assert heartbeat.stop() is True and done


# --- run_once with the heartbeat --------------------------------------------------------

class WaitForBeats(Analyzer):
    """Analysis that returns only after the heartbeat has beaten `n` times."""

    def __init__(self, beats, **kw):
        super().__init__(**kw)
        self.beats = beats

    def __call__(self, *args, **kw):
        assert self.beats.seen.wait(WAIT), "heartbeat never ran during the analysis"
        return super().__call__(*args, **kw)


def test_heartbeat_renews_during_the_analysis_and_stops_before_the_outcome(monkeypatch):
    h = Harness(monkeypatch)
    order = []
    beats = Beats(after=2)
    real_complete = h.complete

    def heartbeat(session, **kw):
        order.append("beat")
        return beats(session, **kw)

    def complete(session, **kw):
        order.append("complete")
        assert heartbeat_threads() == []  # stopped and joined before the write
        return real_complete(session, **kw)
    monkeypatch.setattr(worker, "heartbeat_job", heartbeat)
    monkeypatch.setattr(worker, "complete_job", complete)
    outcome = worker.run_once(h.factory, "w", analyze=WaitForBeats(beats), heartbeat_interval=FAST)
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert order.count("beat") >= 2 and order[-1] == "complete"
    assert all(call == (11, h.calls[0][1]) for call in beats.calls)  # the claim's token


@pytest.mark.parametrize("raises", [None, db_down(), ValueError("x")])
def test_lease_lost_during_the_attempt_writes_nothing(monkeypatch, raises):
    """Success, retry or failure: once the heartbeat saw the lease lost, no write."""
    h = Harness(monkeypatch)
    beats = Beats(False)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    outcome = worker.run_once(h.factory, "w", analyze=WaitForBeats(beats, raises=raises),
                              heartbeat_interval=FAST)
    assert outcome.outcome is Outcome.LEASE_LOST
    assert h.names() == ["claim"]  # no complete, requeue or fail


def test_heartbeat_errors_do_not_change_the_outcome(monkeypatch):
    h = Harness(monkeypatch)
    beats = Beats(db_down(), db_down(), after=2)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    outcome = worker.run_once(h.factory, "w", analyze=WaitForBeats(beats),
                              heartbeat_interval=FAST)
    assert outcome.outcome is Outcome.SUCCEEDED and h.names() == ["claim", "complete"]


def test_forced_stop_during_the_analysis_stops_the_heartbeat_and_writes_nothing(monkeypatch):
    """J-10: the job is left RUNNING; with renewals stopped its lease expires."""
    h = Harness(monkeypatch)
    beats = Beats()
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    with pytest.raises(KeyboardInterrupt):
        worker.run_once(h.factory, "w", analyze=WaitForBeats(beats, raises=KeyboardInterrupt()),
                        heartbeat_interval=FAST)
    assert heartbeat_threads() == []  # thread ended: no further renewals
    assert h.names() == ["claim"]


def test_no_heartbeat_without_a_claimed_job(monkeypatch):
    h = Harness(monkeypatch, claimed=False)
    monkeypatch.setattr(worker, "heartbeat_job", pytest.fail)
    assert worker.run_once(h.factory, "w", heartbeat_interval=FAST).outcome is Outcome.IDLE


# --- CLI --------------------------------------------------------------------------------

def test_main_forced_stop_exits_130(monkeypatch):
    def forced(*args, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(worker, "run_worker", forced)
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    assert worker.main([], session_factory=object()) == worker.EXIT_FORCED == 130


def test_graceful_signal_then_forced_signal_during_a_job(monkeypatch):
    """First signal: the running job finishes, nothing new is claimed. A second
    signal during the next job raises KeyboardInterrupt in the main thread."""
    handlers = {}
    monkeypatch.setattr(worker.signal, "signal",
                        lambda sig, handler: handlers.update({sig: handler}))
    stop = threading.Event()
    worker.install_signal_handlers(stop)
    h = Harness(monkeypatch)

    def analysis(*args, **kw):
        handlers[worker.signal.SIGTERM](worker.signal.SIGTERM, None)  # graceful
        return Analyzer()(*args, **kw)

    last = worker.run_worker(h.factory, "w", stop=stop, recover=lambda f, stop: [],
                             run=lambda f, w: worker.run_once(f, w, analyze=analysis))
    assert last.outcome is Outcome.SUCCEEDED and h.names() == ["claim", "complete"]
    with pytest.raises(KeyboardInterrupt):  # the second signal
        handlers[worker.signal.SIGINT](worker.signal.SIGINT, None)
