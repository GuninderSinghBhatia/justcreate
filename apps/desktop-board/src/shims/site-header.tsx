/**
 * apps/web components/site-header.tsx for the desktop app: the same bar (JustCreate │ context …
 * tools │ menu), with a board picker (the app has an Inbox and your boards) and a menu for the app's
 * own pages: Tools, Settings, Metrics, Logs.
 */
import { useEffect, useRef, useState } from "react";
import { BarSelect } from "@/components/bar";
import { action, currentBoard, setCurrentBoard } from "../api";
import { useBoards } from "../boards";
import Link from "./link";

export function SiteHeader({ context, tools }: { context?: React.ReactNode; tools?: React.ReactNode }) {
  const boards = useBoards();
  const open = currentBoard() ?? boards.find((b) => b.is_inbox)?.id ?? "";

  const pick = async (value: string) => {
    if (value !== "__new") return setCurrentBoard(value);
    const name = window.prompt("Name the new board");
    if (!name?.trim()) return;
    const made = await action<{ id: string }>("createBoard", name);
    if ("error" in made) window.alert(made.error);
    else setCurrentBoard(made.ok.id);
  };

  return (
    <header data-bar-root className="relative z-30 flex h-12 shrink-0 items-center gap-1 border-b border-foreground/10 bg-(--bar-bg) px-3 font-sans text-[13px] sm:px-4">
      <Link href="/board" title="Your board" className="bar-ctl wordmark mr-1 rounded-lg px-1.5 py-1 text-[15px] leading-none hover:bg-foreground/[0.05]">
        JustCreate
      </Link>
      {boards.length > 0 && (
        <BarSelect strong aria-label="Board" title="Board" className="ml-1 max-w-48" value={open} onChange={(e) => void pick(e.target.value)}>
          {boards.map((b) => (
            <option key={b.id} value={b.id}>
              {b.name} ({b.image_count})
            </option>
          ))}
          <option value="__new">New board…</option>
        </BarSelect>
      )}
      <span aria-hidden className="mx-2 h-5 w-px shrink-0 bg-foreground/10" />
      <div data-bar="context" className="flex min-w-0 flex-1 items-center gap-2">{context}</div>
      {tools && <div data-bar="tools" className="flex shrink-0 items-center gap-1">{tools}</div>}
      <span aria-hidden className="mx-1.5 h-5 w-px shrink-0 bg-foreground/10" />
      <AppMenu />
    </header>
  );
}

export function BarTitle({ children }: { children: React.ReactNode }) {
  return <span className="truncate font-semibold text-foreground/80">{children}</span>;
}

/** The app's own pages (worker/ui_static), as the web app's account menu. */
function AppMenu() {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: PointerEvent) => !root.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    window.addEventListener("pointerdown", away, true);
    window.addEventListener("keydown", esc);
    return () => {
      window.removeEventListener("pointerdown", away, true);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  const item = "block w-full rounded px-3 py-1.5 text-left hover:bg-foreground/5";
  return (
    <div ref={root} className="relative">
      <button
        type="button"
        aria-label="Menu"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className={`bar-ctl grid size-8 shrink-0 place-items-center rounded-full transition-colors ${open ? "bg-(--strip-on) text-(--strip-on-text)" : "bg-foreground/[0.06] text-foreground/70 hover:bg-foreground/10 hover:text-foreground"}`}
      >
        <svg viewBox="0 0 16 16" className="size-4" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" aria-hidden>
          <path d="M3 4.5h10M3 8h10M3 11.5h10" />
        </svg>
      </button>
      {open && (
        <div role="menu" className="animate-fade absolute top-full right-0 z-50 mt-2 w-44 rounded-lg border border-foreground/15 bg-background p-1 text-sm shadow-lg">
          {[
            ["tools", "Color & font tools"],
            ["settings", "Settings"],
            ["metrics", "Metrics"],
            ["logs", "Logs"],
          ].map(([tab, label]) => (
            <a key={tab} role="menuitem" href={`/ui/#${tab}`} className={item}>
              {label}
            </a>
          ))}
          <div className="my-1 h-px bg-foreground/10" />
          <a role="menuitem" href="/ui/#boards" className={`${item} text-foreground/60 hover:text-foreground`}>
            Classic boards view
          </a>
        </div>
      )}
    </div>
  );
}
