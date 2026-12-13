/**
 * Wire protocol between the extension and the desktop app's native messaging host
 * (`chrome.runtime.connectNative(HOST_NAME)`). Every message is one JSON object.
 *
 * 1. Handshake, first thing on every connection:
 *      extension → host  {"type": "hello", "protocol": 1, "extension_version": "0.1.0"}
 *      host → extension  {"type": "hello", "app_version": "1.2.0",
 *                         "protocol": {"min": 1, "max": 1},
 *                         "min_extension_version": "0.1.0",          // optional
 *                         "app_running": true}                       // the app answers (hosts from 0.2)
 *    The extension sends nothing else until the reply arrives. Incompatible (our protocol is
 *    outside the host's range, or we're older than `min_extension_version`) → the extension stops
 *    and shows "Please update". The host may also refuse directly:
 *      {"type": "hello", "error": "update_extension" | "update_app", "app_version": ...}
 *
 * 2. A capture is the sync service's capture message (apps/worker/worker/sync.py):
 *      {"type": "capture", "id", "image": {"data": "<base64>"} | {"url": "https://..."},
 *       "page_url", "page_title", "alt_text", "captured_at", "board_id"?, "note"?, "capture_type"?,
 *       "measured"?}
 *    `measured` (page and screenshot captures only): the page's exact colours, fonts and shape, read
 *    from its computed styles (DomMeasured in lib/measure/types.ts, at most 8 KB of JSON).
 *    An image over CHUNK_BYTES goes as numbered chunks first, then the capture message points at them:
 *      {"type": "chunk", "id", "index": 0, "count": 3, "data": "<base64 of bytes [0, CHUNK_BYTES)>"}
 *      ... index 1, index 2 ...
 *      {"type": "capture", "id", "image": {"chunks": 3, "size": <bytes>, "sha256": "<hex>"}, ...}
 *    CHUNK_BYTES is a multiple of 3, so the chunks' base64 strings join into the whole image's base64
 *    (`"".join(data)`); the host checks size and sha256, then passes `image: {"data": joined}` on.
 *    Every message stays well under the 1 MB host → extension limit, and the same size is used
 *    this way round to keep both ends' memory flat. Chunks of one capture are sent back to back,
 *    one capture at a time.
 *
 * 3. The host answers each capture (not each chunk) with the sync service's ack:
 *      {"type": "ack", "id", "status": "saved" | "duplicate", "image_id"}
 *      {"type": "ack", "id", "status": "rejected", "error"}       // drop it, never resend
 *      {"type": "ack", "id", "status": "busy", "retry_after": s}  // keep it, resend later
 *    Missing or broken chunks are acked "rejected" if the bytes can't be right (bad sha256), "busy"
 *    if the host lost them (restarted mid-capture). Resending is always safe: the app dedupes by hash.
 *
 * 4. Start the app (popup button, first run):
 *      extension → host  {"type": "start_app", "id"}
 *      host → extension  {"type": "start_app_result", "id", "ok": true | false, "error"?}
 *    The host launches the installed app in the background and answers once it is up (≤ 45 s).
 *    An older host acks it "rejected" (unknown type).
 *      extension → host  {"type": "status", "id"}
 *      host → extension  {"type": "status_result", "id", "app_running"}   // on an open connection
 */

import type { DomMeasured } from '../measure/types';

export const HOST_NAME = 'com.justcreate.app';
export const PROTOCOL_VERSION = 1;
/** 384 KiB raw → 512 KiB of base64 per chunk. Must stay a multiple of 3 (see above). */
export const CHUNK_BYTES = 3 * 128 * 1024;

export interface Hello {
  type: 'hello';
  protocol: number;
  extension_version: string;
}

export interface HelloReply {
  type: 'hello';
  app_version?: string;
  protocol?: { min: number; max: number };
  min_extension_version?: string;
  /** The app answers (the host checked /health). Missing from older hosts: then assume it does. */
  app_running?: boolean;
  error?: 'update_extension' | 'update_app' | string;
}

export interface StartAppResult {
  type: 'start_app_result';
  id: string;
  ok: boolean;
  error?: string;
}

export interface StatusResult {
  type: 'status_result';
  id: string;
  app_running: boolean;
}

export function isStatusResult(message: unknown): message is StatusResult {
  const m = message as Partial<StatusResult> | null;
  return Boolean(m && m.type === 'status_result' && typeof m.id === 'string' && typeof m.app_running === 'boolean');
}

export function isStartAppResult(message: unknown): message is StartAppResult {
  const m = message as Partial<StartAppResult> | null;
  return Boolean(m && m.type === 'start_app_result' && typeof m.id === 'string' && typeof m.ok === 'boolean');
}

export type ImageField = { data: string } | { url: string } | { chunks: number; size: number; sha256: string };

export interface CaptureMessage {
  type: 'capture';
  id: string;
  image: ImageField;
  page_url?: string;
  page_title?: string;
  alt_text?: string;
  captured_at: string;
  board_id?: string;
  note?: string;
  capture_type?: string;
  measured?: DomMeasured;
}

export interface ChunkMessage {
  type: 'chunk';
  id: string;
  index: number;
  count: number;
  data: string;
}

export type Ack =
  | { type: 'ack'; id: string; status: 'saved' | 'duplicate'; image_id?: string }
  | { type: 'ack'; id: string; status: 'rejected'; error?: string }
  | { type: 'ack'; id: string; status: 'busy'; retry_after?: number; error?: string };

export type Compatibility =
  | { ok: true; appVersion?: string }
  | { ok: false; update: 'extension' | 'app'; appVersion?: string };

/** What a capture to the desktop app is made of, before it goes on the wire. */
export interface DesktopCapture {
  id: string;
  file?: Blob;
  imageUrl?: string;
  pageUrl?: string;
  pageTitle?: string;
  altText?: string;
  capturedAt: string;
  boardId?: string;
  note?: string;
  captureType?: string;
  measured?: DomMeasured;
}

/** Numeric compare of dotted versions ("0.10.0" > "0.9.3"); missing parts count as 0. */
export function compareVersions(a: string, b: string): number {
  const parts = (v: string) => v.split(/[.+-]/).slice(0, 3).map((p) => Number.parseInt(p, 10) || 0);
  const [x, y] = [parts(a), parts(b)];
  for (let i = 0; i < 3; i++) {
    const d = (x[i] ?? 0) - (y[i] ?? 0);
    if (d) return Math.sign(d);
  }
  return 0;
}

export function checkHello(reply: HelloReply, extensionVersion: string, protocol = PROTOCOL_VERSION): Compatibility {
  const appVersion = reply.app_version;
  if (reply.error === 'update_app') return { ok: false, update: 'app', appVersion };
  if (reply.error) return { ok: false, update: 'extension', appVersion };
  const range = reply.protocol;
  if (!range || typeof range.min !== 'number' || typeof range.max !== 'number') {
    return { ok: false, update: 'app', appVersion }; // a host this old doesn't speak the handshake
  }
  if (protocol < range.min) return { ok: false, update: 'extension', appVersion };
  if (protocol > range.max) return { ok: false, update: 'app', appVersion };
  if (reply.min_extension_version && compareVersions(extensionVersion, reply.min_extension_version) < 0) {
    return { ok: false, update: 'extension', appVersion };
  }
  return { ok: true, appVersion };
}

export function isAck(message: unknown): message is Ack {
  const m = message as Partial<Ack> | null;
  return Boolean(m && m.type === 'ack' && typeof m.id === 'string' && typeof m.status === 'string');
}

export function toBase64(bytes: Uint8Array): string {
  let binary = '';
  const step = 0x8000; // String.fromCharCode's argument limit
  for (let i = 0; i < bytes.length; i += step) binary += String.fromCharCode(...bytes.subarray(i, i + step));
  return btoa(binary);
}

async function sha256Hex(blob: Blob): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()));
  return Array.from(digest, (b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * The messages that carry one capture, in send order: chunks (if any) then the capture message.
 * A generator so a large image is read and encoded one chunk at a time.
 */
export async function* captureMessages(
  capture: DesktopCapture,
  chunkBytes = CHUNK_BYTES,
): AsyncGenerator<ChunkMessage | CaptureMessage> {
  if (chunkBytes % 3) throw new Error('chunkBytes must be a multiple of 3');
  let image: ImageField;
  const { file } = capture;
  if (file && file.size > chunkBytes) {
    const count = Math.ceil(file.size / chunkBytes);
    for (let index = 0; index < count; index++) {
      const part = new Uint8Array(await file.slice(index * chunkBytes, (index + 1) * chunkBytes).arrayBuffer());
      yield { type: 'chunk', id: capture.id, index, count, data: toBase64(part) };
    }
    image = { chunks: count, size: file.size, sha256: await sha256Hex(file) };
  } else if (file) {
    image = { data: toBase64(new Uint8Array(await file.arrayBuffer())) };
  } else if (capture.imageUrl) {
    image = { url: capture.imageUrl };
  } else {
    throw new Error('Nothing to save: no image file or URL');
  }
  const message: CaptureMessage = {
    type: 'capture',
    id: capture.id,
    image,
    page_url: httpOnly(capture.pageUrl),
    page_title: capture.pageTitle || undefined,
    alt_text: capture.altText || undefined,
    captured_at: capture.capturedAt,
    board_id: capture.boardId,
    note: capture.note || undefined,
    capture_type: capture.captureType,
    measured: capture.measured,
  };
  yield message;
}

/** The sync service only takes http(s) page URLs: a chrome:// or file:// page is left out, not rejected. */
function httpOnly(url?: string) {
  return url && /^https?:\/\//i.test(url) ? url : undefined;
}

// ---------- tools (Colors / Find font) ----------
//
// 4. A tool request runs the desktop app's Color or Font tool on one image (worker/tools.py):
//      {"type": "tool", "id", "tool": "color" | "font", "image": <ImageField, bytes only>, "region"?: [x0, y0, x1, y1]}
//    Large images go as chunks first, exactly like a capture. The host answers
//      {"type": "tool_result", "id", "result": {...}}  or  {"type": "tool_result", "id", "error": "<for people>"}
//    An older host answers {"type": "ack", "status": "rejected", "error": "unknown message type 'tool'"}.

export type ToolName = 'color' | 'font';

export interface ToolRequest {
  id: string;
  tool: ToolName;
  file: Blob;
  region?: [number, number, number, number];
}

export interface ToolMessage {
  type: 'tool';
  id: string;
  tool: ToolName;
  image: ImageField;
  region?: [number, number, number, number];
}

export type ToolResultMessage =
  | { type: 'tool_result'; id: string; result: Record<string, unknown>; error?: undefined }
  | { type: 'tool_result'; id: string; error: string; result?: undefined };

export function isToolResult(message: unknown): message is ToolResultMessage {
  const m = message as Partial<ToolResultMessage> | null;
  return Boolean(m && m.type === 'tool_result' && typeof m.id === 'string');
}

/** The messages that carry one tool request: chunks (if any) then the request. */
export async function* toolMessages(request: ToolRequest, chunkBytes = CHUNK_BYTES): AsyncGenerator<ChunkMessage | ToolMessage> {
  if (chunkBytes % 3) throw new Error('chunkBytes must be a multiple of 3');
  const { file } = request;
  let image: ImageField;
  if (file.size > chunkBytes) {
    const count = Math.ceil(file.size / chunkBytes);
    for (let index = 0; index < count; index++) {
      const part = new Uint8Array(await file.slice(index * chunkBytes, (index + 1) * chunkBytes).arrayBuffer());
      yield { type: 'chunk', id: request.id, index, count, data: toBase64(part) };
    }
    image = { chunks: count, size: file.size, sha256: await sha256Hex(file) };
  } else {
    image = { data: toBase64(new Uint8Array(await file.arrayBuffer())) };
  }
  yield { type: 'tool', id: request.id, tool: request.tool, image, region: request.region };
}
