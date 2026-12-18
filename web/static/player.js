// WebCodecs decoder that always shows the newest decoded frame.
export class ScreenPlayer {
  constructor(canvas, events = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d", { alpha: false, desynchronized: true });
    this.events = events; // onSize, onFrame(captureTimestampUs), onError
    this.decoder = null;
    this.generation = 0;
    this.pending = null;
    this.scheduled = false;
    this.decoded = 0;
  }

  configure({ gen, codec, description, width, height }) {
    this.close();
    this.generation = gen;
    if (this.canvas.width !== width || this.canvas.height !== height) {
      this.canvas.width = width;
      this.canvas.height = height;
      this.canvas.style.width = `${width}px`;
      this.canvas.style.height = `${height}px`;
      this.events.onSize?.(width, height);
    }
    const decoder = new VideoDecoder({
      output: (frame) => {
        if (this.decoder === decoder) this.show(frame);
        else frame.close(); // an old decoder must not paint over the newly configured stream
      },
      error: (error) => {
        if (this.decoder !== decoder) return;
        // A decoding error already closes the decoder. Forget it instead of calling close() on
        // the closed object during the next configure() (Chrome throws InvalidStateError there).
        this.close();
        if (error?.name === "NotSupportedError") this.events.onUnsupported?.(String(error));
        else this.events.onError?.(String(error));
      },
    });
    this.decoder = decoder;
    try {
      decoder.configure({ codec, description: decodeBase64(description), optimizeForLatency: true });
    } catch (error) {
      this.decoder = null;
      try {
        if (decoder.state !== "closed") decoder.close();
      } catch (closeError) {
        /* already unusable */
      }
      this.events.onUnsupported?.(String(error));
    }
  }

  decode(gen, key, timestamp, data) {
    if (gen !== this.generation || this.decoder?.state !== "configured") return;
    this.decoder.decode(new EncodedVideoChunk({ type: key ? "key" : "delta", timestamp, data }));
  }

  get queue() {
    return this.decoder?.decodeQueueSize ?? 0;
  }

  show(frame) {
    this.pending?.close(); // a newer picture always wins over drawing an older one
    this.pending = frame;
    if (!this.scheduled) {
      this.scheduled = true;
      requestAnimationFrame(() => this.draw());
    }
  }

  draw() {
    this.scheduled = false;
    const frame = this.pending;
    if (!frame) return;
    this.pending = null;
    const captured = frame.timestamp;
    try {
      this.ctx.drawImage(frame, 0, 0, this.canvas.width, this.canvas.height);
    } finally {
      frame.close();
    }
    this.decoded += 1;
    this.events.onFrame?.(captured);
  }

  close() {
    const decoder = this.decoder;
    this.decoder = null;
    if (decoder && decoder.state !== "closed") {
      try {
        decoder.close();
      } catch (error) {
        /* browsers that turn an error-closed decoder into state=closed late */
      }
    }
    this.pending?.close();
    this.pending = null;
  }
}

export function decodeBase64(text) {
  const binary = atob(text);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}
