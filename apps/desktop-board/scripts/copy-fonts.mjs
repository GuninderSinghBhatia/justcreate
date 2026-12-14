// Excalidraw's fonts into public/fonts (served at /ui/board/fonts: window.EXCALIDRAW_ASSET_PATH).
import { cpSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, parse } from "node:path";
import { fileURLToPath } from "node:url";

// The package's root: up from its entry file to the folder with its package.json ("exports" hides it).
let dir = dirname(createRequire(import.meta.url).resolve("@excalidraw/excalidraw"));
while (!existsSync(join(dir, "package.json")) && dir !== parse(dir).root) dir = dirname(dir);
const fonts = join(dir, "dist", "prod", "fonts");
if (!existsSync(fonts)) throw new Error(`no Excalidraw fonts at ${fonts}`);
cpSync(fonts, fileURLToPath(new URL("../public/fonts", import.meta.url)), { recursive: true });
console.log("Excalidraw fonts copied");
