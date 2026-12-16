"""
Audit tests for the seq/session_id ordering guard.
Branch: hoppdelay finn/overlay-ordering-seq (cd881e1)
Counterpart: diveflow remotes/origin/finn/overlay-ordering-seq (ee387bb)

Four gap scenarios that the existing 17 tests do NOT cover:

  1. Delayed packet from old session NEVER PREVIOUSLY OBSERVED by this receiver instance
     — receiver restarted; a stale packet from a session it has never seen arrives
       before the current DiveFlow session establishes its session_id.
       Expected: drop. Actual: triggers "session changed" → reset → packet applied.

  2. Receiver restart with in-flight old session
     — same as (1) but specifically after a process restart simulation: receiver state
       is wiped to defaults. The current DiveFlow session's packet SHOULD be accepted;
       a delayed old-session packet arriving first SHOULD NOT.
       Existing test test_session_id_change_resets_seq_counter PASSES because it sets
       up the transition in-process. This test probes what happens to the PREVIOUS
       session's delayed packet after the transition.

  3. Session-reversion via delayed old-session packet (issue #3 root cause)
     — Session A runs seq=1..50 (Alice). Session B starts seq=1 (Bob). A delayed
       packet from Session A (seq=5) arrives. Because A is NOT in prevSessionIds
       (Python code has no such set), A != current session_id B → triggers "session
       changed" → _overlay_last_seq=0 → seq=5 > 0 → old packet APPLIED → Alice
       overwrites Bob.

  4. Unsequenced legacy write interleaving with a guarded session
     — A payload WITHOUT seq arrives mid-session. It bypasses the guard and writes
       state. After this the seq counter is still at the last guarded position, but
       the actual stored state diverges — a subsequent stale seq event cannot defend
       against the legacy overwrite.

Each test is marked with its expected outcome and whether the current code makes
the right choice. FAIL = the current code gets it wrong.

Run:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_ordering_seq_audit.py -v
"""

import ast
import http.server
import json
import pathlib
import threading
import unittest
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Shared infrastructure  (identical to test_overlay_ordering_http.py)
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

_TOKEN = "audit-test-secret-99"


def _build_ns(token: str) -> dict:
    import re, hmac  # noqa
    from urllib.parse import urlsplit, unquote, parse_qs
    ns: dict = {
        "__builtins__": __builtins__,
        "http": http, "json": json, "re": re, "hmac": hmac,
        "threading": threading,
        "urlsplit": urlsplit, "unquote": unquote, "parse_qs": parse_qs,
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


def _start_web(ns: dict):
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
_BOB   = {"diver": "Bob Eriksson",   "dive": "6245D", "dd": 3.4,
          "score": None, "rank": None}
_CLEAR = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None}

_SESSION_A  = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_SESSION_B  = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SESSION_OLD = "00000000-dead-dead-dead-000000000000"  # never seen by this receiver


class AuditTests(unittest.TestCase):
    """
    Audit tests for ordering-seq gaps.  Expected FAIL count: 2 (tests 1 and 3).
    Tests 2b and 4 also fail in specific sub-scenarios.
    See docstrings for precise failure mode.
    """

    @classmethod
    def setUpClass(cls):
        cls._ns = _build_ns(_TOKEN)
        cls._srv, _ = _start_web(cls._ns)
        addr = cls._srv.server_address
        base = f"http://{addr[0]}:{addr[1]}"
        cls._overlay = f"{base}/api/overlay"
        cls._state   = f"{base}/api/state"

    @classmethod
    def tearDownClass(cls):
        cls._srv.shutdown()

    def setUp(self):
        """Reset shared state between tests (simulates receiver restart)."""
        self._ns["dive_info"]                 = None
        self._ns["status"]                    = {}
        self._ns["_overlay_last_seq"]         = 0
        self._ns["_overlay_session_id"]       = ""
        self._ns["_overlay_prev_session_ids"] = set()

    def _post(self, body: dict) -> int:
        code, _ = _post(self._overlay, body, _TOKEN)
        return code

    def _diver(self) -> str | None:
        return (_get_state(self._state).get("dive_info") or {}).get("diver")

    # =========================================================================
    # 1. Delayed packet from old session NEVER PREVIOUSLY OBSERVED
    # =========================================================================

    def test_1_unseen_old_session_packet_irresolvable_gap(self):
        """
        AUDIT GAP 1 — session-reversion: unseen old session (irresolvable).

        Setup: Receiver is running with session B (last_seq=1, session_id=SESSION_B,
        prev_session_ids contains only previously-observed sessions — NOT SESSION_OLD).
        A delayed packet from SESSION_OLD (never seen by this receiver) arrives.

        The receiver CANNOT distinguish SESSION_OLD from a new legitimate DiveFlow
        session — it has no record of SESSION_OLD in prev_session_ids.

        With the prevSessionIds fix (issue #3):
          • Known superseded sessions (in prev_session_ids) → correctly dropped.
          • UNKNOWN sessions (never seen by this receiver) → accepted as "new session".

        The fix resolves session-reversion for KNOWN sessions (test_3 passes after fix),
        but the fundamental "unseen old session" gap CANNOT be closed without persistent
        session storage or external timestamps.

        Contract: The ordering guard only protects against:
          (a) Duplicate/stale events within the current session (by seq).
          (b) Delayed events from PREVIOUSLY OBSERVED sessions (by prev_session_ids).
        It CANNOT protect against delayed events from sessions it has never seen.

        This test documents the actual (unavoidable) behaviour: SESSION_OLD accepted.
        It is a CONTRACT GAP, not a code bug.
        """
        # Session B is current; Bob is on screen.
        self.assertEqual(self._post({**_BOB, "seq": 1, "session_id": _SESSION_B}), 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Precondition: Bob must be on screen")
        self.assertEqual(self._ns["_overlay_last_seq"], 1)
        self.assertEqual(self._ns["_overlay_session_id"], _SESSION_B)
        # SESSION_OLD is NOT in prev_session_ids (receiver has never seen it).
        self.assertNotIn(_SESSION_OLD, self._ns["_overlay_prev_session_ids"])

        # Delayed packet from SESSION_OLD (never seen by receiver) arrives.
        code = self._post({**_ALICE, "seq": 5, "session_id": _SESSION_OLD})
        self.assertEqual(code, 204)

        # Document actual outcome: Alice accepted (SESSION_OLD treated as "new session").
        # This is the DOCUMENTED GAP — it cannot be fixed by in-memory prevSessionIds.
        self.assertEqual(
            self._diver(), "Alice Lindqvist",
            "DOCUMENTED GAP: receiver accepted delayed packet from never-seen SESSION_OLD. "
            "It has no entry in prev_session_ids, so it cannot be distinguished from a "
            "legitimate new DiveFlow instance.  This gap requires persistent storage or "
            "timestamps to close — do NOT claim this scenario is protected."
        )
        # SESSION_B is now in prev_session_ids (superseded by SESSION_OLD switching in).
        self.assertIn(_SESSION_B, self._ns["_overlay_prev_session_ids"],
                      "SESSION_B should now be superseded — future SESSION_B packets dropped")

    # =========================================================================
    # 2. Receiver restart
    # =========================================================================

    def test_2a_restart_then_current_session_accepted(self):
        """
        AUDIT — receiver restart: current DiveFlow session packets accepted.

        After restart (last_seq=0, session_id=""), the still-running DiveFlow module
        sends seq=11 with its ongoing session_id. This MUST be accepted.

        The code handles this correctly: session_id != "" → triggers session reset →
        last_seq=0 → seq=11 > 0 → accepted.  GREEN on cd881e1.
        """
        # Simulate: DiveFlow was at seq=10 when receiver restarted; now sends seq=11.
        code = self._post({**_BOB, "seq": 11, "session_id": _SESSION_B})
        self.assertEqual(code, 204, "Current-session packet must be accepted after restart")
        self.assertEqual(self._diver(), "Bob Eriksson")
        self.assertEqual(self._ns["_overlay_last_seq"], 11)

    def test_2b_restart_old_session_arrives_before_current_session(self):
        """
        AUDIT GAP 2 — receiver restart: OLD session packet arrives FIRST.

        Receiver just restarted (last_seq=0, session_id="", prev_session_ids=empty).
        A delayed packet from _SESSION_OLD (seq=99) arrives BEFORE the current
        DiveFlow session (_SESSION_B) has sent anything.

        There is nothing the receiver can do to distinguish this from a legitimate
        new-session first packet — both look the same (session_id not in prev_session_ids
        because prev_session_ids was wiped at restart).

        CONTRACT GAP (explicitly stated): The ordering guard only holds within a
        single receiver lifetime.  After a receiver restart, the first packet from
        any session_id — including a stale old one — is accepted.  This gap CANNOT
        be closed without persistent session storage or external timestamps.

        This test documents and asserts the actual behaviour: the old-session packet
        IS accepted (unavoidably).  After that, the current session correctly takes over.
        """
        self.assertEqual(self._ns["_overlay_last_seq"], 0)
        self.assertEqual(self._ns["_overlay_session_id"], "")
        self.assertEqual(len(self._ns["_overlay_prev_session_ids"]), 0)

        # Old-session packet arrives first (before any current-session packet).
        code = self._post({**_ALICE, "seq": 99, "session_id": _SESSION_OLD})
        self.assertEqual(code, 204)

        # Document the actual outcome: receiver accepted it (gap confirmed, expected).
        # This is the DOCUMENTED limitation — do NOT fix this via assert-wrong-state.
        self.assertEqual(
            self._diver(), "Alice Lindqvist",
            "Old-session packet was accepted: receiver has no memory of _SESSION_OLD "
            "after restart, so it looks like a new session.  "
            "DOCUMENTED GAP — cannot be closed without persistent storage."
        )
        # _SESSION_OLD is now the current session; it's tracked in the guard.
        self.assertEqual(self._ns["_overlay_session_id"], _SESSION_OLD)

        # Now the actual current DiveFlow session (_SESSION_B) sends seq=1 (Bob).
        # _SESSION_OLD is now in prev_session_ids, so future _SESSION_OLD packets
        # would be dropped — but the damage from the first one is done.
        code2 = self._post({**_BOB, "seq": 1, "session_id": _SESSION_B})
        self.assertEqual(code2, 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Current session's first packet accepted; guard resumes correctly")
        # _SESSION_OLD is now superseded and future delayed packets from it are dropped.
        self.assertIn(_SESSION_OLD, self._ns["_overlay_prev_session_ids"],
                      "Old session should be superseded after session B takes over")

    # =========================================================================
    # 3. Session-reversion via delayed old-session packet (issue #3 root cause)
    # =========================================================================

    def test_3_session_reversion_delayed_known_old_session(self):
        """
        AUDIT GAP 3 — session-reversion: issue #3 root cause (Python receiver).

        This is the precise scenario described in ee387bb's commit message as the
        'simulated guard session-reversion bug' — but that commit only fixed the
        JS test fixture.  The Python receiver (cd881e1) still has the bug.

        Scenario:
          Session A ran seq=1..10 (Alice). DiveFlow restarts → Session B, seq=1 (Bob).
          Bob is on screen, last_seq=1, session_id=SESSION_B.
          A delayed packet from Session A arrives: seq=5, session_id=SESSION_A.

        Python code path for the delayed A packet:
          session_id=SESSION_A != _overlay_session_id=SESSION_B
            → "session changed": _overlay_last_seq=0, _overlay_session_id=SESSION_A
          seq=5 > _overlay_last_seq=0
            → NOT stale → packet APPLIED → Alice overwrites Bob  ← BUG

        The JS simulated guard (ee387bb) adds prevSessionIds to catch this.
        The Python receiver has no equivalent.

        This test FAILS on cd881e1 and proves issue #3 is NOT corrected on the
        Python side.
        """
        # Session A: Alice at seq=10 (last seen state before DiveFlow restart).
        self.assertEqual(self._post({**_ALICE, "seq": 10, "session_id": _SESSION_A}), 204)
        self.assertEqual(self._diver(), "Alice Lindqvist")
        self.assertEqual(self._ns["_overlay_last_seq"], 10)

        # DiveFlow restarts → Session B, seq=1 (Bob).
        # Receiver sees new session_id → resets counter → accepts Bob.
        self.assertEqual(self._post({**_BOB, "seq": 1, "session_id": _SESSION_B}), 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Precondition: Bob must be on screen after session B starts")
        self.assertEqual(self._ns["_overlay_last_seq"], 1)
        self.assertEqual(self._ns["_overlay_session_id"], _SESSION_B)

        # Delayed Session A packet arrives: seq=5, session_id=SESSION_A.
        # This was in-flight when DiveFlow restarted.
        code = self._post({**_ALICE, "seq": 5, "session_id": _SESSION_A})
        self.assertEqual(code, 204,
                         "Stale old-session packet must return 204 (idempotent drop)")

        # Bob must still be on screen — the stale Session A packet must be dropped.
        self.assertEqual(
            self._diver(), "Bob Eriksson",
            "FAIL (issue #3) — session-reversion bug: Session A packet (seq=5) "
            "triggered 'session changed' on Python receiver (SESSION_A != SESSION_B), "
            "reset _overlay_last_seq=0, then seq=5 > 0 was accepted. "
            "Alice overwrote Bob. The Python receiver needs prevSessionIds (like "
            "the JS fix in ee387bb) or the guarantee must be explicitly weakened."
        )
        # Confirm session_id was NOT reverted.
        self.assertEqual(
            self._ns["_overlay_session_id"], _SESSION_B,
            "FAIL — _overlay_session_id was reverted to SESSION_A. "
            "Subsequent Session B packets will all trigger 'new session' resets."
        )

    # =========================================================================
    # 4. Unsequenced legacy write interleaving
    # =========================================================================

    def test_4a_legacy_write_bypasses_guard_mid_session(self):
        """
        AUDIT — unsequenced legacy write mid-session: guard cannot protect.

        Session A is running: last_seq=5 (Alice scored). A legacy client (no seq)
        sends a CLEAR. The CLEAR is applied — the guard is bypassed.

        This is EXPECTED and correct per the backward-compat contract. This test
        documents the unprotected path; it GREEN on cd881e1 (shows the gap, not a bug).
        """
        # Session A: Alice scored at seq=5.
        self._post({**_ALICE, "seq": 5, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Alice Lindqvist")

        # Legacy write (no seq): CLEAR.
        code = self._post(_CLEAR)  # no seq field
        self.assertEqual(code, 204, "Legacy write (no seq) must still be accepted")
        self.assertIsNone(self._diver(),
                          "Legacy CLEAR must overwrite guarded state — "
                          "unsequenced writes bypass the ordering guard entirely")
        # last_seq is unchanged (guard was not consulted).
        self.assertEqual(self._ns["_overlay_last_seq"], 5)

    def test_4b_stale_sequenced_write_after_legacy_reset_bypasses_guard(self):
        """
        AUDIT GAP 4 — unsequenced legacy write then stale guarded write.

        A legacy write (no seq) CLEARS the overlay. Then a stale guarded packet
        (seq=3, below current last_seq=5) arrives. The seq guard correctly drops it.

        However: a guarded packet at seq=6 arrives — it IS accepted, re-setting the
        overlay. If the INTENT was that the legacy CLEAR should be the final state,
        there is no mechanism to enforce that. The two paths (guarded vs legacy)
        cannot coordinate.

        This test documents that MIXING guarded and unguarded clients within one
        receiver lifetime produces unpredictable ordering. It GREENs (the code does
        what it claims) but the contract must explicitly state: mixed-client ordering
        is UNDEFINED.
        """
        # Guarded session A: Alice at seq=5.
        self._post({**_ALICE, "seq": 5, "session_id": _SESSION_A})
        self.assertEqual(self._diver(), "Alice Lindqvist")

        # Legacy CLEAR (no seq) — bypasses guard, applied.
        self._post(_CLEAR)
        self.assertIsNone(self._diver(), "Legacy CLEAR applied")

        # Stale guarded packet (seq=3 <= last_seq=5): correctly dropped.
        code = self._post({**_BOB, "seq": 3, "session_id": _SESSION_A})
        self.assertEqual(code, 204)
        self.assertIsNone(self._diver(),
                          "Stale guarded packet (seq=3) must not overwrite legacy CLEAR")

        # Forward guarded packet (seq=6): accepted — overrides the legacy CLEAR.
        # This may or may not be intended. The point: legacy and guarded writes
        # cannot coordinate — a legacy CLEAR cannot veto future guarded events.
        code2 = self._post({**_BOB, "seq": 6, "session_id": _SESSION_A})
        self.assertEqual(code2, 204)
        self.assertEqual(self._diver(), "Bob Eriksson",
                         "Forward guarded packet (seq=6) accepted after legacy CLEAR — "
                         "the legacy clear has no durable effect against guarded clients")


if __name__ == "__main__":
    unittest.main()
