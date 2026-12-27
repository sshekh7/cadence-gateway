/**
 * Generates src-tauri/icons/icon.png (256x256) and icon.ico (16/32/48/256 PNG
 * entries) for the Cadence Console — no external dependencies.
 *
 * Design: dark canvas, gold accent ring, three waveform bars.
 */
import { deflateSync } from "node:zlib";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const iconsDir = join(here, "..", "src-tauri", "icons");
mkdirSync(iconsDir, { recursive: true });

/* ----------------------------- tiny PNG encoder ---------------------------- */

const CRC_TABLE = (() => {
  const t = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c;
  }
  return t;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const body = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body));
  return Buffer.concat([len, body, crc]);
}

function png(size, pixels) {
  const sig = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // color type RGBA
  // raw scanlines with filter byte 0
  const raw = Buffer.alloc(size * (size * 4 + 1));
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0;
    pixels.copy(raw, y * (size * 4 + 1) + 1, y * size * 4, (y + 1) * size * 4);
  }
  return Buffer.concat([
    sig,
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(raw, { level: 9 })),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

/* ------------------------------- draw icon -------------------------------- */

function drawIcon(size) {
  const px = Buffer.alloc(size * size * 4);
  const cx = size / 2;
  const cy = size / 2;
  const rOuter = size * 0.42;
  const rInner = size * 0.36;

  // palette
  const bg = [0x16, 0x17, 0x1b]; // surface
  const gold = [0x9a, 0x76, 0x40]; // obsidian-gold accent
  const text = [0xf7, 0xf8, 0xfa];

  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const i = (y * size + x) * 4;
      const dx = x - cx + 0.5;
      const dy = y - cy + 0.5;
      const d = Math.sqrt(dx * dx + dy * dy);

      let color = bg;
      let alpha = 255;

      // rounded-rect-ish vignette: fade corners
      const edge = Math.max(Math.abs(dx), Math.abs(dy)) / (size / 2);
      if (edge > 0.92) alpha = Math.max(0, Math.round(255 * (1 - (edge - 0.92) / 0.08)));

      // gold ring
      if (d >= rInner && d <= rOuter) color = gold;
      // inner disc (slightly lighter)
      else if (d < rInner) color = [0x22, 0x23, 0x2a];

      // three waveform bars inside the disc
      const barH = [0.30, 0.46, 0.24].map((f) => f * size);
      const barW = Math.max(1, Math.round(size * 0.055));
      const gap = Math.max(1, Math.round(size * 0.075));
      const totalW = barW * 3 + gap * 2;
      const startX = cx - totalW / 2;
      for (let b = 0; b < 3; b++) {
        const bx0 = startX + b * (barW + gap);
        const bx1 = bx0 + barW;
        const bh = barH[b];
        const by0 = cy - bh / 2;
        const by1 = cy + bh / 2;
        if (x >= bx0 && x < bx1 && y >= by0 && y < by1) color = b === 1 ? gold : text;
      }

      px[i] = color[0];
      px[i + 1] = color[1];
      px[i + 2] = color[2];
      px[i + 3] = alpha;
    }
  }
  return png(size, px);
}

/* ------------------------------- ICO writer ------------------------------- */

function writeIco(path, sizes) {
  const pngs = sizes.map((s) => ({ size: s, data: drawIcon(s) }));
  const header = Buffer.alloc(6);
  header.writeUInt16LE(0, 0);
  header.writeUInt16LE(1, 2); // type: icon
  header.writeUInt16LE(pngs.length, 4);

  let offset = 6 + pngs.length * 16;
  const entries = [];
  const blobs = [];
  for (const p of pngs) {
    const e = Buffer.alloc(16);
    e[0] = p.size >= 256 ? 0 : p.size; // width (0 = 256)
    e[1] = p.size >= 256 ? 0 : p.size; // height
    e[2] = 0; // palette
    e[3] = 0; // reserved
    e.writeUInt16LE(1, 4); // planes
    e.writeUInt16LE(32, 6); // bpp
    e.writeUInt32LE(p.data.length, 8);
    e.writeUInt32LE(offset, 12);
    entries.push(e);
    blobs.push(p.data);
    offset += p.data.length;
  }
  writeFileSync(path, Buffer.concat([header, ...entries, ...blobs]));
}

const png256 = drawIcon(256);
writeFileSync(join(iconsDir, "icon.png"), png256);
writeIco(join(iconsDir, "icon.ico"), [16, 24, 32, 48, 64, 128, 256]);
console.log(`icons written: ${join(iconsDir, "icon.png")} + icon.ico`);