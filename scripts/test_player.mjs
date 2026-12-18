// WebCodecs player regression: an errored decoder must be replaceable, and late outputs ignored.
//     node scripts/test_player.mjs
import assert from "node:assert/strict";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

class FakeDecoder {
  static last = null;
  static throwOnConfigure = false;
  constructor(init) {
    this.init = init;
    this.state = "unconfigured";
    this.decodeQueueSize = 0;
    this.config = null;
    FakeDecoder.last = this;
  }
  configure(config) {
    if (this.state === "closed") throw Object.assign(new Error("closed"), { name: "InvalidStateError" });
    if (FakeDecoder.throwOnConfigure) throw Object.assign(new Error("unsupported"), { name: "NotSupportedError" });
    this.config = config;
    this.state = "configured";
  }
  decode(chunk) {
    if (this.state !== "configured") throw new Error("decode on unconfigured decoder");
  }
  close() {
    // Chrome throws InvalidStateError when close() is called again on an errored (closed) decoder.
    if (this.state === "closed") throw Object.assign(new Error("closed"), { name: "InvalidStateError" });
    this.state = "closed";
  }
}

globalThis.VideoDecoder = FakeDecoder;
globalThis.EncodedVideoChunk = class { constructor(init) { Object.assign(this, init); } };
globalThis.requestAnimationFrame = () => 0;

const { ScreenPlayer } = await import(pathToFileURL(path.join(ROOT, "web", "static", "player.js")).href);
const canvas = { width: 0, height: 0, style: {}, getContext: () => ({ drawImage() {} }) };
const errors = [];
const unsupported = [];
const sizes = [];
const player = new ScreenPlayer(canvas, {
  onError: (error) => errors.push(error),
  onUnsupported: (error) => unsupported.push(error),
  onSize: (width, height) => sizes.push([width, height]),
});
const description = Buffer.from([1, 2, 3]).toString("base64");
player.configure({ gen: 1, codec: "avc1.640028", description, width: 320, height: 180 });
assert.equal(player.generation, 1);
assert.equal(player.decoder.state, "configured");
assert.deepEqual(sizes, [[320, 180]]);

const first = FakeDecoder.last;
first.state = "closed"; // this is what a WebCodecs decoding error does before invoking the callback
first.init.error(Object.assign(new Error("boom"), { name: "EncodingError" }));
assert.equal(errors.length, 1);
assert.equal(player.decoder, null);
let lateFrameClosed = false;
first.init.output({ close() { lateFrameClosed = true; }, timestamp: 1 });
assert.equal(lateFrameClosed, true, "a late frame from an errored decoder was not closed");

player.configure({ gen: 2, codec: "avc1.640028", description, width: 320, height: 180 });
assert.equal(player.generation, 2);
assert.equal(player.decoder.state, "configured", "decoder did not recover after error");
assert.notEqual(player.decoder, first);
let oldFrameClosed = false;
first.init.output({ close() { oldFrameClosed = true; }, timestamp: 2 });
assert.equal(oldFrameClosed, true, "old generator frame leaked into the new player");
assert.equal(player.pending, null);
player.close();

FakeDecoder.throwOnConfigure = true;
const broken = new ScreenPlayer(canvas, { onUnsupported: (error) => unsupported.push(error) });
assert.doesNotThrow(() => broken.configure({ gen: 1, codec: "bad", description, width: 320, height: 180 }));
FakeDecoder.throwOnConfigure = false;
assert.equal(broken.decoder, null);
assert.equal(unsupported.length, 1);
console.log("player recovery: ok");