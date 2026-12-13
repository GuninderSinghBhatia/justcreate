/**
 * The in-page panel for the "Colors" and "Find font" menu items: what the desktop app's Color Tool
 * and Font Tool found in one image (apps/worker/worker/tools.py). Lives in a shadow root so the
 * page's CSS can't reach it; every value is set as text, never as HTML.
 */

const Z = '2147483647';
const ID = 'justcreate-tools';

type Json = Record<string, any>;

const CSS = `
:host { all: initial; }
.panel { position: fixed; top: 16px; right: 16px; width: 320px; max-height: calc(100vh - 32px); overflow: auto;
  background: #fff; color: #111; border-radius: 10px; box-shadow: 0 8px 32px rgba(0,0,0,.28);
  font: 13px/1.45 system-ui, sans-serif; z-index: ${Z}; }
header { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border-bottom: 1px solid #eee; position: sticky; top: 0; background: #fff; }
header strong { flex: 1; font-size: 13px; }
button { font: inherit; cursor: pointer; border: 1px solid #ddd; background: #fafafa; border-radius: 6px; padding: 3px 8px; color: #111; }
button:hover { background: #f0f0f0; }
.close { border: 0; background: none; font-size: 16px; padding: 0 4px; }
section { padding: 10px 12px; border-bottom: 1px solid #f2f2f2; }
h3 { margin: 0 0 6px; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: #666; }
.row { display: flex; align-items: center; gap: 8px; margin: 3px 0; }
.sw { width: 22px; height: 22px; border-radius: 5px; border: 1px solid rgba(0,0,0,.12); flex: none; cursor: pointer; }
.hex { font-family: ui-monospace, monospace; }
.muted { color: #666; }
.grid { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { display: inline-block; padding: 1px 7px; border-radius: 999px; background: #f1f1f1; margin-right: 4px; font-size: 12px; }
.pass { color: #15803d; } .fail { color: #b91c1c; }
a { color: #3b3bd6; }
.note { font-size: 12px; color: #666; padding: 8px 12px; }
.err { color: #9b1c1c; padding: 12px; }
.line.active { background: #fff7d6; }
`;

function el<K extends keyof HTMLElementTagNameMap>(tag: K, props: Partial<HTMLElementTagNameMap[K]> = {}, ...children: (Node | string)[]) {
  const node = document.createElement(tag);
  Object.assign(node, props);
  node.append(...children);
  return node;
}

const HEX = /^#[0-9a-f]{6}$/i;

function copy(text: string, button?: HTMLElement) {
  void navigator.clipboard?.writeText(text).then(() => {
    if (!button) return;
    const before = button.textContent;
    button.textContent = 'Copied';
    setTimeout(() => (button.textContent = before), 1200);
  });
}

function swatch(hex: string) {
  const s = el('span', { className: 'sw', title: `Copy ${hex}` });
  if (HEX.test(hex)) s.style.background = hex;
  s.addEventListener('click', () => copy(hex));
  return s;
}

let boxes: HTMLElement[] = [];

function clearBoxes() {
  boxes.forEach((b) => b.remove());
  boxes = [];
}

/** Opens (or replaces) the panel. `state`: 'loading' while the app works, then the result or an error. */
export function showToolPanel(tool: 'color' | 'font', state: { loading: true } | { error: string } | { result: Json }, image?: HTMLImageElement | null) {
  let host = document.getElementById(ID);
  if (!host) {
    host = el('div', { id: ID });
    host.attachShadow({ mode: 'open' });
    document.documentElement.append(host);
  }
  const root = host.shadowRoot!;
  root.replaceChildren(el('style', {}, CSS));
  clearBoxes();

  const close = el('button', { className: 'close', title: 'Close' }, '✕');
  close.addEventListener('click', () => {
    clearBoxes();
    host!.remove();
  });
  const panel = el('div', { className: 'panel' }, el('header', {}, el('strong', {}, tool === 'color' ? 'Colors' : 'Find font'), close));
  root.append(panel);

  if ('loading' in state) {
    panel.append(el('p', { className: 'note' }, tool === 'font' ? 'Reading the text…' : 'Measuring the colours…'));
    return;
  }
  if ('error' in state) {
    panel.append(el('p', { className: 'err' }, state.error));
    return;
  }
  if (tool === 'color') colorBody(panel, state.result);
  else fontBody(panel, state.result, image ?? null);
}

function colorBody(panel: HTMLElement, r: Json) {
  const roles: Record<string, string> = r.roles ?? {};
  const rolesSec = el('section', {}, el('h3', {}, 'Roles'));
  for (const [role, hex] of Object.entries(roles)) {
    rolesSec.append(el('div', { className: 'row' }, swatch(hex), el('span', { className: 'hex' }, hex), el('span', { className: 'muted' }, role.replace('_', ' '))));
  }
  const palSec = el('section', {}, el('h3', {}, 'Palette'));
  const grid = el('div', { className: 'grid' });
  for (const p of r.palette ?? []) {
    const item = el('div', { className: 'row', title: `${p.hex} · ${p.pct}%` }, swatch(p.hex), el('span', { className: 'hex' }, p.hex), el('span', { className: 'muted' }, `${p.pct}%`));
    grid.append(item);
  }
  palSec.append(grid);
  const conSec = el('section', {}, el('h3', {}, 'Contrast (WCAG)'));
  for (const c of r.contrast ?? []) {
    conSec.append(el('div', { className: 'row' }, el('span', {}, c.pair.replace('_', ' ')), el('span', { className: 'hex' }, `${c.ratio}:1`), el('span', { className: c.wcag === 'fail' ? 'fail' : 'pass' }, c.wcag)));
  }
  const tags = el('section', {}, el('span', { className: 'chip' }, r.mode), el('span', { className: 'chip' }, r.temperature), ...(r.harmony ?? []).map((h: string) => el('span', { className: 'chip' }, h)));
  const css = ':root {\n' + Object.entries(roles).map(([k, v]) => `  --color-${k.replace('_', '-')}: ${v};`).join('\n') + '\n}';
  const tw = 'colors: {\n' + Object.entries(roles).map(([k, v]) => `  '${k.replace('_', '-')}': '${v}',`).join('\n') + '\n}';
  const b1 = el('button', {}, 'Copy CSS variables');
  b1.addEventListener('click', () => copy(css, b1));
  const b2 = el('button', {}, 'Copy Tailwind');
  b2.addEventListener('click', () => copy(tw, b2));
  panel.append(rolesSec, palSec, conSec, tags, el('section', { className: 'row' }, b1, b2),
    el('p', { className: 'note' }, `Exact pixel values${r.source === 'dom' ? ' (roles from the page)' : ''} · confidence ${Math.round((r.confidence ?? 0) * 100)}%`));
}

function fontBody(panel: HTMLElement, r: Json, image: HTMLImageElement | null) {
  const roles: Record<string, Json> = r.roles ?? {};
  if (!Object.keys(roles).length) {
    panel.append(el('p', { className: 'note' }, 'No readable text in this image.'));
    return;
  }
  if (r.pairing?.display || r.pairing?.body) {
    panel.append(el('section', {}, el('h3', {}, 'Pairing'), el('div', {}, `${r.pairing.display ?? '—'} + ${r.pairing.body ?? '—'}`)));
  }
  for (const role of ['display', 'heading', 'body', 'label', 'mono']) {
    const g = roles[role];
    if (!g) continue;
    const sec = el('section', {}, el('h3', {}, role));
    sec.append(el('div', { className: 'muted' }, `${g.category ?? ''} · ${g.size_px ?? '?'}px · ${g.weight ?? '?'}`));
    if (g.family) sec.append(el('div', {}, el('strong', {}, g.family), el('span', { className: 'muted' }, ' (from the page)')));
    const cands: Json[] = g.candidates ?? [];
    if (!g.family && !cands.length) sec.append(el('div', { className: 'muted' }, 'Not sure enough to suggest a family.'));
    for (const c of cands) {
      const name = typeof c.url === 'string' && c.url.startsWith('https://fonts.google.com/')
        ? el('a', { href: c.url, target: '_blank', rel: 'noopener noreferrer' }, c.family)
        : el('span', {}, c.family);
      const b = el('button', {}, 'CSS');
      b.addEventListener('click', () => copy(c.css, b));
      sec.append(el('div', { className: 'row' }, el('span', { className: 'muted' }, 'similar to'), name, el('span', { className: 'muted' }, `${Math.round(c.score * 100)}%`), b));
    }
    panel.append(sec);
  }
  if (r.disclaimer) panel.append(el('p', { className: 'note' }, `“Similar to”, not identified: fonts can’t be named from pixels.`));
  if (image) drawBoxes(image, r.lines ?? [], r.size);
}

/** Outlines over the right-clicked image where text was read; hover one to see its guess. */
function drawBoxes(image: HTMLImageElement, lines: Json[], size?: [number, number]) {
  const rect = image.getBoundingClientRect();
  const naturalW = size?.[0] || image.naturalWidth;
  const naturalH = size?.[1] || image.naturalHeight;
  if (!naturalW || !naturalH || rect.width < 20) return;
  const sx = rect.width / naturalW;
  const sy = rect.height / naturalH;
  for (const line of lines.slice(0, 40)) {
    const [x0, y0, x1, y1] = line.bbox ?? [];
    if ([x0, y0, x1, y1].some((v) => typeof v !== 'number')) continue;
    const box = el('div');
    const top = line.candidates?.[0]?.family;
    box.title = `${line.role} · ${line.category}${top ? ` · similar to ${top}` : ''}`;
    Object.assign(box.style, {
      position: 'absolute',
      left: `${scrollX + rect.left + x0 * sx}px`,
      top: `${scrollY + rect.top + y0 * sy}px`,
      width: `${(x1 - x0) * sx}px`,
      height: `${(y1 - y0) * sy}px`,
      border: '1.5px solid #3b3bd6',
      borderRadius: '3px',
      background: 'rgba(59,59,214,.08)',
      zIndex: String(Number(Z) - 1),
      pointerEvents: 'auto',
    } satisfies Partial<CSSStyleDeclaration>);
    document.documentElement.append(box);
    boxes.push(box);
  }
}
