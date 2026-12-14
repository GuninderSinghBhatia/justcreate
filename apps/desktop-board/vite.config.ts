/**
 * The web app's board (apps/web: canvas, grid, clusters, design.md) built as a static page for the
 * desktop app, served by worker/ui_canvas.py at /ui/board. The board's own components are used as
 * they are; what needs the web server (Supabase, server actions, next/*) is swapped for the shims in
 * src/shims, which call the desktop app's local API instead.
 */
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));
const shim = (name: string) => here(`./src/shims/${name}`);
const exact = (name: string, file: string) => ({ find: new RegExp(`^${name.replace(/[/.]/g, "\\$&")}$`), replacement: shim(file) });

export default defineConfig({
  base: "/ui/board/",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: [
      exact("@/lib/actions", "actions.ts"),
      exact("@/lib/cluster-actions", "cluster-actions.ts"),
      exact("@/lib/spec-actions", "spec-actions.ts"),
      exact("@/lib/upload", "upload.ts"),
      exact("@/lib/references", "references.ts"),
      exact("@/components/site-header", "site-header.tsx"),
      exact("@/components/image-design-panel", "image-design-panel.tsx"),
      exact("@/components/auto-refresh", "auto-refresh.tsx"),
      exact("next/navigation", "navigation.ts"),
      exact("next/link", "link.tsx"),
      exact("next/dynamic", "dynamic.tsx"),
      exact("next/cache", "cache.ts"),
      exact("server-only", "cache.ts"),
      { find: /^@\//, replacement: here("../web/src/") },
    ],
    dedupe: ["react", "react-dom"],
  },
  // Excalidraw's fonts, served from the app (window.EXCALIDRAW_ASSET_PATH): no CDN, works offline.
  publicDir: here("./public"),
  build: {
    outDir: here("../worker/worker/ui_board_app"),
    emptyOutDir: true,
    chunkSizeWarningLimit: 4000,
  },
  server: {
    port: 3200,
    // Against a running desktop app: DESKTOP_URL=http://127.0.0.1:<port> npm run dev
    proxy: { "/ui/api": process.env.DESKTOP_URL ?? "http://127.0.0.1:8765", "/ui/img": process.env.DESKTOP_URL ?? "http://127.0.0.1:8765" },
  },
});
