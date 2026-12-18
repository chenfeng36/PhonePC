// Minimal fragmented-MP4 writer for an H.264 stream, for browsers that cannot decode it directly.
const text = (value) => Uint8Array.from(value, (character) => character.charCodeAt(0));
const u8 = (value) => Uint8Array.of(value);
const u16 = (value) => Uint8Array.of((value >> 8) & 255, value & 255);
const u32 = (value) => {
  const bytes = new Uint8Array(4);
  new DataView(bytes.buffer).setUint32(0, value);
  return bytes;
};
const u64 = (value) => {
  const bytes = new Uint8Array(8);
  new DataView(bytes.buffer).setUint32(0, Math.floor(value / 4294967296));
  new DataView(bytes.buffer).setUint32(4, value >>> 0);
  return bytes;
};
const zeros = (length) => new Uint8Array(length);
const MATRIX = [0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000].map(u32); // units, no rotation

function concat(parts) {
  const out = new Uint8Array(parts.reduce((size, part) => size + part.length, 0));
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

function box(type, ...parts) {
  const body = concat(parts.flat());
  return concat([u32(8 + body.length), text(type), body]);
}

// a box that starts with its version and 24 bits of flags
function full(type, version, flags, ...parts) {
  return box(type, u8(version), u8(flags >> 16), u8((flags >> 8) & 255), u8(flags & 255), ...parts);
}

/** Everything the player needs to decode: no samples, just the track and its H.264 configuration. */
export function initSegment(width, height, avcC, timescale) {
  const entry = box(
    "avc1", zeros(6), u16(1), zeros(16), u16(width), u16(height), u32(0x00480000), u32(0x00480000),
    zeros(4), u16(1), zeros(32), u16(0x0018), u16(0xffff),
    box("avcC", avcC), // avcC is the bare decoder configuration; here it needs a box around it
  );
  const media = box(
    "mdia",
    full("mdhd", 0, 0, u32(0), u32(0), u32(timescale), u32(0), u16(0x55c4), u16(0)), // language "und"
    full("hdlr", 0, 0, u32(0), text("vide"), zeros(12), u8(0)),
    box(
      "minf",
      full("vmhd", 0, 1, u16(0), u16(0), u16(0)),
      box("dinf", full("dref", 0, 0, u32(1), full("url ", 0, 1))),
      box("stbl", full("stsd", 0, 0, u32(1), entry), full("stts", 0, 0, u32(0)), full("stsc", 0, 0, u32(0)), full("stsz", 0, 0, u32(0), u32(0)), full("stco", 0, 0, u32(0))),
    ),
  );
  const track = box(
    "trak",
    full("tkhd", 0, 3, u32(0), u32(0), u32(1), u32(0), u32(0), zeros(8), u16(0), u16(0), u16(0), u16(0), MATRIX, u32(width << 16), u32(height << 16)),
    media,
  );
  const movie = box(
    "moov",
    full("mvhd", 0, 0, u32(0), u32(0), u32(timescale), u32(0), u32(0x00010000), u16(0x0100), u16(0), zeros(8), MATRIX, zeros(24), u32(2)),
    track,
    box("mvex", full("trex", 0, 0, u32(1), u32(1), u32(0), u32(0), u32(0x00010000))),
  );
  return concat([box("ftyp", text("isom"), u32(0x200), text("iso6avc1mp41")), movie]);
}

/** One video frame: a movie fragment that starts at sample.time, followed by the frame's data. */
export function mediaSegment(sequence, sample) {
  const header = full("mfhd", 0, 0, u32(sequence));
  const description = full("tfhd", 0, 0x020000, u32(1)); // where the data starts is given below
  const timing = full("tfdt", 1, 0, u64(sample.time));
  const run = full(
    "trun", 0, 0x000701, u32(1), u32(0), u32(sample.duration), u32(sample.data.length),
    u32(sample.key ? 0x02000000 : 0x01010000), // a keyframe depends on nothing
  );
  const fragment = box("moof", header, box("traf", description, timing, run));
  // trun's data offset comes after the moof and traf headers, mfhd, tfhd, tfdt, and trun's own
  // header, flags and sample count
  const field = header.length + description.length + timing.length + 8 + 8 + 16;
  new DataView(fragment.buffer, field, 4).setUint32(0, fragment.length + 8);
  return concat([fragment, box("mdat", sample.data)]);
}
