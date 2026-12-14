/**
 * One image's own DESIGN.md (written by the fine-tuned model) in the reference drawer. Only the
 * desktop app writes these: its build swaps this file for apps/desktop-board/src/shims/image-design-panel.tsx.
 * The web app has no per-image DESIGN.md, so here it renders nothing.
 */
export function ImageDesignPanel(_props: { referenceId: string }) {
  return null;
}
