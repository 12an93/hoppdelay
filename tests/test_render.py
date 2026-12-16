"""
RED tests för draw_competition_overlay() — ritar scoreboard-overlay på canvas.

Extraherar draw_competition_overlay() och put_text() via AST utan att
importera hela hoppdelay.py (undviker GStreamer, evdev, kameror).

Kör med: /root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 -m pytest tests/test_render.py -v
"""
import ast
import pathlib
import types
import unittest

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# Extrahera draw_competition_overlay och put_text via AST
# ---------------------------------------------------------------------------
SOURCE = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree = ast.parse(SOURCE.read_text())

_WANT = {"draw_competition_overlay", "put_text", "should_show_status_text"}
_extracted = {
    n.name: n
    for n in _tree.body
    if isinstance(n, ast.FunctionDef) and n.name in _WANT
}

for fn in ("draw_competition_overlay", "put_text"):
    if fn not in _extracted:
        raise ImportError(
            f"{fn}() saknas i hoppdelay.py – implementera den innan tester körs"
        )

_ns: dict = {"cv2": cv2, "np": np}
# Extract should_show_status_text if present (may be absent before implementation → RED)
_sst_node = _extracted.get("should_show_status_text")
if _sst_node is not None:
    exec(
        compile(
            ast.Module(body=[_sst_node], type_ignores=[]),
            str(SOURCE),
            "exec",
        ),
        _ns,
    )
    should_show_status_text = _ns["should_show_status_text"]
else:
    should_show_status_text = None  # will cause AttributeError in tests → RED

for name in ("put_text", "draw_competition_overlay"):
    exec(
        compile(
            ast.Module(body=[_extracted[name]], type_ignores=[]),
            str(SOURCE),
            "exec",
        ),
        _ns,
    )

draw_competition_overlay = _ns["draw_competition_overlay"]
put_text = _ns["put_text"]


def blank(h=720, w=1280):
    """Svart BGR-canvas."""
    return np.zeros((h, w, 3), np.uint8)


DIVE_INFO_BASIC = {
    "diver": "Anna Svensson",
    "club": "IK Simhopp",
    "dive": "5231D",
    "dd": 3.2,
    "height": 7.5,
    "score": None,
    "judge_scores": None,
    "rank": None,
    "color": "#ffffff",
}

DIVE_INFO_WITH_SCORES = {
    **DIVE_INFO_BASIC,
    "score": 73.00,
    "judge_scores": [7.0, 7.5, 7.0],
    "rank": 1,
}


class RenderNoneTests(unittest.TestCase):
    """dive_info=None ska vara en no-op."""

    def test_none_does_not_modify_canvas(self):
        canvas = blank()
        before = canvas.copy()
        draw_competition_overlay(canvas, None)
        np.testing.assert_array_equal(canvas, before, err_msg="Canvas ändrades av None-info")

    def test_clear_dict_does_not_modify_canvas(self):
        """diver=None i dict = rensa overlay → canvas oförändrat."""
        canvas = blank()
        before = canvas.copy()
        draw_competition_overlay(canvas, {"diver": None, "dive": None, "dd": None,
                                          "score": None, "rank": None, "club": None,
                                          "height": None, "judge_scores": None, "color": None})
        np.testing.assert_array_equal(canvas, before, err_msg="Canvas ändrades av clear-dict")


class RenderPresenceTests(unittest.TestCase):
    """Verifierar att pixlar faktiskt ändras när overlay ritas."""

    def test_draws_something_on_canvas(self):
        canvas = blank()
        draw_competition_overlay(canvas, DIVE_INFO_BASIC)
        # Minst 100 icke-svarta pixlar förväntas
        nonzero = np.count_nonzero(canvas)
        self.assertGreater(nonzero, 100, f"Overlay verkar inte rita något (nonzero={nonzero})")

    def test_draws_in_top_area(self):
        """Scoreboard ska vara i övre delen av bilden."""
        canvas = blank()
        draw_competition_overlay(canvas, DIVE_INFO_BASIC)
        top_half = canvas[:360, :, :]
        bottom_half = canvas[360:, :, :]
        top_nonzero = np.count_nonzero(top_half)
        bottom_nonzero = np.count_nonzero(bottom_half)
        self.assertGreater(top_nonzero, bottom_nonzero,
                           "Overlay ska ritas i övre halvan, inte undre")


class RenderColorTests(unittest.TestCase):
    """Textfärgen ska följa color-fältet (konverterat från #rrggbb → BGR)."""

    def _dominant_color_in_overlay(self, canvas):
        """Hämtar den vanligaste icke-svarta pixeln i övre vänstra quadrant."""
        roi = canvas[:200, :400, :]
        pixels = roi.reshape(-1, 3)
        bright = pixels[np.any(pixels > 100, axis=1)]
        if len(bright) == 0:
            return None
        # Medelvärde av ljusa pixlar
        return bright.mean(axis=0)

    def test_white_color_produces_bright_pixels(self):
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "color": "#ffffff"}
        draw_competition_overlay(canvas, info)
        avg = self._dominant_color_in_overlay(canvas)
        self.assertIsNotNone(avg, "Inga ljusa pixlar hittades")
        # Vit → alla kanaler ska vara höga
        self.assertGreater(avg.mean(), 100, f"Förväntade ljus färg, fick medel={avg}")

    def test_yellow_color_produces_yellow_pixels(self):
        """#ffff00 → BGR=(0,255,255) → gröna+blå kanaler ska vara lägre än röd+grön."""
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "color": "#ffff00"}
        draw_competition_overlay(canvas, info)
        roi = canvas[:200, :400, :]
        bright = roi.reshape(-1, 3)[np.any(roi.reshape(-1, 3) > 100, axis=1)]
        if len(bright) == 0:
            self.fail("Inga ljusa pixlar hittades för gult test")
        avg = bright.mean(axis=0)  # BGR
        # Gult i BGR: B~0, G~255, R~255 → R och G ska dominera, B ska vara lägst
        self.assertLess(float(avg[0]), float(avg[1]),
                        f"Blå kanal ({avg[0]:.0f}) bör vara lägre än grön ({avg[1]:.0f}) för gult")

    def test_red_color_produces_red_pixels(self):
        """#ff0000 → BGR=(0,0,255) → röd (B-kanal i OpenCV är låg, R-kanal hög)."""
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "color": "#ff0000"}
        draw_competition_overlay(canvas, info)
        roi = canvas[:200, :400, :]
        bright = roi.reshape(-1, 3)[np.any(roi.reshape(-1, 3) > 100, axis=1)]
        if len(bright) == 0:
            self.fail("Inga ljusa pixlar hittades för rött test")
        avg = bright.mean(axis=0)  # BGR: index 2 = R
        self.assertGreater(float(avg[2]), float(avg[0]),
                           f"Röd kanal ({avg[2]:.0f}) bör dominera över blå ({avg[0]:.0f})")


class RenderPhaseTests(unittest.TestCase):
    """Fas 1 (ingen domarpoäng): visa namn/klubb/hopp. Fas 2: lägg till domarpoäng."""

    def _canvas_pixels_changed(self, info):
        canvas = blank()
        draw_competition_overlay(canvas, info)
        return canvas

    def test_basic_info_renders(self):
        canvas = self._canvas_pixels_changed(DIVE_INFO_BASIC)
        self.assertGreater(np.count_nonzero(canvas), 100)

    def test_scores_phase_adds_more_content(self):
        """Med domarpoäng ska mer av canvasen vara ifylld (fler rader)."""
        c1 = self._canvas_pixels_changed(DIVE_INFO_BASIC)
        c2 = self._canvas_pixels_changed(DIVE_INFO_WITH_SCORES)
        nz1 = np.count_nonzero(c1)
        nz2 = np.count_nonzero(c2)
        self.assertGreater(nz2, nz1,
                           f"Fas 2 (med poäng) bör ha fler icke-svarta pixlar än fas 1 "
                           f"({nz2} vs {nz1})")

    def test_no_premature_scores_in_phase1(self):
        """
        Fas 1: judge_scores=None → inga domarpoäng ska visas.
        Vi jämför fas1-canvas med fas2 och bekräftar att fas1 har FÄRRE pixlar.
        """
        c_phase1 = self._canvas_pixels_changed(DIVE_INFO_BASIC)
        c_phase2 = self._canvas_pixels_changed(DIVE_INFO_WITH_SCORES)
        # Fas 1 ska vara strikt lättare (mindre pixelinnehåll)
        self.assertLess(np.count_nonzero(c_phase1), np.count_nonzero(c_phase2),
                        "Fas 1 ska ha färre pixlar än fas 2 (domarpoäng inte förtidigt)")


class RenderMissingDataTests(unittest.TestCase):
    """Saknade valfria fält ska inte orsaka kraschar."""

    def test_no_club_does_not_crash(self):
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "club": None}
        draw_competition_overlay(canvas, info)  # ska inte krascha
        self.assertGreater(np.count_nonzero(canvas), 50)

    def test_no_height_does_not_crash(self):
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "height": None}
        draw_competition_overlay(canvas, info)
        self.assertGreater(np.count_nonzero(canvas), 50)

    def test_no_color_uses_default(self):
        canvas = blank()
        info = {k: v for k, v in DIVE_INFO_BASIC.items() if k != "color"}
        draw_competition_overlay(canvas, info)
        self.assertGreater(np.count_nonzero(canvas), 50)

    def test_partial_judge_scores_phase1(self):
        """judge_scores=None med score=None → fas 1, inget kraschar."""
        canvas = blank()
        info = {**DIVE_INFO_BASIC, "judge_scores": None, "score": None}
        draw_competition_overlay(canvas, info)
        self.assertGreater(np.count_nonzero(canvas), 50)


class StatusTextSuppressionTests(unittest.TestCase):
    """should_show_status_text(di) — styr om status-text ska ritas i compose().

    När tävlingsoverlayen är aktiv (di har en hoppare) ritar draw_competition_overlay()
    text vid x=16, y=int(sh/22).  Den befintliga put_text(..., text, 16, int(sh/22), ...)
    i compose() skriver på exakt samma position och förstör hopparnamnets läsbarhet.
    should_show_status_text() returnerar False när overlay är aktiv → compose() hoppar
    över den kolliderande put_text-anropet.
    """

    def _sst(self, di):
        """Call should_show_status_text, skip gracefully if not yet implemented."""
        if should_show_status_text is None:
            self.fail(
                "should_show_status_text() finns inte i hoppdelay.py — RED: implementera den"
            )
        return should_show_status_text(di)

    # --- Overlay ACTIVE → status text ska INTE ritas ---

    def test_active_diver_suppresses_status_text(self):
        """di med diver-sträng → returnera False (overlay aktiv, text döljs)."""
        di = {**DIVE_INFO_BASIC}  # diver="Anna Svensson"
        self.assertFalse(self._sst(di),
                         "should_show_status_text ska returnera False när diver är satt")

    def test_active_diver_phase2_suppresses_status_text(self):
        """Fas 2 (scored dive) med diver satt → returnera False."""
        self.assertFalse(self._sst(DIVE_INFO_WITH_SCORES))

    def test_active_diver_minimal_dict_suppresses(self):
        """Minimalt dict med diver-sträng → False."""
        self.assertFalse(self._sst({"diver": "X"}))

    # --- Overlay INACTIVE → status text ska ritas ---

    def test_none_allows_status_text(self):
        """di=None → returnera True (ingen overlay, status-text tillåten)."""
        self.assertTrue(self._sst(None),
                        "should_show_status_text ska returnera True när di är None")

    def test_clear_dict_allows_status_text(self):
        """diver=None i dict (clear) → returnera True."""
        self.assertTrue(self._sst({"diver": None, "dive": None, "dd": None,
                                   "score": None, "rank": None, "club": None,
                                   "height": None, "judge_scores": None, "color": None}))

    def test_empty_diver_string_allows_status_text(self):
        """Tomt diver-namn → returnera True (overlay inaktiv)."""
        self.assertTrue(self._sst({"diver": ""}))

    def test_empty_dict_allows_status_text(self):
        """Tomt dict (inget diver-fält) → returnera True."""
        self.assertTrue(self._sst({}))


if __name__ == "__main__":
    unittest.main()
