// DOM measure tools in a real Chromium (spec §3.14 input A, Phase 11): the extension's
// lib/measure/dom.ts, bundled as-is, run on a fixture page whose colours, fonts and shapes are
// known, and checked value by value. Layout, computed styles and document.fonts can't be faked in
// the unit tests (apps/extension/tests/measure.test.ts covers the analysis on its own).
//
//   cd e2e/browser && npm install && npx playwright install chromium
//   npm run build -w extension     (optional: also checks the built extension's content script)
//   node measure.mjs                (Linux CI: xvfb-run node measure.mjs)
import { chromium } from 'playwright';
import { build } from 'esbuild';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const ENTRY = path.join(REPO, 'apps', 'extension', 'lib', 'measure', 'dom.ts');
// Any real woff2 will do: one that npm install already puts in the repo.
const FONT = path.join(REPO, 'node_modules', '@excalidraw', 'excalidraw', 'dist', 'dev', 'fonts', 'Assistant', 'Assistant-Bold.woff2');

const results = [];
const check = (name, ok, extra = '') => {
  results.push([name, ok]);
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name} ${extra}`);
};
const eq = (name, actual, expected) => check(name, JSON.stringify(actual) === JSON.stringify(expected), `got ${JSON.stringify(actual)}${JSON.stringify(actual) === JSON.stringify(expected) ? '' : `, want ${JSON.stringify(expected)}`}`);

const bundle = await build({ entryPoints: [ENTRY], bundle: true, write: false, format: 'iife', globalName: '__jcMeasure', target: 'chrome120' });
const script = bundle.outputFiles[0].text;
const hasFont = fs.existsSync(FONT);
if (!hasFont) console.log(`note: ${FONT} missing, web font checks skipped`);

const PAGE = `<!doctype html><html><head><meta charset="utf-8"><title>Fixture</title><style>
  @font-face { font-family: "Fixture Display"; src: url(/font.woff2) format("woff2"); font-weight: 700; }
  :root { --primary: oklch(0.55 0.2 260); --background: #fafaf7; --muted-foreground: 215.4 16.3% 46.9%; --radius: 10px; --ring: rgb(37 99 235 / 50%); }
  html { background: #fafaf7; }
  body { margin: 0; color: #1c1917; font: 16px/24px "Not Installed Font", Arial, sans-serif; }
  header { display: flex; gap: 16px; align-items: center; padding: 16px 32px; border-bottom: 1px solid #e7e5e4; }
  h1 { font: 700 56px/60px "Fixture Display", Georgia, serif; letter-spacing: -0.02em; color: #0c0a09; margin: 32px; }
  h2 { font: 600 32px/40px Georgia, serif; color: #0c0a09; margin: 0 0 8px; }
  p { margin: 0 32px 16px; max-width: 900px; }
  .muted { color: rgba(28, 25, 23, 0.6); }
  a { color: #2563eb; }
  .actions { display: flex; gap: 12px; padding: 0 32px 32px; }
  .btn-primary { background: var(--primary); color: #fff; padding: 12px 20px; border: 0; border-radius: 10px; font: 600 15px/20px Arial, sans-serif; }
  .btn-secondary { background: transparent; color: #1c1917; padding: 11px 19px; border: 1px solid #d6d3d1; border-radius: 10px; font: 600 15px/20px Arial, sans-serif; }
  .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 24px; padding: 0 32px 32px; }
  .card { background: #ffffff; border: 1px solid #e7e5e4; border-radius: 16px; padding: 24px; box-shadow: 0 1px 2px rgba(0,0,0,.06); }
  .pill { display: inline-block; border-radius: 999px; padding: 4px 12px; background: #f5f5f4; font-size: 13px; }
  code { font: 13px/20px "Cascadia Code", Consolas, monospace; }
  .gone { display: none; background: #ff00ff; }
  .hidden { visibility: hidden; color: #ff00ff; background: #ff00ff; }
  .clear { opacity: 0; color: #ff00ff; background: #ff00ff; }
</style></head><body>
  <header><strong>Fixture</strong><a href="#">Docs</a><a href="#">Pricing</a><a href="#">Blog</a></header>
  <h1>Measure the page</h1>
  <p>Body copy in the default text colour, long enough to be the dominant text on the page. It runs for a while so that the
  share of characters is clearly larger than everything else here: headings, buttons, labels and links. More words,
  more words, more words, more words, more words, more words, more words, more words, more words.</p>
  <p class="muted">Secondary copy in a softer colour, composited over the canvas, with a <a href="#">link inside it</a> and some more text after.</p>
  <div class="actions"><button class="btn-primary">Get started</button><button class="btn-secondary">Learn more</button></div>
  <div class="grid">
    <div class="card"><span class="pill">New</span><h2>Card one</h2><p style="margin:0">Card text <code>npm i</code> in a card.</p></div>
    <div class="card"><h2>Card two</h2><p style="margin:0">Card text in a card, on a white surface.</p></div>
    <div class="card"><h2>Card three</h2><p style="margin:0">Card text in a card, with its own border.</p></div>
  </div>
  <div class="gone">gone</div><div class="hidden">hidden text</div><div class="clear">clear text</div>
</body></html>`;

const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  await page.route('http://fixture.test/**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/font.woff2') {
      return hasFont ? route.fulfill({ body: fs.readFileSync(FONT), contentType: 'font/woff2' }) : route.fulfill({ status: 404 });
    }
    return route.fulfill({ body: PAGE, contentType: 'text/html' });
  });
  await page.goto('http://fixture.test/');
  await page.evaluate(() => document.fonts.ready);
  await page.addScriptTag({ content: script });
  // Stand-ins for the extension's own UI, which lives on <html> outside <body>.
  await page.evaluate(() => {
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:#00ff00;opacity:.3;pointer-events:auto';
    document.documentElement.append(overlay);
    document.documentElement.append(document.createElement('justcreate-hover'));
  });

  // The CTA is oklch(): what the browser itself paints for it, read back through a canvas.
  const ctaPainted = await page.evaluate(() => {
    const ctx = Object.assign(document.createElement('canvas'), { width: 1, height: 1 }).getContext('2d');
    ctx.fillStyle = getComputedStyle(document.querySelector('.btn-primary')).backgroundColor;
    ctx.fillRect(0, 0, 1, 1);
    return Array.from(ctx.getImageData(0, 0, 1, 1).data.slice(0, 3));
  });

  const started = Date.now();
  const m = await page.evaluate(() => window.__jcMeasure.measurePage({ scope: 'viewport' }));
  const ms = Date.now() - started;
  const bytes = Buffer.byteLength(JSON.stringify(m));
  check('measured fast and small', ms < 1000 && bytes <= 8192, `${ms} ms, ${bytes} bytes`);

  // Colours
  eq('canvas = body background', m.colors.canvas, '#fafaf7');
  eq('ink = body text', m.colors.ink, '#1c1917');
  eq('muted = rgba text composited over the canvas', m.colors.muted, '#757371');
  eq('heading colour', m.colors.heading, '#0c0a09');
  eq('link colour', m.colors.link, '#2563eb');
  const cta = m.colors.cta ? [1, 3, 5].map((i) => parseInt(m.colors.cta.slice(i, i + 2), 16)) : [];
  check('cta = primary button (oklch), as painted', cta.length === 3 && cta.every((v, i) => Math.abs(v - ctaPainted[i]) <= 1), `got ${m.colors.cta}, painted rgb(${ctaPainted})`);
  eq('cta text', m.colors.ctaText, '#ffffff');
  eq('surface = card background', m.colors.surface, '#ffffff');
  eq('border = most used border colour', m.colors.border, '#e7e5e4');
  const hexes = m.palette.map((p) => p.hex);
  check('palette weighted by area: canvas first', hexes[0] === '#fafaf7' && m.palette[0].share > 0.4, JSON.stringify(m.palette.slice(0, 3)));
  check('hidden elements and our own overlay ignored', !hexes.includes('#ff00ff') && !hexes.includes('#00ff00') && !Object.values(m.colors).some((c) => ['#ff00ff', '#00ff00'].includes(c)), JSON.stringify(hexes));
  check('contrast ink on canvas', m.contrast.inkOnCanvas > 15, String(m.contrast.inkOnCanvas));
  eq('css variable --primary resolved', Boolean(m.cssVariables['--primary']), true);
  eq('css variable with hsl components', m.cssVariables['--muted-foreground'], '#64748b');
  eq('css variable with alpha kept', m.cssVariables['--ring'], '#2563eb80');
  eq('non-colour variable left out', m.cssVariables['--radius'], undefined);

  // Fonts
  if (hasFont) {
    eq('display = h1, the loaded web font', [m.fonts.display?.family, m.fonts.display?.source], ['Fixture Display', 'webfont']);
  }
  eq('display size/weight/line-height/letter-spacing', [m.fonts.display?.size, m.fonts.display?.weight, m.fonts.display?.lineHeight, m.fonts.display?.letterSpacing], [56, 700, 60, -1.12]);
  check('body skips the missing first font', m.fonts.body?.family !== 'Not Installed Font' && m.fonts.body?.stack[0] === 'Not Installed Font', JSON.stringify(m.fonts.body));
  if (process.platform === 'win32' || process.platform === 'darwin') eq('body renders in Arial (installed)', [m.fonts.body?.family, m.fonts.body?.source], ['Arial', 'local']);
  eq('body size/weight/line-height', [m.fonts.body?.size, m.fonts.body?.weight, m.fonts.body?.lineHeight], [16, 400, 24]);
  eq('heading = h2', [m.fonts.heading?.size, m.fonts.heading?.weight, m.fonts.heading?.lineHeight], [32, 600, 40]);
  eq('label = button', [m.fonts.label?.size, m.fonts.label?.weight], [15, 600]);
  check('mono = code', m.fonts.mono?.size === 13 && ['Cascadia Code', 'Consolas', 'monospace'].includes(m.fonts.mono?.family), JSON.stringify(m.fonts.mono));
  check('type scale, largest first', m.typeScale[0] === 56 && m.typeScale.includes(16) && m.typeScale.includes(32), JSON.stringify(m.typeScale));

  // Shape
  eq('button radius', m.radii.button, 10);
  eq('card radius', m.radii.card, 16);
  check('rounded scale has 10, 16 and full', Object.values(m.rounded).includes(10) && Object.values(m.rounded).includes(16) && m.rounded.full === 9999, JSON.stringify(m.rounded));
  check('spacing scale has the grid gap and card padding', Object.values(m.spacing).includes(24) && Object.values(m.spacing).includes(32), JSON.stringify(m.spacing));

  // Region: only what's inside the rectangle (the cards)
  const rect = await page.evaluate(() => {
    const r = document.querySelector('.card').getBoundingClientRect();
    return { x: r.x + 4, y: r.y + 4, width: r.width - 8, height: r.height - 8 };
  });
  const region = await page.evaluate((rect) => window.__jcMeasure.measurePage({ scope: 'region', rect }), rect);
  eq('region scope', region.scope, 'region');
  eq('region: the card covers it, so it is the canvas', region.colors.canvas, '#ffffff');
  check('region: no button inside, cta only from --primary', region.colors.ctaText === undefined, JSON.stringify(region.colors));

  // Page scope with an app root covering the body
  await page.evaluate(() => {
    const root = document.createElement('div');
    root.style.cssText = 'position:fixed;inset:0;background:#0b0b0f;color:#f5f5f4';
    root.textContent = 'An app shell over the whole page';
    document.body.append(root);
  });
  const shell = await page.evaluate(() => window.__jcMeasure.measurePage({ scope: 'page' }));
  eq('page scope', shell.scope, 'page');
  eq('a root element covering the screen becomes the canvas', shell.colors.canvas, '#0b0b0f');
} finally {
  await browser.close();
}

// The built extension: its content script answers the background's `measure` request.
const EXT_DIR = path.join(REPO, 'apps', 'extension', '.output', 'chrome-mv3');
if (fs.existsSync(EXT_DIR)) {
  const userDir = fs.mkdtempSync(path.join(os.tmpdir(), 'jc-measure-'));
  const ctx = await chromium.launchPersistentContext(userDir, {
    headless: false,
    viewport: { width: 1280, height: 800 },
    args: [`--disable-extensions-except=${EXT_DIR}`, `--load-extension=${EXT_DIR}`],
  });
  try {
    const sw = ctx.serviceWorkers()[0] ?? (await ctx.waitForEvent('serviceworker'));
    await ctx.route('http://fixture.test/**', (route) =>
      new URL(route.request().url()).pathname === '/font.woff2'
        ? route.fulfill(hasFont ? { body: fs.readFileSync(FONT), contentType: 'font/woff2' } : { status: 404 })
        : route.fulfill({ body: PAGE, contentType: 'text/html' }),
    );
    const page = await ctx.newPage();
    await page.goto('http://fixture.test/');
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(500); // content script at document_idle
    const m = await sw.evaluate(async () => {
      const [tab] = await chrome.tabs.query({ url: 'http://fixture.test/*' });
      return chrome.tabs.sendMessage(tab.id, { kind: 'measure', scope: 'viewport' });
    });
    check('built extension: content script measures the page', m?.source === 'dom' && m.colors.canvas === '#fafaf7' && m.colors.ink === '#1c1917' && m.fonts.display?.size === 56, JSON.stringify(m?.colors ?? m));
  } finally {
    await ctx.close();
    fs.rmSync(userDir, { recursive: true, force: true });
  }
} else {
  console.log(`note: ${EXT_DIR} missing (npm run build -w extension), built-extension check skipped`);
}

const failed = results.filter(([, ok]) => !ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
