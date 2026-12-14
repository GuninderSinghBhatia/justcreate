// apps/web lib/upload.ts: dropped or pasted images go to the desktop app's library, on the open board.
import type { Reference } from "@justcreate/shared";
import { api, currentBoard } from "../api";

export async function uploadImages(files: File[]): Promise<Reference[]> {
  const images = files.filter((f) => f.type.startsWith("image/"));
  const saved: Reference[] = [];
  const failed: string[] = [];
  for (const file of images) {
    try {
      const params = new URLSearchParams({ name: file.name.replace(/\.[^.]+$/, "") });
      const board = currentBoard();
      if (board) params.set("board", board);
      const { reference } = await api<{ reference: Reference }>(`/ui/api/upload?${params}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: file,
      });
      saved.push(reference);
    } catch (err) {
      failed.push(err instanceof Error ? err.message : "Upload failed");
    }
  }
  if (failed.length) {
    const what = failed.length === images.length ? "Upload failed" : `${saved.length} saved, ${failed.length} failed`;
    throw Object.assign(new Error(`${what}: ${failed[0]}`), { saved });
  }
  return saved;
}
