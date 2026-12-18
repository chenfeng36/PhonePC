"""Security, startup-order and panel-command regressions for the PhonePC server.

    python scripts/test_server_fixes.py
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import phonepc.server as server_mod  # noqa: E402
from phonepc.config import Config  # noqa: E402
from phonepc.ffmpeg import FRAME_QUEUE_SIZE, EncoderSession, EncoderSettings  # noqa: E402
from phonepc.video import VideoFrame  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def three_ports() -> list[int]:
    ports: list[int] = []
    while len(ports) < 3:
        port = free_port()
        if port not in ports:
            ports.append(port)
    return ports


class FakeWebSocket:
    def __init__(self) -> None:
        self.closed = 0
        self.sent: list[dict] = []

    async def close(self) -> None:
        self.closed += 1

    async def send_json(self, message: dict) -> None:
        self.sent.append(message)


class StalledWebSocket:
    """Blocks a video write while holding the client's send lock."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send_bytes(self, _data: bytes) -> None:
        self.started.set()
        await self.release.wait()

    async def send_json(self, _message: dict) -> None:
        raise AssertionError("the lock should still be held by send_bytes")


class ServerFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="phonepc-test-")
        self.addCleanup(self.tempdir.cleanup)
        pick = patch.object(server_mod, "pick_encoder", lambda _ffmpeg: "libx264")
        pick.start()
        self.addCleanup(pick.stop)
        firewall = patch.object(
            server_mod.netutil,
            "firewall_status",
            lambda specs: {name: True for name, _protocol, _port in specs},
        )
        firewall.start()
        self.addCleanup(firewall.stop)

    def make_config(self, **overrides) -> Config:
        http_port, https_port, panel_port = three_ports()
        values = dict(
            http_port=http_port,
            https_port=https_port,
            panel_port=panel_port,
            data_dir=Path(self.tempdir.name) / f"data-{http_port}",
            mdns=False,
            usb=False,
            open_panel=False,
        )
        values.update(overrides)
        return Config(**values)

    async def start_server(self) -> server_mod.Server:
        server = server_mod.Server(self.make_config())
        await server.start()
        self.addAsyncCleanup(server.stop)
        return server

    async def test_websocket_origin_and_host_checks(self) -> None:
        server = await self.start_server()
        panel_url = f"ws://127.0.0.1:{server.panel_port}/pc-ws"
        phone_url = f"ws://127.0.0.1:{server.config.http_port}/ws"
        async with aiohttp.ClientSession() as session:
            # A browser page from another origin always sends its own Origin header. WebSockets are
            # not covered by CORS, so this must be rejected by the server itself.
            with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
                await session.ws_connect(panel_url, headers={"Origin": "https://evil.example"})
            self.assertEqual(caught.exception.status, 403)
            with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
                await session.ws_connect(phone_url, headers={"Origin": "http://evil.example"})
            self.assertEqual(caught.exception.status, 403)

            async with session.get(
                f"http://127.0.0.1:{server.panel_port}/pc", headers={"Host": "evil.example"}
            ) as response:
                self.assertEqual(response.status, 403)

            good_origin = f"http://127.0.0.1:{server.panel_port}"
            async with session.ws_connect(panel_url, headers={"Origin": good_origin}) as ws:
                state = await ws.receive_json(timeout=2)
                self.assertEqual(state["t"], "state")
                self.assertTrue(any(f"#t={server.pairing_token}" in url for url in state["entryUrls"]))

            good_origin = f"http://127.0.0.1:{server.config.http_port}"
            async with session.ws_connect(phone_url, headers={"Origin": good_origin}) as ws:
                await ws.send_json({"t": "hello", "token": server.pairing_token, "name": "probe"})
                welcome = await ws.receive_json(timeout=2)
                self.assertEqual(welcome["t"], "welcome")

    async def test_encoder_is_picked_before_listening(self) -> None:
        picking = threading.Event()
        release = threading.Event()

        def slow_pick(_ffmpeg):
            picking.set()
            release.wait(5)
            return "libx264"

        config = self.make_config()
        with patch.object(server_mod, "pick_encoder", slow_pick):
            server = server_mod.Server(config)
            start = asyncio.create_task(server.start())
            try:
                for _ in range(100):
                    if picking.is_set():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(picking.is_set())
                self.assertFalse(start.done())
                async with aiohttp.ClientSession() as session:
                    with self.assertRaises((aiohttp.ClientConnectorError, asyncio.TimeoutError)):
                        await session.get(
                            f"http://127.0.0.1:{config.http_port}/",
                            timeout=aiohttp.ClientTimeout(total=0.5),
                        )
                    release.set()
                    await asyncio.wait_for(start, 10)
                    async with session.get(f"http://127.0.0.1:{config.http_port}/") as response:
                        self.assertEqual(response.status, 200)
            finally:
                release.set()
                if not start.done():
                    await start
                await server.stop()

    async def test_stale_disconnect_and_elevation_failure(self) -> None:
        server = server_mod.Server(self.make_config())
        first_ws, second_ws = FakeWebSocket(), FakeWebSocket()
        first = server_mod.Client(first_ws, "a", False)
        second = server_mod.Client(second_ws, "b", False)
        server.clients = {first.id: first, second.id: second}

        await server._panel_command(None, json.dumps({"cmd": "disconnect", "id": 999999}))
        self.assertEqual((first_ws.closed, second_ws.closed), (0, 0))
        await server._panel_command(None, json.dumps({"cmd": "disconnect"}))
        self.assertEqual((first_ws.closed, second_ws.closed), (1, 1))

        server.clients.clear()
        server._stopped = asyncio.get_running_loop().create_future()
        panel = FakeWebSocket()
        with patch.object(server_mod.netutil, "restart_elevated", return_value=False):
            await server._panel_command(panel, json.dumps({"cmd": "elevate"}))
        self.assertFalse(server._stopped.done())
        self.assertEqual(panel.sent[-1]["t"], "notice")
        with patch.object(server_mod.netutil, "restart_elevated", return_value=True):
            await server._panel_command(panel, json.dumps({"cmd": "elevate"}))
        self.assertTrue(server._stopped.done())

    async def test_handoff_child_retries_until_the_old_port_is_free(self) -> None:
        config = self.make_config()
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("0.0.0.0", config.https_port))
        blocker.listen(1)
        server = server_mod.Server(config)
        with patch.dict(os.environ, {"PHONEPC_HANDOFF": "1"}):
            task = asyncio.create_task(server.start())
            try:
                await asyncio.sleep(0.5)
                self.assertFalse(task.done(), "handoff child gave up while the old listener was still bound")
                blocker.close()
                await asyncio.wait_for(task, 10)
                self.assertEqual(server.encoder, "libx264")
            finally:
                blocker.close()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await server.stop()

    def test_pairing_store_tolerates_non_object_json(self) -> None:
        path = Path(self.tempdir.name) / "paired.json"
        for text in ("null", "[]", '"x"'):
            path.write_text(text, encoding="utf-8")
            self.assertEqual(server_mod.PairingStore(path).devices, {})

    async def test_status_send_times_out_behind_stalled_video_writer(self) -> None:
        ws = StalledWebSocket()
        client = server_mod.Client(ws, "test", False)
        writer = asyncio.create_task(client.send_frame(b"frame"))
        await asyncio.wait_for(ws.started.wait(), 1)
        started = asyncio.get_running_loop().time()
        delivered = await client.try_send({"t": "stats", "fps": 1}, timeout=0.05)
        elapsed = asyncio.get_running_loop().time() - started
        self.assertFalse(delivered)
        self.assertLess(elapsed, 0.5, "status send waited behind the stalled video writer")
        ws.release.set()
        await writer

    async def test_encoder_queue_is_bounded(self) -> None:
        session = EncoderSession(Path("unused-ffmpeg"), EncoderSettings(640, 360, 30))
        for index in range(FRAME_QUEUE_SIZE):
            await session._publish(VideoFrame(True, index * 1000, b"x"))
        blocked = asyncio.create_task(session._publish(VideoFrame(True, 999999999, b"x")))
        await asyncio.sleep(0)
        self.assertFalse(blocked.done(), "the frame queue accepted data without bound")
        await session._queue.get()  # the viewer finally consumes one frame
        await asyncio.sleep(0)
        self.assertTrue(blocked.done())
        self.assertEqual(session._queue.qsize(), FRAME_QUEUE_SIZE)
        await session.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
