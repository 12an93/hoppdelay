"""
Tests for scan(kbds, rejected) – the evdev keyboard scanner.

Root cause verified on device: scan() runs every 5 s and re-opens all evdev
devices on every call, including slow HDMI-audio / WMI-hotkey devices that
take ~40-50 ms each to probe.  With 11 devices the total is ~430 ms, which
blocks the main loop and causes the TV to freeze for ~430 ms per 5 s.

The fix: add a `rejected` set.  Non-keyboard devices are added to `rejected`
on first probe; subsequent calls skip them.  Keyboards remain absent from
`rejected` so they can be re-detected after unplug/replug.
"""
import ast
import pathlib
import types
import unittest

# ---------------------------------------------------------------------------
# Load only the scan() function from hoppdelay.py without running the app
# ---------------------------------------------------------------------------
_source = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
_tree   = ast.parse(_source.read_text())

# We need KEYMAP, E (evdev.ecodes), and the scan() function.
# Extract the assignment nodes for KEYMAP and the scan() def by name.
_wanted_names = {"scan"}  # the function we are testing
_nodes = [
    n for n in _tree.body
    if (isinstance(n, ast.FunctionDef) and n.name in _wanted_names)
]
assert _nodes, "Could not find scan() in hoppdelay.py"

# Build a minimal evdev + E + KEYMAP mock that the scan function uses.
_KEY_A, _KEY_UP = 30, 103  # arbitrary stable constants

_E_mock = types.SimpleNamespace(
    EV_KEY=1,
    KEY_UP=_KEY_UP,
    KEY_DOWN=108, KEY_LEFT=105, KEY_RIGHT=106,
    KEY_SPACE=57, KEY_B=48, KEY_ENTER=28, KEY_ESC=1,
    KEY_R=19, KEY_L=38, KEY_S=31,
    KEY_PAGEUP=104, KEY_PAGEDOWN=109,
)
_KEYMAP_mock = {
    _E_mock.KEY_UP:       ("delay_by", 5),
    _E_mock.KEY_DOWN:     ("delay_by", -5),
    _E_mock.KEY_LEFT:     ("step", -5),
    _E_mock.KEY_PAGEUP:   ("step", -5),
    _E_mock.KEY_RIGHT:    ("step", 5),
    _E_mock.KEY_PAGEDOWN: ("step", 5),
    _E_mock.KEY_SPACE:    ("pause", 0),
    _E_mock.KEY_B:        ("pause", 0),
    _E_mock.KEY_ENTER:    ("live", 0),
    _E_mock.KEY_ESC:      ("live", 0),
    _E_mock.KEY_R:        ("rotate", 0),
    _E_mock.KEY_L:        ("layout_next", 0),
    _E_mock.KEY_S:        ("setup_toggle", 0),
}


def _make_evdev_mock(device_map, opened_paths):
    """
    Returns a fake evdev module.

    device_map: {short_name: is_keyboard}  e.g. {"event6": False, "event0": True}
    opened_paths: list that this mock appends to whenever InputDevice() is called
    """

    class _InputDevice:
        def __init__(self, path):
            opened_paths.append(path)
            self.path = path
            short = path.split("/")[-1]
            self._is_kbd = device_map.get(short, False)

        def capabilities(self):
            if self._is_kbd:
                return {_E_mock.EV_KEY: list(_KEYMAP_mock.keys())}
            return {}

        def grab(self):
            pass

        def close(self):
            pass

    class _FakeEvdev:
        @staticmethod
        def list_devices():
            return [f"/dev/input/{k}" for k in device_map]

        InputDevice = _InputDevice

    return _FakeEvdev()


def _load_scan(evdev_mock):
    """Compile and return the scan() function with the given evdev mock."""
    ns = {
        "evdev": evdev_mock,
        "E":     _E_mock,
        "KEYMAP": _KEYMAP_mock,
    }
    exec(compile(ast.Module(body=_nodes, type_ignores=[]), str(_source), "exec"), ns)
    return ns["scan"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestScanRejectsSlowDevices(unittest.TestCase):

    def test_non_keyboard_device_not_opened_on_second_call(self):
        """
        RED: current scan(kbds) has no `rejected` parameter — this test verifies
        the NEW signature scan(kbds, rejected) skips already-rejected paths.

        A device that was opened, found not to be a keyboard, and added to
        `rejected` must NOT be opened again on subsequent calls.  Without this
        fix each 5-second scan takes ~430 ms on the target hardware.
        """
        opened = []
        evdev_mock = _make_evdev_mock({"event6": False}, opened)
        scan = _load_scan(evdev_mock)

        rejected = set()
        kbds = {}
        scan(kbds, rejected)                   # first call: opens event6, rejects it
        self.assertIn("/dev/input/event6", rejected,
                      "event6 should be in rejected after first scan")
        opened.clear()

        scan(kbds, rejected)                   # second call: must skip event6
        self.assertEqual(opened, [],
                         "rejected device was opened again on second scan – "
                         "this is the slow-scan bug")

    def test_keyboard_is_grabbed_and_not_in_rejected(self):
        """A device with keyboard caps must end up in kbds, not in rejected."""
        opened = []
        evdev_mock = _make_evdev_mock({"event0": True}, opened)
        scan = _load_scan(evdev_mock)

        rejected = set()
        kbds = {}
        scan(kbds, rejected)

        self.assertIn("/dev/input/event0", kbds,
                      "keyboard not added to kbds")
        self.assertNotIn("/dev/input/event0", rejected,
                         "keyboard wrongly added to rejected – "
                         "it must stay detectable after unplug/replug")

    def test_mixed_devices_rejections_and_keyboard(self):
        """With multiple devices, only non-keyboards go into rejected."""
        opened = []
        evdev_mock = _make_evdev_mock(
            {"event0": True, "event6": False, "event7": False}, opened
        )
        scan = _load_scan(evdev_mock)

        rejected = set()
        kbds = {}
        scan(kbds, rejected)

        self.assertIn("/dev/input/event0", kbds)
        self.assertIn("/dev/input/event6", rejected)
        self.assertIn("/dev/input/event7", rejected)
        self.assertNotIn("/dev/input/event0", rejected)

        opened.clear()
        scan(kbds, rejected)                   # second scan: nothing should be opened
        # event0 is in kbds (skipped), event6/7 are in rejected (skipped)
        self.assertEqual(opened, [],
                         "second scan opened at least one already-seen device")

    def test_replugged_keyboard_detected_after_removal(self):
        """
        When a keyboard path is removed from kbds (simulate unplug) it must
        NOT be in rejected, so the next scan re-grabs it.
        """
        opened = []
        evdev_mock = _make_evdev_mock({"event0": True}, opened)
        scan = _load_scan(evdev_mock)

        rejected = set()
        kbds = {}
        scan(kbds, rejected)
        self.assertIn("/dev/input/event0", kbds)

        # Simulate keyboard unplug – removed from kbds but NOT added to rejected
        del kbds["/dev/input/event0"]
        self.assertNotIn("/dev/input/event0", rejected,
                         "keyboard path leaked into rejected – "
                         "it won't be detectable after replug")

        opened.clear()
        scan(kbds, rejected)                   # next scan: should re-grab
        self.assertIn("/dev/input/event0", kbds,
                      "replugged keyboard not re-detected")


if __name__ == "__main__":
    unittest.main()
