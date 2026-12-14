// apps/web lib/spec-actions.ts, run by the desktop app (no monthly limit: it uses your own keys).
import { action } from "../api";

export const generateSpec = (boardId: string, clusterIds: string[], clusterId?: string, fresh = false) =>
  action<string>("generateSpec", boardId, clusterIds, clusterId, fresh);
export const regenerateSection = (boardId: string, section: string, clusterId?: string) =>
  action<string>("regenerateSection", boardId, section, clusterId);
export const saveSpecEdit = (boardId: string, markdown: string, clusterId?: string) =>
  action<number>("saveSpecEdit", boardId, markdown, clusterId);
