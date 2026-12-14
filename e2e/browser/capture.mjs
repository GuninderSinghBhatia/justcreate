// Browser end-to-end: the built extension in Playwright's Chromium → the real native host → the real
// desktop app → the library on disk. The spec's integration cases: large image, app closed, app
// reopened, duplicate image; plus the toolbar badge in each state. Part 4 §23.7: the app closed behind a
// working host (○, the popup says so), "Start the app" from the popup, and the first run after install
// switching captures to the desktop app on its own.
//
//   npm run build -w extension                       (once: apps/extension/.output/chrome-mv3)
//   cd e2e/browser && npm install && npx playwright install chromium
//   node capture.mjs                                 (Linux CI: xvfb-run node capture.mjs)
//
// Uses apps/worker/.venv (run `uv sync` there first). The host is registered for this test
// browser only: on Windows a registry key under HKCU (removed at the end), elsewhere the
// NativeMessagingHosts folder inside the throwaway profile. Nothing touches your own Chrome.
import { chromium } from 'playwright';
import { execFileSync, spawn } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import zlib from 'node:zlib';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const WORKER = path.join(REPO, 'apps', 'worker');
const EXT_DIR = path.join(REPO, 'apps', 'extension', '.output', 'chrome-mv3');
const WIN = process.platform === 'win32';
const PYTHON = path.join(WORKER, '.venv', WIN ? 'Scripts/python.exe' : 'bin/python');
const HOST_NAME = 'com.justcreate.app';
const REG_KEYS = ['Chromium', 'Google\\Chrome for Testing'].map((b) => `HKCU\\Software\\${b}\\NativeMessagingHosts\\${HOST_NAME}`);

for (const [what, p] of [['built extension', EXT_DIR], ['worker venv', PYTHON]]) {
  if (!fs.existsSync(p)) { console.error(`missing ${what}: ${p}`); process.exit(2); }
}

const results = [];
const check = (name, ok, extra = '') => { results.push([name, ok]); console.log(`${ok ? 'PASS' : 'FAIL'} ${name} ${extra}`); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, ms = 15000) { const end = Date.now() + ms; while (Date.now() < end) { if (await fn()) return true; await sleep(300); } return false; }

// Noisy PNGs (stored, not compressed), so the large one really is large.
function png(w, h, seed) {
  const table = Array.from({ length: 256 }, (_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c >>> 0; });
  const crc = (b) => { let c = 0xffffffff; for (const x of b) c = table[(c ^ x) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };
  const chunk = (type, data) => { const len = Buffer.alloc(4); len.writeUInt32BE(data.length); const td = Buffer.concat([Buffer.from(type), data]); const c = Buffer.alloc(4); c.writeUInt32BE(crc(td)); return Buffer.concat([len, td, c]); };
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr[8] = 8; ihdr[9] = 2;
  const raw = Buffer.alloc((w * 3 + 1) * h); crypto.randomFillSync(raw); for (let y = 0; y < h; y++) raw[y * (w * 3 + 1)] = 0;
  raw[1] = seed;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', ihdr), chunk('IDAT', zlib.deflateSync(raw, { level: 0 })), chunk('IEND', Buffer.alloc(0))]);
}
const images = { '/large.png': png(1800, 1800, 1), '/small.png': png(400, 400, 2) }; // ~9.7 MB and ~0.5 MB
const sha = (b) => crypto.createHash('sha256').update(b).digest('hex');
const server = http.createServer((req, res) => {
  if (images[req.url]) { res.writeHead(200, { 'content-type': 'image/png' }); return res.end(images[req.url]); }
  const img = req.url === '/small' ? '/small.png' : '/large.png';
  res.writeHead(200, { 'content-type': 'text/html' });
  res.end(`<!doctype html><title>Test page ${req.url}</title><body style="margin:40px"><img id="i" src="${img}" alt="noise ${img}" width="400" height="400"></body>`);
}).listen(0, '127.0.0.1');
await new Promise((r) => server.once('listening', r));
const base = `http://127.0.0.1:${server.address().port}`;

const work = fs.mkdtempSync(path.join(os.tmpdir(), 'jc-e2e-'));
const home = path.join(work, 'JustCreate');
const userDir = path.join(work, 'profile');
fs.mkdirSync(home, { recursive: true });
const inLibrary = (buf) => fs.existsSync(path.join(home, 'library', `${sha(buf)}.png`));
const libraryCount = () => (fs.existsSync(path.join(home, 'library')) ? fs.readdirSync(path.join(home, 'library')).length : 0);

// ---------- the desktop app ----------
let app = null;
const appToken = () => { try { return JSON.parse(fs.readFileSync(path.join(home, 'app.json'), 'utf8')).token; } catch { return null; } };
async function startApp() {
  const stale = appToken();
  app = spawn(PYTHON, ['-m', 'worker', 'app', '--background'], {
    cwd: WORKER, stdio: 'ignore',
    env: { ...process.env, JUSTCREATE_HOME: home, JOB_DB_PATH: path.join(home, 'jobs.db'), UPDATE_FEED_URL: '' },
  });
  if (!(await waitFor(() => { const t = appToken(); return t && t !== stale; }, 60000))) throw new Error('desktop app did not start');
}
const answers = (port) => new Promise((resolve) => {
  const req = http.get({ host: '127.0.0.1', port, path: '/health', timeout: 1000 }, (res) => { res.resume(); resolve(true); });
  req.on('error', () => resolve(false)).on('timeout', () => { req.destroy(); resolve(false); });
});
// An app the host started (popup "Start the app"): not our child, so stopped by its pid in app.json.
function killStartedApp() {
  let pid = null;
  try { pid = JSON.parse(fs.readFileSync(path.join(home, 'app.json'), 'utf8')).pid; } catch {}
  if (!pid) return;
  try { WIN ? execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore' }) : process.kill(pid, 'SIGTERM'); } catch {}
  fs.rmSync(path.join(home, 'app.json'), { force: true });
}
async function stopApp() {
  if (!app) return;
  let port = null;
  try { port = JSON.parse(fs.readFileSync(path.join(home, 'app.json'), 'utf8')).port; } catch {}
  const pid = app.pid; app = null;
  // /T: the venv's python.exe is a launcher; the app is its child.
  try { WIN ? execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore' }) : process.kill(pid, 'SIGTERM'); } catch {}
  if (port && !(await waitFor(async () => !(await answers(port)), 15000))) throw new Error(`desktop app still answers on ${port}`);
  fs.rmSync(path.join(home, 'app.json'), { force: true });
}

// ---------- the host, registered for the test browser only ----------
function registerHost(extId) {
  const launcher = path.join(work, WIN ? 'host.cmd' : 'host.sh');
  fs.writeFileSync(launcher, WIN
    ? `@echo off\r\nset PYTHONPATH=${WORKER}\r\n"${PYTHON}" -m worker.native_host %*\r\n`
    : `#!/bin/sh\nexport PYTHONPATH="${WORKER}"\nexec "${PYTHON}" -m worker.native_host "$@"\n`);
  if (!WIN) fs.chmodSync(launcher, 0o755);
  const manifest = { name: HOST_NAME, description: 'JustCreate e2e', path: launcher, type: 'stdio', allowed_origins: [`chrome-extension://${extId}/`] };
  if (WIN) {
    const file = path.join(work, `${HOST_NAME}.json`);
    fs.writeFileSync(file, JSON.stringify(manifest));
    for (const key of REG_KEYS) execFileSync('reg', ['add', key, '/ve', '/t', 'REG_SZ', '/d', file, '/f'], { stdio: 'ignore' });
  } else {
    const dir = path.join(userDir, 'NativeMessagingHosts'); // Chromium also reads hosts from the profile folder
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, `${HOST_NAME}.json`), JSON.stringify(manifest));
  }
}
function unregisterHost() {
  if (!WIN) return;
  for (const key of REG_KEYS) {
    try { execFileSync('reg', ['delete', key, '/f'], { stdio: 'ignore' }); } catch {}
    const parent = key.slice(0, key.lastIndexOf('\\'));
    try { // remove NativeMessagingHosts too if this test created it and nothing else lives there
      const left = execFileSync('reg', ['query', parent], { encoding: 'utf8' }).split(/\r?\n/)
        .map((l) => l.trim().replace(/^HKEY_CURRENT_USER\\/, 'HKCU\\')).filter((l) => l && l !== parent);
      if (!left.length) execFileSync('reg', ['delete', parent, '/f'], { stdio: 'ignore' });
    } catch {}
  }
}

// ---------- browser helpers ----------
async function launch(extId, profile = userDir) {
  const env = { ...process.env, JUSTCREATE_HOME: home };
  if (extId) env.JUSTCREATE_EXTENSION_IDS = extId; // the host refuses any other caller
  const ctx = await chromium.launchPersistentContext(profile, {
    headless: false, env, args: [`--disable-extensions-except=${EXT_DIR}`, `--load-extension=${EXT_DIR}`],
  });
  const sw = ctx.serviceWorkers()[0] ?? await ctx.waitForEvent('serviceworker');
  return { ctx, sw };
}
async function hoverSave(ctx, url) {
  const page = await ctx.newPage();
  await page.goto(url);
  await page.locator('#i').evaluate((img) => img.decode());
  const box = await page.locator('#i').boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await sleep(400);
  await page.mouse.move(box.x + box.width - 30, box.y + 20);
  await sleep(200);
  await page.mouse.click(box.x + box.width - 30, box.y + 20); // a real click on the hover Save button
  return page;
}
const badge = (sw) => sw.evaluate(async () => ({ text: await chrome.action.getBadgeText({}), title: await chrome.action.getTitle({}) }));

// ---------- run ----------
try {
  let { ctx, sw } = await launch();
  const extId = new URL(sw.url()).host; // an unpacked extension's id comes from its path
  await ctx.close();
  registerHost(extId);

  await startApp();
  ({ ctx, sw } = await launch(extId));
  await sw.evaluate(() => chrome.storage.local.set({ settings: { target: 'desktop', hoverButton: true } }));
  await sleep(1500);

  await hoverSave(ctx, `${base}/large`);
  check('large image (~9.7 MB, sent in chunks) reaches the library byte for byte',
    await waitFor(() => inLibrary(images['/large.png']), 60000), `${images['/large.png'].length} bytes`);
  const b1 = await badge(sw);
  check('badge shows connected', b1.text === '●', JSON.stringify(b1));

  await stopApp();
  await hoverSave(ctx, `${base}/small`);
  check('app closed: the capture waits in the extension queue', await waitFor(async () => (await badge(sw)).text === '1', 15000),
    JSON.stringify(await badge(sw)));
  check('…and is not in the library yet', !inLibrary(images['/small.png']));

  await startApp();
  check('app reopened: the queued capture is delivered', await waitFor(() => inLibrary(images['/small.png']), 90000));
  check('…and the badge clears', await waitFor(async () => (await badge(sw)).text === '●', 15000), JSON.stringify(await badge(sw)));

  const before = libraryCount();
  await hoverSave(ctx, `${base}/large`);
  await sleep(6000);
  check('the same image again stores nothing new (duplicate)', libraryCount() === before, `${before} → ${libraryCount()}`);
  check('…and nothing is left queued', (await badge(sw)).text === '●', JSON.stringify(await badge(sw)));

  // ---------- Part 4 §23.7 ----------
  await stopApp();
  // popup.html in a tab of its own (Playwright can't reach the toolbar popup).
  const popup = await ctx.newPage();
  popup.on('pageerror', (err) => console.error('popup error:', err.message));
  await popup.goto(`chrome-extension://${extId}/popup.html`);
  const statusText = () => popup.textContent('#desktop-status').then((t) => t ?? '');
  check('popup says the app is closed (not "connected")', await waitFor(async () => /closed/.test(await statusText()), 15000), await statusText());
  check('badge ○ while the app is closed', await waitFor(async () => (await badge(sw)).text === '○', 10000), JSON.stringify(await badge(sw)));
  check('popup offers "Start the app"', await popup.isVisible('#start-app'));
  await popup.click('#start-app');
  check('"Start the app" starts it through the host', await waitFor(() => appToken() !== null, 60000));
  check('…badge back to ●', await waitFor(async () => (await badge(sw)).text === '●', 60000), JSON.stringify(await badge(sw)));
  check('…and the popup says connected', await waitFor(async () => /connected/i.test(await statusText()), 60000), await statusText());
  await popup.close();
  await ctx.close();

  // First run in a fresh profile, host registered: no settings touched by the test.
  const fresh = await launch(extId, path.join(work, 'profile-first-run'));
  const target = () => fresh.sw.evaluate(async () => (await chrome.storage.local.get('settings')).settings?.target);
  check('first run with the app installed: captures go to the desktop app', await waitFor(async () => (await target()) === 'desktop', 30000),
    String(await target()));
  check('…badge ●', await waitFor(async () => (await badge(fresh.sw)).text === '●', 15000), JSON.stringify(await badge(fresh.sw)));
  await fresh.ctx.close();
} catch (err) {
  console.error(err);
  results.push(['script', false]);
} finally {
  unregisterHost();
  await stopApp();
  killStartedApp();
  server.close();
  try { fs.rmSync(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 500 }); } catch {}
  const failed = results.filter(([, ok]) => !ok).length;
  console.log(`${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
}
