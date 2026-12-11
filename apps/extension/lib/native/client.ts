import {
  captureMessages,
  checkHello,
  isAck,
  PROTOCOL_VERSION,
  type Ack,
  type DesktopCapture,
  type HelloReply,
} from './protocol';

/** The slice of `chrome.runtime.Port` this client uses (a fake one in tests). */
export interface NativePort {
  postMessage(message: unknown): void;
  disconnect(): void;
  onMessage: { addListener(fn: (message: unknown) => void): void };
  onDisconnect: { addListener(fn: () => void): void };
}

export type DesktopState =
  | { state: 'unknown' }
  | { state: 'connected'; appVersion?: string }
  | { state: 'not_installed' }
  | { state: 'incompatible'; update: 'extension' | 'app'; appVersion?: string }
  | { state: 'unreachable'; reason: string };

export type SendResult = { ok: true; ack: Ack } | { ok: false; state: Exclude<DesktopState, { state: 'connected' }> };

export interface ClientOptions {
  connect: () => NativePort;
  /** `chrome.runtime.lastError?.message`, read when the port disconnects. */
  lastError: () => string | undefined;
  extensionVersion: string;
  helloTimeoutMs?: number;
  /** From the last message of a capture to its ack (the app may be fetching an image URL). */
  ackTimeoutMs?: number;
  /** Close the port after this long with nothing to send, so the host process can exit. */
  idleMs?: number;
  onState?: (state: DesktopState) => void;
}

interface Connection {
  port: NativePort;
  appVersion?: string;
  pending: Map<string, (ack: Ack | null) => void>;
  closed: boolean;
}

/**
 * One native messaging connection to the desktop app, opened on demand: handshake first, then
 * captures one at a time (their chunks must not interleave), each waiting for its ack.
 */
export class DesktopClient {
  private connection: Promise<Connection | DesktopState> | null = null;
  private lane: Promise<unknown> = Promise.resolve();
  private idleTimer: ReturnType<typeof setTimeout> | undefined;
  private current: DesktopState = { state: 'unknown' };

  constructor(private readonly options: ClientOptions) {}

  get state(): DesktopState {
    return this.current;
  }

  /** Connects (if needed) and reports what the app said. */
  async check(): Promise<DesktopState> {
    const conn = await this.open();
    if (!('port' in conn)) return conn;
    this.armIdle();
    return this.current;
  }

  send(capture: DesktopCapture): Promise<SendResult> {
    const run = this.lane.then(() => this.sendNow(capture));
    this.lane = run.catch(() => undefined);
    return run;
  }

  close() {
    clearTimeout(this.idleTimer);
    const pending = this.connection;
    this.connection = null;
    void pending?.then((conn) => {
      if ('port' in conn) this.shut(conn, { state: 'unknown' }, true);
    });
  }

  private setState(state: DesktopState) {
    this.current = state;
    this.options.onState?.(state);
  }

  private open(): Promise<Connection | DesktopState> {
    this.connection ??= this.handshake().then((result) => {
      if (!('port' in result)) this.connection = null; // nothing open: the next call tries again
      return result;
    });
    return this.connection;
  }

  private handshake(): Promise<Connection | DesktopState> {
    const { connect, lastError, extensionVersion, helloTimeoutMs = 5000 } = this.options;
    return new Promise((resolve) => {
      let port: NativePort;
      try {
        port = connect();
      } catch (err) {
        const state = stateFromError(err instanceof Error ? err.message : String(err));
        this.setState(state);
        resolve(state);
        return;
      }
      const conn: Connection = { port, pending: new Map(), closed: false };
      let greeted = false;
      const fail = (state: DesktopState) => {
        if (greeted) return;
        greeted = true;
        this.shut(conn, state, true);
        resolve(state);
      };
      const timer = setTimeout(() => fail({ state: 'unreachable', reason: 'The desktop app did not answer' }), helloTimeoutMs);

      port.onDisconnect.addListener(() => {
        clearTimeout(timer);
        const state = stateFromError(lastError());
        if (!greeted) fail(state);
        else this.shut(conn, state, false);
      });
      port.onMessage.addListener((message) => {
        if (!greeted) {
          const reply = message as HelloReply;
          if (reply?.type !== 'hello') return; // anything before the hello is not for us
          clearTimeout(timer);
          const compat = checkHello(reply, extensionVersion);
          if (!compat.ok) return fail({ state: 'incompatible', update: compat.update, appVersion: compat.appVersion });
          greeted = true;
          conn.appVersion = compat.appVersion;
          this.setState({ state: 'connected', appVersion: compat.appVersion });
          resolve(conn);
          return;
        }
        if (isAck(message)) conn.pending.get(message.id)?.(message);
      });

      try {
        port.postMessage({ type: 'hello', protocol: PROTOCOL_VERSION, extension_version: extensionVersion });
      } catch (err) {
        clearTimeout(timer);
        fail(stateFromError(err instanceof Error ? err.message : String(err)));
      }
    });
  }

  private async sendNow(capture: DesktopCapture): Promise<SendResult> {
    clearTimeout(this.idleTimer);
    const conn = await this.open();
    if (!('port' in conn)) return { ok: false, state: conn as Exclude<DesktopState, { state: 'connected' }> };

    const ack = new Promise<Ack | null>((resolve) => conn.pending.set(capture.id, resolve));
    try {
      for await (const message of captureMessages(capture)) {
        if (conn.closed) break;
        conn.port.postMessage(message);
      }
    } catch (err) {
      conn.pending.delete(capture.id);
      if (conn.closed) return this.lost();
      // Reading the file failed: not the connection's fault, and resending won't help.
      return { ok: true, ack: { type: 'ack', id: capture.id, status: 'rejected', error: String(err) } };
    }

    const { ackTimeoutMs = 60_000 } = this.options;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<'timeout'>((resolve) => (timer = setTimeout(() => resolve('timeout'), ackTimeoutMs)));
    const result = await Promise.race([ack, timeout]);
    clearTimeout(timer);
    conn.pending.delete(capture.id);

    if (result === 'timeout') {
      // The two ends no longer agree on what was sent: start over on a fresh connection.
      this.shut(conn, { state: 'unreachable', reason: 'The desktop app stopped answering' }, true);
      return this.lost();
    }
    if (result === null) return this.lost();
    this.armIdle();
    return { ok: true, ack: result };
  }

  private lost(): SendResult {
    const state = this.current.state === 'connected' ? { state: 'unreachable' as const, reason: 'Connection lost' } : this.current;
    return { ok: false, state: state as Exclude<DesktopState, { state: 'connected' }> };
  }

  private shut(conn: Connection, state: DesktopState, disconnect: boolean) {
    if (conn.closed) return;
    conn.closed = true;
    if (disconnect) {
      try {
        conn.port.disconnect();
      } catch {
        // already gone
      }
    }
    for (const resolve of conn.pending.values()) resolve(null);
    conn.pending.clear();
    if (this.connection) {
      void this.connection.then((c) => {
        if (c === conn) this.connection = null;
      });
    }
    this.setState(state);
  }

  private armIdle() {
    clearTimeout(this.idleTimer);
    const { idleMs = 30_000 } = this.options;
    // Idle close keeps the last known state: the app was fine, it just has nothing to do.
    this.idleTimer = setTimeout(() => {
      const known = this.current;
      const pending = this.connection;
      this.connection = null;
      void pending?.then((conn) => {
        if ('port' in conn) {
          this.shut(conn, known, true);
        }
      });
    }, idleMs);
  }
}

/** Chrome's wording when a port can't open or drops. */
export function stateFromError(message: string | undefined): Exclude<DesktopState, { state: 'connected' }> {
  const text = message ?? '';
  // "Specified native messaging host not found." / "Access to the specified native messaging host is forbidden."
  if (/not found|forbidden/i.test(text)) return { state: 'not_installed' };
  return { state: 'unreachable', reason: text || 'The desktop app closed the connection' };
}
