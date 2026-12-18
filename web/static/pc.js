// PC page: pairing QR, who is connected, and the switches that stop remote control.
const $ = (id) => document.getElementById(id);
const qrsEl = $("qrs");
const entryEl = $("entry-url");
const secureEl = $("secure-urls");
const warningsEl = $("warnings");
const usbEl = $("usb");
const usbQrEl = $("usb-qr");
const usbUrlEl = $("usb-url");
const usbNoteEl = $("usb-note");
const clientsBody = document.querySelector("#clients tbody");
const clientsEmptyEl = $("clients-empty");
const devicesEl = $("devices");
const dryRunEl = $("dryrun");
const dryRunEventsEl = $("dryrun-events");
const allowEl = $("allow");
const firewallBtn = $("btn-firewall");
const firewallResult = $("firewall-result");

let socket = null;
let shuttingDown = false;
let pendingAllow = null; // the value we sent, so a stale tick cannot flip the checkbox back
const lastSections = new Map();
const clientRows = new Map();

function command(value) {
  if (socket?.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(value));
  return true;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function link(url, label) {
  const anchor = element("a", "", label);
  anchor.href = url;
  return anchor;
}

// Only rebuild a section when its own input changed. The server pushes state once a second, and
// replacing a button between pointerdown and pointerup makes that click disappear.
function changed(section, value) {
  const signature = JSON.stringify(value);
  if (lastSections.get(section) === signature) return false;
  lastSections.set(section, signature);
  return true;
}

function render(state) {
  if (changed("links", [state.qrs, state.entryUrls, state.secureUrls])) {
    qrsEl.replaceChildren(
      ...state.qrs.map(({ host, qr }) => {
        const box = element("div", "pair-qr");
        const code = element("div", "qr");
        code.innerHTML = qr;
        box.append(code, element("div", "qr-label", host));
        return box;
      }),
    );
    entryEl.replaceChildren(...state.entryUrls.map((url) => link(url, new URL(url).host)));
    secureEl.replaceChildren(...state.secureUrls.map((url) => link(url, new URL(url).host)));
  }
  if (pendingAllow !== null && state.allowControl === pendingAllow) pendingAllow = null;
  if (pendingAllow === null && state.allowControl !== allowEl.checked) allowEl.checked = state.allowControl;
  if (changed("warnings", [state.firewall, state.dryRun, state.elevated])) renderWarnings(state);
  if (changed("usb", [state.usbUrl, state.usbQr, state.usbNote])) renderUsb(state);
  renderClients(state);
  if (changed("devices", state.devices)) renderDevices(state);
  if (changed("dryrun", [state.dryRun, state.dryRunEvents])) renderDryRun(state);
}

function renderDryRun(state) {
  dryRunEl.classList.toggle("hidden", !state.dryRun);
  if (!state.dryRun) return;
  dryRunEventsEl.textContent = (state.dryRunEvents || []).map((event) => JSON.stringify(event)).join("\n");
}

function renderUsb(state) {
  const waiting = state.usbNote === "unauthorized";
  usbEl.classList.toggle("hidden", !state.usbUrl && !waiting);
  if (state.usbUrl) {
    usbQrEl.innerHTML = state.usbQr;
    usbUrlEl.replaceChildren(link(state.usbUrl, state.usbUrl));
  }
  usbQrEl.classList.toggle("hidden", !state.usbUrl);
  usbNoteEl.textContent = waiting ? "检测到用数据线连接的手机，但它还没有允许这台电脑调试：解锁手机，在“允许 USB 调试吗？”的提示里点“允许”。" : "";
}

function renderWarnings(state) {
  warningsEl.replaceChildren();
  const statusKnown = Object.keys(state.firewall || {}).length > 0;
  const missing = Object.entries(state.firewall || {}).filter(([, ok]) => !ok).length;
  firewallBtn.disabled = !statusKnown || !missing;
  firewallBtn.textContent = !statusKnown ? "检查防火墙…" : missing ? "放行防火墙" : "防火墙已放行";
  if (missing) {
    const box = element("div", "warn");
    box.append(
      element("div", "", "Windows 防火墙还没放行，手机连不上这台电脑。"),
      Object.assign(element("button", "", "放行防火墙"), { onclick: () => command({ cmd: "firewall" }) }),
    );
    warningsEl.append(box);
  }
  if (state.dryRun) {
    warningsEl.append(element("div", "note", "当前是试运行模式：手机发来的键鼠输入只记录，不会执行。"));
  }
  if (!state.elevated) {
    const box = element("div", "note");
    box.append(
      element("div", "", "当前不是管理员身份，无法操控以管理员身份运行的窗口（任务管理器、部分安装程序）。"),
      Object.assign(element("button", "", "以管理员身份重启"), { onclick: () => command({ cmd: "elevate" }) }),
    );
    warningsEl.append(box);
  }
}

function renderClients(state) {
  clientsEmptyEl.hidden = state.clients.length > 0;
  const seen = new Set();
  for (const client of state.clients) {
    seen.add(client.id);
    let entry = clientRows.get(client.id);
    if (!entry) {
      const row = document.createElement("tr");
      const cells = Array.from({ length: 7 }, () => row.appendChild(element("td")));
      const actions = document.createElement("td");
      actions.append(Object.assign(element("button", "", "断开"), {
        onclick: () => command({ cmd: "disconnect", id: client.id }),
      }));
      row.append(actions);
      entry = { row, cells };
      clientRows.set(client.id, entry);
      clientsBody.append(row);
    }
    const values = [
      client.name,
      client.peer,
      client.secure ? "加密" : "普通",
      client.mode === "control" ? "操控中" : "观看",
      client.quality,
      client.streaming ? `${client.fps} 帧/秒` : "—",
      client.streaming ? `${(client.kbps / 1000).toFixed(1)} Mbps` : "—",
    ];
    values.forEach((text, index) => {
      if (entry.cells[index].textContent !== text) entry.cells[index].textContent = text;
    });
  }
  for (const [id, entry] of clientRows) {
    if (!seen.has(id)) {
      entry.row.remove();
      clientRows.delete(id);
    }
  }
}

function renderDevices(state) {
  devicesEl.replaceChildren(
    ...state.devices.map((device) => {
      const item = document.createElement("li");
      item.append(element("span", "", `${device.name}（${device.paired}）`));
      item.append(Object.assign(element("button", "danger", "取消配对"), { onclick: () => command({ cmd: "revoke", id: device.id }) }));
      return item;
    }),
  );
  devicesEl.nextElementSibling.hidden = state.devices.length > 0; // "no devices yet"
}

function connect() {
  if (shuttingDown) return;
  socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/pc-ws`);
  const ws = socket;
  ws.onopen = () => { pendingAllow = null; };
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.t === "firewall") {
      firewallResult.textContent = message.ok ? "已放行。" : "没有完成：管理员提示被取消或失败。";
    } else if (message.t === "notice") {
      firewallResult.textContent = message.text;
    } else {
      render(message);
    }
  };
  ws.onclose = () => {
    if (!shuttingDown) setTimeout(connect, 1000);
  };
}

allowEl.addEventListener("change", () => {
  pendingAllow = allowEl.checked;
  command({ cmd: "allow", value: pendingAllow });
});
firewallBtn.addEventListener("click", () => command({ cmd: "firewall" }));
$("btn-disconnect").addEventListener("click", () => command({ cmd: "disconnect" }));
$("btn-quit").addEventListener("click", () => {
  if (command({ cmd: "quit" })) {
    shuttingDown = true;
    firewallResult.textContent = "正在退出…";
  } else {
    firewallResult.textContent = "面板连接已断开，无法发送退出命令。";
  }
});

connect();
