// Before first paint (no inline scripts under the page's CSP): the saved canvas colour, as the web
// app's layout does, and where Excalidraw finds its fonts (this app, not a CDN).
try { var p = localStorage.getItem("justcreate:canvas-paper"); if (p) document.documentElement.dataset.paper = p; } catch (e) {}
// Absolute: Excalidraw builds font URLs with new URL(file, base), which needs a full base URL.
window.EXCALIDRAW_ASSET_PATH = location.origin + "/ui/board/";
