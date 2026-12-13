import type { CapturePayload } from '@justcreate/shared';

/** Viewport rectangle in CSS pixels. */
export interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface PageInfo {
  url: string;
  title: string;
  favicon?: string;
  ogImage?: string;
  description?: string;
}

/**
 * What a site adapter found on the page. `fileCandidates` are tried in order as the main file;
 * `elementRect` (already scrolled into view) is screenshotted when no candidate works or when
 * `screenshotElement` is set.
 */
export interface Detection {
  payload: CapturePayload;
  fileCandidates?: string[];
  elementRect?: Rect;
  screenshotElement?: boolean;
  /** Whole-page captures want a full-page screenshot as their file. */
  fullPageScreenshot?: boolean;
}

export interface FullPageInfo {
  scrollHeight: number;
  innerHeight: number;
  innerWidth: number;
}

/** Background → content script. */
export type ContentRequest =
  | { kind: 'ping' }
  | { kind: 'toast'; text: string; tone: 'ok' | 'warn' | 'error' }
  | { kind: 'pageInfo' }
  | { kind: 'imageAlt'; srcUrl: string }
  | { kind: 'detect'; mode: 'auto' | 'tweet' | 'video' }
  | { kind: 'selectRegion' }
  | { kind: 'fullpage:start' }
  | { kind: 'fullpage:scrollTo'; y: number }
  | { kind: 'fullpage:hideFixed' }
  | { kind: 'fullpage:end' }
  /** Exact colours, fonts and shape of the page (lib/measure); `rect` for a region. */
  | { kind: 'measure'; scope: 'viewport' | 'region' | 'page'; rect?: Rect }
  /** The Colors / Find font panel: loading, then the desktop app's result or an error (lib/toolpanel). */
  | {
      kind: 'toolPanel';
      tool: 'color' | 'font';
      state: { loading: true } | { error: string } | { result: Record<string, unknown> };
      srcUrl?: string;
    };

export type ScreenshotMode = 'visible' | 'region' | 'fullpage';

/** Popup → background. */
export type BackgroundRequest =
  | { kind: 'status' }
  | { kind: 'savePage'; note?: string; tabId: number }
  | { kind: 'screenshot'; mode: ScreenshotMode; note?: string; tabId: number }
  | { kind: 'retryQueue' }
  | { kind: 'startApp' }
  | { kind: 'disconnect' }
  | { kind: 'settings'; change: Partial<import('./settings').Settings> }
  | { kind: 'connected'; session: import('@justcreate/shared').ExtensionSession };

export interface StatusResponse {
  connected: boolean;
  email?: string;
  queued: number;
  settings: import('./settings').Settings;
  /** Only when the target is the desktop app: what the handshake said. */
  desktop?: import('./native/client').DesktopState;
  desktopText?: string;
  /** What the popup can offer to fix the desktop state. */
  desktopFix?: 'start' | 'install' | 'update' | null;
}

/** Content script → background: the hover button over an image was clicked. */
export interface SaveImageRequest {
  kind: 'saveImage';
  srcUrl: string;
  altText?: string;
}
