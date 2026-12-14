// The boards the desktop app has (the web app has one; the desktop app keeps an Inbox and your own).
import { useSyncExternalStore } from "react";

export interface BoardSummary {
  id: string;
  name: string;
  is_inbox: boolean;
  image_count: number;
}

let boards: BoardSummary[] = [];
const listeners = new Set<() => void>();
export function setBoards(next: BoardSummary[]) {
  boards = next;
  listeners.forEach((fn) => fn());
}
export function useBoards() {
  return useSyncExternalStore(
    (fn) => {
      listeners.add(fn);
      return () => void listeners.delete(fn);
    },
    () => boards,
  );
}
