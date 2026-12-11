/** Where captures go: the web account (Supabase, as before) or the desktop app over native messaging. */
export type Target = 'web' | 'desktop';

export interface Settings {
  target: Target;
  /** The "Save" button over images on hover. */
  hoverButton: boolean;
}

export const DEFAULT_SETTINGS: Settings = { target: 'web', hoverButton: true };
const KEY = 'settings';

export async function getSettings(): Promise<Settings> {
  const stored = (await browser.storage.local.get(KEY))[KEY] as Partial<Settings> | undefined;
  return { ...DEFAULT_SETTINGS, ...stored };
}

export async function setSettings(change: Partial<Settings>): Promise<Settings> {
  const next = { ...(await getSettings()), ...change };
  await browser.storage.local.set({ [KEY]: next });
  return next;
}

/** For content scripts: calls `fn` now and on every change. */
export function watchSettings(fn: (settings: Settings) => void) {
  void getSettings().then(fn);
  browser.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && KEY in changes) fn({ ...DEFAULT_SETTINGS, ...(changes[KEY].newValue as Partial<Settings>) });
  });
}
