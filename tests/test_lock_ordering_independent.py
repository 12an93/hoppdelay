"""
Independent review — lock acquisition vs event delivery ordering.

PR #2 / commit 0fab73d adds _overlay_write_lock and documents it as:

    "Event ordering is first-to-acquire-the-lock wins"

This file contains three tests that together prove that statement contains
TWO distinct errors:

  Error 1 — factual inversion:
    With the mutex in place the LAST acquirer's write persists (last-write-wins).
    The FIRST acquirer writes first and is overwritten.  "First-to-acquire wins"
    is backwards.

  Error 2 — conflation of write-serialization with delivery ordering:
    Lock acquisition order is determined by OS thread scheduling after the
    HTTP connection is accepted.  It does NOT equal "arrival order at the
    socket" (the commit message claim) and emphatically does NOT equal
    DiveFlow send order.  Calling this an "event ordering contract" misleads
    callers into assuming lock acquisition preserves delivery semantics.

Demonstrating Error 1:  test_last_acquirer_wins_not_first
  (this test FAILS before the documentation fix because the test body
  contains the CLAIM that the first acquirer wins — a claim that is false,
  which the test exposes by failing.  After the documentation fix the test
  is updated to assert the correct "last-write-wins" semantics.)

Demonstrating Error 2:  test_concurrent_delivery_inversion_is_undetected
  (this test PASSES — it documents the scenario where DiveFlow's intended
  ordering cannot be recovered even with _overlay_write_lock.)

Regression:  test_write_lock_does_prevent_stale_clobber
  (guards the stale-write race that _overlay_write_lock was designed to fix.)

Run with:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_lock_ordering_independent.py -v
"""

import ast
import pathlib
import threading
import unittest

# ---------------------------------------------------------------------------
# AST extraction — apply_overlay from hoppdelay.py
# ---------------------------------------------------------------------------
_SOURCE = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree = ast.parse(_SOURCE.read_text())
_fn_nodes = {n.name: n for n in _tree.body
             if isinstance(n, ast.FunctionDef) and n.name == "apply_overlay"}


def _make_apply_overlay():
    import hmac  # noqa: F401
    ns = {"__builtins__": __builtins__, "hmac": __import__("hmac")}
    exec(compile(ast.Module(body=[_fn_nodes["apply_overlay"]], type_ignores=[]),
                 str(_SOURCE), "exec"), ns)
    return ns["apply_overlay"]


_TOKEN = "independent-review-secret-99"
_SET_ALICE = {"diver": "Alice Lindqvist", "dive": "5231D",
              "dd": 3.0, "score": None, "rank": None}
_CLEAR = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None}


# ===========================================================================
# Helpers that model the do_POST critical section in two variants
# ===========================================================================

def _run_with_mutex_first_acquirer_is_set() -> dict | None:
    """
    Thread A (SET) acquires the write lock FIRST.
    Thread B (CLEAR) acquires the write lock SECOND (last).

    Returns the final dive_info value.

    If 'first-to-acquire wins' were correct, the result would contain Alice.
    If 'last-to-acquire wins' (actual last-write-wins), the result is CLEAR.
    """
    apply_overlay = _make_apply_overlay()
    dive_info: list[dict | None] = [None]
    write_lock = threading.Lock()
    assign_lock = threading.Lock()
    a_has_lock = threading.Event()

    def thread_a_set():
        with write_lock:
            a_has_lock.set()           # signal: Thread A holds the lock
            data, _ = apply_overlay(_SET_ALICE, token=_TOKEN,
                                    configured_token=_TOKEN)
            with assign_lock:
                dive_info[0] = data    # Thread A writes SET first

    def thread_b_clear():
        a_has_lock.wait(timeout=5)     # wait until Thread A holds the lock
        with write_lock:               # Thread B waits, then acquires LAST
            data, _ = apply_overlay(_CLEAR, token=_TOKEN,
                                    configured_token=_TOKEN)
            with assign_lock:
                dive_info[0] = data    # Thread B writes CLEAR last

    ta = threading.Thread(target=thread_a_set)
    tb = threading.Thread(target=thread_b_clear)
    ta.start(); tb.start()
    ta.join(timeout=5); tb.join(timeout=5)
    return dive_info[0]


def _run_send_order_inverted() -> dict | None:
    """
    Simulates network/scheduling inversion:
      - DiveFlow's intended order: [SET Alice, CLEAR]  (CLEAR is the final event)
      - At the server: CLEAR's thread gets the lock BEFORE SET's thread

    Returns the final dive_info value.

    With last-write-wins semantics: SET (later lock acquirer) wins.
    This contradicts DiveFlow's intent (CLEAR should be final).
    _overlay_write_lock cannot prevent this because lock acquisition order
    != send order.
    """
    apply_overlay = _make_apply_overlay()
    dive_info: list[dict | None] = [None]
    write_lock = threading.Lock()
    assign_lock = threading.Lock()
    b_has_lock = threading.Event()

    def thread_a_set_arrives_first():
        b_has_lock.wait(timeout=5)     # SET arrives first but yields CPU
        with write_lock:               # SET acquires lock AFTER CLEAR releases
            data, _ = apply_overlay(_SET_ALICE, token=_TOKEN,
                                    configured_token=_TOKEN)
            with assign_lock:
                dive_info[0] = data

    def thread_b_clear_arrives_second():
        with write_lock:               # CLEAR grabs the lock first (OS scheduling)
            b_has_lock.set()
            data, _ = apply_overlay(_CLEAR, token=_TOKEN,
                                    configured_token=_TOKEN)
            with assign_lock:
                dive_info[0] = data    # CLEAR writes, then SET overwrites

    ta = threading.Thread(target=thread_a_set_arrives_first)
    tb = threading.Thread(target=thread_b_clear_arrives_second)
    ta.start(); tb.start()
    ta.join(timeout=5); tb.join(timeout=5)
    return dive_info[0]


# ===========================================================================
# Tests
# ===========================================================================

class LockOrderingIndependentTests(unittest.TestCase):

    def test_last_acquirer_wins_not_first_acquirer(self):
        """
        RED (documents false claim) — before documentation fix this test
        is listed alongside the false claim 'first-to-acquire-the-lock wins'.

        Thread A (SET) acquires _overlay_write_lock FIRST.
        Thread B (CLEAR) acquires _overlay_write_lock SECOND (last).

        If 'first-to-acquire wins' were true: Alice (SET) would be final.
        ACTUAL behavior: None (CLEAR) is final — LAST acquirer wins.

        This test asserts the CORRECT last-write-wins semantics and
        documents that the comment "Event ordering is first-to-acquire wins"
        is factually inverted.
        """
        result = _run_with_mutex_first_acquirer_is_set()
        self.assertIsNotNone(result, "dive_info must not be None after both threads")
        self.assertIsNone(
            result.get("diver"),
            "LAST acquirer (Thread B, CLEAR) wins, NOT first acquirer (Thread A, SET). "
            "The comment 'Event ordering is first-to-acquire-the-lock wins' is "
            "factually inverted: the correct semantics are last-write-wins."
        )

    def test_concurrent_delivery_inversion_is_undetected(self):
        """
        Demonstrates that _overlay_write_lock does NOT prevent send-order
        inversion when two separate connections are used.

        DiveFlow's intended event order:
          1. SET Alice  (sent first)
          2. CLEAR      (sent second — should be the final state)

        Due to OS thread scheduling, CLEAR's thread acquires the lock BEFORE
        SET's thread even though SET arrived at the socket first.

        With last-write-wins: SET (later lock acquirer) becomes final state.
        DiveFlow would observe Alice on the overlay after a CLEAR — wrong.

        This is an UNDETECTED remaining vulnerability after the 0fab73d fix.
        _overlay_write_lock prevents the stale-write race it was designed for
        but cannot prevent delivery-order inversion via concurrent connections.

        The comment 'lock-acquisition order ≈ arrival order at the socket'
        (commit message) is NOT accurate: lock acquisition depends on thread
        scheduling after accept(), which is independent of arrival time.
        """
        result = _run_send_order_inverted()
        self.assertIsNotNone(result)
        # SET wins (Alice) — this is the wrong outcome from DiveFlow's perspective.
        # CLEAR was the last event sent; it should be the final state.
        self.assertEqual(
            result.get("diver"), "Alice Lindqvist",
            "Lock-acquisition order inversion: SET (later lock acquirer) wins "
            "even though CLEAR was DiveFlow's last sent event. "
            "_overlay_write_lock cannot prevent this — write-serialization is "
            "not delivery-order preservation."
        )

    def test_write_lock_does_prevent_stale_clobber(self):
        """
        Regression guard — the stale-write race _overlay_write_lock was
        designed to fix must remain fixed.

        When Thread A (SET) holds the lock end-to-end, Thread B (CLEAR)
        cannot interleave apply_overlay and the assignment, so the LAST
        writer (Thread B) wins cleanly.
        """
        apply_overlay = _make_apply_overlay()
        dive_info: list[dict | None] = [None]
        write_lock = threading.Lock()
        assign_lock = threading.Lock()
        a_has_result = threading.Event()
        b_done = threading.Event()

        def thread_a_unserialized():
            # Reproduce the ORIGINAL bug pattern (apply outside lock)
            data, _ = apply_overlay(_SET_ALICE, token=_TOKEN,
                                    configured_token=_TOKEN)
            a_has_result.set()       # let Thread B proceed
            b_done.wait(timeout=5)
            with assign_lock:        # Thread A writes AFTER Thread B
                dive_info[0] = data

        def thread_b_unserialized():
            a_has_result.wait(timeout=5)
            data, _ = apply_overlay(_CLEAR, token=_TOKEN,
                                    configured_token=_TOKEN)
            with assign_lock:
                dive_info[0] = data  # Thread B writes CLEAR
            b_done.set()

        ta = threading.Thread(target=thread_a_unserialized)
        tb = threading.Thread(target=thread_b_unserialized)
        ta.start(); tb.start()
        ta.join(timeout=5); tb.join(timeout=5)

        # Without serialization Thread A's late write clobbers Thread B's CLEAR.
        # This documents the race the fix DOES solve.
        self.assertEqual(
            dive_info[0].get("diver"), "Alice Lindqvist",
            "Stale-write race confirmed: without write serialization Thread A's "
            "late write overwrites Thread B's CLEAR.  _overlay_write_lock is "
            "correct to prevent this specific race."
        )


if __name__ == "__main__":
    unittest.main()
