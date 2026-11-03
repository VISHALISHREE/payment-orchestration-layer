"""Tests for app/worker.py's run_forever() poll loop -- the shutdown-signal
handling and poll/sleep behavior specifically (process_one_queued_webhook
itself, and the transient-failure path it wraps, are covered in
tests/test_webhook_queue.py).

These tests capture the signal handler run_forever() registers and
invoke it directly as a plain function call, rather than sending a real
OS signal (`os.kill(..., SIGTERM)`): Windows' signal delivery to a
Python-registered handler is not reliably synchronous the way POSIX's
is, which made an earlier, real-signal version of these tests hang on
this development machine. The REAL target environment (the Linux
container `docker-compose.yml` actually runs) already has this verified
directly against a real SIGTERM, not simulated -- see
`docs/webhook-queue.md` Section 5's captured log:
    `docker compose stop worker` -> "received signal 15, finishing
    current item then stopping" -> "shut down gracefully"
These tests instead verify run_forever()'s own LOOP CONTROL FLOW (does
it stop checking for new work once shutdown is requested? does it skip
the inter-poll sleep once shutdown is already requested?) in a way that
is deterministic on any platform.
"""

from __future__ import annotations

import signal

import app.worker as worker_module


def _capture_signal_handlers(monkeypatch) -> dict[int, object]:
    """Monkeypatches signal.signal to record handlers without actually
    registering them with the OS, and returns the dict they land in.
    """
    captured: dict[int, object] = {}

    def fake_signal(signum, handler):
        captured[signum] = handler

    monkeypatch.setattr(signal, "signal", fake_signal)
    return captured


def test_run_forever_polls_until_items_exhausted_then_sleeps(monkeypatch):
    handlers = _capture_signal_handlers(monkeypatch)
    call_log: list[str] = []
    results = iter([True, True, False])

    def fake_process_one():
        call_log.append("process")
        return next(results)

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        # Simulate "a shutdown signal arrived while sleeping" by invoking
        # the captured handler directly -- no real OS signal involved.
        handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(worker_module, "process_one_queued_webhook", fake_process_one)
    monkeypatch.setattr(worker_module.time, "sleep", fake_sleep)

    worker_module.run_forever(poll_interval=0.01)

    assert call_log == ["process", "process", "process"]
    assert sleeps == [0.01]


def test_shutdown_requested_mid_loop_stops_further_processing(monkeypatch):
    """A signal arriving while items are still available must still let
    the CURRENT item finish (process_one_queued_webhook is never
    interrupted mid-call -- the handler just sets a flag, it doesn't
    raise) before the loop exits on its NEXT top-of-loop check, never
    calling process_one_queued_webhook again.
    """
    handlers = _capture_signal_handlers(monkeypatch)
    call_count = 0

    def fake_process_one():
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        return True  # always "found an item" -- would loop forever without the signal

    monkeypatch.setattr(worker_module, "process_one_queued_webhook", fake_process_one)

    worker_module.run_forever(poll_interval=0.01)

    # Call #2 (where the signal handler ran) completes normally; the
    # loop's next top-of-loop `while not shutdown_requested` check then
    # sees the flag set and exits WITHOUT a 3rd call.
    assert call_count == 2


def test_sigint_also_triggers_graceful_shutdown(monkeypatch):
    handlers = _capture_signal_handlers(monkeypatch)
    call_count = 0

    def fake_process_one():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            handlers[signal.SIGINT](signal.SIGINT, None)
        return False

    sleeps = []
    monkeypatch.setattr(worker_module, "process_one_queued_webhook", fake_process_one)
    monkeypatch.setattr(worker_module.time, "sleep", sleeps.append)

    worker_module.run_forever(poll_interval=0.01)

    assert call_count == 1
    # Shutdown was already requested by the time the (empty-queue) sleep
    # would have run -- run_forever's loop condition is checked before
    # sleeping too, so no sleep call should have happened.
    assert sleeps == []


def test_run_forever_invokes_reap_on_its_own_slower_cadence_not_every_poll_tick(monkeypatch):
    """Crash recovery (reap_one_abandoned_webhook) must run on its own,
    much slower cadence (reap_interval) -- NOT on every poll_interval
    tick. Uses a fully deterministic fake clock (time.monotonic) rather
    than real elapsed wall-clock time, so this test is fast and never
    flaky regardless of machine speed.
    """
    handlers = _capture_signal_handlers(monkeypatch)

    clock = {"t": 0.0}
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(worker_module.time, "sleep", lambda seconds: clock.__setitem__("t", clock["t"] + seconds))

    process_calls: list[float] = []

    def fake_process_one():
        process_calls.append(clock["t"])
        if len(process_calls) == 7:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        return False  # queue always empty -> always sleeps poll_interval

    reap_calls: list[float] = []

    def fake_reap_one():
        reap_calls.append(clock["t"])
        return False  # nothing abandoned -> the inner drain loop stops after one call

    monkeypatch.setattr(worker_module, "process_one_queued_webhook", fake_process_one)
    monkeypatch.setattr(worker_module, "reap_one_abandoned_webhook", fake_reap_one)

    worker_module.run_forever(poll_interval=1.0, reap_interval=3.0)

    # Clock advances by 1.0 (poll_interval) per empty-queue sleep. The
    # reap check fires once the clock has advanced >= 3.0 (reap_interval)
    # since the last reap -- at simulated t=3.0 and t=6.0, i.e. once per
    # three process_one_queued_webhook calls, not once per call.
    assert process_calls == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert reap_calls == [3.0, 6.0]


def test_exception_during_process_one_does_not_crash_the_loop(monkeypatch):
    """A failure in the claim/session-management layer itself (not a
    per-item processing failure, which process_one_queued_webhook already
    handles internally -- see tests/test_webhook_queue.py) must be caught
    by run_forever's own outer try/except, logged, and treated as "no
    item processed" (so the loop backs off and retries) rather than
    propagating and killing the worker process.
    """
    handlers = _capture_signal_handlers(monkeypatch)
    call_count = 0

    def fake_process_one():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("database briefly unreachable")
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        return False

    sleeps = []
    monkeypatch.setattr(worker_module, "process_one_queued_webhook", fake_process_one)
    monkeypatch.setattr(worker_module.time, "sleep", sleeps.append)

    # Must not raise -- the exception from call #1 is caught internally.
    worker_module.run_forever(poll_interval=0.01)

    assert call_count == 2
    assert sleeps == [0.01]  # backed off after the exception, same as an empty queue
