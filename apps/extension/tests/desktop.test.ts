import 'fake-indexeddb/auto';
import { randomBytes } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { backoffMs, createDesktopSync, describeState, desktopFix, firstRun } from '../lib/desktop';
import { DesktopClient } from '../lib/native/client';
import type { DesktopCapture } from '../lib/native/protocol';
import { enqueue, listQueue, queueSize } from '../lib/queue';
import { FakeHost } from './fake-host';

let clock = 1_000_000;
const now = () => clock;
let host: FakeHost;
let client: DesktopClient;

beforeEach(async () => {
  // A fresh database per test.
  indexedDB.deleteDatabase('justcreate');
  host = new FakeHost();
  client = new DesktopClient({
    connect: host.connect,
    lastError: () => host.lastError,
    extensionVersion: '0.1.0',
    helloTimeoutMs: 50,
    ackTimeoutMs: 200,
  });
});
afterEach(() => client.close());

let n = 0;
const capture = (bytes: Uint8Array<ArrayBuffer> = randomBytes(300)): DesktopCapture => ({
  id: `cap-${++n}`,
  file: new Blob([bytes]),
  pageUrl: 'https://example.com',
  capturedAt: new Date(clock + n).toISOString(),
});
const sync = () => createDesktopSync(client, now, () => 1); // jitter off: delays are their ceiling

describe('backoff', () => {
  it('doubles from 30 s, caps at 30 min, with jitter between half and all of it', () => {
    expect(backoffMs(0, () => 1)).toBe(30_000);
    expect(backoffMs(1, () => 1)).toBe(60_000);
    expect(backoffMs(20, () => 1)).toBe(30 * 60_000);
    expect(backoffMs(1, () => 0)).toBe(30_000);
  });
});

describe('desktop sync', () => {
  it('saves straight away when the app is up', async () => {
    expect(await sync().save(capture())).toEqual({ status: 'saved' });
    expect(await queueSize()).toBe(0);
  });

  it('app closed → queued with backoff; not retried early; sent once the app is back', async () => {
    const s = sync();
    host.running = false;
    const result = await s.save(capture());
    expect(result).toMatchObject({ status: 'queued' });
    expect(result.status === 'queued' && result.reason).toMatch(/isn't reachable/);
    const [item] = await listQueue();
    expect(item).toMatchObject({ target: 'desktop', attempts: 0, nextAttemptAt: clock + 30_000 });

    host.running = true;
    const before = host.connections;
    expect(await s.flush()).toBe(0); // not due yet: no connection at all
    expect(host.connections).toBe(before);

    clock += 30_000;
    expect(await s.flush()).toBe(1);
    expect(await queueSize()).toBe(0);
    expect(host.stored.size).toBe(1);
  });

  it('backs off further after each failed pass, for every item behind the first', async () => {
    const s = sync();
    host.running = false;
    await s.save(capture());
    await s.save(capture());
    clock += 30_000;
    expect(await s.flush()).toBe(0);
    const items = await listQueue();
    expect(items.map((i) => i.attempts)).toEqual([1, 1]);
    expect(items.every((i) => i.nextAttemptAt === clock + 60_000)).toBe(true);
  });

  it('a successful save sends what was waiting', async () => {
    const s = sync();
    host.running = false;
    await s.save(capture());
    host.running = true;
    expect(await s.save(capture())).toEqual({ status: 'saved' });
    await s.flush(); // joins the pass the save started (it ignores backoff)
    expect(await queueSize()).toBe(0);
    expect(host.stored.size).toBe(2);
  });

  it('a resent capture the app already has is a duplicate and leaves the queue', async () => {
    const s = sync();
    const bytes = randomBytes(400);
    await s.save(capture(bytes));
    host.quit();
    await s.save(capture(bytes)); // e.g. saved again while the app was closed
    host.running = true;
    expect(await s.flush({ force: true })).toBe(1);
    expect(await queueSize()).toBe(0);
    expect(host.stored.size).toBe(1);
  });

  it('drops rejected captures instead of retrying them', async () => {
    const s = sync();
    const result = await s.save(capture(new TextEncoder().encode('<svg/>')));
    expect(result).toMatchObject({ status: 'failed' });
    expect(await queueSize()).toBe(0);
  });

  it('honours retry_after from a busy app', async () => {
    const s = sync();
    host.busyFor = 90;
    expect(await s.save(capture())).toMatchObject({ status: 'queued', reason: 'The desktop app is busy' });
    expect((await listQueue())[0].nextAttemptAt).toBe(clock + 90_000);
    host.busyFor = null;
    clock += 90_000;
    expect(await s.flush()).toBe(1);
  });

  it('keeps captures while the extension is too old, and says so', async () => {
    const s = sync();
    host.protocol = { min: 2, max: 2 };
    expect(await s.save(capture())).toMatchObject({ status: 'queued', reason: 'Please update the JustCreate extension' });
    expect(await queueSize()).toBe(1);
  });

  it('leaves web captures alone', async () => {
    await enqueue({ id: 'web-1', payload: { type: 'image' }, attempts: 0, createdAt: clock });
    await sync().flush({ force: true });
    expect(await queueSize()).toBe(1);
  });

  it('refuses a capture with nothing to send without queueing it', async () => {
    expect(await sync().save({ id: 'x', capturedAt: new Date().toISOString() })).toMatchObject({ status: 'failed' });
    expect(await queueSize()).toBe(0);
  });
});

describe('describeState', () => {
  it('words each state', () => {
    expect(describeState({ state: 'not_installed' })).toMatch(/not installed/);
    expect(describeState({ state: 'incompatible', update: 'app' })).toBe('Please update the JustCreate desktop app');
    expect(describeState({ state: 'connected', appVersion: '1.0.0' })).toBe('Desktop app connected (v1.0.0)');
  });
});

describe('app closed behind a working host (Part 4 §23.7)', () => {
  it('reports the app closed, offers to start it, and starts it', async () => {
    host.appClosed = true;
    const state = await client.check();
    expect(state).toMatchObject({ state: 'connected', appRunning: false });
    expect(describeState(state)).toMatch(/closed/);
    expect(desktopFix(state)).toBe('start');
    expect(await client.startApp()).toEqual({ ok: true });
    expect(client.state).toMatchObject({ state: 'connected', appRunning: true });
    expect(desktopFix(client.state)).toBeNull();
  });

  it('a busy app_not_running ack flips the state to closed, a save flips it back', async () => {
    const s = sync();
    await client.check();
    host.appClosed = true;
    expect((await s.save(capture())).status).toBe('queued');
    expect(client.state).toMatchObject({ appRunning: false });
    host.appClosed = false;
    expect((await s.save(capture())).status).toBe('saved');
    expect(client.state).toMatchObject({ appRunning: true });
  });

  it('passes on a start failure and an old host', async () => {
    host.appClosed = true;
    host.startError = 'not installed here';
    expect(await client.startApp()).toEqual({ ok: false, error: 'not installed here' });
    host.startError = undefined;
    host.oldHost = true;
    client.close();
    expect((await client.startApp()).ok).toBe(false);
  });

  it('install / update fixes', () => {
    expect(desktopFix({ state: 'not_installed' })).toBe('install');
    expect(desktopFix({ state: 'incompatible', update: 'app' })).toBe('update');
    expect(desktopFix({ state: 'incompatible', update: 'extension' })).toBeNull();
    expect(desktopFix({ state: 'connected' })).toBeNull(); // older host: no app_running, assume up
  });
});

describe('first run', () => {
  it('switches to the desktop app and starts it when the host answers', async () => {
    host.appClosed = true;
    const targets: string[] = [];
    const state = await firstRun(client, async (t) => targets.push(t));
    expect(targets).toEqual(['desktop']);
    expect(host.starts).toBe(1);
    expect(state).toMatchObject({ state: 'connected', appRunning: true });
  });

  it('changes nothing without the host', async () => {
    host.installed = false;
    const targets: string[] = [];
    expect((await firstRun(client, async (t) => targets.push(t))).state).toBe('not_installed');
    expect(targets).toEqual([]);
  });
});

describe('status on an open connection', () => {
  it('asks the host again whether the app is up', async () => {
    expect(await client.check()).toMatchObject({ appRunning: true });
    host.appClosed = true;
    expect(await client.check()).toMatchObject({ state: 'connected', appRunning: false });
    host.appClosed = false;
    expect(await client.check()).toMatchObject({ appRunning: true });
  });
});
