import { createHash, randomBytes } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import {
  captureMessages,
  checkHello,
  CHUNK_BYTES,
  compareVersions,
  type CaptureMessage,
  type ChunkMessage,
  type DesktopCapture,
} from '../lib/native/protocol';

const base = (over: Partial<DesktopCapture> = {}): DesktopCapture => ({
  id: 'c1',
  capturedAt: '2026-12-11T10:00:00.000Z',
  pageUrl: 'https://example.com/a',
  pageTitle: 'A page',
  altText: 'a red chair',
  ...over,
});

async function collect(capture: DesktopCapture, chunkBytes?: number) {
  const out: (ChunkMessage | CaptureMessage)[] = [];
  for await (const m of captureMessages(capture, chunkBytes)) out.push(m);
  return out;
}

describe('versions and handshake', () => {
  it('compares dotted versions numerically', () => {
    expect(compareVersions('0.10.0', '0.9.3')).toBe(1);
    expect(compareVersions('1.0', '1.0.0')).toBe(0);
    expect(compareVersions('1.2.3', '1.2.4')).toBe(-1);
  });

  it('accepts a host whose range includes our protocol', () => {
    expect(checkHello({ type: 'hello', app_version: '1.0.0', protocol: { min: 1, max: 2 } }, '0.1.0')).toEqual({
      ok: true,
      appVersion: '1.0.0',
    });
  });

  it('asks to update the extension when the app moved past our protocol', () => {
    expect(checkHello({ type: 'hello', protocol: { min: 2, max: 3 } }, '0.1.0')).toMatchObject({ ok: false, update: 'extension' });
  });

  it('asks to update the app when the extension is newer than it speaks', () => {
    expect(checkHello({ type: 'hello', protocol: { min: 1, max: 1 } }, '0.1.0', 2)).toMatchObject({ ok: false, update: 'app' });
  });

  it('asks to update the extension below min_extension_version', () => {
    const reply = { type: 'hello' as const, protocol: { min: 1, max: 1 }, min_extension_version: '0.2.0' };
    expect(checkHello(reply, '0.1.9')).toMatchObject({ ok: false, update: 'extension' });
    expect(checkHello(reply, '0.2.0')).toMatchObject({ ok: true });
  });

  it('treats a hello without a protocol range as an old app', () => {
    expect(checkHello({ type: 'hello', app_version: '0.0.1' }, '0.1.0')).toMatchObject({ ok: false, update: 'app' });
  });

  it('follows an explicit refusal', () => {
    expect(checkHello({ type: 'hello', error: 'update_app' }, '0.1.0')).toMatchObject({ update: 'app' });
    expect(checkHello({ type: 'hello', error: 'update_extension' }, '0.1.0')).toMatchObject({ update: 'extension' });
  });
});

describe('capture messages', () => {
  it('sends a small image inline, in the sync service shape', async () => {
    const bytes = randomBytes(1000);
    const [only, ...rest] = await collect(base({ file: new Blob([bytes], { type: 'image/png' }), note: 'n', captureType: 'image' }));
    expect(rest).toHaveLength(0);
    expect(only).toEqual({
      type: 'capture',
      id: 'c1',
      image: { data: bytes.toString('base64') },
      page_url: 'https://example.com/a',
      page_title: 'A page',
      alt_text: 'a red chair',
      captured_at: '2026-12-11T10:00:00.000Z',
      note: 'n',
      capture_type: 'image',
    });
  });

  it('sends a URL when there are no bytes', async () => {
    const [m] = await collect(base({ imageUrl: 'https://cdn.example.com/x.jpg' }));
    expect((m as CaptureMessage).image).toEqual({ url: 'https://cdn.example.com/x.jpg' });
  });

  it('refuses a capture with neither', async () => {
    await expect(collect(base())).rejects.toThrow(/Nothing to save/);
  });

  it('leaves out non-http page URLs instead of sending something the app rejects', async () => {
    const [m] = await collect(base({ pageUrl: 'chrome://newtab/', imageUrl: 'https://x.com/a.png' }));
    expect((m as CaptureMessage).page_url).toBeUndefined();
  });

  it('chunks a large image; joined chunks are the whole image, sha256 and size match', async () => {
    const bytes = randomBytes(CHUNK_BYTES * 2 + 12345);
    const messages = await collect(base({ file: new Blob([bytes]) }));
    const chunks = messages.filter((m): m is ChunkMessage => m.type === 'chunk');
    const capture = messages.at(-1) as CaptureMessage;

    expect(chunks.map((c) => c.index)).toEqual([0, 1, 2]);
    expect(chunks.every((c) => c.count === 3 && c.id === 'c1')).toBe(true);
    expect(capture.type).toBe('capture');
    expect(capture.image).toEqual({ chunks: 3, size: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex') });

    const joined = chunks.map((c) => c.data).join('');
    expect(joined).toBe(bytes.toString('base64'));
    // Each message stays under the 1 MB native messaging limit.
    for (const m of messages) expect(JSON.stringify(m).length).toBeLessThan(1024 * 1024);
  });

  it('an image of exactly one chunk goes inline', async () => {
    const messages = await collect(base({ file: new Blob([randomBytes(CHUNK_BYTES)]) }));
    expect(messages).toHaveLength(1);
  });

  it('keeps chunk sizes a multiple of 3 so base64 joins', async () => {
    expect(CHUNK_BYTES % 3).toBe(0);
    await expect(collect(base({ file: new Blob([randomBytes(10)]) }), 1000)).rejects.toThrow(/multiple of 3/);
  });
});
