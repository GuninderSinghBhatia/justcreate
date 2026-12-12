/**
 * measure_colors_dom / measure_fonts_dom / measure_shape_dom (spec §3.14, input A): reads the live
 * page's computed styles in the content script and hands the samples to analyze().
 *
 * - Background colours by on-screen area: a grid of points over the screen (or the selected
 *   region), each resolved to the topmost element there and the background actually painted under
 *   it, semi-transparent layers composited. Points over images, video or gradients count as no colour.
 * - Text and border colours from every visible element's computed style, weighted by painted area.
 * - Fonts: the family actually rendered, i.e. the first entry of the stack that is a loaded
 *   @font-face (document.fonts) or installed locally, not just the first one declared.
 * - Shape: border radii and flex/grid gaps and paddings.
 * Our own elements (toast, hover button, region overlay) sit on <html>, outside <body>, and are skipped.
 */
import type { Rect } from '../messages';
import { analyze, type RadiusSample, type Samples, type TextKind, type TextSample } from './analyze';
import { blend, parseColor, parseVariableColor, toHex, WHITE, type RGBA } from './color';
import type { DomMeasured, FontElement, MeasuredFont } from './types';

export interface MeasureOptions {
  scope: DomMeasured['scope'];
  /** Viewport rectangle, CSS px: required for `region`. */
  rect?: Rect;
  /** Stop walking elements after this long (big pages); what was read so far is used. */
  deadlineMs?: number;
  maxElements?: number;
}

const GRID_COLS = 32;
const GRID_ROWS = 20;
const SKIP = new Set(['script', 'style', 'noscript', 'template', 'link', 'meta', 'head', 'title', 'br', 'wbr', 'source', 'track']);
const MEDIA = new Set(['img', 'video', 'picture', 'canvas', 'iframe', 'svg', 'object', 'embed']);
const GENERIC = new Set([
  'serif', 'sans-serif', 'monospace', 'cursive', 'fantasy', 'system-ui', 'ui-serif', 'ui-sans-serif',
  'ui-monospace', 'ui-rounded', 'math', 'emoji', 'fangsong',
]);
const MAC_SYSTEM = new Set(['-apple-system', 'blinkmacsystemfont']);
const BRANDISH = /(primary|brand|accent|secondary|cta|action|link|background|foreground|surface|canvas|text|ink|border|muted|bg|fg)/i;
const VARIABLES_MAX = 24;

type Box = { x: number; y: number; width: number; height: number };

const px = (v: string) => {
  const n = Number.parseFloat(v);
  return Number.isFinite(n) ? n : 0;
};
const round2 = (v: number) => Math.round(v * 100) / 100;

function intersect(a: Box, b: Box): Box {
  const x = Math.max(a.x, b.x);
  const y = Math.max(a.y, b.y);
  const width = Math.min(a.x + a.width, b.x + b.width) - x;
  const height = Math.min(a.y + a.height, b.y + b.height) - y;
  return { x, y, width: Math.max(0, width), height: Math.max(0, height) };
}

/** Splits a font-family list on commas outside quotes; quotes removed. */
export function parseFontStack(value: string): string[] {
  const out: string[] = [];
  for (const m of value.matchAll(/\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,]+)\s*(?:,|$)/g)) {
    const name = m[1].trim().replace(/^["']|["']$/g, '').replace(/\\(.)/g, '$1').trim();
    if (name) out.push(name);
  }
  return out;
}

const normal = (family: string) => family.trim().replace(/^["']|["']$/g, '').toLowerCase();

/** Which families on this page render: loaded web fonts, or installed ones (canvas width test). */
function fontResolver() {
  const loaded = new Set<string>();
  const declared = new Set<string>();
  try {
    document.fonts.forEach((face) => {
      const name = normal(face.family);
      declared.add(name);
      if (face.status === 'loaded') loaded.add(name);
    });
  } catch {
    // no FontFaceSet: everything is judged by the width test
  }
  const ctx = document.createElement('canvas').getContext('2d');
  const installed = new Map<string, boolean>();
  const isInstalled = (family: string) => {
    const key = normal(family);
    if (installed.has(key)) return installed.get(key)!;
    let found = false;
    if (ctx) {
      const quoted = `"${family.replace(/["\\]/g, '\\$&')}"`;
      const text = 'mmmmmmmmmmlli10OQ@#W';
      for (const base of ['monospace', 'serif', 'sans-serif']) {
        ctx.font = `72px ${base}`;
        const fallback = ctx.measureText(text).width;
        ctx.font = `72px ${quoted}, ${base}`;
        if (ctx.measureText(text).width !== fallback) {
          found = true;
          break;
        }
      }
    }
    installed.set(key, found);
    return found;
  };
  const mac = /mac/i.test(navigator.platform || navigator.userAgent);
  const cache = new Map<string, Pick<MeasuredFont, 'family' | 'stack' | 'source'>>();

  return (fontFamily: string) => {
    const hit = cache.get(fontFamily);
    if (hit) return hit;
    const stack = parseFontStack(fontFamily);
    let result: Pick<MeasuredFont, 'family' | 'stack' | 'source'> | undefined;
    for (const family of stack) {
      const key = family.toLowerCase();
      if (GENERIC.has(key)) result = { family: key, stack, source: 'generic' };
      else if (MAC_SYSTEM.has(key)) {
        if (mac) result = { family, stack, source: 'generic' };
      } else if (loaded.has(key)) result = { family, stack, source: 'webfont' };
      else if (!declared.has(key) && isInstalled(family)) result = { family, stack, source: 'local' };
      if (result) break;
    }
    // Nothing in the stack renders: the browser's default font.
    result ??= { family: 'serif', stack, source: 'generic' };
    result = { ...result, stack: result.stack.slice(0, 4) };
    cache.set(fontFamily, result);
    return result;
  };
}

/** Colours canvas can read but the parser can't (named colours, color-mix() in variables). */
function canvasColorReader() {
  let ctx: CanvasRenderingContext2D | null | undefined;
  return (value: string): RGBA | null => {
    ctx ??= Object.assign(document.createElement('canvas'), { width: 1, height: 1 }).getContext('2d', { willReadFrequently: true });
    if (!ctx) return null;
    ctx.fillStyle = '#010203';
    ctx.fillStyle = value;
    const first = ctx.fillStyle;
    ctx.fillStyle = '#030201';
    ctx.fillStyle = value;
    if (ctx.fillStyle !== first) return null; // not a colour: each sentinel stayed
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return { r, g, b, a: a / 255 };
  };
}

/** Colour-valued custom properties declared on :root, html or body (same-origin sheets only). */
function cssVariables(readColor: (v: string) => RGBA | null): Record<string, string> {
  const names = new Set<string>();
  const visit = (rules: CSSRuleList) => {
    for (const rule of Array.from(rules)) {
      if (names.size >= 400) return;
      if (rule instanceof CSSStyleRule) {
        const roots = rule.selectorText.split(',').some((sel) => /^\s*(:root|html|body)(?![\w-])/i.test(sel));
        if (!roots) continue;
        for (let i = 0; i < rule.style.length; i++) {
          const name = rule.style.item(i);
          if (name.startsWith('--')) names.add(name);
        }
      } else if ('cssRules' in rule) {
        visit((rule as CSSGroupingRule).cssRules);
      }
    }
  };
  const sheets = [...Array.from(document.styleSheets), ...(document.adoptedStyleSheets ?? [])];
  for (const sheet of sheets) {
    try {
      visit(sheet.cssRules);
    } catch {
      // cross-origin stylesheet: its rules can't be read
    }
  }
  for (const el of [document.documentElement, document.body]) {
    for (let i = 0; el && i < el.style.length; i++) {
      const name = el.style.item(i);
      if (name.startsWith('--')) names.add(name);
    }
  }

  const rootStyle = getComputedStyle(document.documentElement);
  const bodyStyle = document.body ? getComputedStyle(document.body) : rootStyle;
  const found: [string, string][] = [];
  for (const name of names) {
    const value = (bodyStyle.getPropertyValue(name) || rootStyle.getPropertyValue(name)).trim();
    if (!value || value.length > 120) continue;
    const color = parseVariableColor(value) ?? (/^[a-z]+$|\(/i.test(value) ? readColor(value) : null);
    if (color) found.push([name, toHex(color, true)]);
  }
  found.sort(([a], [b]) => Number(BRANDISH.test(b)) - Number(BRANDISH.test(a)) || a.length - b.length || a.localeCompare(b));
  return Object.fromEntries(found.slice(0, VARIABLES_MAX));
}

export function collect(options: MeasureOptions): Samples {
  const html = document.documentElement;
  const body = document.body ?? html;
  const view: Box = { x: 0, y: 0, width: html.clientWidth || innerWidth, height: html.clientHeight || innerHeight };
  const area: Box =
    options.scope === 'region' && options.rect
      ? intersect(options.rect, view)
      : options.scope === 'page'
        ? { x: -scrollX, y: -scrollY, width: Math.max(html.scrollWidth, body.scrollWidth), height: Math.max(html.scrollHeight, body.scrollHeight) }
        : view;
  const screen = intersect(area, view);

  const styles = new Map<Element, CSSStyleDeclaration>();
  const style = (el: Element) => {
    let cs = styles.get(el);
    if (!cs) styles.set(el, (cs = getComputedStyle(el)));
    return cs;
  };
  const readCanvasColor = canvasColorReader();
  const color = (value: string): RGBA => parseColor(value) ?? readCanvasColor(value) ?? { r: 0, g: 0, b: 0, a: 0 };

  // The colour painted behind an element: its own background over everything beneath it.
  const backgrounds = new Map<Element, RGBA>();
  const backgroundOf = (el: Element): RGBA => {
    const hit = backgrounds.get(el);
    if (hit) return hit;
    const own = color(style(el).backgroundColor);
    const beneath = el.parentElement ? backgroundOf(el.parentElement) : WHITE;
    const result = blend(own, beneath);
    backgrounds.set(el, result);
    return result;
  };
  const ownBackground = (el: Element) => color(style(el).backgroundColor);
  const rootBackground =
    ownBackground(html).a > 0 || ownBackground(body).a > 0 ? toHex(backgroundOf(body)) : null;

  // ---------- backgrounds by on-screen area ----------
  const points: (string | null)[] = [];
  const paintAt = (start: Element): string | null => {
    for (let el: Element | null = start; el; el = el.parentElement) {
      if (MEDIA.has(el.localName)) return null;
      const cs = style(el);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null;
      if (color(cs.backgroundColor).a > 0) return toHex(backgroundOf(el));
    }
    return toHex(backgroundOf(html));
  };
  if (screen.width >= 1 && screen.height >= 1) {
    for (let row = 0; row < GRID_ROWS; row++) {
      for (let col = 0; col < GRID_COLS; col++) {
        const x = screen.x + ((col + 0.5) * screen.width) / GRID_COLS;
        const y = screen.y + ((row + 0.5) * screen.height) / GRID_ROWS;
        const hit = document.elementsFromPoint(x, y).find((el) => el === html || body.contains(el));
        points.push(hit ? paintAt(hit) : toHex(backgroundOf(html)));
      }
    }
  }

  // ---------- every visible element ----------
  const fontOf = fontResolver();
  const buttonish = new Map<Element, boolean>();
  const isButton = (el: Element | null): boolean => {
    if (!el) return false;
    const hit = buttonish.get(el);
    if (hit !== undefined) return hit;
    const tag = el.localName;
    const cs = style(el);
    const result =
      tag === 'button' ||
      el.getAttribute('role') === 'button' ||
      (tag === 'input' && /^(submit|button|reset)$/i.test((el as HTMLInputElement).type)) ||
      (tag === 'a' && ownBackground(el).a > 0 && px(cs.paddingLeft) >= 8) ||
      /(^|[\s_-])(btn|button|cta)([\s_-]|$)/i.test(el.getAttribute('class') ?? '');
    buttonish.set(el, result);
    return result;
  };
  const fontFor = (cs: CSSStyleDeclaration): MeasuredFont => ({
    ...fontOf(cs.fontFamily),
    size: round2(px(cs.fontSize)),
    weight: Number(cs.fontWeight) || 400,
    lineHeight: cs.lineHeight === 'normal' ? null : round2(px(cs.lineHeight)),
    letterSpacing: cs.letterSpacing === 'normal' ? 0 : round2(px(cs.letterSpacing)),
  });

  const texts: TextSample[] = [];
  const borders: Samples['borders'] = [];
  const buttons: Samples['buttons'] = [];
  const blocks: Samples['blocks'] = [];
  const radii: RadiusSample[] = [];
  const gaps: number[] = [];
  const paddings: number[] = [];
  const scopeArea = area.width * area.height;

  const all = body.querySelectorAll('*');
  const limit = Math.min(all.length, options.maxElements ?? 8000);
  const deadline = performance.now() + (options.deadlineMs ?? 400);
  for (let i = 0; i < limit; i++) {
    if ((i & 63) === 0 && performance.now() > deadline) break;
    const el = all[i];
    const tag = el.localName;
    if (SKIP.has(tag) || tag.startsWith('justcreate')) continue;
    if (el instanceof SVGElement && tag !== 'svg') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const visible = intersect(r, area);
    const visibleArea = visible.width * visible.height;
    if (!visibleArea) continue;
    if (el.checkVisibility && !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    const cs = style(el);
    const button = isButton(el);
    const own = ownBackground(el);
    const painted = backgroundOf(el);

    // Text
    let chars = 0;
    for (const node of Array.from(el.childNodes)) {
      if (node.nodeType === Node.TEXT_NODE) chars += (node.textContent ?? '').replace(/\s+/g, ' ').trim().length;
    }
    if (tag === 'input' && button) chars = ((el as HTMLInputElement).value ?? '').trim().length;
    if (chars > 0) {
      const font = fontFor(cs);
      const heading = el.closest('h1, h2, h3, h4, h5, h6');
      const link = el.closest('a');
      const buttonEl = button ? el : (el.closest('button, [role="button"]') ?? (isButton(link) ? link : null));
      const inButton = Boolean(buttonEl);
      const kind: TextKind = heading
        ? 'heading'
        : inButton
          ? 'button'
          : el.closest('code, pre, kbd, samp')
            ? 'code'
            : link
              ? 'link'
              : 'body';
      const element: FontElement | null = heading
        ? (['h1', 'h2', 'h3'] as const).find((h) => h === heading.localName) ?? null
        : kind === 'body'
          ? 'body'
          : null;
      texts.push({
        color: toHex(blend(color(cs.color), painted)),
        area: Math.min(visibleArea, chars * font.size * font.size * 0.5),
        chars,
        kind,
        element,
        font,
        top: r.top + scrollY,
        buttonBg: buttonEl && ownBackground(buttonEl).a > 0 ? toHex(backgroundOf(buttonEl)) : undefined,
      });
    }

    // Borders
    const shadow = cs.boxShadow && cs.boxShadow !== 'none';
    let bordered = false;
    for (const side of ['Top', 'Right', 'Bottom', 'Left'] as const) {
      const width = px(cs.getPropertyValue(`border-${side.toLowerCase()}-width`));
      const lineStyle = cs.getPropertyValue(`border-${side.toLowerCase()}-style`);
      if (width <= 0 || lineStyle === 'none' || lineStyle === 'hidden') continue;
      const c = color(cs.getPropertyValue(`border-${side.toLowerCase()}-color`));
      if (c.a <= 0) continue;
      bordered = true;
      const length = side === 'Top' || side === 'Bottom' ? visible.width : visible.height;
      borders.push({ color: toHex(blend(c, painted)), area: length * width });
    }

    // Buttons and blocks
    if (button) {
      buttons.push({
        bg: own.a > 0 ? toHex(painted) : null,
        text: toHex(blend(color(cs.color), painted)),
        area: r.width * r.height,
        top: r.top,
      });
    } else if (own.a > 0 && el !== body && el.parentElement) {
      const hex = toHex(painted);
      const share = visibleArea / (scopeArea || 1);
      if (hex !== toHex(backgroundOf(el.parentElement)) && share >= 0.005 && share <= 0.85) {
        blocks.push({ color: hex, area: visibleArea, card: bordered || Boolean(shadow) || px(cs.borderTopLeftRadius) > 0 });
      }
    }

    // Radius
    const radius = cs.borderTopLeftRadius.split(/\s+/)[0] ?? '0px';
    const shorter = Math.min(r.width, r.height);
    const radiusPx = radius.endsWith('%') ? (px(radius) / 100) * shorter : px(radius);
    if (radiusPx > 0) {
      const kind: RadiusSample['kind'] = button
        ? 'button'
        : /^(input|textarea|select)$/.test(tag)
          ? 'input'
          : MEDIA.has(tag)
            ? 'image'
            : own.a > 0 || bordered || shadow
              ? 'card'
              : 'other';
      // A radius on an unpainted, unclipped wrapper isn't visible.
      if (kind !== 'other' || cs.overflow !== 'visible') {
        radii.push({ px: round2(radiusPx), full: radiusPx >= shorter / 2 - 0.5, kind });
      }
    }

    // Spacing
    if (/flex|grid/.test(cs.display) && el.childElementCount >= 2) {
      for (const g of [cs.rowGap, cs.columnGap]) if (px(g) > 0) gaps.push(round2(px(g)));
    }
    // Padding as designed: an outlined button's 11px + 1px border is a 12px inset; a card's 24px
    // padding stays 24 whatever its border. So the border counts only when it lands on a multiple of 4.
    for (const side of ['top', 'right', 'bottom', 'left']) {
      const padding = px(cs.getPropertyValue(`padding-${side}`));
      const lineStyle = cs.getPropertyValue(`border-${side}-style`);
      const border = lineStyle === 'none' || lineStyle === 'hidden' ? 0 : px(cs.getPropertyValue(`border-${side}-width`));
      const onGrid = (v: number) => Math.abs(v / 4 - Math.round(v / 4)) < 0.01;
      if (padding > 0) paddings.push(round2(!onGrid(padding) && onGrid(padding + border) ? padding + border : padding));
    }
  }

  return {
    scope: options.scope,
    viewport: { width: view.width, height: view.height },
    scopeArea,
    rootBackground,
    points,
    texts,
    borders,
    buttons,
    blocks,
    radii,
    gaps,
    paddings,
    variables: cssVariables(readCanvasColor),
  };
}

/** Measures the page (or a region of the screen) and returns the measured values. */
export function measurePage(options: MeasureOptions): DomMeasured {
  return analyze(collect(options));
}
