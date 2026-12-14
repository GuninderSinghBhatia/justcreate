/**
 * The reference drawer's DESIGN.md section in the desktop app: one image's own DESIGN.md, written by
 * the fine-tuned model (worker/design.py) from the image and its measured colours and fonts.
 * GET /ui/api/images/{id} has the saved file and any open job; POST …/design queues a new one.
 * While a job is open the section polls and shows the text as the model writes it.
 */
import { useCallback, useEffect, useState } from "react";
import { api } from "../api";

interface Design {
  markdown: string;
  model: string | null;
  kind: string | null;
  fallback_from: string | null;
  updated_at: string | null;
}
interface Job {
  status: string;
  partial?: string | null;
}
interface ImageInfo {
  design: Design | null;
  job: (Job & { kind: string }) | null;
}

const POLL_MS = 3000;

export function ImageDesignPanel({ referenceId }: { referenceId: string }) {
  const [info, setInfo] = useState<ImageInfo | null>(null);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setInfo(await api<ImageInfo>(`/ui/api/images/${referenceId}`));
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Couldn't load the DESIGN.md");
    }
  }, [referenceId]);

  useEffect(() => {
    void load();
  }, [load]);

  const writing = info?.job?.kind === "design" ? info.job : null;
  const waiting = info?.job && info.job.kind !== "design" ? info.job : null; // the analysis runs first
  useEffect(() => {
    if (!info?.job) return;
    const t = window.setTimeout(() => void load(), POLL_MS);
    return () => window.clearTimeout(t);
  }, [info, load]);

  const write = async () => {
    setBusy(true);
    setStatus("");
    try {
      await api(`/ui/api/images/${referenceId}/design`, { method: "POST", body: JSON.stringify({ fresh: !!info?.design }) });
      await load();
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Couldn't start it");
    } finally {
      setBusy(false);
    }
  };

  const design = info?.design;
  const copy = async () => {
    if (!design) return;
    await navigator.clipboard.writeText(design.markdown);
    setStatus("Copied");
  };
  const download = () => {
    if (!design) return;
    const url = URL.createObjectURL(new Blob([design.markdown], { type: "text/markdown" }));
    const a = Object.assign(document.createElement("a"), { href: url, download: "DESIGN.md" });
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    setStatus("Saved to Downloads");
  };

  return (
    <section aria-label="DESIGN.md" className="flex flex-col gap-2 border-t border-foreground/20 pt-4">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-foreground/60">DESIGN.md</h3>
        {info && !writing && (
          <button
            onClick={() => void write()}
            disabled={busy || !!waiting}
            className="rounded-md bg-foreground px-3 py-1.5 text-xs font-medium text-background disabled:opacity-50"
          >
            {design ? "Rewrite" : "Write DESIGN.md"}
          </button>
        )}
      </div>

      {!info && !status && <p className="text-xs text-foreground/50">Loading…</p>}
      {waiting && <p className="text-xs text-foreground/60">Analysing this image first…</p>}
      {writing && (
        <>
          <p className="text-xs text-foreground/60">
            {writing.status === "pending" ? "Waiting for the model…" : "The model is writing it (a few minutes on this PC)…"}
          </p>
          {writing.partial && <pre className={preClass}>{writing.partial}</pre>}
        </>
      )}

      {design && !writing && (
        <>
          <p className="text-xs text-foreground/50">
            {design.kind === "draft" ? "Draft from the measured values (no model answered)" : `Written by ${design.model ?? "the model"}`}
            {design.fallback_from === "hf" && " (the fine-tuned model failed, so another model wrote it)"}
          </p>
          <pre className={preClass}>{design.markdown}</pre>
          <div className="flex items-center gap-3 text-xs">
            <button onClick={() => void copy()} className={linkClass}>
              Copy
            </button>
            <button onClick={download} className={linkClass}>
              Download
            </button>
          </div>
        </>
      )}
      {info && !design && !writing && !waiting && (
        <p className="text-xs text-foreground/60">
          A DESIGN.md for this image alone: its colours, fonts and layout, written by your model.
        </p>
      )}
      {status && <p className="text-xs text-foreground/60">{status}</p>}
    </section>
  );
}

const preClass =
  "max-h-80 overflow-auto whitespace-pre-wrap rounded-md bg-foreground/5 p-2 font-mono text-[11px] leading-relaxed text-foreground/80";
const linkClass = "text-foreground/70 underline hover:text-foreground";
