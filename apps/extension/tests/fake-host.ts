import { createHash } from 'node:crypto';
import type { NativePort } from '../lib/native/client';

type Listener<T extends unknown[]> = (...args: T) => void;

/** Chrome delivers port messages asynchronously; so does this. */
const later = (fn: () => void) => setTimeout(fn, 0);

class FakePort implements NativePort {
  closed = false;
  private messageListeners: Listener<[unknown]>[] = [];
  private disconnectListeners: Listener<[]>[] = [];

  constructor(private readonly host: FakeHost) {}

  onMessage = { addListener: (fn: Listener<[unknown]>) => void this.messageListeners.push(fn) };
  onDisconnect = { addListener: (fn: Listener<[]>) => void this.disconnectListeners.push(fn) };

  postMessage(message: unknown) {
    if (this.closed) throw new Error('Attempting to use a disconnected port object');
    const copy = JSON.parse(JSON.stringify(message)); // the wire is JSON
    this.host.sent.push(copy);
    later(() => !this.closed && this.host.handle(this, copy));
  }

  disconnect() {
    this.closed = true;
  }

  /** Host → extension. */
  deliver(message: unknown) {
    const size = JSON.stringify(message).length;
    if (size > 1024 * 1024) throw new Error(`host message over 1 MB (${size})`);
    later(() => !this.closed && this.messageListeners.forEach((fn) => fn(message)));
  }

  /** The host process went away: Chrome sets lastError and fires onDisconnect. */
  drop(error: string) {
    if (this.closed) return;
    later(() => {
      if (this.closed) return;
      this.closed = true;
      this.host.lastError = error;
      this.disconnectListeners.forEach((fn) => fn());
      this.host.lastError = undefined;
    });
  }
}

/**
 * A native messaging host speaking lib/native/protocol.ts, standing in for the desktop app:
 * handshake, chunk reassembly with a sha256 check, dedupe by hash, and switches for the failure
 * cases (not installed, closed, silent, busy, incompatible).
 */
export class FakeHost {
  installed = true;
  /** False: the host starts but the app behind it is gone (exits right away). */
  running = true;
  /** The host answers but the app behind it is closed (hello app_running false, captures busy). */
  appClosed = false;
  /** start_app fails with this error. */
  startError?: string;
  starts = 0;
  /** Never answers the hello. */
  silent = false;
  /** Answers the hello, then never acks. */
  ignoreCaptures = false;
  busyFor: number | null = null;
  protocol = { min: 1, max: 1 };
  appVersion = '1.0.0';
  minExtensionVersion?: string;
  refuse?: 'update_extension' | 'update_app';
  /** A host from before tool messages: answers them with a rejected ack. */
  oldHost = false;
  toolError?: string;
  toolRequests: { tool: string; bytes: number; region?: number[] }[] = [];

  lastError: string | undefined;
  sent: any[] = [];
  connections = 0;
  /** sha256 → image id, like the app's library. */
  stored = new Map<string, string>();
  savedBytes: Buffer[] = [];
  private chunks = new Map<string, string[]>();
  private ports: FakePort[] = [];

  connect = (): NativePort => {
    this.connections++;
    const port = new FakePort(this);
    this.ports.push(port);
    if (!this.installed) port.drop('Specified native messaging host not found.');
    else if (!this.running) port.drop('Native host has exited.');
    return port;
  };

  /** Kills every open connection, as if the app quit. */
  quit() {
    this.running = false;
    for (const port of this.ports) port.drop('Native host has exited.');
  }

  openPorts() {
    return this.ports.filter((p) => !p.closed).length;
  }

  handle(port: FakePort, message: any) {
    switch (message.type) {
      case 'hello':
        if (this.silent) return;
        if (this.refuse) return port.deliver({ type: 'hello', error: this.refuse, app_version: this.appVersion });
        return port.deliver({
          type: 'hello',
          app_version: this.appVersion,
          protocol: this.protocol,
          min_extension_version: this.minExtensionVersion,
          ...(this.oldHost ? {} : { app_running: !this.appClosed }),
        });
      case 'status':
        if (this.oldHost) return port.deliver({ type: 'ack', id: message.id, status: 'rejected', error: "unknown message type 'status'" });
        return port.deliver({ type: 'status_result', id: message.id, app_running: !this.appClosed });
      case 'start_app':
        if (this.oldHost) return port.deliver({ type: 'ack', id: message.id, status: 'rejected', error: "unknown message type 'start_app'" });
        this.starts++;
        if (this.startError) return port.deliver({ type: 'start_app_result', id: message.id, ok: false, error: this.startError });
        this.appClosed = false;
        return port.deliver({ type: 'start_app_result', id: message.id, ok: true });
      case 'chunk': {
        const parts = this.chunks.get(message.id) ?? [];
        parts[message.index] = message.data;
        this.chunks.set(message.id, parts);
        return;
      }
      case 'capture':
        if (this.ignoreCaptures) return;
        return port.deliver(this.capture(message));
      case 'tool': {
        if (this.oldHost) return port.deliver({ type: 'ack', id: message.id, status: 'rejected', error: "unknown message type 'tool'" });
        let bytes = 0;
        if (message.image.chunks !== undefined) {
          const parts = this.chunks.get(message.id) ?? [];
          this.chunks.delete(message.id);
          bytes = Buffer.from(parts.join(''), 'base64').length;
        } else bytes = Buffer.from(message.image.data, 'base64').length;
        this.toolRequests.push({ tool: message.tool, bytes, region: message.region });
        if (this.toolError) return port.deliver({ type: 'tool_result', id: message.id, error: this.toolError });
        return port.deliver({ type: 'tool_result', id: message.id, result: { tool: message.tool, bytes } });
      }
    }
  }

  private capture(message: any) {
    const ack = (rest: object) => ({ type: 'ack', id: message.id, ...rest });
    if (this.busyFor !== null) return ack({ status: 'busy', retry_after: this.busyFor });
    if (this.appClosed) return ack({ status: 'busy', error: 'app_not_running', retry_after: 30 });

    let bytes: Buffer;
    const image = message.image;
    if (image.chunks !== undefined) {
      const parts = this.chunks.get(message.id) ?? [];
      this.chunks.delete(message.id);
      if (parts.length !== image.chunks || parts.some((p) => p === undefined)) return ack({ status: 'busy', retry_after: 1 });
      bytes = Buffer.from(parts.join(''), 'base64'); // the joined base64 is the whole image's
      if (bytes.length !== image.size) return ack({ status: 'rejected', error: 'size mismatch' });
      if (createHash('sha256').update(bytes).digest('hex') !== image.sha256) return ack({ status: 'rejected', error: 'sha256 mismatch' });
    } else if (image.data !== undefined) {
      bytes = Buffer.from(image.data, 'base64');
    } else {
      bytes = Buffer.from(`url:${image.url}`);
    }
    if (bytes.subarray(0, 4).toString() === '<svg') return ack({ status: 'rejected', error: 'not an image type we store' });

    const hash = createHash('sha256').update(bytes).digest('hex');
    const existing = this.stored.get(hash);
    if (existing) return ack({ status: 'duplicate', image_id: existing });
    const id = `img_${this.stored.size + 1}`;
    this.stored.set(hash, id);
    this.savedBytes.push(bytes);
    return ack({ status: 'saved', image_id: id });
  }
}
