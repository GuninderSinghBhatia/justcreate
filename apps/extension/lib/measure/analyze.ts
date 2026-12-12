/**
 * Raw samples from the page (dom.ts) → DomMeasured. Pure, so it runs under plain Node in tests.
 * Roles follow the spec: body background → canvas, body text → ink, primary button → cta,
 * links → link, cards → surface.
 */
import { chroma, contrast, fromHex } from './color';
import {
  FULL_RADIUS,
  MEASURED_VERSION,
  type ColorRole,
  type DomMeasured,
  type FontElement,
  type FontRole,
  type MeasuredFont,
  type PaletteEntry,
} from './types';

export type TextKind = 'body' | 'heading' | 'link' | 'button' | 'code';

/** One element with its own text. */
export interface TextSample {
  color: string;
  /** Approximate glyph area, px². */
  area: number;
  chars: number;
  kind: TextKind;
  /** h1–h3 by the closest heading; body for running text; null for text with no font role (h4–h6, links). */
  element: FontElement | null;
  font: MeasuredFont;
  /** Text inside a filled button: that button's background (links the label font to the CTA). */
  buttonBg?: string;
  /** Distance from the top of the page, px (reading order). */
  top: number;
}

export interface ButtonSample {
  /** null: no fill (a text or outline button). */
  bg: string | null;
  text: string | null;
  area: number;
  /** Viewport y of its top edge. */
  top: number;
}

export interface RadiusSample {
  px: number;
  full: boolean;
  kind: 'button' | 'card' | 'input' | 'image' | 'other';
}

export interface Samples {
  scope: DomMeasured['scope'];
  viewport: { width: number; height: number };
  /** px² of the measured area. */
  scopeArea: number;
  /** The body's background with html's beneath it; null when neither sets one (browser white). */
  rootBackground: string | null;
  /** Background colour under each grid point; null = an image, video or gradient there. */
  points: (string | null)[];
  texts: TextSample[];
  borders: { color: string; area: number }[];
  buttons: ButtonSample[];
  /** Elements painting their own background, different from what's beneath. */
  blocks: { color: string; area: number; card: boolean }[];
  radii: RadiusSample[];
  gaps: number[];
  paddings: number[];
  variables: Record<string, string>;
}

const PALETTE_MAX = 12;
const SCALE_MAX = 8;
/** metadata is capped at 16 KB on the web app; stay well inside it. */
export const MEASURED_MAX_BYTES = 8 * 1024;

/** Rounds to a multiple of `step` without float noise (0.1387, not 0.13870000000000002). */
const round = (v: number, step = 0.01) => Number((Math.round(v / step) * step).toFixed(4));
const round2 = (v: number) => Math.round(v * 100) / 100;

/** Sums weights per key; entries sorted heaviest first. */
function tally<T>(items: Iterable<T>, key: (t: T) => string | null, weight: (t: T) => number = () => 1) {
  const totals = new Map<string, number>();
  for (const item of items) {
    const k = key(item);
    if (k === null) continue;
    totals.set(k, (totals.get(k) ?? 0) + weight(item));
  }
  return [...totals.entries()].sort((a, b) => b[1] - a[1]);
}

const top = <T>(items: T[], key: (t: T) => string | null, weight?: (t: T) => number) => tally(items, key, weight)[0]?.[0];

function colors(s: Samples) {
  const found: Partial<Record<ColorRole, string>> = {};
  let evidence = 0;
  const pointTotal = s.points.length || 1;
  const sampled = tally(s.points, (p) => p);

  // Canvas: the body's background, unless something else covers most of the screen (an app root
  // div with its own background is common), then that.
  const [dominant, dominantCount = 0] = sampled[0] ?? [];
  if (dominant && dominantCount / pointTotal >= 0.5 && dominant !== s.rootBackground) {
    found.canvas = dominant;
    evidence++;
  } else if (s.rootBackground) {
    found.canvas = s.rootBackground;
    evidence++;
  } else {
    found.canvas = dominant ?? '#ffffff';
    if (dominant) evidence += 0.5;
  }
  const canvas = fromHex(found.canvas);

  const ofKind = (kind: TextKind) => s.texts.filter((t) => t.kind === kind);
  const byArea = (t: { area: number }) => t.area;
  const bodyText = ofKind('body');
  const inkTally = tally(bodyText, (t) => t.color, byArea);
  if (inkTally[0]) {
    found.ink = inkTally[0][0];
    evidence++;
    // Muted: the next most used body colour, if it is a real share and softer than the ink.
    const [second, weight = 0] = inkTally[1] ?? [];
    if (second && weight >= inkTally[0][1] * 0.1 && contrast(fromHex(second), canvas) < contrast(fromHex(found.ink), canvas)) {
      found.muted = second;
    }
  }
  const heading = top(ofKind('heading'), (t) => t.color, byArea);
  if (heading && heading !== found.ink) found.heading = heading;
  if (!found.ink && heading) found.ink = heading;

  const link = top(ofKind('link'), (t) => t.color, byArea);
  if (link) {
    found.link = link;
    evidence++;
  }

  // CTA: the most prominent filled button: bigger, more vivid, and on the first screen counts for
  // more. It has to stand out from the canvas (a pale grey secondary button doesn't); failing
  // that, a --primary/--brand variable; failing that, the best of the pale ones.
  const filled = s.buttons.filter((b) => b.bg && b.bg !== found.canvas);
  const standsOut = (b: ButtonSample) => contrast(fromHex(b.bg!), canvas) >= 1.5 || chroma(fromHex(b.bg!)) >= 0.25;
  const score = (b: ButtonSample) =>
    b.area * (1 + 2 * chroma(fromHex(b.bg!))) * (b.top < s.viewport.height ? 1.5 : 1);
  const pick = (buttons: ButtonSample[]) => tally(buttons, (b) => b.bg, score)[0]?.[0];
  const fromVariable = Object.entries(s.variables).find(([name]) => /^--(color-)?(primary|brand|accent|cta)$/i.test(name));
  const cta = pick(filled.filter(standsOut)) ?? (fromVariable ? undefined : pick(filled));
  if (cta) {
    found.cta = cta;
    const text = top(filled.filter((b) => b.bg === cta), (b) => b.text);
    if (text) found.ctaText = text;
    evidence += standsOut(filled.find((b) => b.bg === cta)!) ? 1 : 0.5;
  } else if (fromVariable) {
    found.cta = fromVariable[1].slice(0, 7);
    evidence += 0.5;
  }

  // Surface: the most used card background (rounded, bordered or shadowed block), else any block.
  const blocks = s.blocks.filter((b) => b.color !== found.canvas);
  const surface = top(blocks.filter((b) => b.card), (b) => b.color, byArea) ?? top(blocks, (b) => b.color, byArea);
  if (surface) found.surface = surface;

  const border = top(s.borders, (b) => b.color, byArea);
  if (border) found.border = border;

  // Palette: share of the measured area per colour. Backgrounds from the point grid, text and
  // borders from their painted area.
  const shares = new Map<string, { share: number; as: Set<PaletteEntry['as'][number]> }>();
  const add = (hex: string, share: number, as: PaletteEntry['as'][number]) => {
    const entry = shares.get(hex) ?? { share: 0, as: new Set() };
    entry.share += share;
    entry.as.add(as);
    shares.set(hex, entry);
  };
  const area = s.scopeArea || 1;
  for (const [hex, count] of sampled) add(hex, count / pointTotal, 'background');
  for (const t of s.texts) add(t.color, t.area / area, 'text');
  for (const b of s.borders) add(b.color, b.area / area, 'border');
  const palette = [...shares.entries()]
    .sort((a, b) => b[1].share - a[1].share)
    .slice(0, PALETTE_MAX)
    .map(([hex, e]) => ({ hex, share: Math.max(0.0001, round(Math.min(1, e.share), 0.0001)), as: [...e.as].sort() }));

  const ratio = (a?: string, b?: string) => (a && b ? round2(contrast(fromHex(a), fromHex(b))) : undefined);
  const contrasts = {
    inkOnCanvas: ratio(found.ink, found.canvas),
    ctaTextOnCta: ratio(found.ctaText, found.cta),
    linkOnCanvas: ratio(found.link, found.canvas),
  };
  return { found, palette, contrasts, confidence: Math.min(1, evidence / 4) };
}

const fontKey = (f: MeasuredFont) => JSON.stringify([f.family, f.size, f.weight, f.lineHeight, f.letterSpacing]);

/** The style used for most characters among these samples. */
function dominantFont(samples: TextSample[], weight: (t: TextSample) => number = (t) => t.chars): MeasuredFont | undefined {
  const key = top(samples, (t) => fontKey(t.font), weight);
  return key ? samples.find((t) => fontKey(t.font) === key)!.font : undefined;
}

/** The first one in reading order. */
const firstFont = (samples: TextSample[]) => [...samples].sort((a, b) => a.top - b.top)[0]?.font;

function fonts(s: Samples, cta?: string) {
  const of = (element: FontElement) => s.texts.filter((t) => t.element === element);
  const elements: DomMeasured['elements'] = {};
  for (const el of ['h1', 'h2', 'h3'] as const) {
    const f = firstFont(of(el));
    if (f) elements[el] = f;
  }
  // Body: running-text sizes (12–20 px) when they hold a fair share of the text; a hero's big
  // subtitle can have more characters on the first screen than the copy below it.
  const bodyTexts = of('body');
  const running = bodyTexts.filter((t) => t.font.size >= 12 && t.font.size <= 20);
  const chars = (ts: TextSample[]) => ts.reduce((n, t) => n + t.chars, 0);
  const body = dominantFont(chars(running) >= chars(bodyTexts) * 0.15 ? running : bodyTexts);
  if (body) elements.body = body;
  // Label: the font inside the CTA button, else the most used button font. Not by characters
  // alone: a row of tiny menu toggles would win.
  const buttonTexts = s.texts.filter((t) => t.kind === 'button');
  const button = dominantFont(buttonTexts.filter((t) => cta && t.buttonBg === cta)) ?? dominantFont(buttonTexts);
  if (button) elements.button = button;
  const code = dominantFont(s.texts.filter((t) => t.kind === 'code'));
  if (code) elements.code = code;

  const roles: DomMeasured['fonts'] = {};
  // Display: the largest of h1–h3 (some sites use a small h1 as a label over a big h2), then the
  // next largest as heading. No headings: the largest text, if clearly bigger than the body.
  const headings = (['h1', 'h2', 'h3'] as const).map((h) => elements[h]).filter((f): f is MeasuredFont => Boolean(f));
  const [display, ...rest] = [...headings].sort((a, b) => b.size - a.size); // stable: h1 first on ties
  if (display) roles.display = display;
  else if (body) {
    const largest = [...s.texts].sort((a, b) => b.font.size - a.font.size)[0]?.font;
    if (largest && largest.size >= body.size * 1.25) roles.display = largest;
  }
  const heading = rest.find((f) => f.size < display!.size) ?? rest[0];
  if (heading) roles.heading = heading;
  if (body) roles.body = body;
  if (button) roles.label = button;
  if (code) roles.mono = code;

  const sizes = tally(s.texts, (t) => String(round(t.font.size, 0.5)), (t) => t.chars)
    .slice(0, SCALE_MAX)
    .map(([size]) => Number(size))
    .sort((a, b) => b - a);

  const wanted: FontRole[] = ['display', 'heading', 'body', 'label'];
  const present = wanted.filter((r) => roles[r]);
  const named = present.filter((r) => roles[r]!.source !== 'generic').length;
  const confidence = present.length ? (present.length / wanted.length) * (0.5 + 0.5 * (named / present.length)) : 0;
  return { roles, elements, sizes, confidence: round2(confidence) };
}

/** Names for a scale of n steps, smallest first. */
function names(n: number, all: string[]): string[] {
  const mid = Math.floor(all.length / 2);
  const start = Math.max(0, Math.min(all.length - n, mid - Math.ceil((n - 1) / 2)));
  return all.slice(start, start + n);
}

/** The most used values (merged to 0.5 px), as a named scale. */
function scale(values: number[], max: number, steps: string[]): Record<string, number> {
  const picked = tally(values, (v) => String(round(v, 0.5)))
    .filter(([, count], i) => i === 0 || count >= 2)
    .slice(0, max)
    .map(([v]) => Number(v))
    .sort((a, b) => a - b);
  const labels = names(picked.length, steps);
  return Object.fromEntries(picked.map((v, i) => [labels[i], v]));
}

function shape(s: Samples) {
  const finite = s.radii.filter((r) => !r.full);
  const rounded = scale(finite.map((r) => r.px), 5, ['xs', 'sm', 'md', 'lg', 'xl']);
  if (s.radii.some((r) => r.full && r.kind !== 'image')) rounded.full = FULL_RADIUS;

  const radii: DomMeasured['radii'] = {};
  for (const kind of ['button', 'card', 'input', 'image'] as const) {
    const v = top(s.radii.filter((r) => r.kind === kind), (r) => (r.full ? String(FULL_RADIUS) : String(round(r.px, 0.5))));
    if (v !== undefined) radii[kind] = Number(v);
  }

  const values = [...s.gaps, ...s.paddings].filter((v) => v > 0 && v <= 200);
  const spacing = scale(values, 7, ['3xs', '2xs', 'xs', 'sm', 'md', 'lg', 'xl', '2xl', '3xl']);
  const share = (n: number) => values.filter((v) => Math.abs(v / n - Math.round(v / n)) < 0.01).length / (values.length || 1);
  const spacingBase: 4 | 8 | null = values.length >= 5 ? (share(8) >= 0.7 ? 8 : share(4) >= 0.7 ? 4 : null) : null;

  const confidence = round2(Math.min(1, s.radii.length / 20) * 0.5 + Math.min(1, values.length / 30) * 0.5);
  return { rounded, radii, spacing, spacingBase, confidence };
}

export function analyze(s: Samples): DomMeasured {
  const c = colors(s);
  const f = fonts(s, c.found.cta);
  const sh = shape(s);
  const measured: DomMeasured = {
    version: MEASURED_VERSION,
    source: 'dom',
    scope: s.scope,
    viewport: s.viewport,
    colors: c.found,
    palette: c.palette,
    cssVariables: s.variables,
    fonts: f.roles,
    elements: f.elements,
    typeScale: f.sizes,
    rounded: sh.rounded,
    radii: sh.radii,
    spacing: sh.spacing,
    spacingBase: sh.spacingBase,
    contrast: Object.fromEntries(Object.entries(c.contrasts).filter(([, v]) => v !== undefined)),
    confidence: { colors: round2(c.confidence), fonts: f.confidence, shape: sh.confidence },
  };
  return fit(measured);
}

/** Keeps the JSON under MEASURED_MAX_BYTES: drops the least important lists first. */
export function fit(m: DomMeasured): DomMeasured {
  const size = () => new TextEncoder().encode(JSON.stringify(m)).length;
  const vars = Object.entries(m.cssVariables);
  while (size() > MEASURED_MAX_BYTES && vars.length) {
    vars.pop();
    m.cssVariables = Object.fromEntries(vars);
  }
  while (size() > MEASURED_MAX_BYTES && m.palette.length > 4) m.palette = m.palette.slice(0, -1);
  for (const f of [...Object.values(m.fonts), ...Object.values(m.elements)]) {
    if (size() <= MEASURED_MAX_BYTES) break;
    f.stack = f.stack.slice(0, 1).map((s) => s.slice(0, 64));
    f.family = f.family.slice(0, 64);
  }
  return m;
}
