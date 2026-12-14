// The board page: saved images by board, clusters, design.md per board or cluster, one image's
// DESIGN.md, and the job panel. Uses api() and flash() from app.js (loaded after this file, called
// only once the page is up). Everything is built with DOM calls: no HTML strings, nothing from a
// saved page is ever parsed as markup.
"use strict";

const JCBoard = (() => {
  const el = (tag, props = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") node.className = v;
      else if (k === "on") for (const [ev, fn] of Object.entries(v)) node.addEventListener(ev, fn);
      else if (k in node) node[k] = v;
      else node.setAttribute(k, v);
    }
    for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) node.append(c);
    return node;
  };
  const q = (sel) => document.querySelector(sel);

  const state = {
    boards: [],
    boardId: null,
    board: null,
    filter: null, // cluster id shown, or null for all
    detail: null, // {type: "image", id} | {type: "spec", clusterId}
    jobs: [],
    timer: null,
    events: null, // EventSource on /ui/api/events: captures and finished jobs show at once
    live: false, // the event stream is open (polling then slows down)
    watching: null, // job we stream into the side panel: {kind, board_id?, reference_id?}
  };

  // ---------- loading ----------

  async function load() {
    const data = await api("/ui/api/boards");
    state.boards = data.boards;
    if (!state.boardId || !state.boards.some((b) => b.id === state.boardId)) {
      state.boardId = (state.boards[0] || {}).id || null;
    }
    renderBoards();
    await loadBoard();
    await loadJobs();
    start();
    listen();
  }

  // Live view: a capture or a finished job reloads what it touches (debounced: a batch is one reload).
  function listen() {
    if (state.events || typeof EventSource === "undefined") return;
    const es = new EventSource("/ui/api/events", { withCredentials: true });
    state.events = es;
    let pending = null;
    const later = (fn) => {
      clearTimeout(pending);
      pending = setTimeout(() => fn().catch(() => {}), 250);
    };
    es.onopen = () => { state.live = true; };
    es.onerror = () => { state.live = false; }; // the browser reconnects by itself (retry: 3 s)
    es.addEventListener("image.saved", () => later(refreshCounts));
    es.addEventListener("job.finished", () => later(loadJobs));
  }

  async function loadBoard() {
    if (!state.boardId) {
      state.board = null;
      renderMain();
      return;
    }
    state.board = await api(`/ui/api/boards/${state.boardId}`);
    if (state.filter && !state.board.clusters.some((c) => c.id === state.filter)) state.filter = null;
    renderMain();
  }

  async function loadJobs() {
    const data = await api("/ui/api/jobs");
    const before = new Map(state.jobs.map((j) => [j.id, j.status]));
    state.jobs = data.jobs;
    renderJobs(data.counts);
    renderModel(data.model);
    // A job of this board finished since the last look: show its result.
    const finished = state.jobs.some((j) => before.has(j.id) && before.get(j.id) !== j.status &&
      (j.board_id === state.boardId || (state.board && state.board.images.some((i) => i.id === j.reference_id))));
    if (finished) {
      await loadBoard();
      if (state.detail) await openDetail(state.detail, true);
    }
    streamWatched();
  }

  // Every 1.5 s while jobs are open (a design.md streams in), else every 6 s (a capture arrived).
  function start() {
    stop();
    let tick = 0;
    state.timer = setInterval(() => {
      tick += 1;
      const busy = state.jobs.some((j) => j.status === "pending" || j.status === "running");
      const every = state.live ? 20 : 4; // with the live stream open, polls are only a safety net
      if (busy || tick % every === 0) loadJobs().catch(() => {});
      if (!busy && tick % every === 0) refreshCounts().catch(() => {});
    }, 1500);
  }

  // New captures: the board list's counts change; reload the board if it is the one shown.
  async function refreshCounts() {
    const data = await api("/ui/api/boards");
    const sig = (bs) => bs.map((b) => `${b.id}:${b.image_count}:${b.name}`).join(",");
    if (sig(data.boards) === sig(state.boards)) return;
    state.boards = data.boards;
    renderBoards();
    await loadBoard();
  }

  function stop() {
    clearInterval(state.timer);
  }

  // ---------- boards list ----------

  function renderBoards() {
    const list = q("#board-list");
    list.replaceChildren();
    for (const b of state.boards) {
      const item = el("li", { class: b.id === state.boardId ? "board current" : "board" },
        el("button", {
          type: "button", class: "board-name",
          on: { click: () => { state.boardId = b.id; state.filter = null; closeDetail(); renderBoards(); loadBoard(); } },
        }, b.name, el("span", { class: "count" }, String(b.image_count))));
      // Drop an image card here to move it to this board.
      item.addEventListener("dragover", (e) => { e.preventDefault(); item.classList.add("drop"); });
      item.addEventListener("dragleave", () => item.classList.remove("drop"));
      item.addEventListener("drop", async (e) => {
        e.preventDefault();
        item.classList.remove("drop");
        const id = e.dataTransfer.getData("text/x-justcreate-image");
        if (!id || b.id === state.boardId) return;
        await act(`/ui/api/images/${id}/move`, { board_id: b.id }, `Moved to ${b.name}.`);
        await load();
      });
      list.append(item);
    }
  }

  // ---------- main area ----------

  function renderMain() {
    const head = q("#board-head");
    const grid = q("#grid");
    const chips = q("#clusters");
    head.replaceChildren();
    grid.replaceChildren();
    chips.replaceChildren();
    const data = state.board;
    if (!data) {
      grid.append(el("p", { class: "muted" }, "No boards yet."));
      return;
    }
    const b = data.board;
    const specOpen = jobFor({ kind: "spec", board_id: b.id });
    const clusterOpen = jobFor({ kind: "cluster", board_id: b.id });
    head.append(
      el("h2", {}, b.name),
      el("span", { class: "muted" }, `${data.images.length} images${b.clustered_at ? "" : " · not clustered yet"}`),
      el("div", { class: "actions" },
        el("button", { type: "button", textContent: specOpen ? "Writing design.md…" : "Generate design.md", disabled: !!specOpen || !data.images.length, class: "primary",
          on: { click: () => generateSpec(null) } }),
        el("button", { type: "button", textContent: clusterOpen ? "Clustering…" : "Re-cluster", disabled: !!clusterOpen || data.images.length < 2,
          on: { click: () => act(`/ui/api/boards/${b.id}/cluster`, {}, "Clustering queued.").then(loadJobs) } }),
        data.specs.length ? el("button", { type: "button", textContent: "Latest design.md",
          on: { click: () => openDetail({ type: "spec", clusterId: null }) } }) : null,
        el("a", { class: "button", href: `/ui/api/boards/${b.id}/export`, textContent: "Export .zip",
          on: { click: exportBoard } }),
        b.is_inbox ? null : el("button", { type: "button", textContent: "Rename", on: { click: renameBoard } }),
        b.is_inbox ? null : el("button", { type: "button", textContent: "Delete", class: "quiet", on: { click: deleteBoard } }),
      ),
    );

    if (data.clusters.length) {
      chips.append(el("button", { type: "button", class: state.filter ? "chip" : "chip on", textContent: "All",
        on: { click: () => { state.filter = null; renderMain(); } } }));
      for (const c of data.clusters.filter((c) => c.status !== "rejected")) {
        chips.append(el("span", { class: `chip-group ${c.status}` },
          el("button", { type: "button", class: state.filter === c.id ? "chip on" : "chip",
            title: c.summary || "", on: { click: () => { state.filter = c.id; renderMain(); } } },
            c.name, el("span", { class: "count" }, String(c.image_ids.length))),
          el("button", { type: "button", class: "mini", title: "design.md for this cluster", textContent: "design.md",
            on: { click: () => generateSpec(c.id) } }),
          c.status === "accepted" ? null : el("button", { type: "button", class: "mini", title: "Keep this cluster", textContent: "✓",
            on: { click: () => setCluster(c.id, { status: "accepted" }) } }),
          el("button", { type: "button", class: "mini", title: "Not a group: hide it", textContent: "✕",
            on: { click: () => setCluster(c.id, { status: "rejected" }) } }),
        ));
      }
    }

    const shown = state.filter
      ? data.clusters.find((c) => c.id === state.filter).image_ids.map((id) => data.images.find((i) => i.id === id)).filter(Boolean)
      : data.images;
    if (!shown.length) {
      grid.append(el("p", { class: "muted empty-grid" },
        "Nothing saved here yet. Save images with the browser extension (Save to: Desktop app)."));
    }
    for (const img of shown) grid.append(card(img));
  }

  function card(img) {
    const analysing = jobFor({ kind: "analyze", reference_id: img.id });
    const node = el("figure", { class: "card", draggable: true, tabIndex: 0, title: img.title || "",
      on: {
        click: () => openDetail({ type: "image", id: img.id }),
        keydown: (e) => { if (e.key === "Enter") openDetail({ type: "image", id: img.id }); },
        dragstart: (e) => { e.dataTransfer.setData("text/x-justcreate-image", img.id); e.dataTransfer.effectAllowed = "move"; },
      } },
      el("img", { src: `/ui/img/${img.id}`, alt: img.title || img.caption || "Saved image", loading: "lazy" }),
      el("figcaption", {},
        el("span", { class: "caption" }, img.caption || img.title || (analysing ? "Analysing…" : "Not analysed yet")),
        el("span", { class: "swatches" }, img.palette.map((hex) => {
          const s = el("i", { title: hex });
          s.style.background = hex; // CSSOM, allowed under the page's CSP
          return s;
        })),
        img.has_design ? el("span", { class: "badge" }, "DESIGN.md") : null,
      ));
    if (analysing) node.classList.add("busy");
    return node;
  }

  // ---------- side panel ----------

  async function openDetail(detail, quiet = false) {
    state.detail = detail;
    const panel = q("#detail");
    panel.hidden = false;
    if (detail.type === "image") {
      const d = await api(`/ui/api/images/${detail.id}`);
      state.watching = { kind: "design", reference_id: detail.id };
      renderImage(d);
    } else {
      const d = await api(`/ui/api/boards/${state.boardId}/spec${detail.clusterId ? `?cluster_id=${encodeURIComponent(detail.clusterId)}` : ""}`);
      state.watching = { kind: "spec", board_id: state.boardId };
      renderSpec(d.spec, detail.clusterId);
    }
    if (!quiet) panel.scrollTop = 0;
    streamWatched();
  }

  function closeDetail() {
    state.detail = null;
    state.watching = null;
    q("#detail").hidden = true;
  }

  function renderImage(d) {
    const panel = q("#detail-body");
    panel.replaceChildren();
    const a = d.analysis;
    const m = a && a.measured;
    const writing = jobFor({ kind: "design", reference_id: d.image.id });
    panel.append(...[
      el("img", { class: "big", src: `/ui/img/${d.image.id}?full=1`, alt: d.image.page_title || "Saved image" }),
      el("h3", {}, d.image.page_title || d.image.alt_text || "Saved image"),
      a && a.caption ? el("p", { class: "muted" }, a.caption) : null,
      d.image.page_url ? el("p", { class: "muted small" }, d.image.page_url) : null,
      a && a.summary ? el("p", {}, a.summary) : null,
      a && a.tags && a.tags.length ? el("p", { class: "tags" }, a.tags.map((t) => el("span", { class: "tag" }, t))) : null,
      m && m.colors ? el("div", { class: "measured" },
        el("h4", {}, `Measured colours (${m.source === "dom" ? "from the page" : "from pixels"})`),
        el("ul", { class: "roles" }, Object.entries(m.colors).map(([role, hex]) => {
          const s = el("i");
          s.style.background = hex;
          return el("li", {}, s, el("span", {}, role), el("code", {}, hex));
        }))) : null,
      m && m.fonts && Object.keys(m.fonts).length ? el("div", { class: "measured" },
        el("h4", {}, "Measured fonts"),
        el("ul", { class: "plain" }, Object.entries(m.fonts).map(([role, f]) => el("li", {},
          el("strong", {}, role + ": "),
          f.family || (f.similar_to && f.similar_to.length ? `similar to ${f.similar_to.join(", ")}` : f.category || "unknown"),
          f.size ? ` · ${f.size}px` : "", f.weight ? ` · ${f.weight}` : "")))) : null,
      el("div", { class: "actions" },
        el("button", { type: "button", class: "primary", disabled: !!writing,
          textContent: writing ? "Writing DESIGN.md…" : d.design ? "Write again" : "Write DESIGN.md",
          on: { click: () => act(`/ui/api/images/${d.image.id}/design`, { fresh: !!d.design }, "DESIGN.md queued.").then(loadJobs) } }),
        el("select", { title: "Move to board", on: { change: async (e) => {
          if (!e.target.value) return;
          await act(`/ui/api/images/${d.image.id}/move`, { board_id: e.target.value }, "Moved.");
          closeDetail();
          await load();
        } } }, el("option", { value: "" }, "Move to…"),
          state.boards.filter((b) => b.id !== d.image.board_id).map((b) => el("option", { value: b.id }, b.name))),
        el("button", { type: "button", class: "quiet", textContent: "Delete image", on: { click: async () => {
          if (!window.confirm("Delete this image from JustCreate?")) return;
          await act(`/ui/api/images/${d.image.id}/delete`, {}, "Deleted.");
          closeDetail();
          await load();
        } } }),
      ),
      el("pre", { id: "stream", class: "doc", hidden: !(d.design || writing), textContent: d.design ? d.design.markdown : "" }),
      d.design ? docTools(d.design.markdown, "DESIGN.md", `${d.design.kind === "draft" ? "Draft from measured values" : "Written by"} ${d.design.model}${d.design.fallback_from ? " (fine-tuned model failed; fallback)" : ""}`) : null,
    ].filter(Boolean));
  }

  function renderSpec(spec, clusterId) {
    const panel = q("#detail-body");
    panel.replaceChildren();
    const cluster = clusterId && state.board.clusters.find((c) => c.id === clusterId);
    const writing = jobFor({ kind: "spec", board_id: state.boardId });
    panel.append(...[
      el("h3", {}, cluster ? `design.md · ${cluster.name}` : `design.md · ${state.board.board.name}`),
      el("div", { class: "actions" },
        el("button", { type: "button", class: "primary", disabled: !!writing,
          textContent: writing ? "Writing…" : spec ? "Regenerate" : "Generate",
          on: { click: () => generateSpec(clusterId || null, !!spec) } })),
      el("pre", { id: "stream", class: "doc", hidden: !(spec || writing), textContent: spec ? spec.markdown : "" }),
      spec ? docTools(spec.markdown, "design.md", `Version ${spec.version}`) : null,
      !spec && !writing ? el("p", { class: "muted" }, "No design.md yet.") : null,
    ].filter(Boolean));
  }

  function docTools(markdown, filename, note) {
    return el("p", { class: "row doc-tools" },
      el("span", { class: "muted small" }, note),
      el("button", { type: "button", textContent: "Copy", on: { click: async () => {
        await navigator.clipboard.writeText(markdown);
        flash("Copied.");
      } } }),
      el("button", { type: "button", textContent: "Download", on: { click: () => {
        const url = URL.createObjectURL(new Blob([markdown], { type: "text/markdown" }));
        el("a", { href: url, download: filename }).click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } } }));
  }

  // The job the side panel shows, while it runs: its text so far (streamed from the model).
  function streamWatched() {
    if (!state.watching) return;
    const job = jobFor(state.watching);
    const pre = q("#stream");
    if (!job || !pre) return;
    pre.hidden = false;
    if (job.partial) pre.textContent = job.partial;
    else if (job.status === "pending") pre.textContent = "Waiting for its turn…";
    else if (!pre.textContent || pre.textContent === "Waiting for its turn…") pre.textContent = "Writing…";
  }

  // ---------- jobs ----------

  function jobFor(match) {
    return state.jobs.find((j) => (j.status === "pending" || j.status === "running") && j.kind === match.kind &&
      (match.board_id === undefined || j.board_id === match.board_id) &&
      (match.reference_id === undefined || j.reference_id === match.reference_id));
  }

  const KIND = { analyze: "Analyse image", cluster: "Cluster board", spec: "design.md", design: "Image DESIGN.md", embed: "Embed" };

  // The fine-tuned model's endpoint: say so while it starts instead of looking stuck.
  const MODEL_STATE = {
    warming: "Fine-tuned model warming up: a sleeping endpoint takes a few minutes to start. Jobs wait and run once it is up.",
    down: "Fine-tuned model not answering: the fallback model writes for now.",
    limited: "Daily limit reached on the fine-tuned model",
  };
  function renderModel(model) {
    const box = q("#model-status");
    if (!box) return;
    let text = model && MODEL_STATE[model.state];
    if (text && model.state === "limited") {
      const at = model.resets_at ? new Date(model.resets_at * 1000) : null;
      text += at ? `: resets at ${at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : "";
      text += ". The fallback model writes until then, or jobs wait.";
    }
    box.hidden = !text;
    box.textContent = text || "";
    box.title = (model && model.detail) || "";
  }

  function renderJobs(counts) {
    q("#job-counts").textContent = `${counts.running} running · ${counts.pending} waiting · ${counts.failed} failed`;
    const list = q("#job-list");
    list.replaceChildren();
    const shown = state.jobs.slice(0, 25);
    if (!shown.length) list.append(el("li", { class: "muted" }, "No jobs yet."));
    for (const j of shown) {
      list.append(el("li", { class: `job ${j.status}` },
        el("span", { class: "status" }, j.status),
        el("span", {}, KIND[j.kind] || j.kind),
        el("span", { class: "muted small" }, `${(j.updated_at || "").replace("T", " ").slice(5, 16)}${j.attempts > 1 ? ` · try ${j.attempts}` : ""}`),
        j.error ? el("span", { class: j.status === "failed" ? "error small" : "muted small", title: j.error },
          j.error.slice(0, 90)) : null,
        j.status === "failed" ? el("button", { type: "button", class: "mini", textContent: "Retry",
          on: { click: () => act(`/ui/api/jobs/${j.id}/retry`, {}, "Queued again.").then(loadJobs) } }) : null,
      ));
    }
    // Buttons and cards follow job state (Writing… / Analysing…): re-drawn only when that changes.
    const open = state.jobs.filter((j) => j.status === "pending" || j.status === "running")
      .map((j) => `${j.kind}:${j.board_id}:${j.reference_id}`).join(",");
    if (state.board && open !== state.openSig) renderMain();
    state.openSig = open;
  }

  // ---------- actions ----------

  async function act(path, body, ok) {
    try {
      const res = await api(path, body);
      if (res.status === "already-queued") flash("Already queued.");
      else if (ok) flash(ok);
      return res;
    } catch (err) {
      flash(err.message, true);
      throw err;
    }
  }

  async function generateSpec(clusterId, fresh = false) {
    const body = clusterId ? { cluster_id: clusterId } : {};
    if (fresh) body.fresh = true;
    await act(`/ui/api/boards/${state.boardId}/spec`, body, "design.md queued.");
    await loadJobs();
    await openDetail({ type: "spec", clusterId });
  }

  async function setCluster(id, values) {
    await act(`/ui/api/clusters/${id}`, values);
    await loadBoard();
  }

  async function exportBoard(e) {
    // A plain link would go without the X-JustCreate-UI header: fetch, then save the file.
    e.preventDefault();
    try {
      const res = await fetch(e.currentTarget.href, { headers: { "X-JustCreate-UI": "1" }, credentials: "same-origin" });
      if (!res.ok) throw new Error(`Export failed (${res.status})`);
      const url = URL.createObjectURL(await res.blob());
      el("a", { href: url, download: `${state.board.board.name}.zip` }).click();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    } catch (err) {
      flash(err.message, true);
    }
  }

  async function renameBoard() {
    const name = window.prompt("Board name", state.board.board.name);
    if (!name) return;
    await act(`/ui/api/boards/${state.boardId}/rename`, { name }, "Renamed.");
    await load();
  }

  async function deleteBoard() {
    if (!window.confirm(`Delete “${state.board.board.name}”? Its images move to the Inbox.`)) return;
    await act(`/ui/api/boards/${state.boardId}/delete`, {}, "Board deleted.");
    state.boardId = null;
    await load();
  }

  function wire() {
    q("#new-board").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = e.target.name;
      if (!input.value.trim()) return;
      const res = await act("/ui/api/boards", { name: input.value }, "Board created.");
      input.value = "";
      state.boardId = res.board.id;
      await load();
    });
    q("#detail-close").addEventListener("click", closeDetail);
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.detail) closeDetail(); });
  }

  document.addEventListener("DOMContentLoaded", wire);
  return { load, stop };
})();
