"""The PC side: serves the phone page, streams the screen over WebSocket, injects input.

Protocol (all JSON text unless noted), phone -> PC:
  hello {token, name}                    first message; token from the QR code or an earlier pairing
  mode {mode: watch|control}
  video {action: start|stop, quality}
  mouse {dx, dy}                         trackpad move, in video pixels
  abs {x, y}                             pointer position, 0..1 across the captured monitor
  button {b, down} / click {b}           b: left right middle x1 x2
  wheel {dx, dy}                         fractions of a wheel notch; positive dy scrolls up. Sent to
                                         Windows only once a whole notch has accumulated
  key {k}                                chord such as "ctrl+shift+s"
  keydown {code} / keyup {code}          raw event.code for held keys
  text {text}                            committed text to type
  cstats {fps, queue, age}               decode statistics from the phone
PC -> phone:
  welcome, video.init {gen, codec, description, width, height}, notice, stats, pong
  binary frames: 16-byte header <BBHIQ> (type, flags, unused, generation, timestamp_us) + AVCC data
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import itertools
import json
import logging
import os
import secrets
import socket
import ssl
import struct
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import qrcode
from aiohttp import WSMsgType, web

from . import adb, certs, input_win, mdns, netutil
from .config import Config
from .ffmpeg import DEFAULT_FFMPEG, EncoderError, EncoderSession, pick_encoder, preset
from .video import StreamFormatError, VideoFrame

log = logging.getLogger("phonepc")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
FRAME = struct.Struct("<BBHIQ")  # type, flags, unused, stream generation, capture timestamp in microseconds
FRAME_VIDEO, FLAG_KEYFRAME = 1, 1
MAX_FRAME_AGE = 0.25  # seconds a frame may wait behind a newer one before we skip ahead to a keyframe
QUALITIES = ("smooth", "high", "native")
UNAUTHORIZED = 4401
CONTENT_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".txt": "text/plain",
}
SECURITY_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # media-src lets the http page's Media Source player (which needs blob: and, for its cover, data:) work
    "Content-Security-Policy": "default-src 'self'; connect-src 'self'; img-src 'self' data:; media-src 'self' blob:; style-src 'self'; frame-ancestors 'none'",
}


class Unauthorized(Exception):
    """The phone presented neither the current pairing token nor a known device token."""


def _split_host(value: str) -> tuple[str, int | None] | None:
    """Return the normalized hostname and optional port from a Host header."""
    try:
        parsed = urlsplit("//" + value)
        if parsed.username is not None or parsed.password is not None or not parsed.hostname:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        return parsed.hostname.rstrip(".").lower(), parsed.port
    except ValueError:
        return None


def qr_svg(url: str) -> str:
    """The URL as a small inline SVG QR code."""
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    squares = " ".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(matrix) for x, dark in enumerate(row) if dark)
    size = len(matrix)
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" shape-rendering="crispEdges"><path d="{squares}"/></svg>'


class PairingStore:
    """Devices the user paired by scanning the PC's QR code, kept by token hash."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            loaded = json.loads(path.read_text("utf-8"))
            self.devices: dict[str, dict] = (
                {key: value for key, value in loaded.items() if isinstance(key, str) and isinstance(value, dict)}
                if isinstance(loaded, dict) else {}
            )
        except (OSError, ValueError):
            self.devices = {}

    @staticmethod
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def check(self, token: str) -> dict | None:
        return self.devices.get(self.digest(token))

    def add(self, name: str) -> str:
        token = secrets.token_urlsafe(24)
        self.devices[self.digest(token)] = {"name": name, "paired": time.strftime("%Y-%m-%d %H:%M")}
        self._save()
        return token

    def revoke(self, device_id: str) -> None:
        self.devices = {key: device for key, device in self.devices.items() if key[:12] != device_id}
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(self.devices, ensure_ascii=False, indent=1), "utf-8")
        os.replace(temp, self.path)

    def listed(self) -> list[dict]:
        return [
            {"id": key[:12], "name": device.get("name", "?"), "paired": device.get("paired", "?")}
            for key, device in self.devices.items()
        ]


class Client:
    """One connected phone."""

    _ids = itertools.count(1)

    def __init__(self, ws: web.WebSocketResponse, peer: str, secure: bool) -> None:
        self.id = next(Client._ids)
        self.ws = ws
        self.peer = peer
        self.secure = secure
        self.device: str | None = None  # digest of the device token this phone paired with
        self.name = "手机"
        self.mode = "watch"
        self.quality = "high"
        self.video_wanted = False
        self.generation = 0
        self.encoder: EncoderSession | None = None
        self.video_task: asyncio.Task | None = None
        self.send_lock = asyncio.Lock()
        self.report: dict[str, Any] = {}
        self.wheel_acc = [0.0, 0.0]  # wheel travel below one notch, per axis
        self.fps = 0.0
        self.kbps = 0.0
        self.skipped = 0
        self._counted = (time.monotonic(), 0, 0)

    async def send(self, message: dict) -> None:
        async with self.send_lock:
            await self.ws.send_json(message)

    async def send_frame(self, data: bytes) -> None:
        async with self.send_lock:
            await self.ws.send_bytes(data)

    async def try_send(self, message: dict, timeout: float = 0.5) -> bool:
        """Send a replaceable status message without letting a stalled viewer block other work."""
        try:
            await asyncio.wait_for(self.send(message), timeout)
            return True
        except (ConnectionError, RuntimeError, asyncio.TimeoutError):
            return False

    def rate(self, now: float) -> tuple[float, float]:
        """Frames and kilobits per second since the previous call."""
        frames = size = 0
        if self.encoder is not None:
            frames, size = self.encoder.frames_total, self.encoder.bytes_total
        then, last_frames, last_size = self._counted
        self._counted = (now, frames, size)
        seconds = max(now - then, 1e-3)
        return (frames - last_frames) / seconds, (size - last_size) * 8 / seconds / 1000

    def snapshot(self) -> dict:
        return {
            "id": self.id, "name": self.name, "peer": self.peer, "secure": self.secure,
            "mode": self.mode, "quality": self.quality, "streaming": self.encoder is not None,
            "fps": round(self.fps, 1), "kbps": round(self.kbps), "skipped": self.skipped, "phone": self.report,
        }


class Server:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.input = input_win.InputController(dry_run=config.dry_run)
        self.pairing = PairingStore(config.data_dir / "paired.json")
        self.pairing_token = secrets.token_urlsafe(16)
        self.clients: dict[int, Client] = {}
        self.allow_control = config.allow_control
        self.elevated = netutil.is_elevated()
        self.ips = netutil.local_ipv4s()
        self.firewall: dict[str, bool] = {}
        self.panel: set[web.WebSocketResponse] = set()
        self._panel_send_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._sites: list[web.TCPSite] = []
        self._panel_site: web.TCPSite | None = None
        self.panel_port = config.panel_port
        self._rebind_error: str | None = None
        self._tasks: list[asyncio.Task] = []
        self._mdns: mdns.MdnsResponder | None = None
        self.adb = adb.find_adb() if config.usb else None
        self.encoder: str | None = None  # H.264 encoder this machine can run; set in start()
        self._adb_started = False  # true when this run brought up adb's background service
        self.usb: tuple[str | None, str] | None = None  # what adb last said about a phone on the cable
        self._ca_der = Path()
        self._stopped: asyncio.Future[None] | None = None
        self._qr: dict[str, str] = {}  # QR drawings by URL
        self._notified: set[str] = set()
        self.dry_events: deque[dict] = deque(maxlen=30)  # recent input messages in --dry-run

    # ---- lifecycle

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._file("index.html"))
        app.router.add_get("/pc", self._panel_page)
        app.router.add_get("/sw.js", self._file("static/sw.js"))
        app.router.add_get("/clock", self._file("clock.html"))
        app.router.add_get("/manifest.webmanifest", self._file("manifest.webmanifest"))
        app.router.add_get("/static/{name}", self._static)
        app.router.add_get("/ca.crt", self._ca)
        app.router.add_get("/ws", self._phone)
        app.router.add_get("/pc-ws", self._panel)
        loop = asyncio.get_running_loop()
        self._stopped = loop.create_future()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        # Picking the encoder is a couple of GPU probes, so it must not run on the event loop.
        # Do it before accepting connections: a phone reconnecting during the probe would otherwise
        # be told there is no encoder and would stay without video until it retried by hand.
        self.encoder = await loop.run_in_executor(None, pick_encoder, DEFAULT_FFMPEG)
        if self.encoder:
            log.info("画面编码器：%s", self.encoder)
        else:
            log.error("找不到可用的 H.264 编码器，手机端将没有画面")
        await self._listen()
        await self._start_panel()
        self._tasks = [
            asyncio.create_task(coro)
            for coro in (self._watch_network(), self._ticker(), self._load_firewall(), self._watch_usb(), self._cursor_watch())
        ]
        if self.config.mdns:
            name = netutil.local_hostname()
            self._mdns = mdns.MdnsResponder([name] if name else [], netutil.local_ipv4s)
            await self._mdns.start()

    async def wait(self) -> None:
        """Block until the PC page asks the server to quit."""
        assert self._stopped is not None
        await self._stopped

    async def stop(self) -> None:
        if self._stopped is not None and not self._stopped.done():
            self._stopped.set_result(None)
        for client in list(self.clients.values()):
            await client.ws.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.input.release_all()
        if self._mdns is not None:
            await self._mdns.stop()
        if self._adb_started and self.adb is not None:
            await adb.run(self.adb, "kill-server")  # it was not running before this program asked for it
        sites = [*self._sites, *([self._panel_site] if self._panel_site is not None else [])]
        for site in sites:
            try:
                await site.stop()
            except RuntimeError:  # a site whose start failed is registered but has no server
                pass
        if self._runner is not None:
            await self._runner.cleanup()

    async def _listen(self) -> None:
        """Bind the LAN listeners; only replace self._sites once both are actually up."""
        assert self._runner is not None
        ips = netutil.local_ipv4s()
        cert, key = self._server_cert(ips)
        tls = self._tls_context(cert, key)
        # An elevated restart starts a second process before the old one has closed its sockets.
        # Let only that child retry briefly, instead of failing on the handoff race.
        deadline = time.monotonic() + (8.0 if os.environ.get("PHONEPC_HANDOFF") == "1" else 0.0)
        while True:
            sites = [
                web.TCPSite(self._runner, "0.0.0.0", self.config.http_port),
                web.TCPSite(self._runner, "0.0.0.0", self.config.https_port, ssl_context=tls),
            ]
            started: list[web.TCPSite] = []
            try:
                for site in sites:
                    await site.start()
                    started.append(site)
            except OSError:
                for site in sites:  # also unregisters the one that failed to bind
                    try:
                        await site.stop()
                    except RuntimeError:
                        pass
                if time.monotonic() < deadline:
                    await asyncio.sleep(0.2)
                    continue
                raise
            self._sites = started
            self.ips = ips
            return

    @staticmethod
    def _port_free(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    async def _start_panel(self) -> None:
        """The PC page lives on its own loopback port, which adb reverse does not forward."""
        assert self._runner is not None
        port = self.config.panel_port
        if not port and self._port_free(self.config.http_port + 1):
            port = self.config.http_port + 1  # a stable, predictable address in the common case
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        self._panel_site = site
        self.panel_port = site.port

    def _server_cert(self, ips: list[str]) -> tuple[Path, Path]:
        ca_pem, ca_der = certs.ensure_ca(self.config.data_dir)
        self._ca_der = ca_der
        name = netutil.local_hostname()
        return certs.ensure_server_cert(self.config.data_dir, ca_pem, [name] if name else [], ips)

    @staticmethod
    def _tls_context(cert: Path, key: Path) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        return context

    async def _rebind_https(self) -> None:
        """Reissue the certificate for the new addresses and restart only the https listener."""
        assert self._runner is not None
        ips = netutil.local_ipv4s()
        cert, key = self._server_cert(ips)
        site = web.TCPSite(
            self._runner, "0.0.0.0", self.config.https_port, ssl_context=self._tls_context(cert, key)
        )
        old = self._sites[1] if len(self._sites) > 1 else None
        if old is not None:
            await old.stop()  # Windows will not let the new listener share the port
        try:
            await site.start()
        except OSError:
            try:
                await site.stop()  # unregister the listener that failed to bind
            except RuntimeError:
                pass
            if old is not None:
                try:
                    await old.start()
                except OSError:
                    pass
            raise
        if old is not None:
            self._sites[1] = site
        else:
            self._sites.append(site)
        self.ips = ips

    async def _watch_network(self) -> None:
        """Reissue the certificate when the hotspot moves the PC to another address."""
        while True:
            await asyncio.sleep(3)
            if set(netutil.local_ipv4s()) == set(self.ips):
                continue
            try:
                await self._rebind_https()
            except (OSError, ValueError) as exc:
                text = str(exc)
                if text != self._rebind_error:  # do not repeat the same failure every three seconds
                    log.error("could not rebind after the network changed: %s", exc)
                    self._rebind_error = text
            else:
                self._rebind_error = None
                log.info("network changed, now reachable at %s", ", ".join(self.ips))
            await self._push_panel()

    async def _load_firewall(self) -> None:
        await self.refresh_firewall()
        if not all(self.firewall.values()):
            log.warning("防火墙尚未放行，手机会连不上：在电脑端面板点“放行防火墙”并确认管理员提示")
        await self._push_panel()

    async def _watch_usb(self) -> None:
        """Keep a phone on the USB cable able to reach this PC as its own localhost."""
        if self.adb is None:
            return
        self._adb_started = not adb.server_running()  # asking adb for anything starts it
        while True:
            before = self.usb
            try:
                self.usb = await adb.tether(self.adb, self.config.http_port)
            except Exception as exc:  # adb is optional: whatever goes wrong with it is only logged
                log.warning("USB link check failed: %r", exc)
                self.usb = None
            if self.usb != before:
                if self.usb and self.usb[0]:
                    log.info("手机可以通过 USB 访问：在手机上打开 http://localhost:%d", self.config.http_port)
                elif self.usb and self.usb[1] == "unauthorized":
                    log.info("检测到 USB 连接的手机，但手机没有允许 USB 调试")
                await self._push_panel()
            await asyncio.sleep(3)

    async def refresh_firewall(self) -> None:
        loop = asyncio.get_running_loop()
        self.firewall = await loop.run_in_executor(None, netutil.firewall_status, self._rules())

    def _rules(self) -> list[tuple[str, str, int]]:
        return netutil.rule_specs(self.config.http_port, self.config.https_port)

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(1)
            self.input.refresh_monitor()  # the display may have been resized since startup
            now = time.monotonic()
            for client in list(self.clients.values()):
                client.fps, client.kbps = client.rate(now)
                stats = {"t": "stats", "fps": round(client.fps, 1), "kbps": round(client.kbps), "skipped": client.skipped}
                if client.encoder is not None:
                    # refined every second: the first frame arrives late (encoder start-up), so the
                    # capture clock's origin is only trustworthy once faster frames have been seen
                    stats["clock"] = client.encoder.wall_origin()
                await client.try_send(stats)
            await self._push_panel()

    def _cursor_position(self) -> dict:
        """Pointer position as a fraction of the captured monitor; outside 0..1 means another screen."""
        left, top, width, height = self.input.monitor
        x, y = self.input.cursor_pos()
        return {"x": round((x - left) / max(width, 1), 4), "y": round((y - top) / max(height, 1), 4)}

    async def _cursor_watch(self) -> None:
        """Stream the pointer position so the phone's own cursor never waits for a video frame."""
        last: tuple[float, float] | None = None
        while True:
            if not self.clients:
                await asyncio.sleep(0.2)
                last = None  # a new client gets the current position with its welcome
                continue
            position = self._cursor_position()
            point = (position["x"], position["y"])
            if point != last:
                last = point
                for client in list(self.clients.values()):
                    await client.try_send({"t": "cursor", **position}, timeout=0.2)
            await asyncio.sleep(1 / 60)

    # ---- plain HTTP

    def _file(self, name: str, loopback_only: bool = False):
        async def handler(request: web.Request) -> web.Response:
            if loopback_only and request.remote not in ("127.0.0.1", "::1"):
                raise web.HTTPForbidden()
            return await self._serve(name)
        return handler

    @staticmethod
    def _local_port(request: web.Request) -> int | None:
        transport = request.transport
        sock = transport.get_extra_info("sockname") if transport is not None else None
        return sock[1] if sock else None

    @staticmethod
    def _request_host_and_origin_ok(request: web.Request, allowed_hosts: set[str]) -> bool:
        """Reject cross-site browser WebSockets and DNS-rebound Host headers."""
        parts = _split_host(request.headers.get("Host", ""))
        local_port = Server._local_port(request)
        if parts is None or local_port is None:
            return False
        hostname, port = parts
        if hostname not in allowed_hosts:
            return False
        if port is not None and port != local_port:
            return False
        if port is None and local_port != (443 if request.secure else 80):
            return False
        origin = request.headers.get("Origin")
        if origin is None:
            return True  # non-browser clients do not send Origin; browsers always do
        try:
            parsed = urlsplit(origin)
            expected_scheme = "https" if request.secure else "http"
            if parsed.scheme != expected_scheme or parsed.username is not None or parsed.password is not None:
                return False
            if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                return False
            origin_host = (parsed.hostname or "").rstrip(".").lower()
            origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return False
        return origin_host == hostname and origin_port == local_port

    def _phone_allowed_hosts(self) -> set[str]:
        hosts = {"localhost", "127.0.0.1", "::1"} | {ip.lower() for ip in self.ips}
        name = netutil.local_hostname()
        if name:
            hosts.add(name.lower())
            if name.lower().endswith(".local"):
                hosts.add(name.lower()[:-6])
        hostname = socket.gethostname().strip().rstrip(".").lower()
        if hostname:
            hosts.add(hostname)
        return hosts

    def _panel_only(self, request: web.Request) -> bool:
        """The panel is served only on its own loopback port, never on the phone-facing ports."""
        if request.remote not in ("127.0.0.1", "::1"):
            return False
        if self._local_port(request) != self.panel_port:
            return False
        return self._request_host_and_origin_ok(request, {"127.0.0.1", "localhost", "::1"})

    async def _panel_page(self, request: web.Request) -> web.Response:
        if not self._panel_only(request):
            raise web.HTTPForbidden()
        return await self._serve("pc.html")

    async def _serve(self, name: str) -> web.Response:
        path = (WEB_DIR / name).resolve()
        if not path.is_relative_to(WEB_DIR) or not path.is_file():
            raise web.HTTPNotFound(text="missing: " + name)
        content_type = CONTENT_TYPES.get(path.suffix, "application/octet-stream")
        return web.Response(
            body=path.read_bytes(),
            content_type=content_type,
            charset="utf-8" if content_type.startswith("text/") else None,
            headers=SECURITY_HEADERS,
        )

    async def _static(self, request: web.Request) -> web.Response:
        return await self._serve("static/" + request.match_info["name"])

    async def _ca(self, request: web.Request) -> web.Response:
        return web.Response(
            body=self._ca_der.read_bytes(),
            content_type="application/x-x509-ca-cert",
            headers={"Content-Disposition": 'attachment; filename="PhonePC-CA.crt"', "Cache-Control": "no-cache"},
        )

    # ---- the phone

    async def _phone(self, request: web.Request) -> web.StreamResponse:
        if not self._request_host_and_origin_ok(request, self._phone_allowed_hosts()):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=10, compress=False, max_msg_size=1 << 20)
        await ws.prepare(request)
        client = Client(ws, request.remote or "?", request.secure)
        try:
            await self._handshake(client)
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    await self._handle(client, message.data)
        except Unauthorized:
            await ws.close(code=UNAUTHORIZED, message=b"unauthorized")
        except (ConnectionError, asyncio.TimeoutError, RuntimeError):
            pass
        except Exception:
            log.exception("phone session failed")
        finally:
            await self._forget(client)
        return ws

    async def _handshake(self, client: Client) -> None:
        message = await client.ws.receive(timeout=15)
        try:
            hello = json.loads(message.data) if message.type == WSMsgType.TEXT else {}
        except ValueError:
            hello = {}
        token = str(hello.get("token", ""))
        fresh = None
        digest = None
        if token and hmac.compare_digest(token.encode("utf-8"), self.pairing_token.encode("utf-8")):
            fresh = self.pairing.add(str(hello.get("name") or "手机"))
            digest = self.pairing.digest(fresh)
            device = self.pairing.check(fresh)
        else:
            digest = self.pairing.digest(token) if token else None
            device = self.pairing.check(token) if token else None
        if device is None:
            raise Unauthorized
        client.name = str(device.get("name") or "手机")
        client.device = digest
        client.quality = self.config.quality
        self.clients[client.id] = client
        log.info("phone connected: %s (%s)", client.name, client.peer)
        await client.send(
            {
                "t": "welcome",
                # a known device token is echoed back so the page can keep it in localStorage;
                # without that, the https page (opened from "#d=...") would forget the pairing
                "deviceToken": fresh or token,
                "name": client.name,
                "server": socket.gethostname(),
                "allowControl": self.allow_control,
                "dryRun": self.config.dry_run,
                "elevated": self.elevated,
                "quality": client.quality,
                "qualities": list(QUALITIES),
                "monitor": {"w": self.input.monitor[2], "h": self.input.monitor[3]},
                # where the pointer is right now, so the phone can draw it before the first move
                "cursor": self._cursor_position(),
                # for the page's "switch to https" hint when it was opened over plain http
                "httpsPort": self.config.https_port,
            }
        )
        await self._push_panel()

    async def _forget(self, client: Client) -> None:
        if client.id not in self.clients:
            return
        del self.clients[client.id]
        await self._stop_video(client)
        self.input.release_all()
        log.info("phone disconnected: %s", client.name)
        await self._push_panel()

    async def _handle(self, client: Client, raw: str) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("t")
        if kind == "ping":
            message["t"] = "pong"
            message["now"] = time.time()
            await client.send(message)
        elif kind == "mode":
            await self._set_mode(client, str(message.get("mode")))
        elif kind == "video":
            await self._set_video(client, message)
        elif kind == "cstats":
            client.report = message
        elif kind in ("mouse", "abs", "button", "click", "wheel", "key", "keydown", "keyup", "text"):
            self._inject(client, kind, message)

    async def _set_mode(self, client: Client, mode: str) -> None:
        if mode not in ("watch", "control"):
            return
        if mode == "control" and not self.allow_control:
            await client.send({"t": "notice", "text": "电脑端已禁止操控"})
            return
        if mode != client.mode:
            log.info("%s switched to %s", client.name, mode)
        if mode != "control":
            self.input.release_all()
            client.wheel_acc = [0.0, 0.0]
        client.mode = mode
        await self._push_panel()

    async def _set_video(self, client: Client, message: dict) -> None:
        action = message.get("action", "start")
        if action == "stop":
            client.video_wanted = False
            await self._stop_video(client)
            await self._push_panel()
            return
        quality = message.get("quality", client.quality)
        if quality not in QUALITIES:
            quality = "high"
        changed = quality != client.quality
        client.quality = quality
        client.video_wanted = True
        done = client.video_task is None or client.video_task.done()
        if done or changed or action == "restart":
            await self._stop_video(client)
            client.video_task = asyncio.create_task(self._stream_video(client))

    async def _stop_video(self, client: Client) -> None:
        task, client.video_task = client.video_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _stream_video(self, client: Client) -> None:
        """Run one encoder after another for as long as the phone wants video."""
        if self.encoder is None:
            client.video_wanted = False
            self._warn_once(client, "encoder", "这台电脑找不到可用的画面编码器（AMD/NVIDIA/Intel 和 x264 都启动失败）")
            return
        backoff = 0.5
        while client.video_wanted:
            left, top, width, height = self.input.monitor
            session = EncoderSession(DEFAULT_FFMPEG, preset(client.quality, width, height, encoder=self.encoder))
            client.generation += 1
            client.encoder = session
            client.skipped = 0
            sent = False
            try:
                session.start()
                fmt = await session.ready()
                await client.send(
                    {
                        "t": "video.init",
                        "gen": client.generation,
                        "codec": fmt.codec,
                        "description": base64.b64encode(fmt.description).decode("ascii"),
                        "width": session.settings.width or width,
                        "height": session.settings.height or height,
                        "fps": session.settings.fps,
                        # UNIX time of capture timestamp 0, for the phone's latency readout
                        "clock": session.wall_origin(),
                    }
                )
                skipping = False
                async for frame in session.frames():
                    # Drop only when a newer frame is already waiting behind this one. A quiet desktop
                    # can hand us a frame that is late all by itself; discarding it would freeze the
                    # picture until the next keyframe, which on a still screen can take a long time.
                    if session.queued and session.frame_age(frame) > MAX_FRAME_AGE:
                        skipping = True  # we fell behind; only the next keyframe can restart the picture
                    if skipping:
                        client.skipped += 1
                        skipping = not frame.keyframe
                        if not frame.keyframe:
                            continue
                    await client.send_frame(
                        FRAME.pack(FRAME_VIDEO, FLAG_KEYFRAME if frame.keyframe else 0, 0, client.generation, frame.ts_us)
                        + frame.data
                    )
                    sent = True
            except asyncio.CancelledError:
                return
            except EncoderError as exc:
                # EncoderError subclasses RuntimeError, so it must be handled before the generic clause
                log.warning("encoder for %s failed: %s", client.name, exc)
                self._warn_once(client, "encoder", "电脑端画面采集失败，正在重试…")
            except StreamFormatError as exc:
                client.video_wanted = False
                log.warning("encoder for %s sent an unusable stream: %s", client.name, exc)
                self._warn_once(client, "encoder", "电脑端画面格式异常，请重启 PhonePC")
            except (ConnectionError, RuntimeError):
                client.video_wanted = False
                log.info("video stream to %s ended: connection closed", client.name)
            except OSError as exc:
                log.warning("could not start the encoder for %s: %s", client.name, exc)
                self._warn_once(client, "encoder", "电脑端无法启动画面采集，正在重试…")
            finally:
                await session.stop()
                client.encoder = None
                client._counted = (time.monotonic(), 0, 0)
            if client.video_wanted:
                if sent:  # the session worked for a while; retry a new failure quickly
                    backoff = 0.5
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)

    def _inject(self, client: Client, kind: str, message: dict) -> None:
        if self.config.dry_run:
            self.dry_events.append({"t": kind, **{key: value for key, value in message.items() if key != "t"}})
        if client.mode != "control" or not self.allow_control:
            return
        inp = self.input
        session = client.encoder
        left, top, width, height = inp.monitor
        scale_x = width / (session.settings.width or width) if session else 1.0
        scale_y = height / (session.settings.height or height) if session else 1.0
        axes = [0, 0]
        try:
            if kind == "mouse":
                # no default for coordinates: a missing one must not be read as 0, which for "abs" is a corner
                inp.move_by(_number(message, "dx", None) * scale_x, _number(message, "dy", None) * scale_y)
            elif kind == "abs":
                inp.move_to(left + round(_number(message, "x", None) * (width - 1)), top + round(_number(message, "y", None) * (height - 1)))
            elif kind == "button":
                inp.button(str(message.get("b", "left")), bool(message.get("down")))
            elif kind == "click":
                inp.click(str(message.get("b", "left")))
            elif kind == "wheel":
                # Whole notches only. Every program understands those, while many older ones treat any
                # smaller delta as a full notch and would scroll far too fast.
                for axis, name in enumerate(("dx", "dy")):
                    client.wheel_acc[axis] += _number(message, name)
                    notches = int(client.wheel_acc[axis] / 120)
                    client.wheel_acc[axis] -= notches * 120
                    axes[axis] = notches * 120
                if any(axes):
                    inp.wheel(*axes)
            elif kind == "key":
                inp.chord(str(message.get("k", "")))
            elif kind in ("keydown", "keyup"):
                inp.key(str(message.get("code", "")), kind == "keydown")
            elif kind == "text":
                inp.type_text(str(message.get("text", ""))[:2000])
        except (KeyError, TypeError, ValueError):
            pass
        except input_win.InputBlocked:
            self._warn_once(client, "blocked", "Windows 拒绝了这次输入：目标窗口以管理员身份运行，请也让本程序以管理员身份运行")

    def _warn_once(self, client: Client, key: str, text: str) -> None:
        if key in self._notified:
            return
        self._notified.add(key)
        asyncio.create_task(client.send({"t": "notice", "text": text}))
        asyncio.get_running_loop().call_later(30, self._notified.discard, key)

    # ---- the PC page

    def _code(self, url: str) -> str:
        """The QR drawing for a URL, drawn once."""
        if url not in self._qr:
            self._qr[url] = qr_svg(url)
        return self._qr[url]

    def _state(self) -> dict:
        ip = self.ips[0] if self.ips else "127.0.0.1"
        name = netutil.local_hostname()
        # one QR per local address: with a hotspot plus Ethernet the phone can only reach one of them
        entries = [
            (f"http://{address}:{self.config.http_port}/#t={self.pairing_token}", f"{address}:{self.config.http_port}")
            for address in (self.ips or ["127.0.0.1"])
        ]
        secure = [f"https://{candidate}:{self.config.https_port}/#t={self.pairing_token}" for candidate in [ip, *([name] if name else [])]]
        serial, note = self.usb or (None, "")
        usb = f"http://localhost:{self.config.http_port}/#t={self.pairing_token}" if serial else None
        return {
            "t": "state",
            "elevated": self.elevated,
            "firewall": self.firewall,
            "allowControl": self.allow_control,
            "dryRun": self.config.dry_run,
            "entryUrls": [url for url, _ in entries],
            "qrs": [{"host": host, "qr": self._code(url)} for url, host in entries],
            "secureUrls": secure,
            "name": f"{name}:{self.config.https_port}" if name else None,
            "usbUrl": usb,
            "usbQr": self._code(usb) if usb else None,
            "usbNote": note,
            "clients": [client.snapshot() for client in self.clients.values()],
            "devices": self.pairing.listed(),
            "dryRunEvents": list(self.dry_events) if self.config.dry_run else None,
        }

    async def _push_panel(self) -> None:
        if not self.panel:
            return
        async with self._panel_send_lock:
            state = self._state()
            for ws in list(self.panel):
                try:
                    await asyncio.wait_for(ws.send_json(state), 0.5)
                except (ConnectionError, RuntimeError, asyncio.TimeoutError):
                    self.panel.discard(ws)

    async def _panel_reply(self, ws: web.WebSocketResponse, message: dict) -> bool:
        try:
            async with self._panel_send_lock:
                await asyncio.wait_for(ws.send_json(message), 0.5)
            return True
        except (ConnectionError, RuntimeError, asyncio.TimeoutError):
            return False

    async def _panel(self, request: web.Request) -> web.StreamResponse:
        if not self._panel_only(request):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(request)
        self.panel.add(ws)
        try:
            await self._panel_reply(ws, self._state())
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    await self._panel_command(ws, message.data)
        finally:
            self.panel.discard(ws)
        return ws

    async def _panel_command(self, ws: web.WebSocketResponse, raw: str) -> None:
        try:
            command = json.loads(raw)
        except ValueError:
            return
        kind = command.get("cmd")
        if kind == "allow":
            self.allow_control = bool(command.get("value"))
            if not self.allow_control:
                self.input.release_all()
            for client in self.clients.values():
                await client.try_send({"t": "control", "allowed": self.allow_control})
        elif kind == "disconnect":
            if "id" in command and command.get("id") is not None:
                target = self.clients.get(command.get("id"))
                victims = [target] if target else []
            else:
                victims = list(self.clients.values())
            for victim in victims:
                await victim.ws.close()
        elif kind == "revoke":
            device_id = str(command.get("id", ""))
            self.pairing.revoke(device_id)
            for client in list(self.clients.values()):
                if client.device and client.device[:12] == device_id:
                    await client.ws.close()
        elif kind == "firewall":
            loop = asyncio.get_running_loop()
            installed = await loop.run_in_executor(None, netutil.install_firewall_rules, self._rules())
            await self.refresh_firewall()
            await self._panel_reply(ws, {"t": "firewall", "ok": installed, "rules": self.firewall})
        elif kind == "quit":
            assert self._stopped is not None
            self._stopped.set_result(None)
        elif kind == "elevate":
            # the UAC prompt blocks for as long as the user takes, so never run it on the loop
            loop = asyncio.get_running_loop()
            # Keep the open panel's port so its reconnect lands on the new instance; don't open a
            # second browser tab, the existing one reconnects by itself.
            arguments = [*sys.argv, "--panel-port", str(self.panel_port), "--no-open"]
            ok = await loop.run_in_executor(None, netutil.restart_elevated, arguments)
            if ok:
                assert self._stopped is not None
                self._stopped.set_result(None)
            else:
                await self._panel_reply(ws, {"t": "notice", "text": "没有获得管理员权限，服务仍在运行。"})
        await self._push_panel()


def _number(message: dict, key, default=0) -> float:
    value = float(message.get(key, default))
    if value != value or value in (float("inf"), float("-inf")):  # NaN or infinity would reach SendInput
        raise ValueError(key)
    return max(-100000.0, min(100000.0, value))
