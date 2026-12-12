// Dataset rebuild, step 1 (spec §5 Phase 14): render each site with Playwright and run the
// extension's DOM measure tools on it (apps/extension/lib/measure/dom.ts, bundled as-is, the same
// code the extension runs when a user saves a page).
//
//   cd training && npm install && npx playwright install chromium
//   node render_sites.mjs --sites out/sites.json --out out/render [--concurrency 4] [--force] [--retry-failed] [--only brand,brand]
//
// sites.json: [{ "brand": "trello", "website": "https://trello.com" }, ...] (build_dataset.py writes it).
// Per site, in <out>/<brand>/:
//   shot.png     1280 px wide, the top of the full page (at most 2000 px), device pixel ratio 1
//   dom.json     DomMeasured v1, scope "page" (as a page save: measured at the top, before scrolling)
//   render.json  { ok, status, url, title, blocked, error, ms, rendered_at, chromium }
// A site whose render.json exists is skipped unless --force (or --retry-failed and it failed or was blocked): the run
// can be stopped and resumed.
import { chromium } from 'playwright';
import { build } from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..');
const ENTRY = path.join(REPO, 'apps', 'extension', 'lib', 'measure', 'dom.ts');

const VIEWPORT = { width: 1280, height: 800 };
const MAX_HEIGHT = 2000;
const NAV_TIMEOUT = 45_000;
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36';

// Consent banners cover the page and get measured as part of it: try the accept button, then hide
// the common consent platforms' containers.
const ACCEPT = /^(accept( all)?( cookies)?|allow( all)?( cookies)?|i agree|agree|got it|ok(ay)?|accept & close|alle akzeptieren|tout accepter|aceptar( todo)?)$/i;
const CONSENT_SELECTORS = [
  '#onetrust-consent-sdk', '#onetrust-banner-sdk', '#CybotCookiebotDialog', '#didomi-host', '#truste-consent-track',
  '#usercentrics-root', '.qc-cmp2-container', '#sp_message_container', '[id^="sp_message_container"]', '#cookie-banner',
  '#cookiebanner', '#cookie-notice', '.cookie-banner', '.cookie-consent', '#gdpr-banner', '.cc-window', '#hs-eu-cookie-confirmation',
  '[aria-label*="cookie" i][role="dialog"]', '[aria-label*="consent" i][role="dialog"]',
];
// A bot wall or error page instead of the site.
const BLOCKED_TITLE = /(just a moment|attention required|access denied|forbidden|are you a robot|security check|captcha|verify you are human|request blocked|403|404 not found|page not found|site can.t be reached|error \d{3})/i;
const BLOCKED_TEXT = /(verify you are (a )?human|checking (if the site connection is secure|your browser)|enable javascript and cookies to continue|press (&|and) hold|access to this page has been denied|unusual traffic from your)/i;

function args(argv) {
  const out = { concurrency: 4, force: false, retryFailed: false, only: null };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--sites') out.sites = argv[++i];
    else if (a === '--out') out.out = argv[++i];
    else if (a === '--concurrency') out.concurrency = Number(argv[++i]);
    else if (a === '--force') out.force = true;
    else if (a === '--retry-failed') out.retryFailed = true;
    else if (a === '--only') out.only = new Set(argv[++i].split(','));
    else throw new Error(`unknown argument ${a}`);
  }
  if (!out.sites || !out.out) throw new Error('usage: node render_sites.mjs --sites sites.json --out DIR [--concurrency N] [--force] [--retry-failed] [--only a,b]');
  return out;
}

async function dismissConsent(page) {
  try {
    const buttons = page.locator('button, [role="button"], a[role="button"], input[type="button"], input[type="submit"]');
    const n = Math.min(await buttons.count(), 200);
    for (let i = 0; i < n; i++) {
      const b = buttons.nth(i);
      const text = ((await b.innerText({ timeout: 200 }).catch(() => '')) || (await b.getAttribute('value').catch(() => '')) || '').trim();
      if (text && text.length < 40 && ACCEPT.test(text) && (await b.isVisible().catch(() => false))) {
        await b.click({ timeout: 1500 }).catch(() => {});
        await page.waitForTimeout(600);
        break;
      }
    }
  } catch {}
  await page
    .evaluate((selectors) => {
      for (const s of selectors) for (const el of document.querySelectorAll(s)) el.remove();
      // Scroll locks some banners leave behind.
      for (const el of [document.documentElement, document.body]) if (el && getComputedStyle(el).overflow === 'hidden') el.style.overflow = 'visible';
    }, CONSENT_SELECTORS)
    .catch(() => {});
}

async function renderOne(browser, script, site, dir) {
  const started = Date.now();
  const info = { brand: site.brand, website: site.website, ok: false, rendered_at: new Date().toISOString(), chromium: browser.version() };
  const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1, userAgent: UA, locale: 'en-US', timezoneId: 'America/New_York', colorScheme: 'light' });
  const page = await context.newPage();
  try {
    let response = null;
    try {
      response = await page.goto(site.website, { waitUntil: 'load', timeout: NAV_TIMEOUT });
    } catch (err) {
      // Some pages never fire load (long polling, endless trackers): take what's there.
      if (!String(err).includes('Timeout')) throw err;
      info.note = 'load timed out, measured as it was';
    }
    info.status = response?.status() ?? null;
    await page.waitForLoadState('networkidle', { timeout: 8000 }).catch(() => {});
    await dismissConsent(page);
    // Lazy content: scroll through the part that will be in the screenshot, then back to the top.
    await page.evaluate(async (max) => {
      for (let y = 0; y < max; y += 400) {
        window.scrollTo(0, y);
        await new Promise((r) => setTimeout(r, 120));
      }
      window.scrollTo(0, 0);
    }, MAX_HEIGHT);
    await page.evaluate(() => document.fonts.ready).catch(() => {});
    await page.waitForTimeout(1200);
    await dismissConsent(page);

    info.url = page.url();
    info.title = (await page.title().catch(() => '')).slice(0, 200);
    const text = await page.evaluate(() => (document.body?.innerText || document.body?.textContent || '').replace(/\s+/g, ' ').slice(0, 4000)).catch(() => '');
    info.text_chars = text.length;
    const blocked = (info.status && info.status >= 400) || BLOCKED_TITLE.test(info.title) || BLOCKED_TEXT.test(text) || text.trim().length < 40;
    info.blocked = Boolean(blocked);

    // Evaluated over CDP, not as a <script> tag: a page's Content Security Policy can't block it.
    await page.evaluate(`${script}\n;window.__jcMeasure = __jcMeasure;`);
    const dom = await page.evaluate(() => window.__jcMeasure.measurePage({ scope: 'page', deadlineMs: 4000 }));
    fs.writeFileSync(path.join(dir, 'dom.json'), JSON.stringify(dom, null, 1));

    const height = await page.evaluate(() => Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0));
    info.page_height = height;
    await page.screenshot({ path: path.join(dir, 'shot.png'), fullPage: true, clip: { x: 0, y: 0, width: VIEWPORT.width, height: Math.max(VIEWPORT.height, Math.min(MAX_HEIGHT, height)) }, timeout: 30_000 });
    info.ok = !info.blocked;
  } catch (err) {
    info.error = String(err?.message ?? err).split('\n')[0].slice(0, 300);
  } finally {
    info.ms = Date.now() - started;
    await context.close().catch(() => {});
  }
  fs.writeFileSync(path.join(dir, 'render.json'), JSON.stringify(info, null, 1));
  return info;
}

async function main() {
  const opts = args(process.argv);
  const sites = JSON.parse(fs.readFileSync(opts.sites, 'utf8')).filter((s) => !opts.only || opts.only.has(s.brand));
  const bundle = await build({ entryPoints: [ENTRY], bundle: true, write: false, format: 'iife', globalName: '__jcMeasure', target: 'chrome120' });
  const script = bundle.outputFiles[0].text;
  fs.mkdirSync(opts.out, { recursive: true });

  const todo = sites.filter((s) => {
    if (!/^[a-z0-9][a-z0-9._-]{0,80}$/i.test(s.brand)) throw new Error(`bad brand slug ${s.brand}`);
    const done = path.join(opts.out, s.brand, 'render.json');
    if (opts.force || !fs.existsSync(done)) return true;
    const prev = JSON.parse(fs.readFileSync(done, 'utf8'));
    return opts.retryFailed && Boolean(prev.error || prev.blocked);
  });
  console.log(`${sites.length} sites, ${sites.length - todo.length} already rendered, ${todo.length} to go`);

  const browser = await chromium.launch({ args: ['--disable-blink-features=AutomationControlled', '--hide-scrollbars'] });
  let next = 0;
  let done = 0;
  const counts = { ok: 0, blocked: 0, error: 0 };
  const worker = async () => {
    while (next < todo.length) {
      const site = todo[next++];
      const dir = path.join(opts.out, site.brand);
      fs.mkdirSync(dir, { recursive: true });
      let info = await renderOne(browser, script, site, dir);
      // A late redirect or a slow page: one more try.
      if (info.error) info = await renderOne(browser, script, site, dir);
      const kind = info.error ? 'error' : info.blocked ? 'blocked' : 'ok';
      counts[kind]++;
      done++;
      console.log(`[${done}/${todo.length}] ${kind.padEnd(7)} ${site.brand} ${info.ms} ms${info.error ? ` ${info.error}` : ''}${info.blocked ? ` "${info.title}"` : ''}`);
    }
  };
  try {
    await Promise.all(Array.from({ length: Math.max(1, opts.concurrency) }, worker));
  } finally {
    await browser.close();
  }
  console.log(`done: ${counts.ok} ok, ${counts.blocked} blocked, ${counts.error} errors`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
