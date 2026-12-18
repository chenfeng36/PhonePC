// Playback through Media Source, for pages opened over plain http where WebCodecs does not exist.
// Frames are wrapped into fragmented MP4 as they arrive.
//
// It costs more delay than WebCodecs, in two ways that cannot be avoided: a frame is only handed
// over once the next one has shown how long it lasts (or after HOLD_MS on its own), and the browser
// keeps a cushion of video ahead of the playhead so playback does not stutter.
import { initSegment, mediaSegment } from "./mp4.js";
import { decodeBase64 } from "./player.js";

const TIMESCALE = 90000;
const HOLD_MS = 40; // a frame still alone after this long is shown without waiting for the next one
const MAX_FRAME_US = 500000; // a still desktop can be quiet for a long time; do not stretch one frame further
const TARGET_BEHIND = 0.05; // seconds of video to keep ahead of the playhead
const CATCH_UP = 0.6; // further behind than this: jump toward the live edge

// what the source buffer may be given, in order of preference; the stream is always H.264
const H264 = ["avc1.640028", "avc1.64001f", "avc1.42e01f"];

// Array.prototype.findLastIndex needs Chrome 97; the plain-http fallback also serves older browsers
// that lack WebCodecs, so do the short backwards scan directly.
function findLastIndex(items, predicate) {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (predicate(items[index], index, items)) return index;
  }
  return -1;
}

function pickCodec(codec) {
  for (const candidate of [codec, ...H264]) {
    const type = `video/mp4; codecs="${candidate}"`;
    if (MediaSource.isTypeSupported(type)) return type;
  }
  return null;
}

export class MseScreenPlayer {
  constructor(video, events = {}) {
    this.video = video;
    this.events = events; // onSize, onFrame(captureTimestampUs), onError, onUnsupported
    this.buffer = null;
    this.generation = 0;
    this.decoded = 0;
    this.session = 0;
  }

  /** Same shape as ScreenPlayer.configure, so the app does not need to know which one it has. */
  configure({ gen, codec, description, width, height }) {
    this.close();
    this.generation = gen;
    this.width = width;
    this.height = height;
    this.avcC = decodeBase64(description);
    this.codec = pickCodec(codec);
    this.sequence = 1;
    this.cursor = 0; // end of the video handed over so far, in timescale units
    this.marks = []; // where on that timeline each frame sits, to report its capture time
    this.held = null;
    this.pending = []; // frames that arrived before the source was ready
    this.outbox = []; // segments waiting for the source buffer
    this.timer = 0;
    this.trimmed = 0;
    this.events.onSize?.(width, height);
    if (!this.codec) {
      this.events.onUnsupported?.();
      return;
    }
    const source = new MediaSource();
    this.source = source;
    // a page policy that refuses the blob: source shows up here and nowhere else
    this.video.addEventListener("error", () => this.source === source && this.fail(this.video.error?.message ?? "video error"));
    this.video.src = URL.createObjectURL(source);
    source.addEventListener("sourceopen", () => this.open(source), { once: true });
    this.watch = setInterval(() => this.follow(), 100);
    const session = this.session;
    const presented = (_, metadata) => {
      if (session !== this.session) return; // a newer stream has taken over
      this.presented(metadata);
      this.video.requestVideoFrameCallback(presented);
    };
    this.video.requestVideoFrameCallback?.(presented);
  }

  open(source) {
    if (source !== this.source) return;
    this.buffer = source.addSourceBuffer(this.codec);
    this.buffer.addEventListener("updateend", () => this.push());
    this.buffer.addEventListener("error", () => this.fail("浏览器拒绝了这段画面"));
    this.outbox.push(initSegment(this.width, this.height, this.avcC, TIMESCALE));
    for (const frame of this.pending) this.decode(frame.gen, frame.key, frame.timestamp, frame.data);
    this.pending = [];
    this.push();
  }

  decode(gen, key, timestamp, data) {
    if (gen !== this.generation) return;
    if (!this.buffer) {
      // keep what arrived early, but only since the newest keyframe: nothing older can be shown
      this.pending.push({ gen, key, timestamp, data });
      this.pending = this.pending.slice(Math.max(0, findLastIndex(this.pending, (frame) => frame.key)));
      return;
    }
    clearTimeout(this.timer);
    if (this.held) {
      this.emit(this.held, Math.min(Math.max(timestamp - this.held.timestamp, 1000), MAX_FRAME_US));
    }
    this.held = { key, timestamp, data };
    this.timer = setTimeout(() => this.expire(), HOLD_MS);
  }

  // Nothing followed for a while, so the frame's true length is unknown. Give it a short one rather
  // than a long one: the next frame then follows on the timeline as soon as it exists, and the
  // playhead simply waits at the last frame, which is what a still screen should look like.
  expire() {
    const frame = this.held;
    const last = this.marks[this.marks.length - 1];
    const previous = last ? frame.timestamp - last.timestamp : 17000;
    this.emit(frame, Math.min(Math.max(previous, 1000), 50000));
    this.held = null;
  }

  emit(frame, durationUs) {
    const duration = Math.max(1, Math.round((durationUs * TIMESCALE) / 1e6));
    this.marks.push({ time: this.cursor, timestamp: frame.timestamp });
    this.outbox.push(mediaSegment(this.sequence++, { time: this.cursor, duration, key: frame.key, data: frame.data }));
    this.cursor += duration;
    this.push();
  }

  // The browser takes one segment at a time and reports when it has digested it.
  push() {
    const buffer = this.buffer;
    if (!buffer || buffer.updating || this.outbox.length === 0) return;
    try {
      buffer.appendBuffer(this.outbox.shift());
    } catch (error) {
      this.fail(error);
    }
    if (this.video.paused && this.video.readyState >= 2) this.video.play().catch(() => {});
  }

  get queue() {
    return this.outbox.length + (this.buffer?.updating ? 1 : 0);
  }

  presented({ mediaTime }) {
    this.decoded += 1;
    const time = mediaTime * TIMESCALE;
    const index = findLastIndex(this.marks, (mark) => mark.time <= time);
    if (index >= 0) this.events.onFrame?.(this.marks[index].timestamp);
  }

  // Every tenth of a second: keep the playhead a little behind the live edge, neither closer nor much further.
  follow() {
    const video = this.video;
    const edge = this.cursor / TIMESCALE;
    const behind = edge - video.currentTime;
    if (behind > CATCH_UP) {
      video.currentTime = Math.max(0, edge - 0.3);
    } else if (video.paused && this.outbox.length === 0 && !this.buffer?.updating) {
      video.play().catch(() => {});
    }
    // too close to the edge: play a little slowly so a cushion builds up again
    video.playbackRate = behind < TARGET_BEHIND && !video.paused ? 0.85 : 1;
    if (!this.buffer || this.buffer.updating || this.outbox.length > 0) return;
    if (video.currentTime - this.trimmed > 4) {
      this.trimmed = video.currentTime;
      const cutoff = Math.max(0, video.currentTime - 2);
      try {
        this.buffer.remove(0, cutoff); // what has been watched is never needed again
      } catch (error) {
        /* the source has been replaced meanwhile */
      }
      // marks grow with the stream; keep only the ones the playhead can still reach
      const limit = cutoff * TIMESCALE;
      let drop = 0;
      while (drop < this.marks.length - 1 && this.marks[drop].time < limit) drop += 1;
      if (drop) this.marks.splice(0, drop);
    }
  }

  fail(error) {
    this.events.onError?.(String(error));
  }

  close() {
    this.session += 1;
    clearTimeout(this.timer);
    clearInterval(this.watch);
    this.buffer = null;
    this.held = null;
    this.pending = [];
    this.outbox = [];
    this.marks = [];
    if (this.source) {
      URL.revokeObjectURL(this.video.src);
      this.video.removeAttribute("src");
      this.video.load();
      this.source = null;
    }
  }
}
