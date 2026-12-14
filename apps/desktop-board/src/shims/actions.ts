// apps/web lib/actions.ts, on the desktop app: the open board stands in for the web app's one board.
import { currentBoard, strict } from "../api";

export interface ReferenceEdit {
  title?: string | null;
  note?: string | null;
  description?: string | null;
  labels?: string[];
}

export const renameBoard = (name: string) => strict<void>("renameBoard", currentBoard(), name);
export const addReferencesToBoard = (referenceIds: string[]) => strict<void>("addReferencesToBoard", currentBoard(), referenceIds);
export const removeFromBoard = (referenceId: string) => strict<void>("removeFromBoard", currentBoard(), referenceId);
export const updateReference = (referenceId: string, edit: ReferenceEdit) => strict<void>("updateReference", referenceId, edit);
export const deleteReference = (referenceId: string) => strict<void>("deleteReference", referenceId);
