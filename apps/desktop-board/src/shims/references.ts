// apps/web lib/references.ts: the types and helpers client components use (the rest is server code).
import type { Analysis, Reference } from "@justcreate/shared";

export interface ReferenceView extends Reference {
  imageUrl?: string;
  fileUrl?: string;
  analysis?: (Pick<Analysis, "caption" | "tags" | "palette" | "mood" | "components" | "effects" | "fonts"> & {
    styles?: { key: string; name: string; score: number }[] | null;
  }) | null;
}

export function webLink(url: string | null | undefined) {
  return url && /^https?:\/\//i.test(url) ? url : null;
}
