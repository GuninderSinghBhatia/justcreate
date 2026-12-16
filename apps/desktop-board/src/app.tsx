import { useCallback, useEffect, useState } from "react";
import type { Board, BoardItem } from "@justcreate/shared";
import { BoardWorkspace } from "@/app/board/board-workspace";
import { SpecEditor } from "@/app/board/spec/spec-editor";
import type { ClusterWithMembers } from "@/components/cluster-panel";
import { action, api, currentBoard, onRefresh, rememberMarkdownModel, savedMarkdownModel, setCurrentBoard } from "./api";
import { setBoards, type BoardSummary } from "./boards";
import { AutoRefresh } from "./shims/auto-refresh";
import { usePathname, useSearchParams } from "./shims/navigation";
import type { ReferenceView } from "./shims/references";

/** Loads `load()` now, on every refresh (actions, captures, finished jobs) and when `deps` change. */
function useLive<T>(load: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const run = useCallback(load, deps);
  useEffect(() => {
    let live = true;
    const go = () =>
      run().then(
        (d) => live && (setData(d), setError(null)),
        (e: Error) => live && setError(e.message),
      );
    void go();
    const off = onRefresh(() => void go());
    return () => {
      live = false;
      off();
    };
  }, [run]);
  return { data, error };
}

export function App() {
  const path = usePathname();
  return (
    <>
      <AutoRefresh />
      {path.startsWith("/board/spec") ? <SpecPage /> : <BoardPage />}
    </>
  );
}

type CanvasData = {
  board: Board & { is_inbox: boolean };
  boards: BoardSummary[];
  items: BoardItem[];
  references: ReferenceView[];
  clusters: ClusterWithMembers[];
  clustering: boolean;
};

async function loadCanvas(): Promise<CanvasData> {
  const board = currentBoard();
  try {
    const data = await api<CanvasData>(`/ui/api/canvas${board ? `?board=${encodeURIComponent(board)}` : ""}`);
    setBoards(data.boards);
    return data;
  } catch (err) {
    if (board && err instanceof Error && /no such board/.test(err.message)) {
      setCurrentBoard(null); // deleted elsewhere: back to the Inbox
    }
    throw err;
  }
}

function BoardPage() {
  const params = useSearchParams();
  const [boardKey, setBoardKey] = useState(currentBoard());
  useEffect(() => onRefresh(() => setBoardKey(currentBoard())), []);
  const { data, error } = useLive(loadCanvas, [boardKey]);
  if (!data) return <Placeholder error={error} />;
  return (
    <div className="flex h-dvh flex-col">
      <BoardWorkspace
        key={data.board.id}
        board={data.board}
        items={data.items}
        references={data.references}
        clusters={data.clusters}
        clustering={data.clustering}
        initialView={params.get("view") === "grid" ? "grid" : "canvas"}
      />
    </div>
  );
}

type SpecData = Omit<React.ComponentProps<typeof SpecEditor>, "personalGeneration"> & {
  key: string;
  generationModels: { id: string; label: string }[];
  defaultModel: string | null;
};

function SpecPage() {
  const [model, setModel] = useState(savedMarkdownModel);
  const params = useSearchParams();
  const c = params.get("c") ?? "";
  const v = params.get("v") ?? "";
  const { data, error } = useLive(async () => {
    const q = new URLSearchParams({ c, v });
    const board = currentBoard();
    if (board) q.set("board", board);
    return api<SpecData>(`/ui/api/spec-page?${q}`);
  }, [c, v]);
  if (!data) return <Placeholder error={error} />;
  const { key, generationModels, defaultModel, ...props } = data;
  return (
    <div className="flex h-dvh flex-col">
      <SpecEditor
        key={key}
        {...props}
        personalGeneration={{
          models: generationModels,
          defaultModel,
          model,
          select: (choice) => {
            setModel(choice);
            rememberMarkdownModel(choice);
          },
          generate: (clusterIds, fresh) => action("generateSpec", props.boardId, clusterIds, props.scope?.id, fresh, model),
          rewrite: (section) => action("regenerateSection", props.boardId, section, props.scope?.id, model),
        }}
      />
    </div>
  );
}

function Placeholder({ error }: { error: string | null }) {
  return (
    <div className="flex h-dvh items-center justify-center p-8 text-center text-sm text-foreground/60">
      {error ? (
        <p>
          {error}
          <br />
          <a href="/ui/board" className="underline">
            Try again
          </a>
        </p>
      ) : (
        "Loading your board…"
      )}
    </div>
  );
}
