"""
RED tests for HoppDelay /api/overlay endpoint.

Contract: DiveFlow POSTs current dive info (diver name, dive code, DD, score, rank)
to HoppDelay. HoppDelay stores it as `dive_info` and includes it in GET /api/state.
Auth: Bearer token from env var HOPPDELAY_OVERLAY_TOKEN.

These tests run in isolation (no camera, no GStreamer) using the apply_overlay()
helper extracted from hoppdelay.py via AST.
"""
import ast
import pathlib
import types
import unittest

# ---------------------------------------------------------------------------
# Minimal stubs so the AST-extracted function compiles without GStreamer/evdev
# ---------------------------------------------------------------------------
source = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
tree = ast.parse(source.read_text())

# Extract only the apply_overlay function node
_node = next(
    (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "apply_overlay"),
    None,
)
if _node is None:
    raise ImportError(
        "apply_overlay() not found in hoppdelay.py – implement it before running tests"
    )

_ns: dict = {"hmac": __import__("hmac")}
exec(
    compile(ast.Module(body=[_node], type_ignores=[]), str(source), "exec"),
    _ns,
)
apply_overlay = _ns["apply_overlay"]


class OverlayAuthTests(unittest.TestCase):
    def test_valid_token_and_body_returns_data(self):
        body = {"diver": "Anna Svensson", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        data, err = apply_overlay(body, token="secret", configured_token="secret")
        self.assertIsNone(err)
        self.assertEqual(data["diver"], "Anna Svensson")
        self.assertEqual(data["dive"], "5231D")
        self.assertAlmostEqual(data["dd"], 3.2)
        self.assertIsNone(data["score"])
        self.assertIsNone(data["rank"])

    def test_wrong_token_returns_unauthorized(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        data, err = apply_overlay(body, token="wrong", configured_token="secret")
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized")

    def test_missing_token_returns_unauthorized(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        data, err = apply_overlay(body, token="", configured_token="secret")
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized")

    def test_no_configured_token_always_unauthorized(self):
        body = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}
        data, err = apply_overlay(body, token="anything", configured_token="")
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized")


class OverlayValidationTests(unittest.TestCase):
    def _ok(self, body):
        data, err = apply_overlay(body, token="tok", configured_token="tok")
        self.assertIsNone(err, f"unexpected error: {err}")
        return data

    def _bad(self, body):
        data, err = apply_overlay(body, token="tok", configured_token="tok")
        self.assertIsNotNone(err, "expected validation error but got none")

    def test_diver_name_too_long_rejected(self):
        self._bad({"diver": "A" * 151, "dive": "5231D", "dd": 3.2, "score": None, "rank": None})

    def test_dive_code_too_long_rejected(self):
        self._bad({"diver": "Anna", "dive": "X" * 20, "dd": 3.2, "score": None, "rank": None})

    def test_dd_negative_rejected(self):
        self._bad({"diver": "Anna", "dive": "5231D", "dd": -1.0, "score": None, "rank": None})

    def test_dd_above_maximum_rejected(self):
        self._bad({"diver": "Anna", "dive": "5231D", "dd": 6.0, "score": None, "rank": None})

    def test_score_negative_rejected(self):
        self._bad({"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": -1.0, "rank": None})

    def test_score_above_maximum_rejected(self):
        # 3 judges * 10 * DD 5.0 = 150, plus margin; cap at 160
        self._bad({"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": 200.0, "rank": None})

    def test_rank_zero_rejected(self):
        self._bad({"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": 42.0, "rank": 0})

    def test_rank_negative_rejected(self):
        self._bad({"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": 42.0, "rank": -1})

    def test_null_diver_clears_all(self):
        """Empty body (all None) is valid: clears the overlay."""
        data = self._ok({"diver": None, "dive": None, "dd": None, "score": None, "rank": None})
        self.assertIsNone(data["diver"])

    def test_valid_with_score_and_rank(self):
        data = self._ok({"diver": "Anna Svensson", "dive": "5231D", "dd": 3.2, "score": 42.5, "rank": 1})
        self.assertAlmostEqual(data["score"], 42.5)
        self.assertEqual(data["rank"], 1)

    def test_missing_field_rejected(self):
        # dd is required (unless diver is None)
        self._bad({"diver": "Anna", "dive": "5231D"})


class OverlayTokenSecurityTests(unittest.TestCase):
    """
    Token comparison must reject prefix, extension, and wrong-length tokens.

    The XOR-loop implementation alone is insufficient:
      zip(long_token, short_prefix) stops early → diff=0 → false acceptance.
    The len() guard prevents that but leaks token length via timing.
    hmac.compare_digest() fixes both issues atomically.

    These tests document the correctness requirements; timing safety is a code
    property verified by review (not feasible to assert deterministically).
    """

    _TOKEN = "correct-token-for-security-tests-77"
    _BODY = {"diver": "Anna", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}

    def test_prefix_token_is_rejected(self):
        """
        A token that is a prefix of the valid token must be rejected.

        The XOR loop alone would ACCEPT this: zip() stops at the shorter
        string so diff remains 0.  Correct implementations must reject it.

        RED if apply_overlay uses bare zip() without a len guard or
        hmac.compare_digest.
        """
        import hmac as _hmac
        prefix = self._TOKEN[:len(self._TOKEN) // 2]
        # Prove the XOR-loop-alone vulnerability exists:
        ct = self._TOKEN.encode()
        tt = prefix.encode()
        diff = 0
        for a, b in zip(ct, tt):
            diff |= a ^ b
        self.assertEqual(
            diff, 0,
            "XOR loop alone would accept a prefix token — "
            "confirms hmac.compare_digest is required"
        )
        # apply_overlay must still reject it
        data, err = apply_overlay(self._BODY, token=prefix, configured_token=self._TOKEN)
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized",
                         "apply_overlay must reject a prefix token "
                         "(XOR loop alone silently accepts it)")

    def test_extension_token_is_rejected(self):
        """A token that has the valid token as a prefix must be rejected."""
        extended = self._TOKEN + "extra-bytes"
        data, err = apply_overlay(self._BODY, token=extended, configured_token=self._TOKEN)
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized")

    def test_same_length_wrong_token_rejected(self):
        """A same-length but wrong token must be rejected."""
        wrong = "X" * len(self._TOKEN)
        data, err = apply_overlay(self._BODY, token=wrong, configured_token=self._TOKEN)
        self.assertIsNone(data)
        self.assertEqual(err, "unauthorized")

    def test_valid_token_accepted(self):
        """Sanity: the correct token must still work after any security fix."""
        data, err = apply_overlay(self._BODY, token=self._TOKEN, configured_token=self._TOKEN)
        self.assertIsNone(err)
        self.assertIsNotNone(data)


if __name__ == "__main__":
    unittest.main()
