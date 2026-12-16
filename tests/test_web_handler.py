"""
Real Web-handler routing tests for HoppDelay.

Unlike test_http_receiver.py (which uses a *reimplemented* _Handler), this module
extracts the ACTUAL `Web` class from hoppdelay.py via AST and runs an HTTP server
with it.  Any change to Web.do_POST or Web.do_GET path routing will be caught here
even if the reimplemented handler in test_http_receiver.py still passes.

What is covered
---------------
  WebPostAuthTests          – POST /api/overlay auth through real Web.do_POST
  WebPostValidationTests    – validation errors through real Web.do_POST
  WebPostStateCouplingTests – POST → GET /api/state round-trip (the main-loop-
                              coupling gap: without a fix in hoppdelay.py, GET
                              returns {} because `status` is only updated by the
                              main loop, not by the POST handler)
  WebGetStateTests          – GET /api/state structure through real Web.do_GET

Limitations (documented, not hidden)
-------------------------------------
  * No GStreamer, no camera, no broadcast pipeline — not tested here.
  * compose() is not called; draw_competition_overlay() is tested directly
    in test_render.py.
  * GET /api/state returns a snapshot: {**status, "dive_info": locked_snapshot}.
    Without the main loop, status={}, but dive_info is always read fresh under
    dive_info_lock so POST→GET roundtrips are consistent without the main loop.

Run with:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_web_handler.py -v
"""

import ast
import http.server
import json
import os
import pathlib
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from urllib.parse import parse_qs, unquote, urlsplit

# ---------------------------------------------------------------------------
# AST extraction — Web class + helpers from hoppdelay.py
# ---------------------------------------------------------------------------
_SOURCE = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree = ast.parse(_SOURCE.read_text())

_WANT_FN = {"apply_overlay", "put_text", "draw_competition_overlay", "should_show_status_text"}
_WANT_CL = {"Web"}
_fn_nodes = {
    n.name: n
    for n in _tree.body
    if isinstance(n, ast.FunctionDef) and n.name in _WANT_FN
}
_cl_nodes = {
    n.name: n
    for n in _tree.body
    if isinstance(n, ast.ClassDef) and n.name in _WANT_CL
}

for _required in ("apply_overlay", "Web"):
    if _required not in {**_fn_nodes, **_cl_nodes}:
        raise ImportError(
            f"{_required} not found in hoppdelay.py – implement it before running tests"
        )

# ---------------------------------------------------------------------------
# Shared test namespace — minimal globals the real Web handler needs
# ---------------------------------------------------------------------------
_TEST_TOKEN = "test-web-handler-integration-secret-99"


def _make_web_ns(token: str) -> dict:
    """
    Build the global namespace in which Web (and helpers) will be compiled.

    Only the globals actually touched by POST /api/overlay and GET /api/state
    code paths are required.  The many other routes in Web.do_GET / do_POST
    will evaluate their `if parts == [...]` guards to False and short-circuit
    before needing their specific globals (cam_of, broadcast, detector, …).
    """
    import re  # used by Web.do_POST for stream/clip routes (not our paths, but imported)
    import hmac  # used by apply_overlay for constant-time token comparison

    ns: dict = {
        "__builtins__": __builtins__,
        # stdlib modules referenced by name inside Web methods
        "http": http,  # for http.server.BaseHTTPRequestHandler base class
        "json": json,
        "re": re,
        "hmac": hmac,
        "threading": threading,
        "urlsplit": urlsplit,
        "unquote": unquote,
        "parse_qs": parse_qs,
        # App-level globals for the overlay/state paths
        "OVERLAY_TOKEN": token,
        "dive_info": None,
        "dive_info_lock": threading.Lock(),
        "_overlay_write_lock": threading.Lock(),
        "_overlay_last_seq": 0, "_overlay_session_id": "", "_overlay_prev_session_ids": set(),
        "status": {},
    }

    # Compile helpers in dependency order, sharing the same namespace
    for _name in ("put_text", "should_show_status_text", "draw_competition_overlay", "apply_overlay"):
        if _name in _fn_nodes:
            exec(
                compile(
                    ast.Module(body=[_fn_nodes[_name]], type_ignores=[]),
                    str(_SOURCE),
                    "exec",
                ),
                ns,
            )

    # Compile the real Web class into the same namespace
    exec(
        compile(
            ast.Module(body=[_cl_nodes["Web"]], type_ignores=[]),
            str(_SOURCE),
            "exec",
        ),
        ns,
    )
    return ns


# ---------------------------------------------------------------------------
# Server lifecycle helpers
# ---------------------------------------------------------------------------

def _start_server(ns: dict) -> tuple[http.server.HTTPServer, threading.Thread]:
    """Start an HTTPServer using the real Web class from ns."""
    WebCls = ns["Web"]
    srv = http.server.HTTPServer(("127.0.0.1", 0), WebCls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


def _post(url: str, body: dict, token: str | None = None) -> tuple[int, bytes]:
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
    )
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _get_state(state_url: str) -> dict:
    with urllib.request.urlopen(state_url) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# Base test class: one server per class, fresh ns per test
# ---------------------------------------------------------------------------

class _WebTestCase(unittest.TestCase):
    """Each subclass shares one server; ns (and therefore dive_info/status) is
    reset between tests via setUp()."""

    @classmethod
    def setUpClass(cls):
        cls._ns = _make_web_ns(_TEST_TOKEN)
        cls._srv, cls._thread = _start_server(cls._ns)
        addr = cls._srv.server_address
        base = f"http://{addr[0]}:{addr[1]}"
        cls._overlay_url = f"{base}/api/overlay"
        cls._state_url = f"{base}/api/state"

    @classmethod
    def tearDownClass(cls):
        cls._srv.shutdown()

    def setUp(self):
        """Reset shared state before every test."""
        self._ns["dive_info"] = None
        self._ns["status"] = {}


# ---------------------------------------------------------------------------
# 1. Auth through the REAL Web.do_POST
# ---------------------------------------------------------------------------

class WebPostAuthTests(_WebTestCase):

    _VALID = {"diver": "Anna Svensson", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}

    def test_valid_token_returns_204(self):
        status, _ = _post(self._overlay_url, self._VALID, token=_TEST_TOKEN)
        self.assertEqual(status, 204)

    def test_wrong_token_returns_401(self):
        status, _ = _post(self._overlay_url, self._VALID, token="wrong-secret")
        self.assertEqual(status, 401)

    def test_missing_auth_header_returns_401(self):
        data = json.dumps(self._VALID).encode()
        req = urllib.request.Request(
            self._overlay_url, data=data, method="POST",
            headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        self.assertEqual(code, 401)

    def test_empty_bearer_returns_401(self):
        status, _ = _post(self._overlay_url, self._VALID, token="")
        self.assertEqual(status, 401)


# ---------------------------------------------------------------------------
# 2. Validation through the REAL Web.do_POST
# ---------------------------------------------------------------------------

class WebPostValidationTests(_WebTestCase):

    def test_negative_dd_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": -1.0, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_dd_above_max_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 6.0, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_diver_name_too_long_returns_400(self):
        body = {"diver": "X" * 151, "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_rank_zero_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": 42.5, "rank": 0}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_color_without_hash_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None, "color": "ffffff"}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_judge_scores_wrong_count_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None,
                "judge_scores": [7.0, 7.5]}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)


# ---------------------------------------------------------------------------
# 3. dive_info global is updated by real Web.do_POST
# ---------------------------------------------------------------------------

class WebPostDiveInfoUpdateTests(_WebTestCase):
    """
    After a valid POST, the global dive_info in the shared namespace must be
    updated.  This exercises the real `global dive_info; with dive_info_lock:
    dive_info = data` path in Web.do_POST.
    """

    def test_post_updates_dive_info_in_namespace(self):
        body = {"diver": "Erik Lindqvist", "dive": "6245D", "dd": 3.4, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 204)
        di = self._ns["dive_info"]
        self.assertIsNotNone(di, "dive_info must be set after POST")
        self.assertEqual(di["diver"], "Erik Lindqvist")
        self.assertEqual(di["dive"], "6245D")
        self.assertAlmostEqual(di["dd"], 3.4)

    def test_clear_post_nulls_dive_info(self):
        # Set a diver first
        _post(self._overlay_url,
              {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None},
              token=_TEST_TOKEN)
        self.assertIsNotNone(self._ns["dive_info"])
        # Clear
        _post(self._overlay_url,
              {"diver": None, "dive": None, "dd": None, "score": None, "rank": None},
              token=_TEST_TOKEN)
        self.assertIsNone(self._ns["dive_info"]["diver"],
                          "Clear POST must null the diver in dive_info")

    def test_failed_auth_does_not_update_dive_info(self):
        body = {"diver": "Should Not Appear", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token="wrong-token")
        self.assertEqual(status, 401)
        self.assertIsNone(self._ns["dive_info"], "Unauthorized POST must not change dive_info")

    def test_validation_failure_does_not_update_dive_info(self):
        body = {"diver": "Should Not Appear", "dive": "5231D", "dd": 99.9, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)
        self.assertIsNone(self._ns["dive_info"], "Invalid POST must not change dive_info")


# ---------------------------------------------------------------------------
# 4. POST → GET /api/state round-trip (read-after-write consistency)
#
#    GET /api/state must return the posted dive_info immediately after a POST.
#    Fix: Web.do_GET reads dive_info under dive_info_lock and merges the
#    snapshot into the response — no reliance on the main-loop-built status
#    dict, which is replaced on every frame and would lose volatile mutations.
# ---------------------------------------------------------------------------

class WebPostStateCouplingTests(_WebTestCase):
    """
    These tests verify that GET /api/state reflects a just-posted dive_info.
    They route through the REAL Web.do_GET.

    Fix verified here: GET /api/state reads dive_info under dive_info_lock and
    merges it into the response (json.dumps({**status, "dive_info": _di})).
    This is lock-consistent, survives main-loop status rebinds, and removes
    the need for the volatile status["dive_info"] = data mutation in do_POST.
    """

    _BASE = {"diver": "Lina Bergström", "dive": "6245D", "dd": 3.4, "score": None, "rank": None}

    def test_get_state_before_any_post_returns_no_dive_info(self):
        """Without a POST the state must have no dive_info key (or null)."""
        state = _get_state(self._state_url)
        # status starts as {} — dive_info key absent or null is both acceptable
        self.assertIsNone(state.get("dive_info"),
                          "Before any POST, dive_info in state must be absent or null")

    def test_post_then_get_state_reflects_dive_info(self):
        """
        After a valid POST the REAL GET /api/state endpoint must return
        dive_info with the posted diver.

        GET reads dive_info under dive_info_lock and merges into the response,
        so the value is always fresh regardless of main-loop status rebinds.
        """
        code, _ = _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        self.assertEqual(code, 204)

        state = _get_state(self._state_url)
        di = state.get("dive_info")
        self.assertIsNotNone(di,
            "GET /api/state must return dive_info after a valid POST "
            "(fix: add status['dive_info'] = data in Web.do_POST)")
        self.assertEqual(di["diver"], "Lina Bergström")
        self.assertEqual(di["dive"], "6245D")
        self.assertAlmostEqual(di["dd"], 3.4)

    def test_clear_post_nulls_dive_info_in_state(self):
        """After a clear POST, GET /api/state dive_info must have diver=null."""
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        _post(self._overlay_url,
              {"diver": None, "dive": None, "dd": None, "score": None, "rank": None},
              token=_TEST_TOKEN)
        state = _get_state(self._state_url)
        di = state.get("dive_info")
        # After clear, dive_info dict exists but diver is null
        self.assertIsNotNone(di)
        self.assertIsNone(di.get("diver"), "diver must be null after clear POST")

    def test_failed_auth_does_not_alter_state(self):
        """Failed auth POST must not change what GET /api/state returns."""
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        state_before = _get_state(self._state_url).get("dive_info")
        _post(self._overlay_url, {**self._BASE, "diver": "Intruder"}, token="wrong")
        state_after = _get_state(self._state_url).get("dive_info")
        self.assertEqual(
            (state_before or {}).get("diver"),
            (state_after or {}).get("diver"),
        )

    def test_full_payload_round_trips_via_state(self):
        """Extended fields (club/height/judge_scores/score/rank/color) survive POST→state."""
        full = {
            **self._BASE,
            "club": "Västerås SK",
            "height": 10.0,
            "judge_scores": [7.0, 7.5, 7.0],
            "score": 76.50,
            "rank": 2,
            "color": "#ffff00",
        }
        _post(self._overlay_url, full, token=_TEST_TOKEN)
        di = _get_state(self._state_url).get("dive_info")
        self.assertIsNotNone(di)
        self.assertEqual(di.get("club"), "Västerås SK")
        self.assertAlmostEqual(di.get("height"), 10.0)
        self.assertEqual(di.get("judge_scores"), [7.0, 7.5, 7.0])
        self.assertAlmostEqual(di.get("score"), 76.50)
        self.assertEqual(di.get("rank"), 2)
        self.assertEqual(di.get("color"), "#ffff00")


# ---------------------------------------------------------------------------
# 5. GET /api/state structure through REAL Web.do_GET
# ---------------------------------------------------------------------------

class WebGetStateTests(_WebTestCase):
    """
    Verify that GET /api/state routes through real Web.do_GET (urlsplit + parts
    logic) and returns valid JSON.
    """

    def test_get_state_returns_200_with_json(self):
        resp = urllib.request.urlopen(self._state_url)
        self.assertEqual(resp.status, 200)
        ct = resp.headers.get("Content-Type", "")
        self.assertIn("application/json", ct, "state endpoint must return application/json")
        data = json.loads(resp.read())
        self.assertIsInstance(data, dict)

    def test_get_state_with_query_string_still_routes(self):
        """
        Real Web.do_GET uses urlsplit() so path/query are separated.
        GET /api/state?irrelevant=1 must still return 200.
        """
        url = self._state_url + "?irrelevant=1"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
        self.assertIsInstance(data, dict)


# ---------------------------------------------------------------------------
# 6. Status rebind race: main loop replaces the status dict each frame
# ---------------------------------------------------------------------------

class WebStatusRebindRaceTests(_WebTestCase):
    """
    Race condition: `status["dive_info"] = data` in do_POST is volatile.

    The main event loop does `status = {<new frame dict>}` on every frame,
    which REBINDS the global name `status` to a fresh dict.  Any mutation
    do_POST made to the OLD status dict is lost.  GET /api/state must return
    the posted dive_info even after such a rebind.

    Before fix: `status = {}` after rebind → GET returns {} → assertIsNotNone
                fails (no dive_info key).
    After fix:  GET reads `dive_info` directly under `dive_info_lock` and
                merges the snapshot into the response — survives any rebind.
    """

    _BASE = {"diver": "Race Test Diver", "dive": "5231D", "dd": 3.2,
             "score": None, "rank": None}

    def test_get_state_reflects_dive_info_after_main_loop_status_rebind(self):
        """
        POST sets dive_info.  Simulating a main-loop frame rebind (status = {})
        must NOT erase dive_info from GET /api/state.

        RED (before fix): GET returns {} after rebind → fails.
        GREEN (after fix): GET reads dive_info under lock → still returns it.
        """
        code, _ = _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        self.assertEqual(code, 204)

        # Simulate main loop replacing status entirely (new frame, fresh dict,
        # no dive_info key — exactly what happens between frames in production).
        self._ns["status"] = {}

        state = _get_state(self._state_url)
        di = state.get("dive_info")
        self.assertIsNotNone(
            di,
            "GET /api/state must return dive_info even after the main loop "
            "replaces the status dict (fix: GET reads dive_info under "
            "dive_info_lock, not from the volatile status['dive_info'] key)"
        )
        self.assertEqual(di.get("diver"), "Race Test Diver")

    def test_get_state_after_clear_post_and_rebind(self):
        """
        Clear POST leaves dive_info={diver:None,...}.  After main-loop rebind
        GET must still return the cleared dict (not silently drop dive_info).
        """
        # Set a diver
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        # Clear
        _post(self._overlay_url,
              {"diver": None, "dive": None, "dd": None,
               "score": None, "rank": None},
              token=_TEST_TOKEN)

        # Simulate main-loop frame
        self._ns["status"] = {}

        state = _get_state(self._state_url)
        di = state.get("dive_info")
        # dive_info dict should be present (cleared, not absent)
        self.assertIsNotNone(di)
        self.assertIsNone(di.get("diver"))


@unittest.skipUnless(os.environ.get("DIVEFLOW_DIR"), "set DIVEFLOW_DIR to the DiveFlow sender checkout")
class DiveFlowSenderTests(_WebTestCase):
    def test_splash_pending_scored_clear(self):
        script = """
        const assert = require('node:assert/strict');
        const sender = require('./src/hoppdelay-overlay');
        const [url, token] = process.argv.slice(1);
        sender.configure({url, token, timeout: 2000});
        async function send(dive, rank) {
            await sender.push(sender.buildPayload(dive, rank));
            const response = await fetch(new URL('/api/state', url));
            return (await response.json()).dive_info;
        }
        (async () => {
            const dive = {name: 'Åsa', dd: 3.2, height: 0};
            const pending = await send(dive, null);
            assert.equal(pending.diver, dive.name);
            assert.equal(pending.height, 0);
            assert.equal(pending.score, null);
            const scored = await send({...dive, points: 57.6, judge_scores: [5, 6, 7]}, 1);
            assert.equal(scored.score, 57.6);
            assert.equal(scored.rank, 1);
            assert.deepEqual(scored.judge_scores, [5, 6, 7]);
            const cleared = await send(null, null);
            assert.equal(cleared.diver, null);
            assert.equal(cleared.score, null);
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        subprocess.run(["node", "-e", script, self._overlay_url, _TEST_TOKEN],
                       cwd=os.environ["DIVEFLOW_DIR"], check=True, timeout=12)


if __name__ == "__main__":
    unittest.main()
