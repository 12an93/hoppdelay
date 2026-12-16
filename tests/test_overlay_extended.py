"""
RED tests för utökad apply_overlay() med club, height, judge_scores, color.

Testerna extraherar apply_overlay() via AST — ingen GStreamer krävs.
Kör med: /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 -m pytest tests/test_overlay_extended.py -v
"""
import ast
import pathlib
import unittest

source = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
tree = ast.parse(source.read_text())

_node = next(
    (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "apply_overlay"),
    None,
)
if _node is None:
    raise ImportError("apply_overlay() saknas i hoppdelay.py")

_ns: dict = {"hmac": __import__("hmac")}
exec(
    compile(ast.Module(body=[_node], type_ignores=[]), str(source), "exec"),
    _ns,
)
apply_overlay = _ns["apply_overlay"]

TOK = "test-token-min-24-tecken-XY"


def _ok(body):
    data, err = apply_overlay(body, token=TOK, configured_token=TOK)
    assert err is None, f"Oväntat fel: {err}"
    return data


def _bad(body):
    data, err = apply_overlay(body, token=TOK, configured_token=TOK)
    assert err is not None, "Förväntade fel men fick inget"
    return err


BASE = {"diver": "Anna Svensson", "dive": "5231D", "dd": 3.2, "score": None, "rank": None}


class ClubTests(unittest.TestCase):
    def test_club_accepted(self):
        data = _ok({**BASE, "club": "IK Simhopp"})
        self.assertEqual(data["club"], "IK Simhopp")

    def test_club_too_long_rejected(self):
        _bad({**BASE, "club": "X" * 101})

    def test_club_absent_gives_none(self):
        data = _ok({**BASE})
        self.assertIsNone(data.get("club"))

    def test_club_none_accepted(self):
        data = _ok({**BASE, "club": None})
        self.assertIsNone(data["club"])

    def test_club_non_string_rejected(self):
        _bad({**BASE, "club": 42})


class HeightTests(unittest.TestCase):
    def test_height_accepted_7_5(self):
        data = _ok({**BASE, "height": 7.5})
        self.assertAlmostEqual(data["height"], 7.5)

    def test_splash_height_zero(self):
        self.assertEqual(_ok({**BASE, "height": 0})["height"], 0)

    def test_height_bool_rejected(self):
        _bad({**BASE, "height": True})

    def test_height_negative_rejected(self):
        _bad({**BASE, "height": -1.0})

    def test_height_above_30_rejected(self):
        _bad({**BASE, "height": 31.0})

    def test_height_absent_gives_none(self):
        data = _ok({**BASE})
        self.assertIsNone(data.get("height"))

    def test_height_none_accepted(self):
        data = _ok({**BASE, "height": None})
        self.assertIsNone(data["height"])

    def test_height_non_numeric_rejected(self):
        _bad({**BASE, "height": "10m"})


class JudgeScoresTests(unittest.TestCase):
    def test_judge_scores_three_valid(self):
        data = _ok({**BASE, "judge_scores": [7.0, 7.5, 7.0]})
        self.assertEqual(data["judge_scores"], [7.0, 7.5, 7.0])

    def test_judge_scores_absent_gives_none(self):
        data = _ok({**BASE})
        self.assertIsNone(data.get("judge_scores"))

    def test_judge_scores_none_accepted(self):
        data = _ok({**BASE, "judge_scores": None})
        self.assertIsNone(data["judge_scores"])

    def test_judge_scores_wrong_count_two_rejected(self):
        _bad({**BASE, "judge_scores": [7.0, 7.5]})

    def test_judge_scores_wrong_count_four_rejected(self):
        _bad({**BASE, "judge_scores": [7.0, 7.5, 7.0, 6.5]})

    def test_judge_scores_above_10_rejected(self):
        _bad({**BASE, "judge_scores": [7.0, 10.1, 7.0]})

    def test_judge_scores_negative_rejected(self):
        _bad({**BASE, "judge_scores": [-1.0, 7.5, 7.0]})

    def test_judge_scores_non_list_rejected(self):
        _bad({**BASE, "judge_scores": "7.0,7.5,7.0"})

    def test_judge_scores_non_numeric_element_rejected(self):
        _bad({**BASE, "judge_scores": [7.0, "sju", 7.0]})

    def test_judge_scores_exactly_zero_accepted(self):
        data = _ok({**BASE, "judge_scores": [0.0, 0.0, 0.0]})
        self.assertEqual(data["judge_scores"], [0.0, 0.0, 0.0])

    def test_judge_scores_exactly_10_accepted(self):
        data = _ok({**BASE, "judge_scores": [10.0, 10.0, 10.0]})
        self.assertEqual(data["judge_scores"], [10.0, 10.0, 10.0])


class ColorTests(unittest.TestCase):
    def test_color_absent_gives_white_default(self):
        data = _ok({**BASE})
        self.assertEqual(data.get("color", "#ffffff"), "#ffffff")

    def test_color_white_accepted(self):
        data = _ok({**BASE, "color": "#ffffff"})
        self.assertEqual(data["color"], "#ffffff")

    def test_color_yellow_accepted(self):
        data = _ok({**BASE, "color": "#ffff00"})
        self.assertEqual(data["color"], "#ffff00")

    def test_color_uppercase_normalized(self):
        data = _ok({**BASE, "color": "#FFFFFF"})
        self.assertEqual(data["color"].lower(), "#ffffff")

    def test_color_invalid_no_hash_rejected(self):
        _bad({**BASE, "color": "ffffff"})

    def test_color_invalid_too_short_rejected(self):
        _bad({**BASE, "color": "#fff"})

    def test_color_invalid_non_hex_rejected(self):
        _bad({**BASE, "color": "#gggggg"})

    def test_color_non_string_rejected(self):
        _bad({**BASE, "color": 0xFFFFFF})

    def test_color_none_gives_white_default(self):
        data = _ok({**BASE, "color": None})
        self.assertEqual(data.get("color", "#ffffff"), "#ffffff")


class ClearPayloadTests(unittest.TestCase):
    """diver=None rensar alltid overlay — utökade fält ska ignoreras."""

    def test_clear_ignores_extended_fields(self):
        body = {"diver": None, "dive": None, "dd": None, "score": None, "rank": None,
                "club": "IK", "height": 7.5, "judge_scores": [7.0, 7.5, 7.0], "color": "#ff0000"}
        data, err = apply_overlay(body, token=TOK, configured_token=TOK)
        self.assertIsNone(err)
        self.assertIsNone(data["diver"])


if __name__ == "__main__":
    unittest.main()
