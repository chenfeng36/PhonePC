"""What the server does with each message a phone can send, checked without touching real input.

    python scripts/test_input_mapping.py
"""
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc import server as srv  # noqa: E402
from phonepc.config import Config  # noqa: E402


class Recorder:
    """Stands in for the input controller and remembers every call."""

    monitor = (0, 0, 2880, 1800)

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, *args))

        return record


def main() -> int:
    failures = []
    server = srv.Server(Config(dry_run=True, data_dir=Path(tempfile.mkdtemp())))
    server.input = Recorder()
    server.allow_control = True
    client = srv.Client(ws=None, peer="test", secure=False)
    client.mode = "control"

    def sends(name, message, expected) -> None:
        server.input.calls.clear()
        server._inject(client, name, message)
        if server.input.calls != expected:
            failures.append(f"{name} {message}: {server.input.calls} instead of {expected}")

    sends("mouse", {"dx": 10.5, "dy": -4}, [("move_by", 10.5, -4.0)])
    client.encoder = types.SimpleNamespace(settings=types.SimpleNamespace(width=1600, height=1000))
    sends("mouse", {"dx": 10, "dy": -4}, [("move_by", 18.0, -7.2)])  # 2880x1800 screen shown as 1600x1000
    client.encoder = None
    sends("abs", {"x": 0.5, "y": 1.0}, [("move_to", 1440, 1799)])
    sends("button", {"b": "right", "down": True}, [("button", "right", True)])
    sends("click", {"b": "middle"}, [("click", "middle")])
    sends("key", {"k": "ctrl+c"}, [("chord", "ctrl+c")])
    sends("keydown", {"code": "KeyA"}, [("key", "KeyA", True)])
    sends("keyup", {"code": "KeyA"}, [("key", "KeyA", False)])
    sends("text", {"text": "你好"}, [("type_text", "你好")])

    server.input.calls.clear()
    for _ in range(130):
        server._inject(client, "wheel", {"dx": 0, "dy": 1})
    if server.input.calls != [("wheel", 0, 120)]:
        failures.append(f"130 wheel units produced {server.input.calls} instead of one notch")
    sends("wheel", {"dx": 0, "dy": -30}, [])  # 10 left over, 20 the other way: still under a notch
    sends("wheel", {"dx": 0, "dy": -100}, [("wheel", 0, -120)])

    # a broken message must never move the pointer: no coordinate, no movement
    for name, message in (("mouse", {}), ("abs", {"x": "a", "y": 0}), ("abs", {"x": 0.5}), ("mouse", {"dx": 1e400})):
        sends(name, message, [])
    # harmless defaults: no button name means the left one, and the controller rejects an empty chord
    sends("button", {"down": True}, [("button", "left", True)])
    sends("key", {}, [("chord", "")])

    client.mode = "watch"
    sends("click", {"b": "left"}, [])
    client.mode = "control"
    server.allow_control = False
    sends("click", {"b": "left"}, [])

    for failure in failures:
        print("FAIL", failure)
    print("input mapping:", "ok" if not failures else "FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
