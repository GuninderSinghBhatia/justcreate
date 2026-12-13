import { randomBytes } from 'node:crypto';
import { afterEach, describe, expect, it } from 'vitest';
import { DesktopClient, stateFromError, type DesktopState } from '../lib/native/client';
import { CHUNK_BYTES, type DesktopCapture } from '../lib/native/protocol';
import { FakeHost } from './fake-host';

let clients: DesktopClient[] = [];
afterEach(() => {
  clients.forEach((c) => c.close());
  clients = [];
});

function setup(options: { ackTimeoutMs?: number; idleMs?: number; version?: string } = {}) {
  const host = new FakeHost();
  const states: DesktopState[] = [];
  const client = new DesktopClient({
    connect: host.connect,
    lastError: () => host.lastError,
    extensionVersion: options.version ?? '0.1.0',
    helloTimeoutMs: 50,
    ackTimeoutMs: options.ackTimeoutMs ?? 200,
    idleMs: options.idleMs ?? 10_000,
    onState: (s) => states.push(s),
  });
  clients.push(client);
  return { host, client, states };
}

let n = 0;
const capture = (bytes: Uint8Array<ArrayBuffer> = randomBytes(500)): DesktopCapture => ({
  id: `cap-${++n}`,
  file: new Blob([bytes]),
  pageUrl: 'https://example.com',
  capturedAt: new Date().toISOString(),
});

describe('handshake', () => {
  it('connects and reports the app version', async () => {
    const { host, client } = setup();
    host.appVersion = '2.3.4';
    expect(await client.check()).toEqual({ state: 'connected', appVersion: '2.3.4', appRunning: true });
    expect(host.sent[0]).toEqual({ type: 'hello', protocol: 1, extension_version: '0.1.0' });
  });

  it('reports a missing host as not installed', async () => {
    const { host, client } = setup();
    host.installed = false;
    expect(await client.check()).toEqual({ state: 'not_installed' });
  });

  it('reports an app that is not running as unreachable', async () => {
    const { host, client } = setup();
    host.running = false;
    expect(await client.check()).toMatchObject({ state: 'unreachable' });
  });

  it('times out on a host that never says hello', async () => {
    const { host, client } = setup();
    host.silent = true;
    expect(await client.check()).toEqual({ state: 'unreachable', reason: 'The desktop app did not answer' });
    expect(host.openPorts()).toBe(0);
  });

  it('says which side to update and sends no capture', async () => {
    const { host, client } = setup();
    host.protocol = { min: 2, max: 2 };
    expect(await client.check()).toMatchObject({ state: 'incompatible', update: 'extension' });
    host.protocol = { min: 1, max: 1 };
    host.minExtensionVersion = '0.5.0';
    const result = await client.send(capture());
    expect(result).toMatchObject({ ok: false, state: { state: 'incompatible', update: 'extension' } });
    expect(host.sent.filter((m) => m.type === 'capture')).toHaveLength(0);
  });

  it('reuses one connection for several captures', async () => {
    const { host, client } = setup();
    await client.send(capture());
    await client.send(capture());
    expect(host.connections).toBe(1);
  });

  it('closes after being idle and reconnects on the next send', async () => {
    const { host, client } = setup({ idleMs: 20 });
    await client.send(capture());
    await new Promise((r) => setTimeout(r, 60));
    expect(host.openPorts()).toBe(0);
    expect(client.state.state).toBe('connected'); // idle is not an error
    await client.send(capture());
    expect(host.connections).toBe(2);
  });
});

describe('captures', () => {
  it('saves, then acks a resend as duplicate', async () => {
    const { host, client } = setup();
    const bytes = randomBytes(800);
    expect(await client.send(capture(bytes))).toMatchObject({ ok: true, ack: { status: 'saved', image_id: 'img_1' } });
    expect(await client.send(capture(bytes))).toMatchObject({ ok: true, ack: { status: 'duplicate', image_id: 'img_1' } });
    expect(host.stored.size).toBe(1);
  });

  it('sends a large image in chunks that the host puts back together', async () => {
    const { host, client } = setup();
    const bytes = randomBytes(CHUNK_BYTES * 3 + 7);
    expect(await client.send(capture(bytes))).toMatchObject({ ok: true, ack: { status: 'saved' } });
    expect(host.sent.filter((m) => m.type === 'chunk')).toHaveLength(4);
    expect(Buffer.compare(host.savedBytes[0], bytes)).toBe(0);
  });

  it('keeps chunks of concurrent sends from interleaving', async () => {
    const { host, client } = setup();
    const a = capture(randomBytes(CHUNK_BYTES * 2 + 1));
    const b = capture(randomBytes(CHUNK_BYTES * 2 + 1));
    const results = await Promise.all([client.send(a), client.send(b)]);
    expect(results.map((r) => r.ok && r.ack.status)).toEqual(['saved', 'saved']);
    const order = host.sent.filter((m) => m.type !== 'hello').map((m) => m.id);
    // 3 chunks + the capture message each, one capture after the other.
    expect(order).toEqual([...Array(4).fill(a.id), ...Array(4).fill(b.id)]);
  });

  it('passes through rejected and busy acks', async () => {
    const { host, client } = setup();
    expect(await client.send(capture(new TextEncoder().encode('<svg></svg>')))).toMatchObject({ ok: true, ack: { status: 'rejected' } });
    host.busyFor = 12;
    expect(await client.send(capture())).toMatchObject({ ok: true, ack: { status: 'busy', retry_after: 12 } });
  });

  it('treats a missing ack as a lost connection and starts fresh next time', async () => {
    const { host, client } = setup({ ackTimeoutMs: 40 });
    host.ignoreCaptures = true;
    expect(await client.send(capture())).toMatchObject({ ok: false, state: { state: 'unreachable' } });
    expect(host.openPorts()).toBe(0);
    host.ignoreCaptures = false;
    expect(await client.send(capture())).toMatchObject({ ok: true, ack: { status: 'saved' } });
    expect(host.connections).toBe(2);
  });

  it('fails a send in flight when the app quits, and recovers when it is back', async () => {
    const { host, client } = setup();
    await client.check();
    host.ignoreCaptures = true;
    const pending = client.send(capture());
    setTimeout(() => host.quit(), 10);
    expect(await pending).toMatchObject({ ok: false, state: { state: 'unreachable' } });
    expect(client.state.state).toBe('unreachable');

    host.running = true;
    host.ignoreCaptures = false;
    expect(await client.send(capture())).toMatchObject({ ok: true, ack: { status: 'saved' } });
    expect(client.state.state).toBe('connected');
  });
});

describe('stateFromError', () => {
  it('maps Chrome errors', () => {
    expect(stateFromError('Specified native messaging host not found.')).toEqual({ state: 'not_installed' });
    expect(stateFromError('Access to the specified native messaging host is forbidden.')).toEqual({ state: 'not_installed' });
    expect(stateFromError('Native host has exited.')).toMatchObject({ state: 'unreachable' });
    expect(stateFromError(undefined)).toMatchObject({ state: 'unreachable' });
  });
});

describe('tools', () => {
  const request = (bytes: Uint8Array<ArrayBuffer>, tool: 'color' | 'font' = 'color') => ({
    id: `tool-${++n}`,
    tool,
    file: new Blob([bytes]),
  });

  it('runs a tool and returns its result', async () => {
    const { host, client } = setup();
    const out = await client.tool({ ...request(randomBytes(300), 'font'), region: [0, 0, 10, 10] });
    expect(out).toEqual({ ok: true, result: { tool: 'font', bytes: 300 } });
    expect(host.toolRequests).toEqual([{ tool: 'font', bytes: 300, region: [0, 0, 10, 10] }]);
  });

  it('sends a large image in chunks', async () => {
    const { host, client } = setup();
    const out = await client.tool(request(randomBytes(CHUNK_BYTES * 2 + 5)));
    expect(out).toEqual({ ok: true, result: { tool: 'color', bytes: CHUNK_BYTES * 2 + 5 } });
    expect(host.sent.filter((m) => m.type === 'chunk')).toHaveLength(3);
  });

  it('passes on the app’s error, and asks for an update on an older host', async () => {
    const { host, client } = setup();
    host.toolError = 'not an image';
    expect(await client.tool(request(randomBytes(10)))).toEqual({ ok: false, error: 'not an image' });
    host.oldHost = true;
    expect(await client.tool(request(randomBytes(10)))).toMatchObject({ ok: false, error: expect.stringContaining('Update') });
  });

  it('says when the app is not there', async () => {
    const { host, client } = setup();
    host.installed = false;
    expect(await client.tool(request(randomBytes(10)))).toMatchObject({ ok: false, state: { state: 'not_installed' } });
  });
});
