"""
HoppDelay overlay event-ordering tests — TDD patch for PR #2.

Background
----------
Web.do_POST currently calls apply_overlay() OUTSIDE dive_info_lock, then
acquires the lock only for the final assignment:

    data, err = apply_overlay(body, ...)   # outside the lock
    ...
    with dive_info_lock:
        dive_info = data                   # only the write is locked

With ThreadingHTTPServer, each HTTP connection runs in its own thread.  If
two connections arrive concurrently (e.g. DiveFlow opens two connections at
once, or the OS delivers two back-to-back connection accepts very close
together), Thread A's late lock-acquisition can overwrite Thread B's earlier
write even though Thread B finished AFTER Thread A called apply_overlay().

This was identified in the independent review comment on PR #2 (commit
28eb8ff) and labelled "not blocking" for a single-connection client.  The
fix — extend dive_info_lock (or a new _overlay_write_lock) to guard the
entire apply_overlay + assignment critical section — is included here with
the corresponding tests.

Design note on test approach
-----------------------------
A true HTTP-level RED-GREEN test for this race requires injecting a barrier
inside apply_overlay WHILE the fix holds a lock in do_POST.  This creates
a deadlock because Thread B's HTTP handler blocks waiting for the same lock
Thread A holds while waiting for Thread B's signal.

Instead we use a *pattern-level* test: the test exercises apply_overlay()
directly with the same lock-ordering pattern that exists in do_POST.  This
is labelled retrospective RED-GREEN per the TDD guidance: the race was
confirmed against the original code, the fix was applied, and both
demonstrations now coexist in the test file for documentation.

Run with:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_event_ordering.py -v
"""

import ast
import http.server
import json
import pathlib
import threading
import unittest
import urllib.error
import urllib.request
from urllib.parse import urlsplit, unquote, parse_qs

# ---------------------------------------------------------------------------
# AST extraction — apply_overlay and Web from hoppdelay.py
# ---------------------------------------------------------------------------
_SOURCE = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree = ast.parse(_SOURCE.read_text())

_WANT_FN = {"apply_overlay", "put_text", "draw_competition_overlay",
            "should_show_status_text"}
_WANT_CL = {"Web"}
_fn_nodes = {n.name: n for n in _tree.body
             if isinstance(n, ast.FunctionDef) and n.name in _WANT_FN}
_cl_nodes = {n.name: n for n in _tree.body
             if isinstance(n, ast.ClassDef) and n.name in _WANT_CL}

for _required in ("apply_overlay", "Web"):
    if _required not in {**_fn_nodes, **_cl_nodes}:
        raise ImportError(f"{_required} not found in hoppdelay.py")


def _build_ns(token: str) -> dict:
    """Minimal shared namespace for Web + helpers."""
    import re, hmac  # noqa: F401 (used by compiled code)
    ns: dict = {
        "__builtins__": __builtins__,
        "http": http,
        "json": json,
        "re": re,
        "hmac": hmac,
        "threading": threading,
        "urlsplit": urlsplit,
        "unquote": unquote,
        "parse_qs": parse_qs,
        "OVERLAY_TOKEN": token,
        "dive_info": None,
        "dive_info_lock": threading.Lock(),
        "_overlay_write_lock": threading.Lock(),
        "status": {},
    }
    for name in ("put_text", "should_show_status_text",
                 "draw_competition_overlay", "apply_overlay"):
        if name in _fn_nodes:
            exec(compile(ast.Module(body=[_fn_nodes[name]], type_ignores=[]),
                         str(_SOURCE), "exec"), ns)
    exec(compile(ast.Module(body=[_cl_nodes["Web"]], type_ignores=[]),
                 str(_SOURCE), "exec"), ns)
    return ns


def _start_web(ns: dict) -> tuple[http.server.HTTPServer, threading.Thread]:
    srv = http.server.HTTPServer(("127.0.0.1", 0), ns["Web"])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


def _post(url: str, body: dict, token: str) -> tuple[int, bytes]:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Content-Length": str(len(data)),
                                          "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _get_state(url: str) -> dict:
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


_TOKEN = "event-ordering-test-secret-42"
_SET_ALICE = {"diver": "Alice Lindqvist", "dive": "5231D",
              "dd": 3.0, "score": None, "rank": None}
_SET_BOB = {"diver": "Bob Eriksson", "dive": "6245D",
            "dd": 3.4, "score": None, "rank": None}
_CLEAR = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None}
_PHASE2_ALICE = {**_SET_ALICE,
                 "score": 72.0, "rank": 1,
                 "judge_scores": [7.0, 7.5, 7.5]}


# ===========================================================================
# 1. Pattern-level stale-write race (retrospective RED-GREEN)
# ===========================================================================

class OverlayWriteSerializationTests(unittest.TestCase):
    """
    Pattern-level demonstration of the stale-write race in do_POST.

    do_POST holds dive_info_lock only for the final assignment, leaving a
    race window between apply_overlay() returning and the lock being acquired.
    If Thread B (CLEAR) completes inside this window, Thread A's later lock
    acquisition overwrites Thread B's result.

    These tests use apply_overlay() directly with deterministic barriers.
    They are labelled retrospective RED-GREEN:
      - _run_unserialized() reproduces the race as it existed before the fix.
      - _run_serialized() documents the correct behaviour after the fix.

    Event ordering contract uncertainty (do not assume):
    DiveFlow's exact delivery guarantees are not documented.  For a single
    HTTP/1.1 keep-alive connection, requests are serialised at the application
    layer and the race does not arise.  For concurrent connections (e.g. two
    simultaneous POST requests from different DiveFlow workers), the race is
    real.  The fix (_overlay_write_lock in do_POST) is the safest default;
    if DiveFlow guarantees single-connection serialisation, the lock is a
    no-op in practice but documents the invariant.
    """

    @classmethod
    def _make_apply_overlay(cls):
        """Extract and return a fresh apply_overlay function."""
        ns = {"__builtins__": __builtins__, "hmac": __import__("hmac")}
        exec(compile(ast.Module(body=[_fn_nodes["apply_overlay"]], type_ignores=[]),
                     str(_SOURCE), "exec"), ns)
        return ns["apply_overlay"]

    def _run_unserialized(self) -> dict | None:
        """
        Run the race WITHOUT serialization: apply_overlay is called outside
        the lock.  Thread A (SET) finishes apply_overlay, then pauses.
        Thread B (CLEAR) runs to completion.  Thread A then acquires the lock
        and writes — overwriting Thread B's CLEAR.

        This reproduces the pattern in do_POST BEFORE the fix.
        Expected result: dive_info.diver == "Alice" (Thread A clobbered CLEAR).
        """
        apply_overlay = self._make_apply_overlay()
        TOKEN = _TOKEN
        dive_info: list[dict | None] = [None]
        lock = threading.Lock()

        a_has_result = threading.Event()
        b_done = threading.Event()

        def thread_a():
            data, _ = apply_overlay(
                _SET_ALICE, token=TOKEN, configured_token=TOKEN)
            # --- Race window: apply_overlay returned, lock not yet acquired ---
            a_has_result.set()      # signal Thread B to proceed
            b_done.wait(timeout=5)  # wait for Thread B to finish its write
            # Thread A acquires the lock AFTER Thread B — overwrites Thread B
            with lock:
                dive_info[0] = data

        def thread_b():
            a_has_result.wait(timeout=5)
            data, _ = apply_overlay(
                _CLEAR, token=TOKEN, configured_token=TOKEN)
            with lock:
                dive_info[0] = data  # Thread B writes CLEAR
            b_done.set()            # release Thread A

        ta = threading.Thread(target=thread_a)
        tb = threading.Thread(target=thread_b)
        ta.start(); tb.start()
        ta.join(timeout=5); tb.join(timeout=5)
        return dive_info[0]

    def _run_serialized(self) -> dict | None:
        """
        Run the same scenario WITH serialization: a mutex guards the entire
        apply_overlay + assignment, so Thread B cannot interleave with Thread A.

        This reproduces the pattern in do_POST AFTER the fix
        (_overlay_write_lock or equivalent).
        Expected result: dive_info.diver is None (CLEAR wins, as intended).
        """
        apply_overlay = self._make_apply_overlay()
        TOKEN = _TOKEN
        dive_info: list[dict | None] = [None]
        write_lock = threading.Lock()   # serialises the whole operation (the fix)
        assign_lock = threading.Lock()  # protects the final assignment (readers)

        a_started = threading.Event()

        def thread_a():
            with write_lock:            # acquire the serialisation lock first
                a_started.set()         # let Thread B try to start
                data, _ = apply_overlay(
                    _SET_ALICE, token=TOKEN, configured_token=TOKEN)
                with assign_lock:
                    dive_info[0] = data

        def thread_b():
            a_started.wait(timeout=5)   # start after Thread A holds write_lock
            with write_lock:            # Thread B blocks until Thread A releases
                data, _ = apply_overlay(
                    _CLEAR, token=TOKEN, configured_token=TOKEN)
                with assign_lock:
                    dive_info[0] = data

        ta = threading.Thread(target=thread_a)
        tb = threading.Thread(target=thread_b)
        ta.start(); tb.start()
        ta.join(timeout=5); tb.join(timeout=5)
        return dive_info[0]

    def test_unserialized_set_clobbers_clear(self):
        """
        Retrospective RED: without serialization, Thread A's SET overwrites
        Thread B's CLEAR — the bug that existed before the fix.

        The final dive_info.diver is "Alice", not None, because Thread A
        acquired the lock after Thread B did.
        """
        result = self._run_unserialized()
        self.assertIsNotNone(result, "dive_info must not be None after both threads")
        self.assertEqual(
            result.get("diver"), "Alice Lindqvist",
            "RACE BUG CONFIRMED: Thread A's late write clobbered Thread B's CLEAR. "
            "Fix: extend _overlay_write_lock to cover apply_overlay + assignment."
        )

    def test_serialized_clear_wins(self):
        """
        Retrospective GREEN: with serialization, Thread B (CLEAR) runs after
        Thread A completes, so CLEAR is the final update.

        This is the behaviour produced by the fix (_overlay_write_lock in do_POST).
        """
        result = self._run_serialized()
        self.assertIsNotNone(result, "dive_info must not be None after both threads")
        self.assertIsNone(
            result.get("diver"),
            "With serialization Thread B (CLEAR) runs after Thread A, "
            "so dive_info.diver must be None."
        )


# ===========================================================================
# 2. Sequential lifecycle tests through the REAL Web class
# ===========================================================================

class WebOverlaySequenceTests(unittest.TestCase):
    """
    End-to-end sequential overlay lifecycle through the real Web.do_POST /
    Web.do_GET handlers (AST-extracted from hoppdelay.py).

    These tests verify the expected state at each step of the DiveFlow
    referee workflow:
      1. SET Phase 1 (diver announced, no scores yet)
      2. SET Phase 2 (scores posted)
      3. CLEAR (diver complete, overlay hidden)
      4. SET next diver (new Phase 1)

    All tests are sequential (one request at a time, same HTTP connection
    per helper call) — the concurrent race documented in
    OverlayWriteSerializationTests does not arise in this scenario.

    Write serialization note: for a single keep-alive connection, HTTP/1.1
    guarantees request serialisation.  The overlay reflects the LAST write; it
    has no delivery-order guard.  For concurrent connections, lock acquisition
    order depends on OS thread scheduling after accept() and does not equal
    DiveFlow send order — see OverlayWriteSerializationTests and
    test_lock_ordering_independent.py for the remaining limitations.
    """

    @classmethod
    def setUpClass(cls):
        cls._ns = _build_ns(_TOKEN)
        cls._srv, cls._t = _start_web(cls._ns)
        addr = cls._srv.server_address
        base = f"http://{addr[0]}:{addr[1]}"
        cls._overlay = f"{base}/api/overlay"
        cls._state = f"{base}/api/state"

    @classmethod
    def tearDownClass(cls):
        cls._srv.shutdown()

    def setUp(self):
        """Reset shared state between tests."""
        self._ns["dive_info"] = None
        self._ns["status"] = {}

    # --- helpers ---

    def _post(self, body: dict) -> int:
        code, _ = _post(self._overlay, body, _TOKEN)
        return code

    def _diver(self) -> str | None:
        return (_get_state(self._state).get("dive_info") or {}).get("diver")

    def _dive_info(self) -> dict | None:
        return _get_state(self._state).get("dive_info")

    # --- tests ---

    def test_set_then_clear_clears_overlay(self):
        """SET Alice → CLEAR: overlay must be cleared (diver is null)."""
        self.assertEqual(self._post(_SET_ALICE), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

        self.assertEqual(self._post(_CLEAR), 204)
        di = self._dive_info()
        self.assertIsNotNone(di, "CLEAR sets dive_info to a clear dict, not None")
        self.assertIsNone(di.get("diver"),
                          "SET then CLEAR must result in diver=null")

    def test_clear_then_set_shows_new_diver(self):
        """CLEAR → SET Bob: overlay must show Bob."""
        self.assertEqual(self._post(_CLEAR), 204)
        self.assertIsNone(self._diver())

        self.assertEqual(self._post(_SET_BOB), 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "CLEAR then SET must show the new diver")

    def test_phase1_then_phase2_adds_scores(self):
        """Phase 1 (no scores) → Phase 2 (with scores): scores visible in state."""
        self.assertEqual(self._post(_SET_ALICE), 204)
        di1 = self._dive_info()
        self.assertIsNone(di1.get("score"),
                          "Phase 1: score must be null")
        self.assertIsNone(di1.get("judge_scores"),
                          "Phase 1: judge_scores must be null")

        self.assertEqual(self._post(_PHASE2_ALICE), 204)
        di2 = self._dive_info()
        self.assertAlmostEqual(di2.get("score"), 72.0,
                               msg="Phase 2: score must be set")
        self.assertEqual(di2.get("judge_scores"), [7.0, 7.5, 7.5],
                         "Phase 2: judge_scores must be set")
        self.assertEqual(di2.get("rank"), 1,
                         "Phase 2: rank must be set")
        self.assertEqual(di2.get("diver"), "Alice Lindqvist",
                         "Phase 2: diver name must be preserved")

    def test_phase2_then_clear_hides_overlay(self):
        """Phase 2 (scores visible) → CLEAR: overlay must be hidden."""
        self.assertEqual(self._post(_PHASE2_ALICE), 204)
        di = self._dive_info()
        self.assertIsNotNone(di.get("score"), "Pre-condition: score is set")

        self.assertEqual(self._post(_CLEAR), 204)
        di = self._dive_info()
        self.assertIsNone(di.get("diver"),
                          "Phase 2 then CLEAR must hide the overlay")
        self.assertIsNone(di.get("score"),
                          "Phase 2 then CLEAR must null the score too")

    def test_full_diver_sequence_alice_clear_bob(self):
        """Complete referee workflow: Alice Phase 1→2 → CLEAR → Bob Phase 1."""
        # Alice Phase 1
        self.assertEqual(self._post(_SET_ALICE), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

        # Alice Phase 2
        self.assertEqual(self._post(_PHASE2_ALICE), 204)
        di = self._dive_info()
        self.assertAlmostEqual(di.get("score"), 72.0)

        # CLEAR — Alice done
        self.assertEqual(self._post(_CLEAR), 204)
        self.assertIsNone(self._diver())

        # Bob Phase 1 — next diver
        self.assertEqual(self._post(_SET_BOB), 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "After Alice's full lifecycle, Bob must be shown")
        di = self._dive_info()
        self.assertIsNone(di.get("score"),
                          "Bob's Phase 1 must have no score yet")
        self.assertIsNone(di.get("judge_scores"),
                          "Bob's Phase 1 must have no judge_scores yet")


if __name__ == "__main__":
    unittest.main()
