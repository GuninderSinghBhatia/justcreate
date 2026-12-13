import { imageUrlCandidates, type CapturePayload } from '@justcreate/shared';
import { flushQueue, upload, type UploadResult } from '../lib/api';
import { createDesktopSync, describeState, desktopFix, firstRun } from '../lib/desktop';
import { DesktopClient, type DesktopState } from '../lib/native/client';
import { HOST_NAME, type DesktopCapture } from '../lib/native/protocol';
import type { DomMeasured } from '../lib/measure/types';
import { getSettings, setSettings } from '../lib/settings';
import { getSession, setSession } from '../lib/auth';
import { APP_URL } from '../lib/config';
import type {
  BackgroundRequest,
  ContentRequest,
  Detection,
  FullPageInfo,
  PageInfo,
  Rect,
  SaveImageRequest,
  ScreenshotMode,
  StatusResponse,
} from '../lib/messages';
import { queueSize } from '../lib/queue';
import { captureFullPage, captureVisible, crop, imageSize } from '../lib/screenshot';

type Tab = Browser.tabs.Tab;

const MENU = {
  image: 'save-image',
  post: 'save-post',
  video: 'save-video',
  page: 'save-page',
  visible: 'shot-visible',
  region: 'shot-region',
  fullpage: 'shot-fullpage',
  colors: 'tool-colors',
  font: 'tool-font',
} as const;

const X_PATTERNS = ['https://x.com/*', 'https://twitter.com/*', 'https://mobile.x.com/*'];
const YOUTUBE_PATTERNS = ['https://www.youtube.com/*', 'https://m.youtube.com/*', 'https://youtu.be/*'];

// Made in main(): WXT imports this module at build time, where there is no browser.
let desktopClient: DesktopClient;
let desktop: ReturnType<typeof createDesktopSync>;

export default defineBackground(() => {
  desktopClient = new DesktopClient({
    connect: () => browser.runtime.connectNative(HOST_NAME),
    lastError: () => browser.runtime.lastError?.message,
    extensionVersion: browser.runtime.getManifest().version,
    onState: () => void updateBadge(),
  });
  desktop = createDesktopSync(desktopClient);

  browser.runtime.onInstalled.addListener((details) => {
    // Fresh install: find the desktop app and send captures there (no ids or tokens to paste).
    if (details.reason === 'install') {
      void firstRun(desktopClient, (target) => setSettings({ target })).then(() => updateBadge());
    }
    browser.contextMenus.removeAll(() => {
      const add = (props: Browser.contextMenus.CreateProperties) => browser.contextMenus.create(props);
      add({ id: MENU.image, title: 'Save image to JustCreate', contexts: ['image'] });
      add({ id: MENU.post, title: 'Save post to JustCreate', contexts: ['page', 'link', 'image', 'video', 'selection'], documentUrlPatterns: X_PATTERNS });
      add({ id: MENU.video, title: 'Save video to JustCreate', contexts: ['page', 'video', 'link'], documentUrlPatterns: YOUTUBE_PATTERNS });
      add({ id: MENU.page, title: 'Save page to JustCreate', contexts: ['page'] });
      add({ id: MENU.visible, title: 'Screenshot visible area', contexts: ['page'] });
      add({ id: MENU.region, title: 'Screenshot a region…', contexts: ['page', 'image'] });
      add({ id: MENU.fullpage, title: 'Screenshot full page', contexts: ['page'] });
      add({ id: MENU.colors, title: 'Colors in this image', contexts: ['image'] });
      add({ id: MENU.font, title: 'Find the font in this image', contexts: ['image'] });
    });
    browser.alarms.create('retry-queue', { periodInMinutes: 1 });
  });

  browser.runtime.onStartup.addListener(() => void retryQueue());
  // A fresh service worker knows nothing about the app: ask, so the badge tells the truth.
  void getSettings().then((settings) => {
    if (settings.target === 'desktop') void desktopClient.check();
  });
  browser.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === 'retry-queue') void retryQueue();
  });

  browser.contextMenus.onClicked.addListener((info, tab) => {
    if (!tab?.id) return;
    const run = (): Promise<unknown> => {
      switch (info.menuItemId) {
        case MENU.image:
          return saveImage(tab, info.srcUrl!);
        case MENU.post:
          return saveDetected(tab, 'tweet');
        case MENU.video:
          return saveDetected(tab, 'video');
        case MENU.page:
          return saveDetected(tab, 'auto');
        case MENU.visible:
          return saveScreenshot(tab, 'visible');
        case MENU.region:
          return saveScreenshot(tab, 'region');
        case MENU.fullpage:
          return saveScreenshot(tab, 'fullpage');
        case MENU.colors:
          return runTool(tab, 'color', info.srcUrl!);
        case MENU.font:
          return runTool(tab, 'font', info.srcUrl!);
      }
      return Promise.resolve();
    };
    void guarded(tab, run);
  });

  browser.commands.onCommand.addListener(async (command, tab) => {
    tab ??= (await browser.tabs.query({ active: true, currentWindow: true }))[0];
    if (!tab?.id) return;
    if (command === 'save-page') void guarded(tab, () => saveDetected(tab, 'auto'));
    if (command === 'screenshot-region') void guarded(tab, () => saveScreenshot(tab, 'region'));
  });

  browser.runtime.onMessage.addListener((message: BackgroundRequest | SaveImageRequest, sender, sendResponse) => {
    // The hover button: from our own content script in a tab (it only fires on real clicks).
    if (message.kind === 'saveImage') {
      const tab = sender.tab;
      if (sender.id !== browser.runtime.id || !tab?.id || typeof message.srcUrl !== 'string') {
        sendResponse({ error: 'Not allowed' });
        return false;
      }
      void guarded(tab, () => saveImage(tab, message.srcUrl, message.altText ?? null));
      sendResponse({ ok: true });
      return false;
    }
    // A session is only taken from our own content script on the app's /connect page: content
    // scripts run inside web pages, so any other sender could plant a session of its choosing.
    if (message.kind === 'connected' ? !fromConnectPage(sender) : !fromExtensionPage(sender)) {
      sendResponse({ error: 'Not allowed' });
      return false;
    }
    handlePopup(message).then(sendResponse, (err) => sendResponse({ error: String(err) }));
    return true;
  });

  // Test hook for automated browser tests (context menus can't be clicked by automation).
  if (import.meta.env.MODE === 'development') {
    Object.assign(globalThis, { __justcreate: { saveImage, saveDetected, saveScreenshot, retryQueue, handlePopup } });
  }
});

/**
 * The popup and other pages of this extension (not content scripts, which run inside web pages: their
 * sender.url is the page's). The popup may also be open in a tab of its own (popup.html), top frame
 * only; the extension lists no web-accessible resources, so no website can load or frame its pages.
 */
function fromExtensionPage(sender: { id?: string; tab?: { url?: string }; url?: string; frameId?: number }) {
  const own = browser.runtime.getURL('/');
  if (sender.id !== browser.runtime.id || !sender.url?.startsWith(own)) return false;
  return !sender.tab || (sender.frameId === 0 && Boolean(sender.tab.url?.startsWith(own)));
}

function fromConnectPage(sender: { id?: string; url?: string }) {
  if (sender.id !== browser.runtime.id || !sender.url) return false;
  const url = new URL(sender.url);
  return url.origin === new URL(APP_URL).origin && url.pathname === '/connect';
}

async function handlePopup(message: BackgroundRequest): Promise<unknown> {
  switch (message.kind) {
    case 'status': {
      const session = await getSession();
      const settings = await getSettings();
      const state = settings.target === 'desktop' ? await desktopClient.check() : undefined;
      return {
        connected: Boolean(session),
        email: session?.email,
        queued: await queueSize(),
        settings,
        desktop: state,
        desktopText: state && describeState(state),
        desktopFix: desktopFix(state),
      } satisfies StatusResponse;
    }
    case 'connected':
      await setSession(message.session);
      void retryQueue();
      return { ok: true };
    case 'disconnect':
      await setSession(null);
      return { ok: true };
    case 'retryQueue':
      return { saved: await retryQueue(true) };
    case 'startApp': {
      const outcome = await desktopClient.startApp();
      if (outcome.ok) void retryQueue(true); // the app is up: everything waiting goes now
      await updateBadge();
      return outcome;
    }
    case 'settings': {
      const settings = await setSettings(message.change);
      if (settings.target !== 'desktop') desktopClient.close();
      await updateBadge();
      return settings;
    }
    case 'savePage': {
      const tab = await browser.tabs.get(message.tabId);
      void guarded(tab, () => saveDetected(tab, 'auto', message.note));
      return { ok: true };
    }
    case 'screenshot': {
      const tab = await browser.tabs.get(message.tabId);
      void guarded(tab, () => saveScreenshot(tab, message.mode, message.note));
      return { ok: true };
    }
  }
}

// ---------- capture flows ----------

async function saveImage(tab: Tab, srcUrl: string, altText?: string | null) {
  // From the context menu: the content script knows which image was right-clicked.
  if (altText === undefined) altText = await send<string | null>(tab, { kind: 'imageAlt', srcUrl }).catch(() => null);
  const file = await fetchImage(srcUrl, tab.url);
  const size = file ? await imageSize(file) : undefined;
  const payload: CapturePayload = {
    type: 'image',
    sourceUrl: srcUrl.startsWith('data:') ? undefined : srcUrl,
    pageUrl: tab.url,
    title: tab.title,
    // The server retries the download if the extension couldn't read the image.
    remoteFileUrl: file || srcUrl.startsWith('data:') ? undefined : srcUrl,
    metadata: { pageTitle: tab.title, altText: altText || undefined, ...size },
  };
  await finish(tab, await deliver(payload, file ?? undefined, undefined, altText ?? undefined), 'Image saved');
}

async function saveDetected(tab: Tab, mode: 'auto' | 'tweet' | 'video', note?: string) {
  const detection = await send<Detection>(tab, { kind: 'detect', mode });
  const payload: CapturePayload = { ...detection.payload, note: note || undefined };
  // Whole pages: measured before the full-page shot scrolls and hides headers.
  const measured = payload.type === 'webpage' ? await measure(tab, 'page') : undefined;

  let file: Blob | null = null;
  for (const url of detection.fileCandidates ?? []) {
    file = await fetchImage(url, tab.url);
    if (file) break;
  }
  if (!file && detection.elementRect) {
    file = await crop(await captureVisible(tab.windowId), detection.elementRect, await viewportWidth(tab));
  }
  let thumbnail: Blob | undefined;
  if (!file && detection.fullPageScreenshot) {
    // Card image = what the user sees; the full-page shot is kept as the file.
    thumbnail = await captureVisible(tab.windowId);
    file = await fullPage(tab);
  }
  if (file) {
    const full = await imageSize(file);
    const card = thumbnail ? await imageSize(thumbnail) : full;
    payload.metadata = { ...payload.metadata, ...card, fullHeight: full?.height };
  }
  if (measured) payload.metadata = { ...payload.metadata, measured };

  const label = payload.type === 'video' ? 'Video saved' : payload.type === 'tweet' ? 'Post saved' : 'Page saved';
  await finish(tab, await deliver(payload, file ?? undefined, thumbnail), label);
}

async function saveScreenshot(tab: Tab, mode: ScreenshotMode, note?: string) {
  let file: Blob;
  let measured: DomMeasured | undefined;
  if (mode === 'region') {
    const { rect, innerWidth } = await send<{ rect: Rect | null; innerWidth: number }>(tab, { kind: 'selectRegion' });
    if (!rect) return; // cancelled
    file = await crop(await captureVisible(tab.windowId), rect, innerWidth);
    measured = await measure(tab, 'region', rect);
  } else if (mode === 'fullpage') {
    measured = await measure(tab, 'page');
    file = await fullPage(tab);
  } else {
    file = await captureVisible(tab.windowId);
    measured = await measure(tab, 'viewport');
  }

  const info = await send<PageInfo>(tab, { kind: 'pageInfo' }).catch(() => null);
  const payload: CapturePayload = {
    type: 'screenshot',
    sourceUrl: tab.url,
    pageUrl: tab.url,
    title: tab.title,
    note: note || undefined,
    metadata: {
      screenshotMode: mode,
      pageTitle: tab.title,
      favicon: info?.favicon,
      ...(await imageSize(file)),
      measured,
    },
  };
  await finish(tab, await deliver(payload, file), 'Screenshot saved');
}

/**
 * Colors / Find font: the desktop app's Color or Font tool on the right-clicked image, shown in a
 * panel on the page. Needs the desktop app (the tools run there), whatever the capture target is.
 */
async function runTool(tab: Tab, tool: 'color' | 'font', srcUrl: string) {
  const panel = (state: Extract<ContentRequest, { kind: 'toolPanel' }>['state']) =>
    send(tab, { kind: 'toolPanel', tool, state, srcUrl });
  await panel({ loading: true });
  const file = await fetchImage(srcUrl, tab.url);
  if (!file) return panel({ error: "Couldn't read this image (it may be protected by the site)." });
  const outcome = await desktopClient.tool({ id: crypto.randomUUID(), tool, file });
  void updateBadge();
  if (outcome.ok) return panel({ result: outcome.result });
  const why = outcome.state ? describeState(outcome.state) : outcome.error;
  return panel({ error: `The Colors and Find font tools run in the JustCreate desktop app. ${why}` });
}

function fullPage(tab: Tab) {
  return captureFullPage(tab.windowId, {
    start: () => send<FullPageInfo>(tab, { kind: 'fullpage:start' }),
    scrollTo: (y) => send<number>(tab, { kind: 'fullpage:scrollTo', y }),
    hideFixed: () => send<void>(tab, { kind: 'fullpage:hideFixed' }),
    end: () => send<void>(tab, { kind: 'fullpage:end' }),
  });
}

// ---------- delivery ----------

/** Sends a capture where the settings say: the web account, or the desktop app. */
async function deliver(payload: CapturePayload, file?: Blob, thumbnail?: Blob, altText?: string): Promise<UploadResult> {
  const { target } = await getSettings();
  const result = target === 'desktop' ? await desktop.save(toDesktopCapture(payload, file, altText)) : await upload(payload, file, thumbnail);
  await updateBadge();
  return result;
}

/** The app stores one image per capture: the file if there is one (for pages, the full-page shot), else its URL. */
function toDesktopCapture(payload: CapturePayload, file?: Blob, altText?: string): DesktopCapture {
  const imageUrl = file ? undefined : (payload.remoteFileUrl ?? (payload.type === 'image' ? payload.sourceUrl : undefined));
  return {
    id: crypto.randomUUID(),
    file,
    imageUrl,
    pageUrl: payload.pageUrl,
    pageTitle: payload.title,
    altText,
    capturedAt: new Date().toISOString(),
    note: payload.note,
    captureType: payload.type,
    measured: payload.metadata?.measured as DomMeasured | undefined,
  };
}

const MEASURE_TIMEOUT_MS = 3000;

/**
 * The page's exact colours, fonts and shape (lib/measure). Best effort: a page that can't be
 * measured (no content script, too slow) is still saved, just without them.
 */
async function measure(tab: Tab, scope: 'viewport' | 'region' | 'page', rect?: Rect): Promise<DomMeasured | undefined> {
  const timeout = new Promise<undefined>((resolve) => setTimeout(() => resolve(undefined), MEASURE_TIMEOUT_MS));
  const measured = send<DomMeasured>(tab, { kind: 'measure', scope, rect }).catch(() => undefined);
  return Promise.race([measured, timeout]);
}

// ---------- helpers ----------

/** The best copy of an image the worker can read: the original behind a CDN resize when there is one. */
/**
 * The extension can read any address, past CORS: a public page must not use it to pull files off
 * the user's own machine or network (an image src pointing at localhost or a router). Pages that
 * are themselves on such an address (an intranet) can still save their own images.
 */
function reachableFrom(candidate: string, pageUrl?: string) {
  const host = (u: string) => {
    try {
      return new URL(u).hostname.replace(/^\[|\]$/g, '');
    } catch {
      return '';
    }
  };
  const target = host(candidate);
  if (!target || !isLocalHost(target)) return true; // data:, blob: and public hosts
  return Boolean(pageUrl && isLocalHost(host(pageUrl)));
}

function isLocalHost(h: string) {
  return (
    h === 'localhost' ||
    h.endsWith('.localhost') ||
    h.endsWith('.local') ||
    h.endsWith('.internal') ||
    /^(127|10|0)\./.test(h) ||
    /^169\.254\./.test(h) ||
    /^192\.168\./.test(h) ||
    /^172\.(1[6-9]|2\d|3[01])\./.test(h) ||
    /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(h) ||
    h === '::1' ||
    h === '::' ||
    /^::ffff:/i.test(h) ||
    /^f[cd][0-9a-f]{2}:/i.test(h) ||
    /^fe80:/i.test(h)
  );
}

async function fetchImage(url: string, pageUrl?: string): Promise<Blob | null> {
  for (const candidate of imageUrlCandidates(url)) {
    if (!reachableFrom(candidate, pageUrl)) continue;
    try {
      const res = await fetch(candidate);
      if (!res.ok) continue;
      const blob = await res.blob();
      if (blob.type.startsWith('image/') && blob.size > 0) return blob;
    } catch {
      // blob: URLs and some CDNs can't be read from the worker
    }
  }
  return null;
}

async function viewportWidth(tab: Tab) {
  const [result] = await browser.scripting.executeScript({ target: { tabId: tab.id! }, func: () => innerWidth });
  return result.result as number;
}

/** Sends to the tab's content script, injecting it first in tabs opened before install. */
async function send<T>(tab: Tab, message: ContentRequest): Promise<T> {
  const tabId = tab.id!;
  try {
    await browser.tabs.sendMessage(tabId, { kind: 'ping' } satisfies ContentRequest);
  } catch {
    await browser.scripting.executeScript({ target: { tabId }, files: ['/content-scripts/content.js'] });
  }
  const response = (await browser.tabs.sendMessage(tabId, message)) as T | { error: string };
  if (response && typeof response === 'object' && 'error' in response) throw new Error(response.error);
  return response as T;
}

async function finish(tab: Tab, result: UploadResult, label: string) {
  if (result.status === 'saved') return notify(tab, `${label} to JustCreate`, 'ok');
  if (result.status === 'queued') return notify(tab, `Not saved yet: ${result.reason}. Will retry automatically.`, 'warn');
  return notify(tab, `Couldn't save: ${result.reason}`, 'error');
}

async function guarded(tab: Tab, run: () => Promise<unknown>) {
  try {
    await run();
  } catch (err) {
    await notify(tab, `Couldn't capture this page: ${err instanceof Error ? err.message : String(err)}`, 'error');
  }
}

/** Toast in the page; on pages where scripts can't run (chrome://, the Web Store), a badge instead. */
async function notify(tab: Tab, text: string, tone: 'ok' | 'warn' | 'error') {
  try {
    await send(tab, { kind: 'toast', text, tone });
  } catch {
    await browser.action.setBadgeBackgroundColor({ color: tone === 'ok' ? '#111' : '#b91c1c' });
    await browser.action.setBadgeText({ text: tone === 'ok' ? '✓' : '!', tabId: tab.id });
    setTimeout(() => browser.action.setBadgeText({ text: '', tabId: tab.id }), 4000);
  }
}

/** Resends what's waiting: web captures when signed in, desktop captures that are due (all with `force`). */
async function retryQueue(force = false) {
  let saved = (await getSession()) ? await flushQueue() : 0;
  saved += await desktop.flush({ force });
  await updateBadge();
  return saved;
}

const BADGE = { connected: '#15803d', queued: '#b45309', error: '#b91c1c' };

/** Toolbar badge: desktop app connected (●) / app closed (○) / captures waiting (n) / desktop app problem (!). */
async function updateBadge() {
  const [{ target }, queued] = await Promise.all([getSettings(), queueSize()]);
  const set = async (text: string, color: string, title: string) => {
    await browser.action.setBadgeBackgroundColor({ color });
    await browser.action.setBadgeText({ text });
    await browser.action.setTitle({ title });
  };
  const waiting = `${queued} capture${queued === 1 ? '' : 's'} waiting`;
  if (target === 'web') return set(queued ? String(queued) : '', BADGE.queued, queued ? `JustCreate: ${waiting}` : 'JustCreate');

  const state: DesktopState = desktopClient.state;
  const broken = state.state === 'not_installed' || state.state === 'incompatible';
  if (broken || (state.state === 'unreachable' && !queued)) return set('!', BADGE.error, `JustCreate: ${describeState(state)}`);
  if (queued) return set(String(queued), BADGE.queued, `JustCreate: ${waiting}. ${describeState(state)}`);
  if (state.state === 'connected' && state.appRunning === false) return set('○', BADGE.queued, `JustCreate: ${describeState(state)}`);
  if (state.state === 'connected') return set('●', BADGE.connected, `JustCreate: ${describeState(state)}`);
  return set('', BADGE.connected, 'JustCreate');
}

