"""
HTTP integration tests for POST /api/overlay delivery ordering.

Covers the seq/session_id guard added in finn/overlay-ordering-seq:
  • seq absent           → no ordering enforcement (backward compat)
  • seq increasing       → events accepted in order
  • seq duplicate        → idempotent 204, state NOT changed (stale drop)
  • seq decreasing       → stale drop, earlier state preserved
  • session_id change    → seq counter resets (DiveFlow restart)
  • session_id absent    → seq tracked across all requests
  • CLEAR ordering       → CLEAR at seq N+1 is not clobbered by stale SET at seq N

All tests use the real Web HTTP handler (AST-extracted from hoppdelay.py) and
real HTTP connections — no mocking.

Run with:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_overlay_ordering_http.py -v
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
# AST extraction — same technique as test_event_ordering.py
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

# Global names required for the ordering guard (extracted from module level).
_WANT_GLOBALS = {"_overlay_write_lock", "_overlay_last_seq", "_overlay_session_id",
                  "_overlay_prev_session_ids"}
_global_assigns = {}
for node in _tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in _WANT_GLOBALS:
                _global_assigns[t.id] = node
    elif isinstance(node, ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.target.id in _WANT_GLOBALS:
            _global_assigns[node.target.id] = node

_TOKEN = "ordering-test-secret-77"


def _build_ns(token: str) -> dict:
    """Minimal shared namespace for Web + helpers."""
    import re, hmac  # noqa: F401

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
        "_overlay_last_seq": 0,
        "_overlay_session_id": "",
        "_overlay_prev_session_ids": set(),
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
    req = urllib.request.Request(
        url, data=data, method="POST",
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


# Payloads
_ALICE = {"diver": "Alice Lindqvist", "dive": "5231D", "dd": 3.0,
          "score": None, "rank": None}
_BOB = {"diver": "Bob Eriksson", "dive": "6245D", "dd": 3.4,
        "score": None, "rank": None}
_ALICE_SCORED = {**_ALICE, "score": 72.0, "rank": 1,
                 "judge_scores": [7.0, 7.5, 7.5]}
_CLEAR = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None}

_SESSION_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_SESSION_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


class OverlayOrderingHTTPTests(unittest.TestCase):
    """HTTP integration tests for the seq/session_id ordering guard."""

    @classmethod
    def setUpClass(cls):
        cls._ns = _build_ns(_TOKEN)
        cls._srv, _ = _start_web(cls._ns)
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
        self._ns["_overlay_last_seq"] = 0
        self._ns["_overlay_session_id"] = ""
        self._ns["_overlay_prev_session_ids"] = set()

    # --- helpers ---

    def _post(self, body: dict) -> int:
        code, _ = _post(self._overlay, body, _TOKEN)
        return code

    def _diver(self) -> str | None:
        return (_get_state(self._state).get("dive_info") or {}).get("diver")

    def _dive_info(self) -> dict | None:
        return _get_state(self._state).get("dive_info")

    # ===========================================================================
    # 1. Backward compatibility — seq absent
    # ===========================================================================

    def test_no_seq_field_accepted_backward_compat(self):
        """Payload without seq/session_id is accepted (backward compat)."""
        self.assertEqual(self._post(_ALICE), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

    def test_no_seq_clear_then_set_backward_compat(self):
        """CLEAR then SET without seq: both accepted, final state is SET."""
        self.assertEqual(self._post(_CLEAR), 204)
        self.assertIsNone(self._diver())
        self.assertEqual(self._post(_BOB), 204)
        self.assertEqual(self._diver(), "Bob Eriksson")

    # ===========================================================================
    # 2. Monotonic forward progress
    # ===========================================================================

    def test_seq_increasing_accepted(self):
        """Events at seq 1, 2, 3 are all accepted in order."""
        self.assertEqual(self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

        self.assertEqual(self._post({**_ALICE_SCORED, "seq": 2, "session_id": _SESSION_A}), 204)
        self.assertAlmostEqual(self._dive_info()["score"], 72.0)

        self.assertEqual(self._post({**_CLEAR, "seq": 3, "session_id": _SESSION_A}), 204)
        self.assertIsNone(self._diver())

    def test_seq_1_on_fresh_server(self):
        """seq=1 is accepted when last_seq=0 (server just started/reset)."""
        self.assertEqual(self._ns["_overlay_last_seq"], 0)
        self.assertEqual(self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")
        self.assertEqual(self._ns["_overlay_last_seq"], 1)

    # ===========================================================================
    # 3. Stale event drop
    # ===========================================================================

    def test_duplicate_seq_is_idempotent_204_no_state_change(self):
        """
        seq=1 SET Alice, then seq=1 again with CLEAR:
        second request returns 204 (idempotent) but state is NOT changed.
        Duplicate retry of an already-applied event is safe.
        """
        self.assertEqual(self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

        # Retry at same seq: idempotent success, but state is NOT overwritten
        self.assertEqual(self._post({**_CLEAR, "seq": 1, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist",
                         "Duplicate seq must not overwrite existing state")

    def test_lower_seq_is_stale_dropped(self):
        """
        seq=5 arrives first, then seq=3 (inversion):
        seq=3 is stale and must not overwrite seq=5's state.

        This is the core ordering guarantee: a reordered or delayed event
        carrying a lower seq is silently discarded.
        """
        self.assertEqual(self._post({**_ALICE_SCORED, "seq": 5, "session_id": _SESSION_A}), 204)
        self.assertAlmostEqual(self._dive_info()["score"], 72.0)

        # Stale event at seq=3 (would clear scores if applied)
        self.assertEqual(self._post({**_ALICE, "seq": 3, "session_id": _SESSION_A}), 204)
        # Score must still be set — stale event did NOT overwrite
        self.assertAlmostEqual(self._dive_info()["score"], 72.0,
                               msg="Stale seq=3 must not overwrite seq=5's scored state")

    def test_clear_not_clobbered_by_stale_set(self):
        """
        DiveFlow sends SET at seq=1, then CLEAR at seq=2.
        Due to OS scheduling, SET request is accepted at seq=1; CLEAR at seq=2.
        A subsequent stale retry of SET at seq=1 must not un-clear the overlay.

        This is the most critical production scenario: overlay must not get stuck
        showing a diver who has already been cleared.
        """
        # Normal forward flow
        self.assertEqual(self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")

        self.assertEqual(self._post({**_CLEAR, "seq": 2, "session_id": _SESSION_A}), 204)
        self.assertIsNone(self._diver())

        # Stale retry of the original SET (seq=1 <= last_seq=2)
        self.assertEqual(self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A}), 204,
                         "Stale retry must still return 204 (idempotent)")
        self.assertIsNone(self._diver(),
                          "CLEAR at seq=2 must NOT be clobbered by stale SET at seq=1")

    # ===========================================================================
    # 4. Session restart (DiveFlow module reload / configure())
    # ===========================================================================

    def test_session_id_change_resets_seq_counter(self):
        """
        DiveFlow session A reaches seq=50; DiveFlow restarts (new session_id).
        DiveFlow session B sends seq=1 — this must be accepted (not stale-dropped)
        because the session_id changed.
        """
        # Session A reaches high seq
        self.assertEqual(self._post({**_ALICE, "seq": 50, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._ns["_overlay_last_seq"], 50)

        # Session B starts fresh at seq=1
        self.assertEqual(self._post({**_BOB, "seq": 1, "session_id": _SESSION_B}), 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "seq=1 from new session B must be accepted after session A's seq=50")
        self.assertEqual(self._ns["_overlay_last_seq"], 1,
                         "last_seq must be reset to 1 (session B's first event)")

    def test_session_id_change_clears_stale_state(self):
        """After session restart, session B's CLEAR is accepted even though
        session A had a higher seq."""
        self._post({**_ALICE_SCORED, "seq": 100, "session_id": _SESSION_A})
        self.assertAlmostEqual(self._dive_info()["score"], 72.0)

        # DiveFlow restarts; first thing it sends is a CLEAR
        self.assertEqual(self._post({**_CLEAR, "seq": 1, "session_id": _SESSION_B}), 204)
        self.assertIsNone(self._diver(),
                          "CLEAR at seq=1 from new session must be accepted and clear the overlay")

    def test_same_session_id_does_not_reset_seq(self):
        """Same session_id on every request; counter advances monotonically."""
        self._post({**_ALICE, "seq": 10, "session_id": _SESSION_A})
        self.assertEqual(self._ns["_overlay_last_seq"], 10)

        # seq=9 (lower) with same session should still be stale
        self._post({**_BOB, "seq": 9, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Alice Lindqvist",
                         "Lower seq with same session_id must still be stale")

    # ===========================================================================
    # 5. seq without session_id (partial annotation)
    # ===========================================================================

    def test_seq_without_session_id_still_guards_ordering(self):
        """seq present but session_id absent: ordering is still enforced."""
        self.assertEqual(self._post({**_ALICE, "seq": 5}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")
        self.assertEqual(self._ns["_overlay_last_seq"], 5)

        # Stale (no session_id, same guard)
        self.assertEqual(self._post({**_CLEAR, "seq": 4}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist",
                         "Stale seq=4 (no session_id) must not overwrite seq=5")

    # ===========================================================================
    # 6. Malformed seq rejected
    # ===========================================================================

    def test_seq_zero_rejected(self):
        """seq=0 is not a valid counter value (must be ≥ 1)."""
        code = self._post({**_ALICE, "seq": 0})
        self.assertEqual(code, 400, "seq=0 must be rejected with 400")

    def test_seq_negative_rejected(self):
        """Negative seq is rejected."""
        code = self._post({**_ALICE, "seq": -1})
        self.assertEqual(code, 400, "Negative seq must be rejected with 400")

    def test_seq_non_integer_rejected(self):
        """Float seq (e.g. 1.5) is rejected — seq must be a whole integer."""
        code = self._post({**_ALICE, "seq": 1.5})
        self.assertEqual(code, 400, "Float seq must be rejected with 400")

    # ===========================================================================
    # 7. Auth still enforced with seq present
    # ===========================================================================

    def test_wrong_token_with_seq_still_401(self):
        """Auth failure with seq field: returns 401, seq counter not advanced."""
        data = json.dumps({**_ALICE, "seq": 1, "session_id": _SESSION_A}).encode()
        req = urllib.request.Request(
            self._overlay, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "Content-Length": str(len(data)),
                     "Authorization": "Bearer wrong-token"})
        try:
            urllib.request.urlopen(req)
            self.fail("Expected 401")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 401)
        self.assertEqual(self._ns["_overlay_last_seq"], 0,
                         "Auth failure must not advance seq counter")

    # ===========================================================================
    # 8. Full referee lifecycle with seq
    # ===========================================================================

    def test_full_referee_lifecycle_with_seq(self):
        """
        Realistic referee workflow:
          seq=1  SET Alice Phase 1 (name announced, no score)
          seq=2  SET Alice Phase 2 (scores posted)
          seq=3  CLEAR (Alice done)
          seq=4  SET Bob Phase 1
          seq=3  stale CLEAR retry (must not wipe Bob)
        """
        self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Alice Lindqvist")
        self.assertIsNone(self._dive_info()["score"])

        self._post({**_ALICE_SCORED, "seq": 2, "session_id": _SESSION_A})
        self.assertAlmostEqual(self._dive_info()["score"], 72.0)

        self._post({**_CLEAR, "seq": 3, "session_id": _SESSION_A})
        self.assertIsNone(self._diver())

        self._post({**_BOB, "seq": 4, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Bob Eriksson")

        # Stale retry of Alice's CLEAR must not affect Bob
        self._post({**_CLEAR, "seq": 3, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Stale CLEAR retry must not wipe the next diver")

    def test_concurrent_inversion_resolved_by_seq(self):
        """
        Two concurrent connections deliver events in inverted OS order.
        seq=1 (SET Alice) is delivered second (later lock acquisition).
        seq=2 (CLEAR) is delivered first.

        Without seq guard: last-write-wins → SET Alice wins → overlay stuck on Alice.
        With seq guard: seq=1 <= last_seq=2 → stale drop → CLEAR is preserved.

        This test uses deterministic serialization (barriers) to reproduce the race.
        """
        import threading

        ns = _build_ns(_TOKEN)
        srv, _ = _start_web(ns)
        addr = srv.server_address
        overlay_url = f"http://{addr[0]}:{addr[1]}/api/overlay"
        state_url = f"http://{addr[0]}:{addr[1]}/api/state"

        try:
            # Simulate: CLEAR at seq=2 wins the lock first (inverse delivery order),
            # then SET at seq=1 tries to acquire but is stale-dropped.
            # With a real concurrent test we can't guarantee ordering, so we serialize
            # deterministically using the _overlay_write_lock directly in the namespace.

            # Step 1: pre-advance last_seq to 2 (as if CLEAR was applied first)
            lock = ns["_overlay_write_lock"]
            with lock:
                ns["_overlay_last_seq"] = 2
                ns["_overlay_session_id"] = _SESSION_A
                # Manually set state to "cleared" (simulating CLEAR was applied)
                with ns["dive_info_lock"]:
                    ns["dive_info"] = {k: None for k in
                                       ("diver", "dive", "dd", "score", "rank",
                                        "club", "height", "judge_scores", "color")}

            # Step 2: send SET Alice at seq=1 (stale)
            code, _ = _post(overlay_url, {**_ALICE, "seq": 1, "session_id": _SESSION_A}, _TOKEN)
            self.assertEqual(code, 204, "Stale event must still return 204 (idempotent)")

            # State must remain cleared — SET at seq=1 was stale-dropped
            with urllib.request.urlopen(state_url) as r:
                state = json.loads(r.read())
            di = state.get("dive_info") or {}
            self.assertIsNone(di.get("diver"),
                              "Stale SET at seq=1 must not un-clear the overlay after CLEAR at seq=2")
        finally:
            srv.shutdown()

    # ===========================================================================
    # 9. Session-reversion protection (regression tests for the superseded-session fix)
    # ===========================================================================

    def test_delayed_old_session_does_not_overwrite_new_session(self):
        """
        REGRESSION TEST (session-reversion bug fix):

        Scenario: Session A reaches seq=10 showing Alice. DiveFlow restarts
        (new session B) and shows Bob at seq=1. A delayed packet from the dead
        Session A arrives with seq=5 — it must be dropped, not applied.

        Without the fix: session_id == SESSION_A != SESSION_B triggered the
        'new session' branch, reset last_seq=0, and applied seq=5 (Alice over Bob).
        With the fix: SESSION_A is in _overlay_prev_session_ids → silent drop.
        """
        # Session A establishes seq=10
        self._post({**_ALICE, "seq": 10, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Alice Lindqvist")
        self.assertEqual(self._ns["_overlay_last_seq"], 10)

        # DiveFlow restart: Session B takes over at seq=1
        self._post({**_BOB, "seq": 1, "session_id": _SESSION_B})
        self.assertEqual(self._diver(), "Bob Eriksson")
        self.assertEqual(self._ns["_overlay_last_seq"], 1)
        self.assertIn(_SESSION_A, self._ns["_overlay_prev_session_ids"],
                      "Session A must be in superseded set after Session B takes over")

        # Delayed packet from the dead Session A (seq=5 — higher than B's seq=1, but OLD session)
        code = self._post({**_ALICE, "seq": 5, "session_id": _SESSION_A})
        self.assertEqual(code, 204, "Stale old-session packet must return 204 (idempotent)")
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Dead Session A must not overwrite live Session B state")
        self.assertEqual(self._ns["_overlay_last_seq"], 1,
                         "last_seq must remain at Session B's seq=1")
        self.assertEqual(self._ns["_overlay_session_id"], _SESSION_B,
                         "session_id must remain Session B")

    def test_flip_flop_between_sessions_prevented(self):
        """
        REGRESSION TEST (session-reversion bug fix):

        Without the fix, alternating delayed packets from Session A and B would
        flip-flop: each change in session_id would reset last_seq and apply the
        stale payload.  The fix prevents any session in _overlay_prev_session_ids
        from ever being re-admitted.
        """
        # Session B is current at seq=5
        self._post({**_BOB, "seq": 5, "session_id": _SESSION_B})
        self.assertEqual(self._diver(), "Bob Eriksson")
        # (No prior session was set in this test, so SESSION_A is not superseded yet)
        # Advance to demonstrate the scenario: B supersedes A
        self._ns["_overlay_prev_session_ids"].add(_SESSION_A)  # simulate A was superseded

        # Delayed old Session A packet with seq=1 arrives
        code = self._post({**_ALICE, "seq": 1, "session_id": _SESSION_A})
        self.assertEqual(code, 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Dead Session A must not flip-flop back over Session B")

    def test_third_session_after_restart_works(self):
        """
        After two restarts (A → B → C), Session C's events are accepted.
        Both A and B are in _overlay_prev_session_ids and their delayed
        packets are dropped.
        """
        _SESSION_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        _CAROL = {**_ALICE, "diver": "Carol Johansson"}

        # Session A
        self._post({**_ALICE, "seq": 5, "session_id": _SESSION_A})
        # Session B restart
        self._post({**_BOB, "seq": 1, "session_id": _SESSION_B})
        # Session C restart
        self._post({**_CAROL, "seq": 1, "session_id": _SESSION_C})

        self.assertEqual(self._diver(), "Carol Johansson")
        self.assertIn(_SESSION_A, self._ns["_overlay_prev_session_ids"])
        self.assertIn(_SESSION_B, self._ns["_overlay_prev_session_ids"])
        self.assertEqual(self._ns["_overlay_session_id"], _SESSION_C)

        # Delayed packets from A and B are both dropped
        self._post({**_ALICE, "seq": 10, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Carol Johansson", "Session A must be dropped")

        self._post({**_BOB, "seq": 10, "session_id": _SESSION_B})
        self.assertEqual(self._diver(), "Carol Johansson", "Session B must be dropped")

        # Session C continues advancing normally
        self._post({**_CAROL, "seq": 2, "session_id": _SESSION_C})
        self.assertEqual(self._diver(), "Carol Johansson")
        self.assertEqual(self._ns["_overlay_last_seq"], 2)


if __name__ == "__main__":
    unittest.main()
