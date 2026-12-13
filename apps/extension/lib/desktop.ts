import type { UploadResult } from './api';
import type { DesktopClient, DesktopState } from './native/client';
import type { DesktopCapture } from './native/protocol';
import { dequeue, enqueue, isDesktop, listQueue, type DesktopQueued } from './queue';

const BASE_DELAY_MS = 30_000;
const MAX_DELAY_MS = 30 * 60_000;

/** Exponential backoff with jitter: 30 s, 1 min, 2 min … capped at 30 min, each 50–100% of that. */
export function backoffMs(attempts: number, random = Math.random) {
  const ceiling = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** Math.max(0, attempts));
  return Math.round(ceiling * (0.5 + random() / 2));
}

/** Why the app couldn't take a capture, in words for a toast or the popup. */
export function describeState(state: DesktopState): string {
  switch (state.state) {
    case 'connected':
      if (state.appRunning === false) return 'The desktop app is closed: captures wait until it starts';
      return `Desktop app connected${state.appVersion ? ` (v${state.appVersion})` : ''}`;
    case 'not_installed':
      return 'The JustCreate desktop app is not installed';
    case 'incompatible':
      return state.update === 'extension'
        ? 'Please update the JustCreate extension'
        : 'Please update the JustCreate desktop app';
    case 'unreachable':
      return `The desktop app isn't reachable (${state.reason})`;
    case 'unknown':
      return 'Not checked yet';
  }
}

/** What the popup offers for a state: start the closed app, get the app, or nothing. */
export function desktopFix(state: DesktopState | undefined): 'start' | 'install' | 'update' | null {
  if (!state) return null;
  if (state.state === 'connected') return state.appRunning === false ? 'start' : null;
  if (state.state === 'not_installed') return 'install';
  if (state.state === 'incompatible') return state.update === 'app' ? 'update' : null;
  return null;
}

/**
 * First run after install: if the desktop app's host answers, captures go to the app (the
 * local-first default) and a closed app is started. Without the host nothing changes (web account).
 */
export async function firstRun(
  client: Pick<DesktopClient, 'check' | 'startApp'>,
  setTarget: (target: 'desktop') => Promise<unknown>,
): Promise<DesktopState> {
  const state = await client.check();
  if (state.state !== 'connected') return state;
  await setTarget('desktop');
  if (state.appRunning === false) await client.startApp();
  return client.check();
}

export interface DesktopSync {
  save(capture: DesktopCapture): Promise<UploadResult>;
  /** Resends queued captures that are due (all of them with `force`). Returns how many were stored. */
  flush(options?: { force?: boolean }): Promise<number>;
  pending(): Promise<DesktopQueued[]>;
}

export function createDesktopSync(client: DesktopClient, now = Date.now, random = Math.random): DesktopSync {
  let flushing: Promise<number> | null = null;

  const pending = async () =>
    (await listQueue()).filter(isDesktop).sort((a, b) => a.capture.capturedAt.localeCompare(b.capture.capturedAt));

  async function save(capture: DesktopCapture): Promise<UploadResult> {
    if (!capture.file && !capture.imageUrl) return { status: 'failed', reason: 'Nothing to save on this page' };
    const result = await client.send(capture);
    if (!result.ok) {
      await enqueue(queued(capture, 0));
      return { status: 'queued', reason: describeState(result.state) };
    }
    const { ack } = result;
    switch (ack.status) {
      case 'saved':
      case 'duplicate':
        void flush({ force: true }); // the app is back: anything waiting goes now, backoff or not
        return { status: 'saved' };
      case 'rejected':
        return { status: 'failed', reason: ack.error ?? 'The desktop app refused it' };
      case 'busy':
        await enqueue(queued(capture, 0, ack.retry_after));
        return { status: 'queued', reason: 'The desktop app is busy' };
    }
  }

  function queued(capture: DesktopCapture, attempts: number, retryAfterS?: number): DesktopQueued {
    const delay = retryAfterS !== undefined ? retryAfterS * 1000 : backoffMs(attempts, random);
    return { id: capture.id, target: 'desktop', capture, attempts, createdAt: now(), nextAttemptAt: now() + delay };
  }

  function flush(options: { force?: boolean } = {}): Promise<number> {
    // One pass at a time: an alarm and a fresh save can both ask for one.
    flushing ??= run(options.force ?? false).finally(() => (flushing = null));
    return flushing;
  }

  async function run(force: boolean): Promise<number> {
    const due = (await pending()).filter((item) => force || (item.nextAttemptAt ?? 0) <= now());
    let stored = 0;
    for (let i = 0; i < due.length; i++) {
      const item = due[i];
      const result = await client.send(item.capture);
      if (result.ok && result.ack.status !== 'busy') {
        await dequeue(item.id); // saved, duplicate, or rejected (resending can't change that)
        if (result.ack.status !== 'rejected') stored++;
        continue;
      }
      // Busy or unreachable: the same goes for everything behind it, so they all wait.
      const retryAfter = result.ok && result.ack.status === 'busy' ? result.ack.retry_after : undefined;
      for (const rest of due.slice(i)) {
        const attempts = rest.attempts + 1;
        const delay = retryAfter !== undefined ? retryAfter * 1000 : backoffMs(attempts, random);
        await enqueue({ ...rest, attempts, nextAttemptAt: now() + delay });
      }
      break;
    }
    return stored;
  }

  return { save, flush, pending };
}
