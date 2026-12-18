// Phone client: connection, video, touch and keyboard.
import { Gestures } from "./gestures.js";
import { CONFIRM_FIRST, KEY_GROUPS, KNOWN_CODES, MODIFIERS } from "./keys.js";
import { MseScreenPlayer } from "./mse.js";
import { ScreenPlayer } from "./player.js";

const $ = (id) => document.getElementById(id);
const appEl = $("app");
const canvas = $("screen");
const video = $("video");
const surface = $("surface");
const pointerEl = $("pointer");
const overlay = $("overlay");
const overlayText = $("overlay-text");
const overlayExtra = $("overlay-extra");
const overlayBtn = $("overlay-btn");
const statusEl = $("status");
const topbar = $("topbar");
const hotkeysEl = $("hotkeys");
const kbd = $("kbd");
const toastEl = $("toast");
const statsEl = $("stats");
const bigClock = $("bigclock");
const params = new URLSearchParams(location.hash.slice(1));
// WebCodecs exists only on https pages (and on localhost); over plain http the picture goes through
// Media Source instead, with more delay. "#mse" asks for that path even where it is not needed.
const useMse = (params.has("mse") || typeof VideoDecoder === "undefined") && typeof MediaSource !== "undefined";
if (useMse) appEl.classList.add("mse");
const QUALITY_LABEL = { smooth: "流畅", high: "高清", native: "原画" };
const SCROLL_GAIN = 2; // wheel units (1/120 notch) per CSS px of two-finger travel at zoom 1
// Capture and hardware encoding before a frame reaches the network. Measured by filming a PC clock:
// the clock seen in the picture ran 56-67 ms behind the page's own copy of that clock.
const CAPTURE_PIPELINE_MS = 45;

const app = {
  ws: null,
  // "t" is this run's pairing token from the QR code; "d" is a device token handed over by the http page
  token: params.get("d") || localStorage.getItem("deviceToken") || params.get("t") || "",
  hashToken: params.get("t") || "", // only good for the first pairing of this server run
  httpsPort: 8443,
  online: false,
  hinting: false, // the "switch to https" overlay is up
  allowControl: false,
  mode: "watch",
  quality: "high",
  gen: 0,
  videoW: 1920,
  videoH: 1200,
  clock: 0, // PC wall-clock time (s) of capture timestamp 0
  offset: null, // PC clock minus this phone's clock (ms), from the fastest ping
  bestRtt: Infinity,
  latency: 0, // capture to screen (ms) for the last picture drawn
  captured: 0, // capture timestamp of the last picture drawn, microseconds
  kbps: 0,
  skipped: 0,
  fps: 0,
  held: new Set(), // event.code values held through keydown
  mods: new Set(),
  attempts: 0,
  reconnectTimer: 0,
  pingId: 0,
  lastRestart: 0,
  restartTimer: 0,
  composing: false,
  model: "Android 手机",
  wakeLock: null,
  wakePending: false,
  cursor: { x: 0.5, y: 0.5, visible: false }, // pointer position on the captured monitor, 0..1
};

// ---- layout (the app may be drawn sideways when the phone cannot lock to landscape)

let rotated = false;
const size = () => (rotated ? { w: innerHeight, h: innerWidth } : { w: innerWidth, h: innerHeight });
const local = (event) => (rotated ? { x: event.clientY, y: innerWidth - event.clientX } : { x: event.clientX, y: event.clientY });
const place = (x, y, scale) => {
  const transform = `translate(${x}px,${y}px) scale(${scale})`;
  canvas.style.transform = transform;
  video.style.transform = transform;
  renderCursor();
};

const view = {
  zoom: 1,
  x: 0,
  y: 0,
  scale: 1,
  base() {
    const { w, h } = size();
    return Math.min(w / app.videoW, h / app.videoH);
  },
  layout() {
    const { w: vw, h: vh } = size();
    this.scale = this.base() * this.zoom;
    const w = app.videoW * this.scale;
    const h = app.videoH * this.scale;
    this.x = Math.min(Math.max(this.x, Math.min(0, vw - w)), Math.max(0, vw - w));
    this.y = Math.min(Math.max(this.y, Math.min(0, vh - h)), Math.max(0, vh - h));
    place(this.x, this.y, this.scale);
  },
  reset() {
    const { w: vw, h: vh } = size();
    this.zoom = 1;
    this.scale = this.base();
    this.x = (vw - app.videoW * this.scale) / 2;
    this.y = (vh - app.videoH * this.scale) / 2;
    this.layout();
  },
  pinch(factor, dx, dy, cx, cy) {
    const before = this.scale;
    this.zoom = Math.min(8, Math.max(1, this.zoom * factor));
    this.layout();
    const ratio = this.scale / before;
    this.x = cx - (cx - this.x) * ratio + dx;
    this.y = cy - (cy - this.y) * ratio + dy;
    this.layout();
  },
  toVideo(x, y) {
    return { x: (x - this.x) / this.scale, y: (y - this.y) / this.scale };
  },
};

function updateOrientation() {
  const sideways = matchMedia("(orientation: portrait)").matches && navigator.maxTouchPoints > 0;
  if (sideways !== rotated) {
    rotated = sideways;
    appEl.classList.toggle("rotate", rotated);
    view.reset();
  } else {
    view.layout();
  }
}

// ---- the pointer is drawn here, not read from the video, so it can follow the finger at once

function renderCursor() {
  if (!pointerEl) return; // an older cached page has no pointer element
  const { x, y, visible } = app.cursor;
  if (!visible || x < 0 || x > 1 || y < 0 || y > 1) {
    pointerEl.classList.remove("show"); // off the captured monitor (another screen) or disconnected
    return;
  }
  const left = view.x + x * app.videoW * view.scale;
  const top = view.y + y * app.videoH * view.scale;
  pointerEl.style.transform = `translate(${left}px, ${top}px)`;
  pointerEl.classList.add("show");
}

function setCursor(x, y) {
  app.cursor = { x, y, visible: true };
  renderCursor();
}

function previewCursor(dx, dy) {
  if (app.mode !== "control" || !app.allowControl) return;
  const width = app.videoW * view.scale;
  const height = app.videoH * view.scale;
  setCursor(
    Math.min(1, Math.max(0, app.cursor.x + dx / width)),
    Math.min(1, Math.max(0, app.cursor.y + dy / height)),
  );
}

// ---- video

const playerEvents = {
  onSize(width, height) {
    app.videoW = width;
    app.videoH = height;
    view.reset();
  },
  onFrame(capturedUs) {
    app.captured = capturedUs;
    // The PC can only time-stamp a frame once it has been captured and encoded, so what the clocks
    // give us is the transport-and-decode part; CAPTURE_PIPELINE_MS stands in for the rest.
    if (app.offset !== null) app.latency = CAPTURE_PIPELINE_MS + Date.now() + app.offset - (app.clock + capturedUs / 1e6) * 1000;
  },
  onError() {
    toast("画面解码出错，正在恢复…");
    restartVideo();
  },
  onUnsupported() {
    showOverlay("这个浏览器无法播放", "它不支持 H.264 画面。请用 Chrome 或 Edge 打开。");
  },
};

const player = useMse ? new MseScreenPlayer(video, playerEvents) : new ScreenPlayer(canvas, playerEvents);

// ---- connection

function send(message) {
  if (app.ws?.readyState !== WebSocket.OPEN) return false;
  app.ws.send(JSON.stringify(message));
  return true;
}

function control(message) {
  // anything that moves the PC's pointer or types is only allowed while controlling
  return canControl() ? send(message) : false;
}

function canControl() {
  return app.mode === "control" && app.allowControl && app.ws?.readyState === WebSocket.OPEN;
}

function connect() {
  clearTimeout(app.reconnectTimer);
  app.reconnectTimer = 0;
  if (app.ws?.readyState === WebSocket.OPEN || app.ws?.readyState === WebSocket.CONNECTING) return;
  setStatus("连接中", "");
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  app.ws = ws;
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    if (app.ws === ws) ws.send(JSON.stringify({ t: "hello", token: app.token, name: app.model }));
  };
  ws.onmessage = (event) => {
    if (app.ws !== ws) return;
    try {
      if (typeof event.data === "string") onCommand(JSON.parse(event.data));
      else onFrame(event.data);
    } catch (error) {
      console.error(error);
    }
  };
  ws.onclose = (event) => {
    if (app.ws === ws) disconnected(event);
  };
}

function retryNow() {
  // The explicit retry button must not leave the previous attempt running: its late onclose would
  // otherwise mark the new socket offline and one decoder would receive two interleaved streams.
  clearTimeout(app.reconnectTimer);
  app.reconnectTimer = 0;
  const old = app.ws;
  app.ws = null;
  if (old) {
    try {
      old.close();
    } catch (error) {
      /* already closed */
    }
  }
  connect();
}

function disconnected(event) {
  const wasOnline = app.online;
  app.online = false;
  clearTimeout(app.restartTimer);
  app.restartTimer = 0;
  releaseHeld();
  gestures.cancel();
  app.cursor.visible = false;
  renderCursor();
  if (event.code === 4401) {
    const hashToken = app.hashToken;
    if (hashToken && app.token !== hashToken) {
      // the stored pairing no longer exists on the PC: pair again with the QR code's token
      app.token = hashToken;
      app.hashToken = "";
      localStorage.removeItem("deviceToken");
      connect();
      return;
    }
    setStatus("未配对", "bad");
    showOverlay("配对已失效", "请在电脑端面板重新扫码。");
    return;
  }
  const delay = Math.min(5000, 1000 * 2 ** app.attempts);
  app.attempts += 1;
  app.reconnectTimer = setTimeout(connect, delay);
  setStatus("已断开", "bad");
  if (wasOnline || app.attempts > 1) {
    showOverlay("连接断开", `正在重连（${Math.round(delay / 1000)} 秒后）…`, "立即重试", retryNow);
  }
}

function onCommand(message) {
  switch (message.t) {
    case "welcome":
      if (message.deviceToken) {
        app.token = message.deviceToken;
        localStorage.setItem("deviceToken", message.deviceToken);
      }
      // drop the QR pairing token from the URL now that this browser has its own device token;
      // the stored device token keeps working after a reload or from the home screen
      app.hashToken = "";
      dropTokenFromHash();
      app.online = true;
      app.attempts = 0;
      app.bestRtt = Infinity;
      app.offset = null;
      app.latency = 0;
      clearTimeout(app.restartTimer);
      app.restartTimer = 0;
      app.lastRestart = 0;
      app.allowControl = message.allowControl;
      if (message.cursor) setCursor(message.cursor.x, message.cursor.y);
      // a new connection on the PC starts in watch: restore what these buttons show, so the
      // page is never "controlling" while the PC drops every input
      if (app.mode === "control" && !app.allowControl) setMode("watch");
      send({ t: "mode", mode: app.mode });
      app.httpsPort = message.httpsPort || app.httpsPort;
      app.quality = message.quality || app.quality;
      $("btn-quality").textContent = QUALITY_LABEL[app.quality];
      if (!app.hinting) hideOverlay(); // the https hint waits behind "connected" until it is answered
      setStatus("已连接", "ok");
      requestWakeLock();
      send({ t: "video", action: "start", quality: app.quality });
      if (useMse && !localStorage.getItem("httpsHintSeen")) showHttpsHint();
      if (message.dryRun) toast("电脑处于试运行模式：输入不会被执行");
      break;
    case "video.init":
      app.gen = message.gen;
      app.clock = message.clock;
      clearTimeout(app.restartTimer);
      app.restartTimer = 0;
      player.configure(message);
      break;
    case "control":
      app.allowControl = message.allowed;
      if (!message.allowed) {
        setMode("watch");
        toast("电脑端已禁止操控");
      }
      break;
    case "stats":
      app.kbps = message.kbps;
      app.skipped = message.skipped;
      if (message.clock) app.clock = message.clock;
      break;
    case "cursor":
      setCursor(message.x, message.y);
      break;
    case "pong":
      if (message.c != null) {
        const rtt = Date.now() - message.c;
        if (rtt < app.bestRtt) {
          app.bestRtt = rtt;
          app.offset = message.now * 1000 + rtt / 2 - Date.now();
        }
      }
      break;
    case "notice":
      toast(message.text);
      break;
    default:
  }
}

function onFrame(buffer) {
  if (buffer.byteLength < 16) return;
  const head = new DataView(buffer, 0, 16);
  if (head.getUint8(0) !== 1) return;
  const captured = head.getUint32(8, true) + head.getUint32(12, true) * 4294967296; // EncodedVideoChunk takes a number, not a BigInt
  player.decode(head.getUint32(4, true), (head.getUint8(1) & 1) === 1, captured, new Uint8Array(buffer, 16));
}

function dropTokenFromHash() {
  const rest = new URLSearchParams(location.hash.slice(1));
  if (!rest.has("t") && !rest.has("d")) return;
  rest.delete("t");
  rest.delete("d");
  const hash = rest.toString();
  history.replaceState(null, "", `${location.pathname}${location.search}${hash ? `#${hash}` : ""}`);
}

function restartVideo() {
  const now = performance.now();
  if (!app.online) return;
  const wait = 3000 - (now - app.lastRestart);
  if (wait > 0) {
    // Never lose a recovery request to the rate limit: retry it when the cooldown ends instead.
    if (!app.restartTimer) {
      app.restartTimer = setTimeout(() => {
        app.restartTimer = 0;
        restartVideo();
      }, wait);
    }
    return;
  }
  app.lastRestart = now;
  send({ t: "video", action: "restart" });
}

// ---- modes and UI

function setMode(mode) {
  if (mode === app.mode) return;
  app.mode = mode;
  topbar.classList.toggle("watch", mode !== "control");
  $("mode-watch").classList.toggle("on", mode === "watch");
  $("mode-control").classList.toggle("on", mode === "control");
  if (mode !== "control") {
    releaseHeld();
    gestures.cancel();
    hotkeysEl.classList.remove("open");
    $("btn-keys").classList.remove("on");
    kbd.blur();
  }
  send({ t: "mode", mode });
  requestWakeLock();
}

function setStatus(text, tone) {
  statusEl.textContent = text;
  statusEl.className = `pill ${tone}`;
}

let toastTimer = 0;
function toast(text) {
  toastEl.textContent = text;
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove("show"), 3200);
}

function showOverlay(text, extra, buttonLabel, action) {
  app.hinting = false; // any other overlay replaces the https hint
  overlayText.textContent = text;
  overlayExtra.innerHTML = extra;
  overlayBtn.classList.toggle("hidden", !buttonLabel);
  overlayBtn.textContent = buttonLabel || "";
  overlayBtn.onclick = action || null;
  overlay.classList.remove("hidden");
}

function hideOverlay() {
  overlay.classList.add("hidden");
}

async function enterFullscreen() {
  try {
    await document.documentElement.requestFullscreen({ navigationUI: "hide" });
  } catch (error) {
    /* already fullscreen or not allowed; the layout works either way */
  }
  try {
    await screen.orientation?.lock?.("landscape");
  } catch (error) {
    /* browsers that cannot lock orientation get the rotated layout instead */
  }
  updateOrientation();
}

async function requestWakeLock() {
  if (!("wakeLock" in navigator) || document.visibilityState !== "visible") return;
  if (app.wakePending || (app.wakeLock && !app.wakeLock.released)) return;
  app.wakePending = true;
  try {
    const lock = await navigator.wakeLock.request("screen");
    app.wakeLock = lock;
    lock.addEventListener?.("release", () => {
      if (app.wakeLock === lock) app.wakeLock = null;
    });
  } catch (error) {
    app.wakeLock = null;
  } finally {
    app.wakePending = false;
  }
}

// ---- touch

const gestures = new Gestures(
  surface,
  {
    onMove: (dx, dy) => {
      control({ t: "mouse", dx: dx / view.scale, dy: dy / view.scale });
      previewCursor(dx, dy); // move the drawn pointer at once; the PC confirms it a moment later
    },
    onAbs: (x, y) => {
      const v = view.toVideo(x, y);
      const nx = Math.min(1, Math.max(0, v.x / app.videoW));
      const ny = Math.min(1, Math.max(0, v.y / app.videoH));
      control({ t: "abs", x: nx, y: ny });
      if (app.mode === "control" && app.allowControl) setCursor(nx, ny);
    },
    onClick: (button) => control({ t: "click", b: button }),
    onButton: (button, down) => control({ t: "button", b: button, down }),
    onScroll: (dx, dy) => control({ t: "wheel", dx: (SCROLL_GAIN * dx) / view.scale, dy: (-SCROLL_GAIN * dy) / view.scale }),
    onPinch: (factor, dx, dy, cx, cy) => view.pinch(factor, dx, dy, cx, cy),
  },
  local,
);

// ---- keyboard

function pressHotkey(chord) {
  if (!canControl()) {
    toast("请先切换到操控模式");
    return;
  }
  if (CONFIRM_FIRST.has(chord) && !confirm("这会锁定电脑。锁屏画面无法远程查看，也无法远程解锁。确定吗？")) return;
  control({ t: "key", k: chord });
}

function releaseHeld() {
  const modifiers = [...app.mods]
    .map((name) => MODIFIERS.find(([key]) => key === name)?.[2])
    .filter(Boolean);
  for (const code of new Set([...app.held, ...modifiers])) send({ t: "keyup", code });
  app.held.clear();
  app.mods.clear();
  for (const button of hotkeysEl.querySelectorAll("button.active")) button.classList.remove("active");
}

function buildHotkeys() {
  const add = (label, onDown) => {
    const button = document.createElement("button");
    button.textContent = label;
    button.addEventListener("pointerdown", (event) => {
      event.preventDefault(); // keep the on-screen keyboard open
      onDown(button);
    });
    hotkeysEl.append(button);
    return button;
  };
  const heading = (text) => {
    const h = document.createElement("h3");
    h.textContent = text;
    hotkeysEl.append(h);
  };

  heading("修饰键（点一下保持按下）");
  for (const [name, label, code] of MODIFIERS) {
    add(label, (button) => {
      if (app.mods.has(name)) {
        app.mods.delete(name);
        button.classList.remove("active");
        control({ t: "keyup", code });
      } else {
        if (!control({ t: "keydown", code })) {
          toast("请先切换到操控模式");
          return;
        }
        app.mods.add(name);
        button.classList.add("active");
      }
    });
  }
  heading("鼠标");
  add("按住左键", (button) => {
    if (!gestures.locked && !canControl()) {
      toast("请先切换到操控模式");
      return;
    }
    gestures.setLock(!gestures.locked);
    button.classList.toggle("active", gestures.locked);
  });
  add("右键", () => control({ t: "click", b: "right" }));
  add("中键", () => control({ t: "click", b: "middle" }));
  add("指针:滑动", (button) => {
    gestures.mode = gestures.mode === "trackpad" ? "touch" : "trackpad";
    button.textContent = gestures.mode === "trackpad" ? "指针:滑动" : "指针:点哪";
  });
  for (const { title, keys } of KEY_GROUPS) {
    heading(title);
    for (const [chord, label] of keys) add(label, () => pressHotkey(chord));
  }
  if (useMse) {
    heading("连接");
    add("切换到 https（延迟更低）", () => showHttpsHint());
  }
}

// ---- the step from plain http to https

function showHttpsHint() {
  // The https page is another origin: it cannot read the pairing kept here, so the token travels along.
  showOverlay(
    "可以再快一点",
    `<p>现在是通过 http 连接的兼容模式，画面比低延迟模式慢一些。安装一次电脑的证书后就能切换，之后还能“添加到主屏幕”当独立应用用。</p>
     <ol>
       <li>下载证书：<a href="/ca.crt" download>PhonePC-CA.crt</a>。下载完成后点“打开”，给证书起个名字并确认。手机需要先设置锁屏密码。</li>
       <li>如果下载后没有弹出安装：打开手机设置，搜索“加密与凭据”或“安装证书”，选择“CA 证书”，再选刚下载的文件。</li>
       <li>回到这里，点下面的按钮。</li>
     </ol>
     <button id="open-https" class="primary">打开 https 版</button>`,
    "继续用兼容模式",
    () => {
      localStorage.setItem("httpsHintSeen", "1");
      app.hinting = false;
      hideOverlay();
    },
  );
  app.hinting = true;
  $("open-https").addEventListener("click", () => {
    // Build this at click time: welcome has usually replaced the QR token with this device's own
    // token and supplied the configured https port by then.
    location.href = `https://${location.hostname}:${app.httpsPort}/#d=${encodeURIComponent(app.token)}`;
  });
}

kbd.addEventListener("beforeinput", (event) => {
  if (event.isComposing || app.composing || !event.cancelable) return;
  const type = event.inputType;
  if (type === "insertText" || type === "insertReplacementText") {
    if (event.data) control({ t: "text", text: event.data });
  } else if (type === "deleteContentBackward") {
    control({ t: "key", k: "backspace" });
  } else if (type === "deleteWordBackward") {
    control({ t: "key", k: "ctrl+backspace" });
  } else if (type === "insertLineBreak" || type === "insertParagraph") {
    control({ t: "key", k: "enter" });
  } else {
    return;
  }
  event.preventDefault();
  kbd.value = "";
});

kbd.addEventListener("input", (event) => {
  // keyboards that insert text without a cancelable beforeinput
  if (event.isComposing || app.composing) return;
  const text = kbd.value;
  kbd.value = "";
  if (text) control({ t: "text", text });
});

kbd.addEventListener("compositionstart", () => {
  app.composing = true;
});
kbd.addEventListener("compositionend", () => {
  app.composing = false;
});

window.addEventListener("keydown", (event) => {
  // a physical keyboard attached to the phone acts like the PC's own, IME included
  if (event.isComposing || !KNOWN_CODES.test(event.code)) return;
  event.preventDefault();
  if (!app.held.has(event.code) && control({ t: "keydown", code: event.code })) {
    app.held.add(event.code);
  }
});

window.addEventListener("keyup", (event) => {
  if (KNOWN_CODES.test(event.code)) event.preventDefault();
  if (app.held.delete(event.code)) control({ t: "keyup", code: event.code });
});

// ---- housekeeping

function tick() {
  const now = performance.now();
  app.fps = ((player.decoded - tick.decoded) * 1000) / Math.max(now - tick.at, 1);
  tick.decoded = player.decoded;
  tick.at = now;
  if (!app.online) return;
  send({ t: "cstats", fps: Math.round(app.fps), queue: player.queue, latency: Math.round(app.latency) });
  if (player.queue > 12) restartVideo(); // the decoder cannot keep up: start over on a keyframe
  if (statsEl.classList.contains("show")) {
    statsEl.textContent = `${app.fps.toFixed(0)} fps · ${(app.kbps / 1000).toFixed(1)} Mbps · 延迟 ${Math.round(app.latency)} ms · 解码队列 ${player.queue} · 跳过 ${app.skipped} 帧`;
  }
}
tick.decoded = 0;
tick.at = performance.now();

function ping() {
  if (app.online) send({ t: "ping", n: ++app.pingId, c: Date.now() });
}

$("mode-watch").addEventListener("click", () => setMode("watch"));
$("mode-control").addEventListener("click", () => {
  if (!app.allowControl) {
    toast("电脑端已禁止操控");
    return;
  }
  setMode("control");
});
$("btn-keys").addEventListener("click", (event) => {
  hotkeysEl.classList.toggle("open");
  event.currentTarget.classList.toggle("on", hotkeysEl.classList.contains("open"));
});
$("btn-kbd").addEventListener("click", () => kbd.focus());
// The hidden textarea keeps focus after the IME is dismissed, and the next touch would open it
// again; touching the trackpad means the user is done typing.
surface.addEventListener("pointerdown", () => {
  if (document.activeElement === kbd) kbd.blur();
});
$("btn-quality").addEventListener("click", (event) => {
  const order = Object.keys(QUALITY_LABEL);
  app.quality = order[(order.indexOf(app.quality) + 1) % order.length];
  event.currentTarget.textContent = QUALITY_LABEL[app.quality];
  send({ t: "video", action: "start", quality: app.quality });
});
$("btn-fullscreen").addEventListener("click", enterFullscreen);

function setReadout(on) {
  statsEl.classList.toggle("show", on);
  bigClock.classList.toggle("show", on && app.offset !== null);
  if (on) {
    tick();
    requestAnimationFrame(drawClock);
  }
}

function drawClock() {
  if (!statsEl.classList.contains("show")) {
    bigClock.classList.remove("show"); // the readout was switched off between two frames
    return;
  }
  // the PC's clock as this page estimates it right now
  bigClock.classList.toggle("show", app.offset !== null);
  const now = new Date(Date.now() + (app.offset ?? 0));
  const pad = (value, width = 2) => String(value).padStart(width, "0");
  bigClock.textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}.${pad(now.getMilliseconds(), 3)}`;
  requestAnimationFrame(drawClock);
}

let statusPress = 0;
statusEl.addEventListener("pointerdown", () => {
  statusPress = setTimeout(() => setReadout(!statsEl.classList.contains("show")), 600); // long-press: lag and frame readout
});
statusEl.addEventListener("pointerup", () => clearTimeout(statusPress));
statusEl.addEventListener("pointercancel", () => clearTimeout(statusPress));

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    releaseHeld();
    gestures.cancel(); // never leave the PC's left button or a key held while this page is away
    return;
  }
  requestWakeLock();
  if (useMse) video.play().catch(() => {});
  if (!app.online) connect();
});
window.addEventListener("resize", updateOrientation);
let viewportHeight = innerHeight;
window.addEventListener("resize", () => {
  const height = innerHeight;
  // closing the IME makes the viewport grow; drop the focus so no later touch opens it again
  if (height > viewportHeight + 80 && document.activeElement === kbd) kbd.blur();
  viewportHeight = height;
});
window.addEventListener("blur", () => {
  releaseHeld();
  gestures.cancel();
});

navigator.userAgentData?.getHighEntropyValues?.(["model"]).then((values) => {
  if (values.model) app.model = values.model;
});

buildHotkeys();
overlayBtn.onclick = enterFullscreen;
document.addEventListener("pointerdown", () => requestWakeLock(), { passive: true });
updateOrientation();
Object.assign((window.phonepc = app), { setReadout, player, useMse }); // handy in the browser console when something feels off
if (useMse) {
  connect();
  // a browser only starts a muted video by itself some of the time; any touch is a good moment to insist
  document.addEventListener("pointerdown", () => video.play().catch(() => {}), { passive: true });
} else if (typeof VideoDecoder === "undefined") {
  showOverlay("这个浏览器无法播放", "请用 Chrome 或 Edge 打开。");
} else {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  connect();
}
if (!window.isSecureContext && !["localhost", "127.0.0.1"].includes(location.hostname)) {
  toast("当前是普通 http 连接：无法常亮，也不能添加到主屏幕");
}
setInterval(tick, 1000);
setInterval(ping, 2000);
