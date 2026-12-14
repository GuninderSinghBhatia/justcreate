// apps/web components/auto-refresh.tsx for the desktop page: the app tells the page when something
// changed (a capture saved, a job finished: /ui/api/events), so it refreshes then instead of polling.
import { useEffect } from "react";
import { refreshAll } from "../api";

export function AutoRefresh({ intervalMs = 30000 }: { intervalMs?: number }) {
  useEffect(() => {
    let timer: number | undefined;
    const soon = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(refreshAll, 400); // a burst of captures: one refresh
    };
    const events = new EventSource("/ui/api/events");
    events.addEventListener("image.saved", soon);
    events.addEventListener("job.finished", soon);
    events.addEventListener("job.failed", soon);
    const visible = () => document.visibilityState === "visible" && soon();
    const id = window.setInterval(visible, intervalMs);
    window.addEventListener("focus", visible);
    return () => {
      events.close();
      window.clearTimeout(timer);
      window.clearInterval(id);
      window.removeEventListener("focus", visible);
    };
  }, [intervalMs]);
  return null;
}
