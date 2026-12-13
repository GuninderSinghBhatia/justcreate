// The Tools tab: Color Tool and Font Tool on any image (worker/tools.py through /ui/api/tools/*).
// Drop, paste or pick an image. Click it for the exact pixel (eyedropper), drag to pick a region,
// then "Colors" or "Find font" measure the region (or the whole image). Every value is set as text.
"use strict";

const JCTools = (() => {
  const $ = (sel) => document.querySelector(sel);
  let image = null; // {b64, width, height}
  let region = null; // [x0, y0, x1, y1] in image px
  let colors = null; // last Color Tool result
  let checker = []; // two hex values for the contrast checker
  let bound = false;

  async function call(name, body, raw = false) {
    const res = await fetch(`/ui/api/tools/${name}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-JustCreate-UI": "1", "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (raw && res.ok) return res;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || `Request failed (${res.status})`);
    return data;
  }

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "style") Object.assign(node.style, v);
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node[k] = v;
    }
    node.append(...children.filter((c) => c !== null && c !== undefined));
    return node;
  }

  const HEX = /^#[0-9a-f]{6}$/i;
  function swatch(hex, onclick) {
    const s = el("button", { type: "button", className: "sw", title: `${hex}: click to use in the contrast checker` });
    if (HEX.test(hex)) s.style.background = hex;
    s.addEventListener("click", onclick || (() => addToChecker(hex)));
    return s;
  }

  // ---------- colour maths for the eyedropper (same formulas as tools.py) ----------

  const hex2 = (n) => n.toString(16).padStart(2, "0");
  const toHex = (r, g, b) => `#${hex2(r)}${hex2(g)}${hex2(b)}`;
  function hsl(r, g, b) {
    r /= 255; g /= 255; b /= 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2;
    if (max === min) return [0, 0, Math.round(l * 100)];
    const d = max - min, s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    const h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
    return [Math.round(h * 60), Math.round(s * 100), Math.round(l * 100)];
  }
  function oklch(r, g, b) {
    const lin = (c) => ((c /= 255) <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
    const [R, G, B] = [lin(r), lin(g), lin(b)];
    const l = Math.cbrt(0.4122214708 * R + 0.5363325363 * G + 0.0514459929 * B);
    const m = Math.cbrt(0.2119034982 * R + 0.6806995451 * G + 0.1073969566 * B);
    const s = Math.cbrt(0.0883024619 * R + 0.2817188376 * G + 0.6299787005 * B);
    const L = 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
    const A = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s;
    const Bb = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
    const C = Math.hypot(A, Bb);
    const h = C > 1e-4 ? ((Math.atan2(Bb, A) * 180) / Math.PI + 360) % 360 : 0;
    return `oklch(${(L * 100).toFixed(1)}% ${C.toFixed(3)} ${h.toFixed(1)})`;
  }
  function luminance(hex) {
    const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  }
  function ratio(a, b) {
    const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p);
    return (x + 0.05) / (y + 0.05);
  }
  const grade = (r) => (r >= 7 ? "AAA" : r >= 4.5 ? "AA" : r >= 3 ? "AA large" : "fail");

  // ---------- image in ----------

  function readFile(file) {
    if (!file || !file.type.startsWith("image/")) return;
    // createImageBitmap, not <img src="data:…">: the page's CSP (img-src 'self') blocks data: images.
    const reader = new FileReader();
    reader.onload = () => {
      const url = String(reader.result);
      createImageBitmap(file).then((img) => {
        const canvas = $("#tool-canvas");
        canvas.width = img.width;
        canvas.height = img.height;
        canvas.getContext("2d", { willReadFrequently: true }).drawImage(img, 0, 0);
        image = { b64: url.slice(url.indexOf(",") + 1), width: img.width, height: img.height };
        img.close();
        region = null;
        $("#tool-stage").hidden = false;
        $("#tool-drop").classList.add("small");
        clearBoxes();
        drawRegion();
        $("#tool-results").replaceChildren();
        $("#tool-pick").replaceChildren(el("span", { className: "muted" }, "Click the image for a pixel's exact colour, drag to pick a region."));
      }).catch(() => flash("Couldn't read that image.", true));
    };
    reader.readAsDataURL(file);
  }

  // ---------- canvas: eyedropper and region ----------

  function imagePoint(e) {
    const canvas = $("#tool-canvas");
    const r = canvas.getBoundingClientRect();
    return [
      Math.max(0, Math.min(image.width - 1, Math.floor(((e.clientX - r.left) / r.width) * image.width))),
      Math.max(0, Math.min(image.height - 1, Math.floor(((e.clientY - r.top) / r.height) * image.height))),
    ];
  }

  function showPixel(x, y) {
    const [r, g, b] = $("#tool-canvas").getContext("2d", { willReadFrequently: true }).getImageData(x, y, 1, 1).data;
    const hex = toHex(r, g, b);
    const [h, s, l] = hsl(r, g, b);
    $("#tool-pick").replaceChildren(
      swatch(hex),
      el("code", {}, hex),
      el("span", { className: "muted" }, `rgb(${r} ${g} ${b}) · hsl(${h} ${s}% ${l}%) · ${oklch(r, g, b)} · at ${x}, ${y}`),
      el("button", { type: "button", onclick: () => navigator.clipboard?.writeText(hex) }, "Copy"),
    );
  }

  function drawRegion() {
    const box = $("#tool-region");
    if (!region || !image) return (box.hidden = true);
    const [x0, y0, x1, y1] = region;
    Object.assign(box.style, {
      left: `${(x0 / image.width) * 100}%`, top: `${(y0 / image.height) * 100}%`,
      width: `${((x1 - x0) / image.width) * 100}%`, height: `${((y1 - y0) / image.height) * 100}%`,
    });
    box.hidden = false;
    $("#tool-region-label").textContent = `Region ${x0}, ${y0} → ${x1}, ${y1}`;
  }

  function bindCanvas() {
    const canvas = $("#tool-canvas");
    let start = null;
    canvas.addEventListener("mousedown", (e) => {
      if (!image) return;
      e.preventDefault();
      start = imagePoint(e);
    });
    window.addEventListener("mousemove", (e) => {
      if (!start || !image) return;
      const [x, y] = imagePoint(e);
      if (Math.abs(x - start[0]) > 3 || Math.abs(y - start[1]) > 3) {
        region = [Math.min(x, start[0]), Math.min(y, start[1]), Math.max(x, start[0]), Math.max(y, start[1])];
        drawRegion();
      }
    });
    window.addEventListener("mouseup", (e) => {
      if (!start || !image) return;
      const [x, y] = imagePoint(e);
      if (Math.abs(x - start[0]) <= 3 && Math.abs(y - start[1]) <= 3) showPixel(x, y);
      start = null;
    });
  }

  // ---------- results ----------

  function clearBoxes() {
    $("#tool-boxes").replaceChildren();
  }

  function addToChecker(hex) {
    checker = [...checker, hex].slice(-2);
    renderChecker();
  }

  function renderChecker() {
    const out = $("#tool-checker");
    if (!out) return;
    if (checker.length < 2) {
      out.replaceChildren(el("span", { className: "muted" }, "Click two swatches to check their contrast."), ...checker.map((h) => swatch(h)));
      return;
    }
    const [a, b] = checker;
    const r = ratio(a, b);
    const sample = el("span", { className: "contrast-sample", style: { background: b, color: a } }, "Aa Sample text");
    out.replaceChildren(swatch(a), swatch(b), sample, el("strong", {}, `${r.toFixed(2)}:1`),
      el("span", { className: grade(r) === "fail" ? "warn" : "good-text" }, grade(r)),
      el("span", { className: "muted" }, `normal text ${r >= 4.5 ? "AA ✓" : "AA ✗"} · large text ${r >= 3 ? "AA ✓" : "AA ✗"} · ${r >= 7 ? "AAA ✓" : "AAA ✗"}`));
  }

  function renderColors(r) {
    colors = r;
    checker = [];
    const roles = el("div", { className: "tool-list" });
    for (const [role, hex] of Object.entries(r.roles)) roles.append(el("div", { className: "tool-row" }, swatch(hex), el("code", {}, hex), el("span", { className: "muted" }, role.replace("_", " "))));
    const palette = el("div", { className: "tool-palette" });
    for (const p of r.palette) {
      palette.append(el("div", { className: "tool-row", title: `hsl(${p.hsl.join(" ")}) · oklch(${p.oklch.join(" ")})` },
        swatch(p.hex), el("code", {}, p.hex), el("span", { className: "muted" }, `${p.pct}%${p.role ? ` · ${p.role}` : ""}`)));
    }
    const contrast = el("div", { className: "tool-list" });
    for (const c of r.contrast) contrast.append(el("div", { className: "tool-row" }, el("span", {}, c.pair.replace("_", " ")), el("code", {}, `${c.ratio}:1`), el("span", { className: c.wcag === "fail" ? "warn" : "good-text" }, c.wcag)));
    const exportRow = el("div", { className: "row" }, ...["css", "tailwind", "json", "ase"].map((fmt) =>
      el("button", { type: "button", onclick: () => download(fmt) }, { css: "CSS variables", tailwind: "Tailwind", json: "JSON tokens", ase: "Adobe .ase" }[fmt])));
    $("#tool-results").replaceChildren(el("article", {},
      el("h2", {}, "Colors"),
      el("p", { className: "muted" }, `${r.mode} · ${r.temperature} · ${r.harmony.join(", ")} · ${r.source === "dom" ? "roles from the page" : "exact pixel values"} · role confidence ${Math.round(r.confidence * 100)}%`),
      el("h3", {}, "Roles"), roles, el("h3", {}, "Palette"), palette,
      el("h3", {}, "Contrast"), contrast,
      el("h3", {}, "Contrast checker"), el("div", { id: "tool-checker", className: "tool-row wrap" }),
      el("h3", {}, "Export"), exportRow));
    renderChecker();
  }

  async function download(fmt) {
    try {
      const res = await call("export", { roles: colors.roles, palette: colors.palette, format: fmt }, true);
      const blob = await res.blob();
      const a = el("a", { href: URL.createObjectURL(blob), download: `colors.${{ tailwind: "js" }[fmt] || fmt}` });
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (err) {
      flash(err.message, true);
    }
  }

  function renderFonts(r) {
    clearBoxes();
    const list = el("div", {});
    if (r.pairing.display || r.pairing.body) list.append(el("p", {}, el("strong", {}, "Pairing: "), `${r.pairing.display || "—"} + ${r.pairing.body || "—"}`));
    for (const role of ["display", "heading", "body", "label", "mono"]) {
      const g = r.roles[role];
      if (!g) continue;
      const cands = (g.candidates || []).map((c) => el("div", { className: "tool-row" },
        el("span", { className: "muted" }, "similar to"),
        c.url && c.url.startsWith("https://fonts.google.com/") ? el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer" }, c.family) : el("span", {}, c.family),
        el("span", { className: "muted" }, `${Math.round(c.score * 100)}%`),
        el("button", { type: "button", onclick: () => navigator.clipboard?.writeText(c.css) }, "Copy CSS")));
      list.append(el("section", { className: "tool-font" },
        el("h3", {}, role),
        el("p", { className: "muted" }, `${g.category} · ~${g.size_px}px · weight ${g.weight}${g.sample ? ` · “${g.sample.slice(0, 50)}”` : ""}`),
        g.family ? el("p", {}, el("strong", {}, g.family), " (from the page)") : null,
        ...(cands.length || g.family ? cands : [el("p", { className: "muted" }, "Not sure enough to suggest a family; the category is all it can tell.")])));
    }
    if (!Object.keys(r.roles).length) list.append(el("p", { className: "muted" }, "No readable text found."));
    const detail = el("p", { id: "tool-line", className: "muted" }, r.lines.length ? "Click a box on the image for that line's guess." : "");
    $("#tool-results").replaceChildren(el("article", {}, el("h2", {}, "Fonts"), detail, list,
      r.disclaimer ? el("p", { className: "muted small" }, "“Similar to”, not identified: a font can't be named from pixels alone.") : null,
      r.stage_b ? null : el("p", { className: "muted small" }, "Font files for the closer match aren't on this computer: the guesses use letter shapes only.")));
    for (const line of r.lines) {
      const [x0, y0, x1, y1] = line.bbox;
      const box = el("button", {
        type: "button", className: `tool-box role-${line.role}`, title: line.text,
        style: { left: `${(x0 / image.width) * 100}%`, top: `${(y0 / image.height) * 100}%`, width: `${((x1 - x0) / image.width) * 100}%`, height: `${((y1 - y0) / image.height) * 100}%` },
        onclick: () => {
          const top = line.candidates.map((c) => c.family).join(", ");
          $("#tool-line").textContent = `“${line.text}” · ${line.role} · ${line.category} · ~${line.size_px}px · weight ${line.weight}${top ? ` · similar to ${top}` : ""}`;
        },
      });
      $("#tool-boxes").append(box);
    }
  }

  async function run(name) {
    if (!image) return flash("Add an image first.", true);
    const button = $(`#tool-run-${name}`);
    button.disabled = true;
    const before = button.textContent;
    button.textContent = name === "font" ? "Reading text…" : "Measuring…";
    try {
      const body = { image: image.b64, ...(region ? { region } : {}) };
      const result = await call(name, body);
      if (name === "color") renderColors(result);
      else renderFonts(result);
    } catch (err) {
      flash(err.message, true);
    } finally {
      button.disabled = false;
      button.textContent = before;
    }
  }

  function bind() {
    if (bound) return;
    bound = true;
    const drop = $("#tool-drop");
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("over"));
    drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); readFile(e.dataTransfer.files[0]); });
    $("#tool-file").addEventListener("change", (e) => readFile(e.target.files[0]));
    document.addEventListener("paste", (e) => {
      if ($("#tools").hidden) return;
      const item = [...(e.clipboardData?.items || [])].find((i) => i.type.startsWith("image/"));
      if (item) readFile(item.getAsFile());
    });
    $("#tool-run-color").addEventListener("click", () => run("color"));
    $("#tool-run-font").addEventListener("click", () => run("font"));
    $("#tool-clear-region").addEventListener("click", () => { region = null; drawRegion(); });
    bindCanvas();
  }

  return { load: async () => bind() };
})();
