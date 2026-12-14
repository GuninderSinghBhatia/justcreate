/**
 * next/navigation for the desktop page. The board's code uses the web app's paths (/board,
 * /board/spec?c=…); in the app they live under /ui (/ui/board…). Settings and the extension page are
 * the app's own page (/ui/#settings).
 */
import { useMemo, useSyncExternalStore } from "react";
import { refreshAll } from "../api";

const PREFIX = "/ui";

/** A path of the web app → where it is in the desktop app. */
export function toBrowser(href: string): string {
  if (/^[a-z]+:/i.test(href) || href.startsWith("#")) return href;
  if (href.startsWith("/board")) return PREFIX + href;
  if (href.startsWith("/settings") || href.startsWith("/connect")) return `${PREFIX}/#settings`;
  return href;
}

/** Inside the board page (handled here) or another page (a full load). */
export const isBoardPath = (browserHref: string) => /^\/ui\/board(\/spec)?(\?|$)/.test(browserHref);

const listeners = new Set<() => void>();
const notify = () => listeners.forEach((fn) => fn());
window.addEventListener("popstate", notify);

function subscribe(fn: () => void) {
  listeners.add(fn);
  return () => void listeners.delete(fn);
}
const href = () => location.pathname + location.search;

export function navigate(to: string, replace = false) {
  const target = toBrowser(to);
  if (!isBoardPath(target)) {
    location.href = target;
    return;
  }
  // Keep the history state others put there (the cluster gallery marks its entry).
  if (replace) history.replaceState(history.state, "", target);
  else history.pushState(null, "", target);
  notify();
}

/** The current location, re-rendering on navigation. */
export function useLocationHref() {
  return useSyncExternalStore(subscribe, href, href);
}

export function usePathname() {
  const current = useLocationHref();
  const path = current.split("?")[0];
  return path.startsWith(PREFIX + "/board") ? path.slice(PREFIX.length) : path;
}

export function useSearchParams() {
  const current = useLocationHref();
  return useMemo(() => new URLSearchParams(current.split("?")[1] ?? ""), [current]);
}

const router = {
  push: (to: string, _options?: { scroll?: boolean }) => navigate(to),
  replace: (to: string, _options?: { scroll?: boolean }) => navigate(to, true),
  refresh: () => refreshAll(),
  back: () => history.back(),
  forward: () => history.forward(),
  prefetch: () => {},
};

export function useRouter() {
  return router;
}

export function redirect(to: string): never {
  navigate(to, true);
  throw new Error("redirect");
}
