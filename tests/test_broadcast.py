import ast
import pathlib
import threading
import types
import unittest


# Load the real Broadcast class without running the application's camera/server startup.
source = pathlib.Path(__file__).resolve().parents[1] / "hoppdelay.py"
module = ast.parse(source.read_text())
node = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "Broadcast")
namespace = {"threading": threading, "Gst": types.SimpleNamespace(
    Buffer=types.SimpleNamespace(new_wrapped=lambda data: data),
    State=types.SimpleNamespace(NULL="NULL"),
)}
exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
Broadcast = namespace["Broadcast"]


class Source:
    def __init__(self):
        self.frames = []
        self.stopping = threading.Event()
        self.release = threading.Event()

    def emit(self, action, *args):
        if action == "end-of-stream":
            self.stopping.set()
            self.release.wait(2)
        elif action == "push-buffer":
            self.frames.append(args[0])


class Pipeline:
    def __init__(self):
        self.src = Source()

    def get_by_name(self, name):
        return self.src

    def set_state(self, state):
        pass


class BroadcastTests(unittest.TestCase):
    def setUp(self):
        self.broadcast = Broadcast.__new__(Broadcast)
        self.broadcast.lock = threading.Lock()
        self.pipeline = Pipeline()
        self.broadcast.pipes = {"local": self.pipeline}

    def test_feed_passes_frame_to_active_pipeline(self):
        self.broadcast.feed(0, b"frame")
        self.assertEqual(self.pipeline.src.frames, [b"frame"])

    def test_feed_does_not_wait_for_stalled_stop(self):
        def stop():
            with self.broadcast.lock:
                self.broadcast.stop("local")

        stopping = threading.Thread(target=stop)
        stopping.start()
        self.assertTrue(self.pipeline.src.stopping.wait(1))
        finished = threading.Event()
        feeding = threading.Thread(target=lambda: (self.broadcast.feed(0, b"frame"), finished.set()))
        try:
            feeding.start()
            self.assertTrue(finished.wait(0.2), "capture waited for broadcast shutdown")
        finally:
            self.pipeline.src.release.set()
            feeding.join(2)
            stopping.join(2)


if __name__ == "__main__":
    unittest.main()
