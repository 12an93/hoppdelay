"""
HTTP receiver integration tests for HoppDelay /api/overlay endpoint.

Scope: apply_overlay() and draw_competition_overlay() extracted via AST; a
hand-rolled _Handler that re-implements the /api/overlay and /api/state routes.
This does NOT exercise the production Web.do_POST routing path, the outer
except (ValueError, ...) at ~line 1853, or routing order. Use test_web_handler.py
for real-Web-class routing coverage.

What is covered:
  - POST /api/overlay → 204 / 401 / 400 (via _Handler reimplementation)
  - GET /api/state    → {"dive_info": ...}
  - POST → state → draw_competition_overlay() render pipeline

A minimal test HTTP server is spun up in-process (no GStreamer, no camera).
apply_overlay() and draw_competition_overlay() are extracted from hoppdelay.py
via AST so the test has zero external dependencies beyond opencv-python.

Run with:
  /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
      -m pytest tests/test_http_receiver.py -v
"""
import ast
import http.server
import json
import pathlib
import threading
import unittest
import urllib.error
import urllib.request

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# AST extraction — apply_overlay and draw_competition_overlay from hoppdelay.py
# ---------------------------------------------------------------------------
_SOURCE = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree = ast.parse(_SOURCE.read_text())

_WANT = {"apply_overlay", "draw_competition_overlay", "put_text", "should_show_status_text"}
_nodes = {
    n.name: n
    for n in _tree.body
    if isinstance(n, ast.FunctionDef) and n.name in _WANT
}
for _fn in ("apply_overlay", "draw_competition_overlay", "put_text"):
    if _fn not in _nodes:
        raise ImportError(f"{_fn}() not found in hoppdelay.py – implement it before running tests")

_ns: dict = {"cv2": cv2, "np": np, "hmac": __import__("hmac")}
for _name in ("put_text", "should_show_status_text", "draw_competition_overlay", "apply_overlay"):
    if _name not in _nodes:
        continue
    exec(
        compile(
            ast.Module(body=[_nodes[_name]], type_ignores=[]),
            str(_SOURCE),
            "exec",
        ),
        _ns,
    )

apply_overlay = _ns["apply_overlay"]
draw_competition_overlay = _ns["draw_competition_overlay"]

# ---------------------------------------------------------------------------
# Minimal test HTTP server — mirrors the production /api/overlay handler
# ---------------------------------------------------------------------------
_TEST_TOKEN = "hoppdelay-integration-test-token-X7"


def _make_test_server(token: str) -> tuple[http.server.HTTPServer, dict]:
    """Spin up a test HTTPServer on 127.0.0.1:<OS-assigned port>.

    Returns (server, shared_state) where shared_state["dive_info"] is
    updated by POST /api/overlay and read by GET /api/state.
    The server must be shut down with server.shutdown() after use.
    """
    shared: dict = {"dive_info": None}
    lock = threading.Lock()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass  # silence server output during tests

        def _reply(self, code: int, body: bytes = b"", ctype: str = "text/plain") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.strip("/") == "api/overlay":
                # Token from Authorization header — mirrors production exactly
                auth = self.headers.get("Authorization", "")
                tok = auth.removeprefix("Bearer ").strip()
                cl = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(min(cl, 65536)) if cl else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except (ValueError, TypeError):
                    return self._reply(400)
                data, err = apply_overlay(body, token=tok, configured_token=token)
                if err == "unauthorized":
                    return self._reply(401)
                if err:
                    return self._reply(400)
                with lock:
                    shared["dive_info"] = data
                return self._reply(204)
            self._reply(404)

        def do_GET(self):
            if self.path.strip("/") == "api/state":
                with lock:
                    payload = json.dumps({"dive_info": shared["dive_info"]}).encode()
                return self._reply(200, payload, "application/json")
            self._reply(404)

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    return srv, shared


def _post(url: str, body: dict, token: str | None = None) -> tuple[int, bytes]:
    """POST JSON to url. Returns (status_code, response_body)."""
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
    )
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _get_state(url: str) -> dict:
    """GET /api/state → parsed JSON dict."""
    with urllib.request.urlopen(url) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# Base class: starts one server per test class, resets dive_info each test
# ---------------------------------------------------------------------------
class _ServerTestCase(unittest.TestCase):
    _srv: http.server.HTTPServer
    _shared: dict
    _overlay_url: str
    _state_url: str
    _thread: threading.Thread

    @classmethod
    def setUpClass(cls):
        cls._srv, cls._shared = _make_test_server(_TEST_TOKEN)
        addr = cls._srv.server_address
        base = f"http://{addr[0]}:{addr[1]}"
        cls._overlay_url = f"{base}/api/overlay"
        cls._state_url = f"{base}/api/state"
        cls._thread = threading.Thread(target=cls._srv.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls._srv.shutdown()

    def setUp(self):
        """Reset state before every test so tests are independent."""
        self._shared["dive_info"] = None


# ---------------------------------------------------------------------------
# 1. HTTP authentication tests
# ---------------------------------------------------------------------------
class HttpAuthTests(_ServerTestCase):
    _VALID_BODY = {
        "diver": "Anna Svensson",
        "dive": "5231D",
        "dd": 3.2,
        "score": None,
        "rank": None,
    }

    def test_valid_token_returns_204(self):
        status, _ = _post(self._overlay_url, self._VALID_BODY, token=_TEST_TOKEN)
        self.assertEqual(status, 204, "Valid token should return 204")

    def test_wrong_token_returns_401(self):
        status, _ = _post(self._overlay_url, self._VALID_BODY, token="wrong-token")
        self.assertEqual(status, 401, "Wrong token should return 401")

    def test_missing_token_returns_401(self):
        # No Authorization header
        data = json.dumps(self._VALID_BODY).encode()
        req = urllib.request.Request(
            self._overlay_url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        self.assertEqual(status, 401, "Missing Authorization should return 401")

    def test_empty_bearer_returns_401(self):
        status, _ = _post(self._overlay_url, self._VALID_BODY, token="")
        self.assertEqual(status, 401, "Empty token should return 401")


# ---------------------------------------------------------------------------
# 2. HTTP validation error tests
# ---------------------------------------------------------------------------
class HttpValidationTests(_ServerTestCase):

    def test_invalid_dd_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": -1.0, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_invalid_dd_above_max_returns_400(self):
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

    def test_invalid_color_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None, "color": "ffffff"}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)

    def test_invalid_judge_scores_wrong_count_returns_400(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None, "judge_scores": [7.0, 7.5]}
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)


# ---------------------------------------------------------------------------
# 3. State integration: POST sets dive_info visible via GET /api/state
# ---------------------------------------------------------------------------
class HttpStateIntegrationTests(_ServerTestCase):
    _BASE = {
        "diver": "Erik Lindqvist",
        "dive": "6245D",
        "dd": 3.4,
        "score": None,
        "rank": None,
    }

    def test_initial_state_has_null_dive_info(self):
        state = _get_state(self._state_url)
        self.assertIsNone(state["dive_info"], "Initial state must have dive_info=null")

    def test_post_sets_dive_info_visible_in_get(self):
        status, _ = _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        self.assertEqual(status, 204)
        state = _get_state(self._state_url)
        di = state["dive_info"]
        self.assertIsNotNone(di)
        self.assertEqual(di["diver"], "Erik Lindqvist")
        self.assertEqual(di["dive"], "6245D")
        self.assertAlmostEqual(di["dd"], 3.4)
        self.assertIsNone(di["score"])

    def test_post_full_payload_state_all_fields(self):
        body = {
            **self._BASE,
            "club": "Västerås SK",
            "height": 10.0,
            "judge_scores": [7.0, 7.5, 7.0],
            "score": 76.50,
            "rank": 2,
            "color": "#ffff00",
        }
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 204)
        di = _get_state(self._state_url)["dive_info"]
        self.assertEqual(di["club"], "Västerås SK")
        self.assertAlmostEqual(di["height"], 10.0)
        self.assertEqual(di["judge_scores"], [7.0, 7.5, 7.0])
        self.assertAlmostEqual(di["score"], 76.50)
        self.assertEqual(di["rank"], 2)
        self.assertEqual(di["color"], "#ffff00")

    def test_clear_payload_nulls_state(self):
        # First set a diver
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        self.assertIsNotNone(_get_state(self._state_url)["dive_info"]["diver"])
        # Then clear
        clear = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None}
        status, _ = _post(self._overlay_url, clear, token=_TEST_TOKEN)
        self.assertEqual(status, 204)
        di = _get_state(self._state_url)["dive_info"]
        self.assertIsNotNone(di)       # dict was written
        self.assertIsNone(di["diver"]) # but diver is cleared

    def test_failed_auth_does_not_change_state(self):
        # Set a known diver
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        di_before = _get_state(self._state_url)["dive_info"]
        # Attempt overwrite with wrong token
        new_body = {**self._BASE, "diver": "Intruder"}
        status, _ = _post(self._overlay_url, new_body, token="bad-token")
        self.assertEqual(status, 401)
        # State must be unchanged
        di_after = _get_state(self._state_url)["dive_info"]
        self.assertEqual(di_before["diver"], di_after["diver"])

    def test_validation_failure_does_not_change_state(self):
        _post(self._overlay_url, self._BASE, token=_TEST_TOKEN)
        di_before = _get_state(self._state_url)["dive_info"]
        bad_body = {**self._BASE, "dd": 99.9}  # invalid
        status, _ = _post(self._overlay_url, bad_body, token=_TEST_TOKEN)
        self.assertEqual(status, 400)
        di_after = _get_state(self._state_url)["dive_info"]
        self.assertEqual(di_before["diver"], di_after["diver"])


# ---------------------------------------------------------------------------
# 4. Concurrent safety: parallel POSTs must not corrupt state
# ---------------------------------------------------------------------------
class HttpConcurrencyTests(_ServerTestCase):

    def test_concurrent_posts_all_accepted(self):
        """20 parallel POST requests — all must get 204 and state must be valid after."""
        results = []
        lock = threading.Lock()

        def _worker(i):
            body = {
                "diver": f"Diver {i}",
                "dive": "5231D",
                "dd": 3.0,
                "score": None,
                "rank": None,
            }
            code, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
            with lock:
                results.append(code)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(len(results), 20, "All threads must complete")
        self.assertTrue(all(c == 204 for c in results), f"Non-204 codes: {set(results)}")

        # State must be a valid non-corrupted dict
        di = _get_state(self._state_url)["dive_info"]
        self.assertIsNotNone(di)
        self.assertIsInstance(di.get("diver"), str, "dive_info.diver must be a string after concurrent writes")


# ---------------------------------------------------------------------------
# 5. Render-pipeline integration: POST → state → draw_competition_overlay
# ---------------------------------------------------------------------------
class RenderPipelineIntegrationTests(_ServerTestCase):
    """
    End-to-end: POST dive info over HTTP → retrieve from state → render
    onto a synthetic canvas using draw_competition_overlay().

    No camera, no GStreamer — canvas is a np.zeros black frame.
    Verifies that the HTTP→state→render chain produces meaningful output.
    """

    def _blank(self, h=720, w=1280):
        return np.zeros((h, w, 3), np.uint8)

    def test_phase1_pipeline_renders_pixels(self):
        """POST phase-1 info (no scores) → render → canvas has pixels."""
        body = {
            "diver": "Lina Bergström",
            "dive": "6245D",
            "dd": 3.4,
            "score": None,
            "rank": None,
            "club": "Hellas",
            "height": 7.5,
            "color": "#ffffff",
        }
        status, _ = _post(self._overlay_url, body, token=_TEST_TOKEN)
        self.assertEqual(status, 204)

        di = _get_state(self._state_url)["dive_info"]
        self.assertIsNotNone(di)

        canvas = self._blank()
        draw_competition_overlay(canvas, di)
        nonzero = int(np.count_nonzero(canvas))
        self.assertGreater(nonzero, 200,
                           f"Phase-1 render must produce pixels on canvas (got nonzero={nonzero})")

    def test_phase2_pipeline_renders_more_than_phase1(self):
        """POST phase-2 info (with scores) renders MORE than phase-1."""
        base = {"diver": "Lina Bergström", "dive": "6245D", "dd": 3.4,
                "score": None, "rank": None, "color": "#ffffff"}
        full = {**base, "score": 76.50, "rank": 1, "judge_scores": [7.0, 7.5, 7.0]}

        # Phase 1
        _post(self._overlay_url, base, token=_TEST_TOKEN)
        di1 = _get_state(self._state_url)["dive_info"]
        c1 = self._blank()
        draw_competition_overlay(c1, di1)

        # Phase 2
        _post(self._overlay_url, full, token=_TEST_TOKEN)
        di2 = _get_state(self._state_url)["dive_info"]
        c2 = self._blank()
        draw_competition_overlay(c2, di2)

        nz1 = int(np.count_nonzero(c1))
        nz2 = int(np.count_nonzero(c2))
        self.assertGreater(nz2, nz1,
                           f"Phase-2 render must have more pixels than phase-1 ({nz2} vs {nz1})")

    def test_clear_pipeline_renders_nothing(self):
        """POST clear → retrieve cleared state → canvas untouched by draw_competition_overlay."""
        # Set a diver first
        _post(self._overlay_url, {"diver": "X", "dive": "5231D", "dd": 3.0, "score": None, "rank": None},
              token=_TEST_TOKEN)
        # Clear
        _post(self._overlay_url, {"diver": None, "dive": None, "dd": None, "score": None, "rank": None},
              token=_TEST_TOKEN)

        di = _get_state(self._state_url)["dive_info"]
        canvas = self._blank()
        before = canvas.copy()
        draw_competition_overlay(canvas, di)
        np.testing.assert_array_equal(canvas, before,
                                      err_msg="Cleared state must produce no pixels on canvas")

    def test_yellow_color_round_trips_to_canvas(self):
        """Color #ffff00 posted via HTTP reaches the canvas as yellow pixels."""
        body = {
            "diver": "Per Åberg",
            "dive": "5231D",
            "dd": 3.2,
            "score": None,
            "rank": None,
            "color": "#ffff00",
        }
        _post(self._overlay_url, body, token=_TEST_TOKEN)
        di = _get_state(self._state_url)["dive_info"]
        self.assertEqual(di.get("color"), "#ffff00",
                         "Color must survive HTTP POST → state round trip")

        canvas = self._blank()
        draw_competition_overlay(canvas, di)
        roi = canvas[:200, :400, :]
        bright = roi.reshape(-1, 3)[np.any(roi.reshape(-1, 3) > 100, axis=1)]
        self.assertGreater(len(bright), 0, "No bright pixels found for yellow overlay")
        avg = bright.mean(axis=0)  # BGR
        # Yellow: B low, G and R both high → avg[0] < avg[1]
        self.assertLess(float(avg[0]), float(avg[1]),
                        f"Expected yellow (G>B), got BGR avg={avg}")

    def test_all_extended_fields_round_trip(self):
        """Full payload with club/height/judge_scores/score/rank/color round-trips correctly."""
        body = {
            "diver": "Maja Eriksson",
            "dive": "6245D",
            "dd": 3.6,
            "club": "Uppsala Sim",
            "height": 10.0,
            "judge_scores": [8.0, 8.5, 8.0],
            "score": 87.12,
            "rank": 1,
            "color": "#ff4400",
        }
        _post(self._overlay_url, body, token=_TEST_TOKEN)
        di = _get_state(self._state_url)["dive_info"]
        self.assertEqual(di["diver"], "Maja Eriksson")
        self.assertEqual(di["club"], "Uppsala Sim")
        self.assertAlmostEqual(di["height"], 10.0)
        self.assertEqual(di["judge_scores"], [8.0, 8.5, 8.0])
        self.assertAlmostEqual(di["score"], 87.12)
        self.assertEqual(di["rank"], 1)
        self.assertEqual(di["color"], "#ff4400")

        # Also render to canvas — must produce pixels
        canvas = self._blank()
        draw_competition_overlay(canvas, di)
        self.assertGreater(int(np.count_nonzero(canvas)), 200,
                           "Full-payload render must produce pixels on canvas")


if __name__ == "__main__":
    unittest.main()
