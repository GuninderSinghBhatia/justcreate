/**
 * The desktop app's local API (worker/ui_canvas.py). Every call carries X-JustCreate-UI (the app
 * refuses API calls without it) and the session cookie.
 */
export const UI_HEADER = { "X-JustCreate-UI": "1" } as const;

const MODEL_KEY = "justcreate:markdown-model";

export function savedMarkdownModel(): string {
  try {
    return localStorage.getItem(MODEL_KEY) ?? "";
  } catch {
    return "";
  }
}

export function rememberMarkdownModel(model: string) {
  try {
    localStorage.setItem(MODEL_KEY, model);
  } catch {
    // The editor still keeps the selection for this visit.
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(path, {
    ...init,
    credentials: "same-origin",
    headers: { ...UI_HEADER, ...(init.body && typeof init.body === "string" ? { "Content-Type": "application/json" } : {}), ...init.headers },
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error((body as { detail?: string }).detail ?? `Request failed (${res.status})`);
  return body as T;
}

// ---------- which board is open ----------

const BOARD_KEY = "justcreate:desktop-board";
let board: string | null = (() => {
  try {
    return localStorage.getItem(BOARD_KEY);
  } catch {
    return null;
  }
})();

export const currentBoard = () => board;
export function setCurrentBoard(id: string | null) {
  board = id;
  try {
    if (id) localStorage.setItem(BOARD_KEY, id);
    else localStorage.removeItem(BOARD_KEY);
  } catch {
    // private mode: the choice lasts for this visit
  }
  refreshAll();
}

// ---------- refresh: what Next's router.refresh() / revalidatePath did ----------

const listeners = new Set<() => void>();
export function onRefresh(fn: () => void) {
  listeners.add(fn);
  return () => void listeners.delete(fn);
}
export function refreshAll() {
  for (const fn of listeners) fn();
}

/** A web app server action, run by the desktop app: `{ ok }` or `{ error }` as the web app's userFacing. */
export async function action<T = unknown>(name: string, ...args: unknown[]): Promise<{ ok: T } | { error: string }> {
  const result = await api<{ ok: T } | { error: string }>(`/ui/api/act/${name}`, {
    method: "POST",
    body: JSON.stringify({ args: args.map((a) => (a === undefined ? null : a)) }),
  });
  refreshAll();
  return result;
}

/** An action that throws on failure (the web app's plain server actions). */
export async function strict<T = unknown>(name: string, ...args: unknown[]): Promise<T> {
  const result = await action<T>(name, ...args);
  if ("error" in result) throw new Error(result.error);
  return result.ok;
}
