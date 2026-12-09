"""Benchmarks for the Structured Data system: 100, 1,000, 10,000 and 100,000 nodes.

For each size (a JSON document with that many values, deterministic from a fixed seed) the script reports, in a fresh process so that memory is clean:

* latency (median, 95th percentile and maximum of N repeats) of: parse, the node diagram as the interface asks for it (bounded fan-out), the
  node diagram with every box (the unbounded layout), a tree window, a one-value edit (patch, re-parse, identity carry-over), the PNG picture and
  the SVG export;
* peak Python allocation and peak resident memory of the whole run;
* layout quality of the full drawing: overlapping box pairs, edge crossings, and the mental-map displacement after a local edit and after
  collapsing one box;
* the layered (Sugiyama) layout of a schema with the same number of boxes, with its crossings.

Run:  PYTHONPATH=<repo root> python3 -m applications.slai_writer.benchmarks.structured_bench [--sizes 100 1000 10000 100000] [--json out.json]
Nothing here is a pass/fail gate; the numbers are reported as measured on the machine that ran them (see the header line).
"""
from __future__ import annotations

import argparse
import gc
import json
import platform
import random
import resource
import statistics
import subprocess
import sys
import time
import tracemalloc
from typing import Any

SIZES = (100, 1_000, 10_000, 100_000)


def make_document(nodes: int, seed: int = 7) -> str:
    """A JSON document with about ``nodes`` values: nested objects and arrays, 3 to 6 members each, mixed scalar types, depth about log(n)."""
    rng = random.Random(seed)
    count = 0

    def scalar() -> Any:
        k = rng.randrange(5)
        return [rng.randrange(10_000), round(rng.random() * 100, 2), "value %d" % rng.randrange(1000), rng.random() < .5, None][k]

    def build(budget: int, depth: int) -> Any:
        nonlocal count
        count += 1
        if budget <= 1 or depth > 12:
            return scalar()
        width = rng.randint(3, 6)
        container_kids = min(width, max(1, budget // 6))
        share = max(1, (budget - 1) // max(1, container_kids + (width - container_kids) // 2))
        items: list[Any] = []
        for i in range(width):
            items.append(build(share, depth + 1) if i < container_kids else scalar())
            count += 0 if i < container_kids else 1
        if rng.random() < .5:
            return {"k%d" % i: v for i, v in enumerate(items)}
        return items

    root: dict[str, Any] = {}
    i = 0
    while count < nodes:
        root["part%d" % i] = build(min(nodes - count, max(50, nodes // 8)), 1)
        i += 1
    return json.dumps(root, separators=(", ", ": "))


def make_schema(boxes: int, seed: int = 3) -> dict[str, Any]:
    """A schema with ``boxes`` named subschemas under $defs, each with properties that refer to earlier ones (a DAG with sharing, so crossings are real)."""
    rng = random.Random(seed)
    defs: dict[str, Any] = {}
    for i in range(boxes):
        props: dict[str, Any] = {"id": {"type": "integer"}}
        for j in range(rng.randint(1, 4)):
            if i:
                props["r%d" % j] = {"$ref": "#/$defs/T%d" % rng.randrange(max(0, i - 30), i)}
        defs["T%d" % i] = {"type": "object", "properties": props}
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "properties": {"root": {"$ref": "#/$defs/T%d" % (boxes - 1)}}, "$defs": defs}


def timed(fn, repeats: int) -> dict[str, float]:
    samples = []
    for _ in range(repeats):
        gc.collect()
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    samples.sort()
    p95 = samples[min(len(samples) - 1, int(round(0.95 * (len(samples) - 1))))]
    return {"median_ms": round(statistics.median(samples), 2), "p95_ms": round(p95, 2), "max_ms": round(samples[-1], 2), "runs": repeats}


def run_one(n: int) -> dict[str, Any]:
    from ..structured import parse
    from ..structured.diagram import AUTO_LIMIT, Presentation, build_graph, geometry, layout_graph, schema_geometry, tree_rows
    from ..structured.edit import apply_edit
    from ..structured.layout import displacement, edge_crossings, layout_hash, overlaps, Placed
    from ..structured.render import render
    from ..structured.model import DEFAULT_LIMITS, Limits
    limits = Limits(max_source_chars=8_000_000, max_nodes=400_000, max_depth=200)
    text = make_document(n)
    repeats = 25 if n <= 1_000 else 9 if n <= 10_000 else 3
    result: dict[str, Any] = {"nodes_requested": n, "source_chars": len(text)}
    parsed = parse(text, "json", limits)
    model = parsed.model
    assert model is not None, parsed.diagnostics[:1]
    result["nodes"] = len(model.nodes)
    result["parse"] = timed(lambda: parse(text, "json", limits), repeats)
    pres = Presentation(orientation="LR")
    result["diagram_bounded"] = timed(lambda: geometry(model, pres), repeats)
    g_bounded = geometry(model, pres)
    result["diagram_bounded"]["boxes"] = len(g_bounded["boxes"])
    full = Presentation(orientation="LR", auto_limit=10 ** 9)
    result["diagram_full"] = timed(lambda: geometry(model, full), max(1, repeats // 3))
    g_full = geometry(model, full)
    result["diagram_full"]["boxes"] = len(g_full["boxes"])
    result["tree_window"] = timed(lambda: tree_rows(model, pres, offset=0, limit=200, default_depth=3), repeats)
    # quality of the full drawing
    graph = build_graph(model, full)
    layout, _ = layout_graph(graph, full)
    t = time.perf_counter()
    ov = overlaps(layout.nodes)
    ov_ms = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    cr = edge_crossings(layout) if len(layout.edges) <= 30_000 else None
    cr_ms = (time.perf_counter() - t) * 1000
    result["quality_full"] = {"boxes": len(layout.nodes), "overlapping_pairs": ov, "edge_crossings": cr if cr is not None else "not measured (more than 30,000 edges)",
                              "overlap_check_ms": round(ov_ms, 1), "crossing_check_ms": round(cr_ms, 1) if cr is not None else None}
    h1 = layout_hash(layout)
    layout2, _ = layout_graph(build_graph(model, full), full)
    result["quality_full"]["deterministic"] = h1 == layout_hash(layout2)
    # edits
    scalars = [x for x in model.nodes.values() if x.kind == "number"]
    target = scalars[len(scalars) // 2]
    ptr = "/" + "/".join(str(s).replace("~", "~0").replace("/", "~1") for s in model.path_of(target.id))
    spec = {"op": "replace", "path": ptr, "value": {"type": "number", "value": "12345"}}
    result["edit_one_value"] = timed(lambda: apply_edit(model, spec, limits), repeats)
    # mental map: displacement of the drawing the user was looking at (bounded) after a local edit and after one collapse
    edited = apply_edit(model, spec, limits)
    before = {b["id"]: (b["x"], b["y"]) for b in g_bounded["boxes"]}
    after = geometry(edited.model, pres, previous=before, anchor=model.root)
    result["mental_map"] = {"displacement_after_value_edit": after["metrics"].get("displacement", 0.0)}
    visible = {b["id"] for b in g_bounded["boxes"]}
    containers = [model.nodes[i] for i in sorted(visible) if i in model.nodes and model.nodes[i].kind in ("object", "array") and model.nodes[i].parent is not None
                  and any(c in visible for c in model.nodes[i].children)]
    if containers:
        victim = containers[len(containers) // 3]
        c = Presentation(orientation="LR", collapsed={victim.id})
        g2 = geometry(model, c, previous=before, anchor=model.root)
        result["mental_map"]["displacement_after_collapsing_one_box"] = g2["metrics"].get("displacement", 0.0)
        result["mental_map"]["boxes_hidden_by_that_collapse"] = len(g_bounded["boxes"]) - len(g2["boxes"])
    # pictures: what the page shows (an overview, bounded), the edit as the user experiences it (edit + new picture), and the exports of the full view
    from .. import structured_service as SV
    from ..structured.render import RenderError
    ext = SV.new_ext("json", text)
    result["page_picture"] = timed(lambda: SV.picture(ext), max(1, repeats // 3))
    _, record = SV.picture(ext)
    result["page_picture"].update({"pixels": [record["width"], record["height"]], "placeholder": "error" in record})
    ext2 = SV.validate_ext(ext)
    action = {"kind": "edit", "op": spec}
    result["edit_end_to_end"] = timed(lambda: SV.picture(SV.apply_action(ext2, action)[0]), max(1, repeats // 3))
    for fmt in ("svg", "png"):
        def export(fmt=fmt):
            try:
                return SV.export_view(ext2, fmt, view="diagram", theme="light", scale=2.0)
            except (SV.StructuredError, RenderError) as exc:
                return str(exc)
        out = export()
        entry = timed(export, max(1, repeats // 3))
        entry["outcome"] = f"{len(out[0]):,} bytes" if isinstance(out, tuple) else "refused by design: " + str(out)[:90]
        result[f"export_{fmt}_of_editor_view"] = entry
    rss_after_timings = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    # memory pass, separate from the timings (tracemalloc slows everything it watches, so no latency above is measured under it)
    del parsed, model, g_bounded, g_full, graph, layout, layout2, edited, after, ext, ext2
    gc.collect()
    tracemalloc.start()
    m2 = parse(text, "json", limits).model
    geometry(m2, pres)
    SV.picture(SV.new_ext("json", text))
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["memory"] = {"python_peak_mb_parse_diagram_picture": round(peak / 1e6, 1), "rss_peak_mb_whole_run": round(rss_after_timings, 1)}
    # layered layout of a schema with the same number of boxes (capped: the layered layout is the heavier one)
    boxes = min(n // 10 or 10, 800)
    schema = make_schema(boxes)
    sg = schema_geometry(schema)
    result["schema_layered"] = {"boxes": len(sg["boxes"]), **timed(lambda: schema_geometry(schema), max(1, min(repeats // 3, 3)))}
    from ..structured.layout import Layout
    lay = Layout({b["id"]: Placed(b["x"], b["y"], b["w"], b["h"]) for b in sg["boxes"]}, {(e["from"], e["to"]): [tuple(p) for p in e["path"]] for e in sg["edges"]})
    result["schema_layered"].update({"overlapping_pairs": overlaps(lay.nodes), "edge_crossings": edge_crossings(lay) if len(lay.edges) <= 30_000 else None, "edges": len(sg["edges"])})
    del DEFAULT_LIMITS, AUTO_LIMIT, displacement
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", type=int, nargs="*", default=list(SIZES))
    ap.add_argument("--json", default="")
    ap.add_argument("--one", type=int, default=0, help="internal: run one size in this process and print JSON")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()
    if args.one:
        print(json.dumps(run_one(args.one)))
        return
    header = {"python": platform.python_version(), "machine": platform.machine(), "processor": platform.processor() or platform.platform(), "cpus": __import__("os").cpu_count()}
    print("Structured Data benchmarks:", json.dumps(header))
    out: list[dict[str, Any]] = []
    for n in args.sizes:
        cmd = [sys.executable, "-m", "applications.slai_writer.benchmarks.structured_bench", "--one", str(n)]
        t = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout, env={**__import__("os").environ, "PYTHONPATH": __import__("os").environ.get("PYTHONPATH", ".")})
            res = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else {"nodes_requested": n, "error": (r.stderr or r.stdout)[-600:]}
        except subprocess.TimeoutExpired:
            res = {"nodes_requested": n, "error": f"timed out after {args.timeout} s"}
        res["wall_s"] = round(time.time() - t, 1)
        out.append(res)
        print(json.dumps(res, indent=1))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"header": header, "results": out}, f, indent=1)


if __name__ == "__main__":
    main()
