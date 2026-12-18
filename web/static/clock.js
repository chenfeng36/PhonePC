// Shows the PC clock in big digits. Hold it up in the phone's picture and compare it with the clock the
// phone page draws itself (long-press the status pill there): the difference is the real delay.
const canvas = document.getElementById("screen");
const ctx = canvas.getContext("2d");
canvas.style.width = `${canvas.width}px`;
canvas.style.height = `${canvas.height}px`;

function stamp() {
  const now = new Date();
  const pad = (value, width = 2) => String(value).padStart(width, "0");
  return `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}.${pad(now.getMilliseconds(), 3)}`;
}

function fit() {
  const scale = Math.min(innerWidth / canvas.width, innerHeight / canvas.height);
  canvas.style.transform = `translate(${(innerWidth - canvas.width * scale) / 2}px,${(innerHeight - canvas.height * scale) / 2}px) scale(${scale})`;
}

function draw() {
  ctx.fillStyle = "#06120a";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = "#6ee7a8";
  ctx.font = "bold 190px Consolas, monospace";
  ctx.textBaseline = "middle";
  ctx.fillText(stamp(), 90, canvas.height / 2);
  requestAnimationFrame(draw);
}

fit();
addEventListener("resize", fit);
draw();
