export const APP_URL: string = (import.meta.env.WXT_APP_URL as string | undefined) ?? 'http://localhost:3100';

/** Where to get the desktop app (its installer), shown when the native host is missing. */
export const DOWNLOAD_URL: string =
  (import.meta.env.WXT_DOWNLOAD_URL as string | undefined) ?? `${APP_URL}/download`;
