// Turns touches on the overlay into trackpad or touch input for the PC.
//
// trackpad mode (the finger never points at the picture, it drives the pointer):
//   one finger: drag  move the pointer      tap  left click      press and hold  right click
//               tap, then touch again right away and drag  left-button drag
//   two fingers: drag together  scroll      move apart or together  zoom the view
//                tap  right click
//   three fingers: tap  middle click
// touch mode: the finger acts on the picture itself; taps click where they land.

const TAP_SLOP = 10; // CSS px a finger may drift and still count as a tap
const TAP_MS = 280;
const DOUBLE_TAP_MS = 330; // touching again this soon after a tap starts a drag
const DOUBLE_TAP_PX = 56;
const LONG_PRESS_MS = 500;
const DECIDE_PX = 8; // two-finger travel before the gesture is scroll or pinch
const PINCH_PX = 16;

export class Gestures {
  constructor(surface, actions, local) {
    this.surface = surface;
    this.actions = actions;
    this.local = local; // event -> {x, y} in app coordinates
    this.mode = "trackpad";
    this.pointers = new Map();
    this.gesture = null;
    this.lastTap = null;
    this.leftDown = false; // a touch holds the left button
    this.locked = false; // drag lock: the left button stays held between touches

    surface.addEventListener("pointerdown", (event) => this.down(event));
    surface.addEventListener("pointermove", (event) => this.move(event));
    surface.addEventListener("pointerup", (event) => this.up(event));
    surface.addEventListener("pointercancel", (event) => this.up(event, true));
    for (const type of ["touchstart", "touchmove", "touchend", "contextmenu"]) {
      surface.addEventListener(type, (event) => event.preventDefault(), { passive: false });
    }
  }

  down(event) {
    const { x, y } = this.local(event);
    try {
      this.surface.setPointerCapture(event.pointerId);
    } catch (error) {
      /* the pointer is already gone; the gesture simply ends early */
    }
    this.pointers.set(event.pointerId, { x, y });
    if (this.pointers.size === 1) {
      this.gesture = { type: "single", x, y, sx: x, sy: y, time: performance.now(), moved: false, drag: false, long: false };
      this.beginSingle(this.gesture);
    } else if (this.pointers.size === 2) {
      this.beginDouble();
    } else {
      this.abandonSingle();
      this.gesture = { type: "multi", x, y, sx: x, sy: y, time: performance.now(), moved: false };
    }
  }

  beginSingle(g) {
    const last = this.lastTap;
    const again = last && g.time - last.time < DOUBLE_TAP_MS && Math.hypot(g.x - last.x, g.y - last.y) < DOUBLE_TAP_PX;
    if (this.locked) {
      g.drag = true;
    } else if (this.mode === "trackpad" && again) {
      this.lastTap = null;
      g.drag = true;
      this.press(true);
    } else if (this.mode === "trackpad") {
      g.timer = setTimeout(() => {
        if (this.gesture === g && !g.moved) g.long = true;
      }, LONG_PRESS_MS);
    } else {
      this.actions.onAbs(g.x, g.y);
    }
  }

  beginDouble() {
    this.abandonSingle();
    const [a, b] = this.pointers.values();
    const cx = (a.x + b.x) / 2;
    const cy = (a.y + b.y) / 2;
    const d = Math.hypot(a.x - b.x, a.y - b.y) || 1;
    this.gesture = { type: "double", mode: null, cx, cy, d, cx0: cx, cy0: cy, d0: d, time: performance.now() };
  }

  move(event) {
    const finger = this.pointers.get(event.pointerId);
    if (!finger) return;
    const { x, y } = this.local(event);
    const g = this.gesture;
    finger.x = x;
    finger.y = y;
    if (!g) return;
    if (g.type === "single") {
      if (!g.moved) {
        if (Math.hypot(x - g.sx, y - g.sy) < TAP_SLOP) return;
        g.moved = true;
        clearTimeout(g.timer);
        if (this.mode === "touch") {
          g.drag = true;
          this.press(true);
        }
      }
      if (this.mode === "touch") this.actions.onAbs(x, y);
      else this.actions.onMove(x - g.x, y - g.y);
      g.x = x;
      g.y = y;
    } else if (g.type === "double") {
      const [a, b] = this.pointers.values();
      const cx = (a.x + b.x) / 2;
      const cy = (a.y + b.y) / 2;
      const d = Math.hypot(a.x - b.x, a.y - b.y) || 1;
      if (!g.mode) {
        const spread = Math.abs(d - g.d0);
        const travel = Math.hypot(cx - g.cx0, cy - g.cy0);
        if (spread > PINCH_PX && spread >= travel) g.mode = "pinch";
        else if (travel > DECIDE_PX) g.mode = "scroll";
      }
      if (g.mode === "scroll") this.actions.onScroll(cx - g.cx, cy - g.cy);
      else if (g.mode === "pinch") this.actions.onPinch(d / g.d, cx - g.cx, cy - g.cy, cx, cy);
      Object.assign(g, { cx, cy, d });
    } else if (g.type === "multi" && Math.hypot(x - g.sx, y - g.sy) > TAP_SLOP) {
      g.moved = true;
    }
  }

  up(event, cancelled = false) {
    this.pointers.delete(event.pointerId);
    const g = this.gesture;
    if (!g) return;
    if (g.type === "single") {
      clearTimeout(g.timer);
      if (g.drag) {
        if (!this.locked) this.press(false);
      } else if (!cancelled) {
        const quick = performance.now() - g.time < TAP_MS;
        if (!g.moved && quick) {
          this.actions.onClick("left");
          this.lastTap = { x: g.x, y: g.y, time: g.time };
        } else if (!g.moved && g.long) {
          this.actions.onClick("right");
        }
      }
    } else if (!cancelled && !g.moved && !g.mode && performance.now() - g.time < TAP_MS) {
      this.actions.onClick(g.type === "double" ? "right" : "middle");
    }
    // a finger left over from a multi-finger gesture does nothing until it lifts
    this.gesture = this.pointers.size ? { type: "idle" } : null;
  }

  abandonSingle() {
    const g = this.gesture;
    if (g?.type !== "single") return;
    clearTimeout(g.timer);
    if (g.drag && !this.locked) this.press(false);
    this.gesture = null;
  }

  press(down) {
    if (down === this.leftDown) return;
    this.leftDown = down;
    this.actions.onButton("left", down);
  }

  setLock(on) {
    this.locked = on;
    this.press(on);
    if (this.gesture?.type === "single" && !on) this.gesture.drag = false;
  }

  cancel() {
    // the phone stopped controlling or lost the connection: let go of everything
    this.abandonSingle();
    this.gesture = null;
    this.pointers.clear();
    this.locked = false;
    this.press(false);
  }
}
