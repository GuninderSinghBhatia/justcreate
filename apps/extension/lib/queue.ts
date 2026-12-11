import type { CapturePayload } from '@justcreate/shared';
import type { DesktopCapture } from './native/protocol';

interface QueuedBase {
  id: string;
  attempts: number;
  createdAt: number;
  /** Not retried before this time (ms). Unset: on the next pass. */
  nextAttemptAt?: number;
}

/** A capture for the web account. Rows from before the desktop app have no `target`. */
export interface WebQueued extends QueuedBase {
  target?: 'web';
  payload: CapturePayload;
  file?: Blob;
  thumbnail?: Blob;
  /** Account (email) that made the capture: it is only ever uploaded into that account. */
  owner?: string;
}

/** A capture for the desktop app, kept until the app acks it. */
export interface DesktopQueued extends QueuedBase {
  target: 'desktop';
  capture: DesktopCapture;
}

/** Captures that failed to upload, kept in IndexedDB (Blobs survive there) until a retry succeeds. */
export type QueuedCapture = WebQueued | DesktopQueued;

const DB = 'justcreate';
const STORE = 'queue';

function open(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE, { keyPath: 'id' });
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function tx<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await open();
  try {
    return await new Promise<T>((resolve, reject) => {
      const req = run(db.transaction(STORE, mode).objectStore(STORE));
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  } finally {
    db.close();
  }
}

export const enqueue = (item: QueuedCapture) => tx('readwrite', (s) => s.put(item));
export const dequeue = (id: string) => tx('readwrite', (s) => s.delete(id));
export const listQueue = () => tx<QueuedCapture[]>('readonly', (s) => s.getAll());
export const queueSize = () => tx<number>('readonly', (s) => s.count());

export const isDesktop = (item: QueuedCapture): item is DesktopQueued => item.target === 'desktop';
