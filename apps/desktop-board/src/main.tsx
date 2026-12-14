import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { UI_HEADER } from "./api";
import { App } from "./app";
import "./index.css";

// The board's own code calls the web app's routes; here they are the desktop app's local API.
const nativeFetch = window.fetch.bind(window);
window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
  if (typeof input !== "string") return nativeFetch(input, init);
  let url = input;
  const canvas = url.match(/^\/api\/boards\/([^/?]+)\/canvas$/);
  if (canvas) url = `/ui/api/canvas/${canvas[1]}`;
  else if (url.startsWith("/api/references")) url = "/ui/api/library" + url.slice("/api/references".length);
  if (url.startsWith("/ui/api/")) {
    init = { ...init, credentials: "same-origin", headers: { ...UI_HEADER, ...(init?.headers as Record<string, string> | undefined) } };
  }
  return nativeFetch(url, init);
};

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
