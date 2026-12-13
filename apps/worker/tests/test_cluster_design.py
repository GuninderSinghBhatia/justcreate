"""Better clustering (COLOR_FONT_TOOLS.md Part 2): design-feature similarity, UMAP + HDBSCAN
with a stability check, learned blend weights, LLM refinement, the eval harness, and the cluster
job's dry-run plan / re-embedding on the local store."""

import dataclasses

import numpy as np
import pytest
from PIL import Image, ImageDraw

from worker import cluster_eval, features, jobs, refine
from worker.cluster import (
    SIM_WEIGHTS, Suggestion, blend, fit_weights, learn_weights, min_samples_for, pair_labels, pair_rows,
    part_similarities,
    suggest_from_similarity,
)
from worker.features import DesignFeatures, design_features, layout_metrics

PALETTES = {
    "dark": [("#0b0b0f", 0.7), ("#15151c", 0.2), ("#ff4d2e", 0.1)],
    "pastel": [("#fdf6f0", 0.6), ("#f9d5e5", 0.25), ("#a0c4ff", 0.15)],
    "mono": [("#ffffff", 0.8), ("#111111", 0.2)],
}


# ---------- design features ----------

def test_palette_similarity_is_share_weighted_emd():
    same = DesignFeatures(palette=PALETTES["dark"])
    shifted = DesignFeatures(palette=[("#0d0d12", 0.7), ("#17171e", 0.2), ("#ff5030", 0.1)])  # a few ΔE off
    other = DesignFeatures(palette=PALETTES["pastel"])
    reweighted = DesignFeatures(palette=[("#0b0b0f", 0.1), ("#15151c", 0.2), ("#ff4d2e", 0.7)])  # same colours, orange canvas
    sim, mask = features.palette_similarity([same, shifted, other, reweighted, DesignFeatures()])
    assert sim[0, 1] > 0.85 > sim[0, 3] > sim[0, 2]  # near-identical > same colours other shares > another palette
    assert np.allclose(sim, sim.T) and np.allclose(np.diag(sim), 1)
    assert not mask[0, 4] and mask[0, 1]  # no palette: the part drops out for that reference


def test_type_similarity_category_then_families():
    a = DesignFeatures(category="serif", families={"lora", "merriweather"})
    b = DesignFeatures(category="serif", families={"lora", "playfair display"})
    c = DesignFeatures(category="grotesk", families={"inter"})
    d = DesignFeatures(category="serif")
    sim, mask = features.type_similarity([a, b, c, d, DesignFeatures()])
    assert sim[0, 1] > sim[0, 3] > sim[0, 2] == 0  # category + family overlap > category only > nothing
    assert sim[0, 3] == pytest.approx(0.7 + 0.3 * features.UNKNOWN_FAMILY)
    assert not mask[0, 4]


def test_layout_metrics_on_plain_busy_and_dark_pictures():
    blank = Image.new("RGB", (400, 300), (255, 255, 255))
    busy = Image.fromarray(np.random.default_rng(0).integers(0, 255, (300, 400, 3), dtype=np.uint8))
    dark = Image.new("RGB", (400, 300), (12, 12, 16))
    ImageDraw.Draw(dark).rectangle((40, 40, 200, 80), fill=(240, 240, 240))
    b, n, d = layout_metrics(blank), layout_metrics(busy), layout_metrics(dark)
    assert b["whitespace"] == 1.0 and b["ink"] == 0.0 and b["edges"] == 0.0 and not b["dark"]
    assert n["edges"] > 0.5 and n["whitespace"] < 0.1
    assert d["dark"] and 0 < d["ink"] < 0.2 and d["whitespace"] > 0.7
    lay, _ = features.layout_similarity([design_features(None, None, x) for x in (b, b, n, d)])
    assert lay[0, 1] == 1 and lay[0, 2] < lay[0, 1] and lay[0, 3] < 0.6  # dark vs light canvas counts


def test_design_features_from_a_stored_analysis():
    dom = {"source": "dom", "palette": [{"hex": "#FAFAF8", "share": 3}, {"hex": "#111111", "share": 1}, {"hex": "nope"}],
           "fonts": {"display": {"family": "Playfair Display"}, "body": {"family": "Inter"}}}
    f = design_features(dom, ["#000000"], {"ink": 0.2, "whitespace": 0.6, "edges": 0.05, "dark": False})
    assert f.palette == [("#fafaf8", 0.75), ("#111111", 0.25)]  # shares normalised, bad hex dropped
    assert f.category == "serif"  # a DOM family gets its category from the reference table
    assert f.families == {"playfair display", "inter"} and f.layout == (0.2, 0.6, 0.05) and f.dark is False
    pixels = {"fonts": {"body": {"similar_to": ["Inter", "Roboto"], "category": "grotesk"}}}
    g = design_features(pixels, ["#0b0b0f", "#ffffff"], None)
    assert g.category == "grotesk" and g.families == {"inter", "roboto"}
    assert g.palette == [("#0b0b0f", 0.5), ("#ffffff", 0.5)] and g.dark is True and g.layout is None


# ---------- grouping ----------

def chained_board(seed=0, noise=0.04):
    """Two families joined by a thin chain of in-between references (min_samples=1 can walk a chain)."""
    rng = np.random.default_rng(seed)
    dim = 16
    a, b = np.eye(dim)[0], np.eye(dim)[1]
    ids, vecs = [], []
    for name, c in (("a", a), ("b", b)):
        for i in range(8):
            v = c + rng.normal(0, noise, dim)
            vecs.append(v / np.linalg.norm(v))
            ids.append(f"{name}{i}")
    for i, t in enumerate(np.linspace(0.2, 0.8, 4)):
        v = (1 - t) * a + t * b + rng.normal(0, noise, dim)
        vecs.append(v / np.linalg.norm(v))
        ids.append(f"x{i}")
    m = np.array(vecs)
    return ids, np.clip(m @ m.T, 0, 1)


def test_umap_finds_both_families_across_a_chain_at_least_as_well_as_legacy():
    for seed in range(3):
        ids, sim = chained_board(seed, noise=0.12)
        truth = {r: (r[0] if r[0] in "ab" else None) for r in ids}
        new = suggest_from_similarity(ids, sim, min_cluster_size=3)
        old = suggest_from_similarity(ids, sim, min_cluster_size=3, method="legacy")
        s_new = cluster_eval.score(truth, [x.core for x in new], [set(x.members) for x in new])
        s_old = cluster_eval.score(truth, [x.core for x in old], [set(x.members) for x in old])
        assert s_new["chaining"] == 0 and s_new["clusters"] == 2
        assert s_new["ari"] >= s_old["ari"] - 1e-9 and s_new["unclustered"] <= s_old["unclustered"]


def test_leaf_selection_is_available():
    ids, sim = chained_board()
    out = suggest_from_similarity(ids, sim, min_cluster_size=3, selection="leaf")
    assert all(len({r[0] for r in s.core} - {"x"}) == 1 for s in out)  # finer, never mixed


def test_min_samples_and_too_small_boards():
    assert (min_samples_for(10), min_samples_for(39), min_samples_for(40)) == (2, 2, 3)
    ids, sim = chained_board()
    assert suggest_from_similarity(ids[:3], sim[:3, :3]) == []
    # Small boards (under UMAP_MIN) still group, deterministically, on the distance itself.
    small = [0, 1, 2, 3, 8, 9, 10, 11]
    out = suggest_from_similarity([ids[i] for i in small], sim[np.ix_(small, small)], min_cluster_size=3)
    assert sorted(sorted(r[0] for r in s.core) for s in out) == [["a"] * 4, ["b"] * 4]


def test_design_features_separate_styles_that_clip_mixes_by_subject():
    """Image vectors follow the subject (cars, food, people), the style lives in palette / type / layout:
    with the design features in the blend, the style families come back."""
    rng = np.random.default_rng(4)
    dim = 24
    styles = {"dark": ("grotesk", (0.3, 0.2, 0.2), True), "pastel": ("serif", (0.15, 0.7, 0.05), False),
              "mono": ("mono", (0.5, 0.4, 0.4), False)}
    ids, images, texts, tags, feats, truth = [], [], [], [], [], {}
    for s, (cat, lay, dark) in styles.items():
        for subject in range(3):
            for k in range(3):
                ref = f"{s}-{subject}-{k}"
                v = np.eye(dim)[subject] + rng.normal(0, 0.08, dim)
                ids.append(ref)
                images.append(v / np.linalg.norm(v))
                texts.append(None)
                tags.append([])
                jitter = [(h, w) for h, w in PALETTES[s]]
                feats.append(DesignFeatures(palette=jitter, category=cat, layout=tuple(x + rng.normal(0, 0.02) for x in lay), dark=dark))
                truth[ref] = s
    parts = part_similarities(images, texts, tags, feats)
    image_only = suggest_from_similarity(ids, blend({"image": parts["image"]}), min_cluster_size=3)
    with_design = suggest_from_similarity(ids, blend(parts, SIM_WEIGHTS), min_cluster_size=3)
    before = cluster_eval.score(truth, [s.core for s in image_only])
    after = cluster_eval.score(truth, [s.core for s in with_design])
    assert after["ari"] > before["ari"] + 0.3, (before, after)
    assert after["chaining"] == 0


# ---------- learned weights ----------

def test_pair_labels_from_decisions():
    ids = ["a", "b", "c", "d", "e"]
    labels = pair_labels(ids, [{"a", "b"}, {"c", "d", "zz"}], [{"a", "e"}, {"c", "d"}])
    assert (0, 1, 1) in labels and (2, 3, 1) in labels  # kept clusters: together
    assert (0, 2, 0) in labels and (1, 3, 0) in labels  # two different kept clusters: apart
    assert (0, 4, 0) in labels  # a rejected cluster: apart
    assert (2, 3, 0) not in labels  # ...unless a kept cluster says otherwise


def test_learned_weights_follow_the_part_that_predicts_the_users_groups():
    rng = np.random.default_rng(2)
    n = 30
    group = np.repeat([0, 1, 2], 10)
    same = (group[:, None] == group[None, :]).astype(float)
    noise = lambda: np.clip(rng.random((n, n)), 0, 1)  # noqa: E731
    palette = np.clip(0.7 * same + 0.3 * noise(), 0, 1)
    image = noise()
    full = np.ones((n, n), bool)
    parts = {"palette": ((palette + palette.T) / 2, full), "image": ((image + image.T) / 2, full)}
    groups = [set(map(str, np.where(group == g)[0][:6])) for g in range(3)]
    labels = pair_labels([str(i) for i in range(n)], groups, [])
    w = learn_weights(parts, labels)
    assert w is not None and w["palette"] > 0.8 and abs(sum(w.values()) - 1) < 1e-3
    assert learn_weights(parts, labels[:20]) is None  # too few pairs: the defaults stay


def test_weights_fit_across_boards_with_parts_missing():
    rng = np.random.default_rng(4)

    def board(n_groups, with_palette):
        n = n_groups * 4
        group = np.repeat(np.arange(n_groups), 4)
        same = (group[:, None] == group[None, :]).astype(float)
        palette = np.clip(0.8 * same + 0.2 * rng.random((n, n)), 0, 1)
        image = rng.random((n, n))
        full = np.ones((n, n), bool)
        parts = {"image": ((image + image.T) / 2, full)}
        if with_palette:
            parts["palette"] = ((palette + palette.T) / 2, full)
        groups = [set(map(str, np.where(group == g)[0])) for g in range(n_groups)]
        return pair_rows(parts, pair_labels([str(i) for i in range(n)], groups, []))

    one, other = board(2, True), board(2, False)
    assert len(one) == 28 and fit_weights(one) is None  # one board: too few pairs
    rows = one + other + board(2, True)
    assert all("palette" not in r for r, _ in other) and all("image" in r for r, _ in rows)
    w = fit_weights(rows)
    assert w is not None and w["palette"] > w["image"] and abs(sum(w.values()) - 1) < 1e-3


def test_blend_is_fitted_per_user_when_a_board_has_too_few_decisions():
    rng = np.random.default_rng(5)
    vec = {}
    clusters, embeddings, analyses = [], [], []
    for b in range(4):  # four other boards, each with two kept families of 4 and one rejected mix
        fams = []
        for f in range(2):
            ids = [f"b{b}f{f}r{k}" for k in range(4)]
            centre = rng.normal(size=8)
            for r in ids:
                vec[r] = centre + 0.05 * rng.normal(size=8)
            fams.append(ids)
            clusters.append({"board_id": f"b{b}", "status": "accepted", "source": "ai",
                             "cluster_members": [{"reference_id": r} for r in ids]})
        clusters.append({"board_id": f"b{b}", "status": "rejected", "source": "ai",
                         "cluster_members": [{"reference_id": r} for r in fams[0][:2] + fams[1][:2]]})
    clusters.append({"board_id": "here", "status": "accepted", "source": "ai", "cluster_members": []})
    for r, v in vec.items():
        embeddings.append({"reference_id": r, "model_version": "fake/clip",
                           "image_embedding": "[" + ",".join(map(str, v)) + "]", "text_embedding": None})
        analyses.append({"reference_id": r, "tags": ["t"], "mood": [], "components": [], "palette": [],
                         "observed": {}, "model_version": "llm"})

    class FakeDB:
        def select(self, table, params):
            if table == "clusters":
                assert params["board_id"] == "neq.here" and params["user_id"] == "eq.u"
                return [c for c in clusters if c["board_id"] != "here"]
            wanted = set(params["reference_id"][4:-1].split(","))
            rows = embeddings if table == "embeddings" else analyses
            return [r for r in rows if r["reference_id"] in wanted]

    class FakeClip:
        version = "fake/clip"

    from test_llm import BASE

    worker = object.__new__(jobs.Worker)
    worker.settings, worker.db = BASE, FakeDB()
    import worker.jobs as jm
    original = jm.get_clip
    jm.get_clip = lambda s: FakeClip()
    try:
        rows = worker._user_pair_rows("u", "here", None, False)
    finally:
        jm.get_clip = original
    assert len(rows) >= 50 and {y for _, y in rows} == {0, 1}
    w = fit_weights(rows)
    assert w is not None and w["image"] > 0.5  # the picture is what separates this user's families


# ---------- refinement ----------

def test_refinement_edits_within_limits():
    s0 = Suggestion(members={f"a{i}": 0.9 for i in range(6)}, core={f"a{i}" for i in range(6)})
    s1 = Suggestion(members={"b0": 0.8, "b1": 0.7, "b2": 0.6}, core={"b0", "b1", "b2"})
    s2 = Suggestion(members={"c0": 0.8, "c1": 0.7}, core={"c0", "c1"})
    order = [list(s0.members), list(s1.members), list(s2.members)]
    review = refine.Refinement(
        outliers=[refine.Outlier(cluster=0, member=5, reason="photo, not UI"),
                  refine.Outlier(cluster=0, member=4, reason="x"), refine.Outlier(cluster=0, member=3, reason="x"),  # only 2 of 6 may go
                  refine.Outlier(cluster=2, member=0, reason="would leave one"), refine.Outlier(cluster=9, member=0, reason="bad")],
        merges=[refine.Merge(clusters=[2, 1], reason="same palette"), refine.Merge(clusters=[1, 1], reason="self")])
    edit = refine.apply([s0, s1, s2], order, review)
    assert "a5" not in s0.members and "a4" not in s0.members and "a3" in s0.members
    assert edit.removed == {0: ["a5", "a4"]}
    assert edit.merged == {2: 1} and set(s1.members) == {"b0", "b1", "b2", "c0", "c1"} and s2.members == {}
    assert len(edit.reasons) == 3


def test_refine_needs_a_model(monkeypatch):
    from test_llm import BASE

    assert refine.refine(BASE, [{"name": "x", "members": [{"caption": "a"}] * 3}]) is None
    keyed = dataclasses.replace(BASE, anthropic_api_key="sk", cluster_refine=True)
    seen = {}

    def fake(settings, task, system, text, schema):
        seen.update(task=task, text=text)
        return refine.Refinement()

    monkeypatch.setattr(refine, "structured", fake)
    assert refine.refine(keyed, [{"name": "Neon", "members": [{"caption": "neon sign", "styles": ["Y2K"]}] * 3}]) == refine.Refinement()
    assert seen["task"] == "naming" and "member 2: neon sign | styles: Y2K" in seen["text"]

    def broken(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(refine, "structured", broken)
    assert refine.refine(keyed, [{"name": "Neon", "members": [{}] * 3}]) is None


# ---------- eval ----------

def test_score_metrics():
    truth = {"a1": "A", "a2": "A", "a3": "A", "b1": "B", "b2": "B", "n1": None}
    perfect = cluster_eval.score(truth, [{"a1", "a2", "a3"}, {"b1", "b2"}])
    assert perfect == {"ari": 1.0, "unclustered": 0.0, "chaining": 0.0, "clusters": 2}
    chained = cluster_eval.score(truth, [{"a1", "a2", "b1", "b2"}])
    assert chained["chaining"] == 1.0 and chained["unclustered"] == pytest.approx(1 / 5)
    stray = cluster_eval.score(truth, [{"a1", "a2", "a3", "b1"}])
    assert stray["chaining"] == 0.0  # one stray member is an outlier, not a chain


# ---------- the cluster job on the local store ----------

def test_plan_is_dry_and_stale_vectors_are_embedded_again(tmp_path, monkeypatch):
    from test_local_pipeline import STYLE_WORDS, capture, fake_analysis, page

    from worker import vision
    from worker.localdb import LOCAL_USER, LocalDB
    from worker.queue import SqliteQueue
    from worker.store import LocalStore
    from worker.sync import SyncService
    from test_llm import BASE

    settings = dataclasses.replace(BASE, local_home=str(tmp_path), job_store="sqlite", measure_fonts=False,
                                   embeddings="off", job_db_path=str(tmp_path / "jobs.db"), anthropic_api_key="sk-test",
                                   cluster_refine=True)
    store, queue = LocalStore(tmp_path), SqliteQueue(tmp_path / "jobs.db", settings)
    db = LocalDB(store)
    try:
        calls = iter(STYLE_WORDS)
        monkeypatch.setattr(vision, "analyze_with_llm", lambda s, image, ctx: fake_analysis(next(calls)))
        monkeypatch.setattr(jobs, "name_clusters", lambda s, groups, taken: [("Group", None) for _ in groups])
        reviewed = []
        monkeypatch.setattr(jobs.refine, "refine", lambda s, clusters: reviewed.append(clusters) or refine.Refinement(
            outliers=[], merges=[refine.Merge(clusters=[0, 1], reason="same")] if len(clusters) > 1 else []))
        sync = SyncService(store, settings, queue=queue, analyze=True)
        colours = [(250, 250, 248)] * 3 + [(12, 12, 16)] * 3
        ids = [sync.handle(capture(page(color=c, seed=i * 20), id=f"c{i}"))["image_id"] for i, c in enumerate(colours)]
        worker = jobs.Worker(settings, db, queue)
        worker.run_due()
        board = store.inbox()["id"]
        rows = db.select("analyses", {"reference_id": "in.(" + ",".join(ids) + ")", "select": "reference_id,observed"})
        assert all("layout_metrics" in r["observed"] for r in rows)  # measured at analysis time
        dark = {r["reference_id"]: r["observed"]["layout_metrics"]["dark"] for r in rows}
        assert [dark[i] for i in ids] == [False] * 3 + [True] * 3

        before = db.select("clusters", {"board_id": f"eq.{board}", "select": "id"})
        plan = worker.plan_clusters(LOCAL_USER, board, name=False, refine_on=False)
        assert plan is not None and db.select("clusters", {"board_id": f"eq.{board}", "select": "id"}) == before
        assert set(plan.weights) == set(SIM_WEIGHTS)

        # The eval harness on the same board: a template to fill in, then every variant, still dry.
        labels = cluster_eval.template(db, LOCAL_USER, board)["boards"][0]
        assert set(labels["groups"]) == set(ids) and set(labels["captions"]) == set(ids)
        truth = {r: ("light" if i < 3 else "dark") for i, r in enumerate(ids)}
        result = cluster_eval.run(worker, LOCAL_USER, [(board, truth)], cluster_eval.DEFAULT_VARIANTS)
        assert set(result) == set(cluster_eval.DEFAULT_VARIANTS)
        assert all(result[v]["mean"]["ari"] is not None for v in result)
        assert db.select("clusters", {"board_id": f"eq.{board}", "select": "id"}) == before

        # Analysed before layout metrics existed, and with another model's vectors: brought up to date.
        old = ids[0]  # a light one (the select above isn't ordered)
        obs = {k: v for k, v in next(r for r in rows if r["reference_id"] == old)["observed"].items() if k != "layout_metrics"}
        db.update("analyses", {"reference_id": f"eq.{old}"}, {"observed": obs})
        db.update("embeddings", {"reference_id": f"eq.{old}"}, {"model_version": "other/model", "image_embedding": "[1,0]"})

        class FakeClip:
            version = "fake/clip"

            def image(self, image):
                return np.ones(4) / 2

            def text(self, text):
                return np.ones(4) / 2

        monkeypatch.setattr(jobs, "get_clip", lambda s: FakeClip())
        monkeypatch.setattr(jobs, "style_text_matrix", lambda fn: np.zeros((len(jobs.BY_KEY), 4)))
        worker.plan_clusters(LOCAL_USER, board, name=False, refine_on=False)
        emb = db.select("embeddings", {"reference_id": "in.(" + ",".join(ids) + ")", "select": "reference_id,model_version"})
        assert {e["model_version"] for e in emb} == {"fake/clip"}
        again = db.select("analyses", {"reference_id": f"eq.{old}", "select": "observed"})[0]["observed"]
        assert again["layout_metrics"]["dark"] is False  # measured again (from the card image)
        assert reviewed, "the real run had the model review its suggestions"
    finally:
        queue.close()
        store.close()


def test_cluster_settings_from_the_environment(monkeypatch):
    from worker import config

    for k, v in {"CLUSTER_METHOD": "legacy", "CLUSTER_REFINE": "1", "CLUSTER_LEARN": "off", "CLUSTER_STYLE_PASS": "0",
                 "STRUCTURE_MODEL": "vit_small_patch14_dinov2.lvd142m"}.items():
        monkeypatch.setenv(k, v)
    s = config.load_settings(require_supabase=False)
    assert (s.cluster_method, s.cluster_refine, s.cluster_learn, s.cluster_style_pass, s.structure_model) == (
        "legacy", True, False, False, "vit_small_patch14_dinov2.lvd142m")
    for k in ("CLUSTER_METHOD", "CLUSTER_REFINE", "CLUSTER_LEARN", "CLUSTER_STYLE_PASS", "STRUCTURE_MODEL"):
        monkeypatch.delenv(k)
    d = config.load_settings(require_supabase=False)
    assert (d.cluster_method, d.cluster_refine, d.cluster_learn, d.cluster_style_pass, d.structure_model) == (
        "umap", False, True, True, None)
