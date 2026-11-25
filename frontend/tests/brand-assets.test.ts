/*
 * Brand logo (25 Nov 2026): the masthead and the browser icons use assets derived from
 * public/brand/analysin-logo.png. Offline: file headers and source text only.
 */

import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

const src = process.env.ANALYSIN_FRONTEND_SRC ?? join(__dirname, "..", "..", "src");
const root = join(src, "..");

/** Width, height and colour type (2 = RGB, 6 = RGBA) from a PNG's IHDR chunk. */
function png(path: string) {
  const b = readFileSync(join(root, path));
  assert.deepEqual([...b.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], `${path} is not a PNG`);
  return { width: b.readUInt32BE(16), height: b.readUInt32BE(20), colorType: b[25] };
}

describe("logo assets", () => {
  test("the source logo is kept", () => {
    assert.deepEqual(png("public/brand/analysin-logo.png"), { width: 1254, height: 1254, colorType: 2 });
  });
  test("the masthead mark is a square transparent crop", () => {
    assert.deepEqual(png("public/brand/analysin-mark.png"), { width: 96, height: 96, colorType: 6 });
  });
  test("app icons keep the navy background", () => {
    assert.deepEqual(png("src/app/icon.png"), { width: 512, height: 512, colorType: 2 });
    assert.deepEqual(png("src/app/apple-icon.png"), { width: 180, height: 180, colorType: 2 });
  });
  test("favicon.ico holds 16, 32 and 48 px images", () => {
    const b = readFileSync(join(src, "app", "favicon.ico"));
    assert.equal(b.readUInt16LE(2), 1); // icon
    const sizes = Array.from({ length: b.readUInt16LE(4) }, (_, i) => b[6 + i * 16] || 256).sort((x, y) => x - y);
    assert.deepEqual(sizes, [16, 32, 48]);
  });
  test("favicon.ico frames are ones Turbopack can decode (no RGB PNG frames)", () => {
    // Next 16's ICO decoder rejects PNG frames that are not RGBA ("The PNG is not in RGBA format!").
    const b = readFileSync(join(src, "app", "favicon.ico"));
    for (let i = 0; i < b.readUInt16LE(4); i++) {
      const frame = b.subarray(b.readUInt32LE(6 + i * 16 + 12));
      if (frame[0] === 0x89) assert.equal(frame[25], 6, `frame ${i} is a non-RGBA PNG`);
      else assert.equal(frame.readUInt16LE(14), 32, `frame ${i} is not a 32-bit BMP`);
    }
  });
});

describe("references", () => {
  test("the masthead renders the new mark at 24 px", () => {
    const masthead = readFileSync(join(src, "components", "shell", "masthead.tsx"), "utf8");
    assert.ok(masthead.includes('src="/brand/analysin-mark.png"'));
    assert.match(masthead, /width=\{24\}\s+height=\{24\}/);
    assert.ok(!masthead.includes("LogoMark"));
  });
  test("the old SVG mark is gone", () => {
    assert.ok(!readFileSync(join(src, "components", "ui", "icons.tsx"), "utf8").includes("LogoMark"));
    assert.ok(existsSync(join(src, "app", "icon.png")) && existsSync(join(src, "app", "apple-icon.png")));
  });
});
