import { APP_URL, DOWNLOAD_URL } from '../../lib/config';
import type { BackgroundRequest, ScreenshotMode, StatusResponse } from '../../lib/messages';
import type { Settings, Target } from '../../lib/settings';
import { isX } from '../../lib/adapters/x';
import { isYouTube } from '../../lib/adapters/youtube';

const $ = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const ask = <T>(message: BackgroundRequest) => browser.runtime.sendMessage(message) as Promise<T>;

async function render() {
  const status = await ask<StatusResponse>({ kind: 'status' });
  const desktop = status.settings.target === 'desktop';
  // The desktop app needs no account: captures go to this computer.
  const ready = desktop || status.connected;
  $('disconnected').hidden = ready;
  $('connected').hidden = !ready;
  $('account').hidden = desktop;
  $('email').textContent = status.email ?? '';
  $<HTMLSelectElement>('target').value = status.settings.target;
  $<HTMLInputElement>('hover').checked = status.settings.hoverButton;

  const line = $('desktop-status');
  line.hidden = !desktop;
  line.textContent = status.desktopText ?? '';
  const closed = status.desktop?.state === 'connected' && status.desktop.appRunning === false;
  line.dataset.tone = closed ? 'warn' : status.desktop?.state === 'connected' ? 'ok' : status.desktop?.state === 'unknown' ? '' : 'error';
  const fix = desktop ? status.desktopFix : null;
  $('desktop-fix').hidden = !fix;
  $('start-app').hidden = fix !== 'start';
  $('get-app').hidden = fix !== 'install' && fix !== 'update';
  $('get-app').textContent = fix === 'update' ? 'Update the desktop app' : 'Get the desktop app';
  $('check-again').hidden = fix !== 'install' && fix !== 'update';
  renderQueue(status.queued, desktop);
}

/** Runs once per popup: buttons get one listener each (re-adding them would save twice per click). */
async function init() {
  $<HTMLAnchorElement>('board').href = `${APP_URL}/board`;
  $<HTMLAnchorElement>('get-app').href = DOWNLOAD_URL;
  const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
  await render();


  const url = tab?.url ?? '';
  $('page-kind').textContent = isYouTube(url)
    ? 'YouTube video detected: saves title, channel, thumbnail and current timestamp.'
    : isX(url)
      ? 'X post detected: saves the post text, author, media and a screenshot.'
      : 'Saves the URL, title, preview image and a full-page screenshot.';

  const change = (c: Partial<Settings>) => ask<Settings>({ kind: 'settings', change: c });
  $<HTMLSelectElement>('target').addEventListener('change', async (e) => {
    await change({ target: (e.target as HTMLSelectElement).value as Target });
    await render();
  });
  $<HTMLInputElement>('hover').addEventListener('change', (e) => void change({ hoverButton: (e.target as HTMLInputElement).checked }));

  $('connect').addEventListener('click', () => {
    void browser.tabs.create({ url: `${APP_URL}/connect` });
    window.close();
  });

  $('disconnect').addEventListener('click', async () => {
    await ask({ kind: 'disconnect' });
    await render();
  });

  $('start-app').addEventListener('click', async (e) => {
    const button = e.currentTarget as HTMLButtonElement;
    button.disabled = true;
    button.textContent = 'Starting…';
    const outcome = await ask<{ ok: boolean; error?: string }>({ kind: 'startApp' });
    button.disabled = false;
    button.textContent = 'Start the app';
    await render();
    if (!outcome.ok) $('desktop-status').textContent = outcome.error ?? "The desktop app couldn't be started";
  });

  $('check-again').addEventListener('click', () => void render());

  $('retry').addEventListener('click', async () => {
    await ask({ kind: 'retryQueue' });
    await render();
  });

  const note = () => $<HTMLTextAreaElement>('note').value.trim();

  $('save-page').addEventListener('click', async () => {
    if (!tab?.id) return;
    await ask({ kind: 'savePage', tabId: tab.id, note: note() });
    window.close(); // the page shows a toast when it's saved
  });

  for (const button of document.querySelectorAll<HTMLButtonElement>('[data-shot]')) {
    button.addEventListener('click', async () => {
      if (!tab?.id) return;
      await ask({ kind: 'screenshot', mode: button.dataset.shot as ScreenshotMode, tabId: tab.id, note: note() });
      window.close();
    });
  }
}


function renderQueue(count: number, desktop: boolean) {
  $('queue').hidden = count === 0;
  const where = desktop ? 'for the desktop app' : 'to upload';
  $('queue-count').textContent = `${count} capture${count === 1 ? '' : 's'} waiting ${where}.`;
}

void init();
