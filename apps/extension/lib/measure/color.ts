/**
 * CSS colour values → sRGB. Computed styles come back as rgb()/rgba() for most pages, but Chrome
 * keeps the authored space for newer syntaxes (oklch(), lab(), color(display-p3 …)), and CSS
 * variables hold whatever the author wrote. Out-of-gamut colours are clamped to sRGB.
 */

/** 0–255 channels (not rounded), alpha 0–1. */
export interface RGBA {
  r: number;
  g: number;
  b: number;
  a: number;
}

export const WHITE: RGBA = { r: 255, g: 255, b: 255, a: 1 };

const clamp = (v: number, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));

/** sRGB transfer function, 0–1. */
const encode = (c: number) => {
  const v = Math.abs(c);
  const out = v <= 0.0031308 ? 12.92 * v : 1.055 * v ** (1 / 2.4) - 0.055;
  return Math.sign(c) * out;
};
const decode = (c: number) => {
  const v = Math.abs(c);
  const out = v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  return Math.sign(c) * out;
};

function fromLinear(r: number, g: number, b: number, a: number): RGBA {
  return { r: clamp(encode(r)) * 255, g: clamp(encode(g)) * 255, b: clamp(encode(b)) * 255, a: clamp(a) };
}

function oklabToRgb(L: number, A: number, B: number, alpha: number): RGBA {
  const l = (L + 0.3963377774 * A + 0.2158037573 * B) ** 3;
  const m = (L - 0.1055613458 * A - 0.0638541728 * B) ** 3;
  const s = (L - 0.0894841775 * A - 1.291485548 * B) ** 3;
  return fromLinear(
    4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s,
    alpha,
  );
}

/** CIE Lab (D50, as CSS defines it) → sRGB. */
function labToRgb(L: number, A: number, B: number, alpha: number): RGBA {
  const kappa = 24389 / 27;
  const eps = 216 / 24389;
  const fy = (L + 16) / 116;
  const fx = fy + A / 500;
  const fz = fy - B / 200;
  const x = (fx ** 3 > eps ? fx ** 3 : (116 * fx - 16) / kappa) * 0.3457 / 0.3585;
  const y = L > kappa * eps ? fy ** 3 : L / kappa;
  const z = (fz ** 3 > eps ? fz ** 3 : (116 * fz - 16) / kappa) * (1 - 0.3457 - 0.3585) / 0.3585;
  // XYZ D50 → linear sRGB (Bradford adaptation folded in)
  return fromLinear(
    3.1341359569958707 * x - 1.6173863321612538 * y - 0.4906619460083532 * z,
    -0.978795502912089 * x + 1.916254567259524 * y + 0.03344273116131949 * z,
    0.07195537988411677 * x - 0.2289768264158322 * y + 1.405386058324125 * z,
    alpha,
  );
}

function hslToRgb(h: number, s: number, l: number, alpha: number): RGBA {
  h = ((h % 360) + 360) % 360;
  const k = (n: number) => (n + h / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => l - a * Math.max(-1, Math.min(k(n) - 3, 9 - k(n), 1));
  return { r: clamp(f(0)) * 255, g: clamp(f(8)) * 255, b: clamp(f(4)) * 255, a: clamp(alpha) };
}

/** A number, percentage (scaled so 100% = `percentScale`) or `none` (0). */
function num(token: string | undefined, percentScale = 1): number {
  if (!token || token === 'none') return 0;
  if (token.endsWith('%')) return (Number.parseFloat(token) / 100) * percentScale;
  return Number.parseFloat(token);
}

function hue(token: string | undefined): number {
  if (!token || token === 'none') return 0;
  const v = Number.parseFloat(token);
  if (token.endsWith('turn')) return v * 360;
  if (token.endsWith('grad')) return v * 0.9;
  if (token.endsWith('rad')) return (v * 180) / Math.PI;
  return v; // deg or unitless
}

/** "a b c / d" or "a, b, c, d" → [a, b, c] and alpha. */
function args(inner: string, legacyAlpha = true): { parts: string[]; alpha: number } {
  let alpha = 1;
  let body = inner.trim();
  const slash = body.indexOf('/');
  if (slash >= 0) {
    alpha = num(body.slice(slash + 1).trim());
    body = body.slice(0, slash);
  }
  const parts = body.split(/[\s,]+/).filter(Boolean);
  if (legacyAlpha && slash < 0 && parts.length === 4) alpha = num(parts.pop()); // rgba(r, g, b, a)
  return { parts, alpha: Number.isFinite(alpha) ? alpha : 1 };
}

function hex(value: string): RGBA | null {
  const h = value.slice(1);
  if (!/^[0-9a-f]+$/i.test(h) || ![3, 4, 6, 8].includes(h.length)) return null;
  const full = h.length <= 4 ? [...h].map((c) => c + c).join('') : h;
  const at = (i: number) => Number.parseInt(full.slice(i, i + 2), 16);
  return { r: at(0), g: at(2), b: at(4), a: full.length === 8 ? at(6) / 255 : 1 };
}

const NAMED: Record<string, RGBA> = {
  black: { r: 0, g: 0, b: 0, a: 1 },
  white: WHITE,
  transparent: { r: 0, g: 0, b: 0, a: 0 },
};

/** Parses a CSS colour value; null for anything it can't read (named colours, color-mix(), …). */
export function parseColor(input: string): RGBA | null {
  const value = input.trim().toLowerCase();
  if (!value) return null;
  if (value in NAMED) return { ...NAMED[value] };
  if (value.startsWith('#')) return hex(value);
  const m = /^([a-z-]+)\((.*)\)$/s.exec(value);
  if (!m) return null;
  const [, fn, inner] = m;
  if (inner.includes('(')) return null; // var(), calc(), relative colours: not resolved here
  const { parts, alpha } = args(inner, fn !== 'color'); // color(space a b c): four parts, no alpha
  const [p0, p1, p2] = parts;
  let out: RGBA | null = null;
  switch (fn) {
    case 'rgb':
    case 'rgba':
      out = { r: clamp(num(p0, 255), 0, 255), g: clamp(num(p1, 255), 0, 255), b: clamp(num(p2, 255), 0, 255), a: clamp(alpha) };
      break;
    case 'hsl':
    case 'hsla':
      // Saturation and lightness: percentages, or (modern syntax) plain numbers on the same 0–100 scale.
      out = hslToRgb(hue(p0), clamp(num(p1, 100) / 100), clamp(num(p2, 100) / 100), alpha);
      break;
    case 'oklab':
      out = oklabToRgb(num(p0, 1), num(p1, 0.4), num(p2, 0.4), alpha);
      break;
    case 'oklch': {
      const C = num(p1, 0.4);
      const h = (hue(p2) * Math.PI) / 180;
      out = oklabToRgb(num(p0, 1), C * Math.cos(h), C * Math.sin(h), alpha);
      break;
    }
    case 'lab':
      out = labToRgb(num(p0, 100), num(p1, 125), num(p2, 125), alpha);
      break;
    case 'lch': {
      const C = num(p1, 150);
      const h = (hue(p2) * Math.PI) / 180;
      out = labToRgb(num(p0, 100), C * Math.cos(h), C * Math.sin(h), alpha);
      break;
    }
    case 'color': {
      const [space, ...rest] = parts;
      const [x, y, z] = rest.map((t) => num(t, 1));
      if (space === 'srgb') out = { r: clamp(x) * 255, g: clamp(y) * 255, b: clamp(z) * 255, a: clamp(alpha) };
      else if (space === 'srgb-linear') out = fromLinear(x, y, z, alpha);
      else if (space === 'display-p3') {
        const [lr, lg, lb] = [x, y, z].map(decode);
        out = fromLinear(
          1.2249401762805598 * lr - 0.22494017628055996 * lg,
          -0.042056954709688163 * lr + 1.0420569547096881 * lg,
          -0.019637554590334432 * lr - 0.07863604555063188 * lg + 1.0982736001409663 * lb,
          alpha,
        );
      }
      break;
    }
  }
  if (!out || [out.r, out.g, out.b, out.a].some((v) => !Number.isFinite(v))) return null;
  return out;
}

/**
 * Colour-like values CSS variables often hold that aren't colours by themselves: shadcn-style
 * "222 47% 11%" (hsl components) and bare "255 0 0"/"255, 0, 0" (rgb components).
 */
export function parseVariableColor(input: string): RGBA | null {
  const value = input.trim();
  const direct = parseColor(value);
  if (direct) return direct;
  const hslParts = /^(-?[\d.]+)(?:deg)?[\s,]+([\d.]+)%[\s,]+([\d.]+)%(?:\s*\/\s*([\d.]+%?))?$/.exec(value);
  if (hslParts) return parseColor(`hsl(${hslParts[1]} ${hslParts[2]}% ${hslParts[3]}%${hslParts[4] ? ` / ${hslParts[4]}` : ''})`);
  const rgbParts = /^(\d{1,3})[\s,]+(\d{1,3})[\s,]+(\d{1,3})$/.exec(value);
  if (rgbParts) return parseColor(`rgb(${rgbParts[1]} ${rgbParts[2]} ${rgbParts[3]})`);
  return null;
}

/** `top` painted over `bottom` (source-over). */
export function blend(top: RGBA, bottom: RGBA): RGBA {
  if (top.a >= 1) return top;
  if (top.a <= 0) return bottom;
  const a = top.a + bottom.a * (1 - top.a);
  const mix = (t: number, b: number) => (t * top.a + b * bottom.a * (1 - top.a)) / a;
  return { r: mix(top.r, bottom.r), g: mix(top.g, bottom.g), b: mix(top.b, bottom.b), a };
}

const h2 = (v: number) => Math.round(clamp(v, 0, 255)).toString(16).padStart(2, '0');

/** "#rrggbb"; "#rrggbbaa" only when `keepAlpha` and the colour isn't opaque. */
export function toHex(c: RGBA, keepAlpha = false): string {
  const base = `#${h2(c.r)}${h2(c.g)}${h2(c.b)}`;
  return keepAlpha && c.a < 1 ? base + h2(c.a * 255) : base;
}

export function fromHex(value: string): RGBA {
  return hex(value) ?? { r: 0, g: 0, b: 0, a: 1 };
}

/** WCAG relative luminance. */
export function luminance(c: RGBA): number {
  const [r, g, b] = [c.r, c.g, c.b].map((v) => decode(v / 255));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** WCAG contrast ratio, 1–21. */
export function contrast(a: RGBA, b: RGBA): number {
  const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
}

/** max − min of the channels, 0–1: 0 for greys, high for vivid colours. */
export function chroma(c: RGBA): number {
  return (Math.max(c.r, c.g, c.b) - Math.min(c.r, c.g, c.b)) / 255;
}
