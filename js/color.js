// Pulls the two strongest colours out of a cover so the app can glow in the song's own colour.

function rgbToHsl(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min, s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  const h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [h * 60, s, l];
}

const hsl = (h, s, l) => `hsl(${Math.round(h)} ${Math.round(s * 100)}% ${Math.round(l * 100)}%)`;

/** Two colours [glow, depth] for any id, used before a song has cover art. */
export function auraFromId(id) {
  let n = 0;
  for (const ch of id) n = (n * 31 + ch.charCodeAt(0)) >>> 0;
  const h = n % 360;
  return [hsl(h, 0.62, 0.56), hsl((h + 40) % 360, 0.55, 0.32)];
}

/** Two colours [glow, depth] from an image blob. */
export async function auraFromBlob(blob) {
  const bmp = await createImageBitmap(blob);
  const size = 36;
  const c = typeof OffscreenCanvas === "function"
    ? new OffscreenCanvas(size, size)
    : Object.assign(document.createElement("canvas"), { width: size, height: size });
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(bmp, 0, 0, size, size);
  const px = ctx.getImageData(0, 0, size, size).data;
  const bins = Array.from({ length: 12 }, () => ({ w: 0, h: 0, s: 0, l: 0 }));
  for (let i = 0; i < px.length; i += 4) {
    const [h, s, l] = rgbToHsl(px[i], px[i + 1], px[i + 2]);
    const w = s * Math.max(0, 1 - Math.abs(l - 0.5) * 1.7); // vivid mid-tones count, greys and near-black don't
    if (w <= 0.02) continue;
    const b = bins[Math.floor(h / 30) % 12];
    b.w += w; b.h += h * w; b.s += s * w; b.l += l * w;
  }
  const ranked = bins.map((b, i) => ({ ...b, i })).filter((b) => b.w > 0).sort((a, b) => b.w - a.w);
  if (!ranked.length) return null; // black-and-white cover: caller falls back to auraFromId
  const top = ranked[0];
  const second = ranked.find((b) => Math.min(Math.abs(b.i - top.i), 12 - Math.abs(b.i - top.i)) >= 2) || top;
  const col = (b, l, minS) => hsl(b.h / b.w, Math.max(minS, b.s / b.w), l);
  return [col(top, 0.58, 0.5), second === top ? hsl((top.h / top.w + 35) % 360, 0.5, 0.3) : col(second, 0.36, 0.4)];
}
