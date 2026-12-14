// apps/web lib/cluster-actions.ts, run by the desktop app.
import { action, strict } from "../api";

export const setClusterStatus = (clusterId: string, status: "accepted" | "rejected" | "suggested") =>
  strict<void>("setClusterStatus", clusterId, status);
export const renameCluster = (clusterId: string, name: string) => strict<void>("renameCluster", clusterId, name);
export const mergeClusters = (clusterIds: string[]) => strict<void>("mergeClusters", clusterIds);
export const addClusterMembers = (clusterId: string, referenceIds: string[]) => strict<void>("addClusterMembers", clusterId, referenceIds);
export const removeClusterMember = (clusterId: string, referenceId: string) => strict<void>("removeClusterMember", clusterId, referenceId);
export const deleteCluster = (clusterId: string) => strict<void>("deleteCluster", clusterId);
export const createManualCluster = (boardId: string, name: string, referenceIds: string[]) =>
  strict<void>("createManualCluster", boardId, name, referenceIds);
export const reclusterBoard = (boardId: string) => action<void>("reclusterBoard", boardId);
