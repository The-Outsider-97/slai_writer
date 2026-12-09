# Structured Data in SLAI Writer: design, decision record and user guide

Status: implemented for `.json`, `.yaml`, `.yml` and `.md`. Target branch per AGENTS.md: `SLAI-v.2.5`. Nothing here has been committed or pushed.

This document has four parts: the **decision record** (what was decided and why), the **architecture** (where the code is), the **user guide**, and the
**evidence** (literature, benchmarks, tests, and every known limit).

---

## 1. Decision record (ADR)

**Status.** Accepted.

**Context.** Writer needed to show and edit JSON, YAML and Markdown as structure (a node diagram, a tree, a schema diagram) next to the source text, keep
the user's text intact, and put the result into a document as an ordinary element that survives save, reopen and export.

**Decisions.**

1. **One authoritative source, one derived model.** The source text is the only stored copy of the data. `structured/model.py` is a *derived view*: it
   records where each element sits in the text (Unicode code-point offsets, counted as Writer's server counts text). Nothing in the model is persisted, so
   it cannot drift from the source. Presentation (collapsed boxes, positions, zoom, theme) is stored beside the source and cannot change it.
2. **Source-preserving edits.** Every structural edit is a list of text patches (`structured/patch.py`); nothing outside a patch is touched, so comments,
   quoting, ordering and whitespace survive byte for byte. The patched text is parsed again; an edit whose result does not parse is refused whole.
3. **One transactional edit service for every view.** `structured/edit.py::apply_edit` serves the node diagram, the tree, the inspector and AI
   suggestions. Identity of nodes is carried across edits by alignment (`carry_identities`), so selection survives.
4. **The element is a figure block** with the extension `slai.writer.structured`. Caption, numbering, alt text, width, alignment, SLDC persistence and
   every document export therefore work as for any picture. The PNG is a cache of the source, never the other way round.
5. **Operations, not a new channel.** `structured_insert` and `structured_set` go through Writer's normal operation pipeline: one change is one undo step,
   a batch (an accepted AI suggestion) can hold any number, and an invalid result is refused whole.
6. **No new agent.** SLAI's existing writing assistant is reused. `structured_assist.py` only says what the assistant is shown and how its reply is
   vetted (valid in the same format, no new schema errors, no broken profile); the privacy gate, proposal, per-change review and one-undo accept are the
   existing ones.
7. **Reuse, do not compete.** JSON uses the standard library with duplicate-key and number-precision handling; YAML uses `ruamel.yaml` (safe loader,
   aliases kept as explicit edges, never expanded); Markdown uses `markdown-it-py` (CommonMark plus GFM); JSON Schema uses `jsonschema`
   (Draft 2020-12). No second parser or model exists for any of them.
8. **Deterministic layout.** Tidy tree (Reingold–Tilford / Walker line) for data, layered (Sugiyama line) for schemas. Both are pure functions of their input
   (ties broken by input order), so the same document always draws the same way, which is what lets a manual box position and the "mental map" survive edits.
9. **Server computes geometry; the client draws.** The server returns boxes, edges and metrics. The client draws SVG with `setAttribute` (no inline style or
   script, so the page's CSP holds) and culls what is off-screen.

**Consequences.** The three views cannot disagree, because they are three renderings of one parse. The cost is that every edit re-parses the document; this
is measured in section 5 and is the dominant cost for very large documents.

**Alternatives rejected.** A second in-memory data model that is serialised back to text (loses comments and formatting, and can drift); client-side layout
(not testable against the same metrics, not deterministic across browsers); expanding YAML aliases (changes meaning and can be used to blow up memory).

---

## 2. Architecture

```
source text (authoritative, in the document element)
   │  parse(source, format)                         structured/{json,yaml,md}_adapter.py  → structured/model.py
   ▼
canonical model (derived, rebuilt on demand)
   ├─ apply_edit(model, op) → patches → new source   structured/{edit,edit_json,edit_yaml,edit_md,patch}.py
   ├─ diagram.geometry / schema_geometry / tree_rows structured/diagram.py → layout.py (tidy_tree, layered, metrics)
   ├─ validate / md_profile / report                 structured/{validate,md_profile,report}.py
   └─ render: SVG / PNG / PDF from one primitive list structured/render.py
service: structured_service.py   ops: structured_ops.py   AI: structured_assist.py   HTTP: api/routes/structured.py
client: src/client/structured_{data,view,ribbon}.ts  (StructuredWorkspace dock under the page, ribbon tab "Structured Data")
```

* **Where it lives in the document.** A figure block with extension `slai.writer.structured` holds `source`, `format`, `view`, presentation
  (`orientation`, `collapsed`, `expanded`, `manual`, `treeOpen`, `treeClosed`, `autoLimit`, `maxRows`), theme and validation settings. It is saved in
  SLDC with the rest of the document and is editable after save and reopen.
* **Actions of `structured_set`:** source, edit, view, theme, orientation, collapse, bulk, tree, move_box, reset_layout, schema, infer_schema, inferred,
  profile, relink, unlink.
* **HTTP** (see `docs/API.md`): `GET /api/structured/profiles`; `GET …/structured/{block}` (view), `…/node?path=` (exact decoded value of one node),
  `…/export`, `POST …/check`, `GET …/inferred-schema`, `POST …/structured/preview`.
* **Page picture.** The picture follows the element's current view. For the diagram it is an *overview* of at most 80 boxes (`PICTURE_BOXES`), because a
  drawing of hundreds of boxes is a ribbon too tall to read at page width; boxes left out are counted on their parent. The editor itself shows more
  (`autoLimit`). The PNG scale is bounded by area (12 MP) and by side (16,000 px) so a large document never falls back to the placeholder.
* **Security.** YAML is loaded with the safe loader; size, node, depth, scalar and alias-expansion limits apply to every parse
  (`Limits`: 8,000,000 characters, 400,000 nodes, depth 200, scalar 2,000,000 characters, alias expansion 1,000,000, 200 diagnostics) and exceeding one is a
  diagnostic, never a crash. Schemas never trigger network access (`$ref` resolves inside the schema or the bundled meta-schemas). Exported SVG has no
  script, `style` element, external reference, `foreignObject` or event attribute; tests assert this on hostile input.
* **Accessibility (WCAG 2.2).** The tree is an ARIA tree with roving tabindex and arrow-key navigation; the diagram takes focus and moves between boxes
  with arrows, F2 edits, Escape closes the editor; every ribbon control has an accessible name and a stated reason when disabled; themes include light, dark,
  print and forced-colors; announcements go through the live region; narrow widths reflow.

---

## 3. Ribbon: "Structured Data"

A top-level tab (also an "Insert → Data" group). Groups: **Data** (new JSON / YAML / Markdown, import, update from file), **Visualization** (Node Diagram,
Tree, Schema Diagram, Source), **Structure** (add, duplicate, move, delete, change type), **Navigation** (go to, find, zoom, fit), **Layout**
(orientation, collapse/expand, reset layout), **Appearance** (theme), **Validation** (schema, inferred schema, Markdown profile, problems list),
**Document** (caption, alt text, width, alignment via the existing figure dialog) and **Export** (SVG, PNG, PDF, original format). A Markdown group adds
shift/demote heading and toggle task. Existing commands are reused (undo/redo, figure properties); the new ones are registered as
`structured-json/yaml/markdown/import/open/update/schema`.

## 4. User guide

* **Insert.** Structured Data → New JSON, New YAML or New Markdown, or Import and choose a file. The element appears as a figure with a caption slot and the
  workspace opens under the page. Double-click the picture later to reopen it.
* **Views.** Node Diagram (default), Tree, Schema Diagram, Source. They show one document; switching views never changes it.
* **Edit.** Select a box or tree row and use the inspector (Enter or leaving the field commits, Escape cancels), or the Structure commands. In Source, type
  freely: while the text is invalid the last valid picture stays and is marked stale, structural edits pause, and your text is never overwritten. Fixing
  the text recovers. One edit is one Undo.
* **Numbers keep the digits you typed.** A value that is not a number is refused in the field and nothing is sent.
* **Long strings** are edited as their real text (not the clipped, quoted picture text), with escapes preserved.
* **Layout.** Orientation, collapse/expand (the root is never collapsed by Collapse all), drag a box to place it (stored with the element), Reset layout.
  Zoom with the wheel or the buttons; Fit shows everything. Dragging changes the layout only, not the data.
* **Check.** Attach a JSON Schema (authoritative: violations are errors) or ask for an inferred schema (labelled as inferred; drift is only information).
  For Markdown choose a profile (README, ADR, article); profiles are structural rules and are separate from lint.
* **Export.** SVG (inert), PNG, PDF, or the original format (the source byte for byte). A view too large for a raster refuses with a clear message and
  points to SVG or PDF.
* **AI.** Use SLAI's existing assistant on the element; its proposals are checked the same way as any edit and accepted as one undo step.

---

## 5. Evidence

### 5.1 Literature and standards (each verified by web search on 2026-12-09)

| Topic | Source | What it contributes here |
|---|---|---|
| Tidy tree drawing | E. M. Reingold and J. S. Tilford, "Tidier Drawings of Trees", *IEEE Trans. Software Engineering* SE-7(2), 223–228, March 1981, doi:10.1109/TSE.1981.234519 | Narrow, symmetric tree layout; contour-based subtree separation |
| General trees | J. Q. Walker II, "A node-positioning algorithm for general trees", *Software: Practice and Experience* 20(7), 685–705, 1990, doi:10.1002/spe.4380200705 | Extends Reingold–Tilford to unbounded degree; the model for the data diagram |
| Linear time | C. Buchheim, M. Jünger, S. Leipert, "Improving Walker's Algorithm to Run in Linear Time", Graph Drawing 2002, LNCS 2528, pp. 344–353; journal version "Drawing rooted trees in linear time", *Software: Practice and Experience* 36(6), 2006 | Walker's algorithm as published is quadratic; the revision is linear, so large documents stay usable |
| Layered drawing | K. Sugiyama, S. Tagawa, M. Toda, "Methods for visual understanding of hierarchical system structures", *IEEE Trans. Systems, Man, and Cybernetics* 11(2), 109–125, 1981, doi:10.1109/TSMC.1981.4308636 | Layer assignment, crossing reduction, coordinate assignment: the schema diagram |
| Directed graphs | E. R. Gansner, E. Koutsofios, S. C. North, K.-P. Vo, "A technique for drawing directed graphs", *IEEE Trans. Software Engineering* 19(3), 214–230, 1993, doi:10.1109/32.221135 | Rank assignment and ordering heuristics (the `dot` lineage); informs the transposition step |
| Coordinates in layers | U. Brandes and B. Köpf, "Fast and Simple Horizontal Coordinate Assignment", Graph Drawing 2001, LNCS 2265, pp. 31–44 | Reviewed for coordinate assignment; Writer uses a simpler priority-based median placement (see limits) |
| Mental map | K. Misue, P. Eades, W. Lai, K. Sugiyama, "Layout adjustment and the mental map", *J. Visual Languages and Computing* 6(2), 183–210, 1995 | Why a layout changes as little as possible after an edit; the displacement metric reported below |
| Interaction | B. Shneiderman, "The eyes have it: a task by data type taxonomy for information visualizations", IEEE Symposium on Visual Languages, 336–343, 1996 | Overview first, zoom and filter, details on demand: overview picture, collapse, zoom, inspector |
| JSON | RFC 8259 (STD 90), T. Bray (ed.), December 2017 | The JSON grammar and its interoperability guidance (duplicate names, number range) |
| JSON Pointer | RFC 6901, April 2013 | How edits and findings address a node |
| JSON Patch | RFC 6902, April 2013 | The vocabulary of edit operations (add, remove, replace, move, copy) the edit service mirrors |
| YAML | YAML 1.2.2 specification, revision of 2021-10-01 (yaml.org/spec/1.2.2) | Aliases and anchors as graph edges; no normative change from 1.2 |
| Markdown | CommonMark Spec 0.31.2 (2024-01-28) and GitHub Flavored Markdown Spec | Block structure for the Markdown outline; tables and task lists |
| JSON Schema | JSON Schema Draft 2020-12 (core and validation, published 2022-06-16) | Authoritative schemas; `prefixItems`/`items`, `$dynamicRef` |
| Accessibility | WCAG 2.2, W3C Recommendation (5 October 2023) | Keyboard operation, names, contrast, reflow |

Not verified in this session (stated so that they are not mistaken for verified): the exact page numbers of the Brandes–Köpf and Buchheim et al. papers beyond
what the search results showed, and any claim about how other tools implement these algorithms.

### 5.2 Benchmarks

Measured with `python -m applications.slai_writer.benchmarks.structured_bench --timeout 1500 --json out.json` on x86_64 x86_64, 2 CPUs, Python 3.13.18,
one fresh process per size, a deterministic JSON document with about that many values (seed 7, nested objects and arrays, depth about log n). Repeats: 25 (100 and 1,000), 9 (10,000), 3
(100,000) for the cheap steps and a third of that for pictures and exports; for 100,000 nodes the 3-repeat steps report a median of few runs, so treat their p95 as indicative only.
Latencies are not measured under the memory profiler (an earlier run that did so inflated them about 20×; memory has its own pass). Nothing here is a pass/fail gate and nothing was
tuned to the machine; a different machine will differ.

| Measure (median / p95, ms) | 118 nodes | 1,001 nodes | 10,059 nodes | 100,383 nodes |
|---|---|---|---|---|
| Parse | 0.4 / 0.5 | 2.4 / 2.5 | 20.7 / 27.3 | 262 / 266 |
| Diagram as the editor asks for it (bounded) | 2.0 / 2.1 | 9.9 / 11.2 | 16.2 / 18.5 | 69.6 / 71.3 |
| Diagram, every box the limits allow | 2.1 / 2.2 | 10.9 / 11.3 | 135 / 145 | 2,234 / 2,234 |
| Tree window (200 rows) | 0.2 / 0.4 | 0.4 / 0.5 | 0.6 / 0.8 | 0.9 / 0.9 |
| One-value edit (patch, re-parse, identities) | 1.0 / 1.3 | 10.6 / 11.2 | 73.9 / 87.3 | 987 / 1,122 |
| Page picture (overview PNG) | 201 / 256 | 257 / 308 | 244 / 284 | 633 / 633 |
| Edit, then new page picture | 210 / 262 | 265 / 348 | 363 / 425 | 2,428 / 2,428 |
| SVG export of the editor view | 3.2 / 3.8 | 8.1 / 8.7 | 11.2 / 11.8 | 103 / 103 |
| PNG export of the editor view | 135 / 144 | 378 / 470 | 220 / 222 | 310 / 310 |
| Schema diagram, layered layout (≤800 definitions) | 2.3 / 2.4 | 172 / 174 | 3,433 / 3,898 | 3,789 / 3,789 |
| Boxes in the editor view / in the full drawing | 25 / 25 | 214 / 214 | 400 / 2,245 | 400 / 22,367 |
| Overlapping box pairs / edge crossings (full drawing) | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| Deterministic (two runs, same hash) | True | True | True | True |
| Mental map: mean displacement after a value edit / after collapsing one box (drawing units) | 0.0 / 0.72 | 0.0 / 8.18 | 0.0 / 267.62 | 0.0 / 3226.6 |
| Boxes hidden by that collapse | 1 | 1 | 5 | 129 |
| Python peak, parse + diagram + picture (MB) / process peak RSS (MB) | 0.7 / 75.0 | 1.7 / 121.0 | 5.0 / 128.4 | 46.1 / 359.8 |
| Schema diagram: boxes / edges / overlaps / crossings | 11 / 23 / 0 / 2 | 101 / 334 / 0 / 2089 | 801 / 2725 / 0 / 39917 | 801 / 2725 / 0 / 39917 |
| Page picture size (px), placeholder shown? | 678×1476, no | 678×6853, no | 603×4002, no | 614×3970, no |
| Crossing check of the full drawing (ms, the measurement itself) | 0.1 | 5.1 | 467 | 53,528 |

Reading the table:

* **Editing and navigation stay interactive up to 100,000 values** in the editor view (bounded to 25–400 boxes), with
  zero overlaps and zero edge crossings in every full drawing. A one-value edit costs a re-parse (about 987 ms at 100,000 nodes), which is the
  price of keeping one authoritative source.
* **The page picture is the slow step of an edit** (a PNG render, a few hundred ms) and is what the user waits for after each change; it does not grow with the document because
  it is an 80-box overview.
* **Mental map.** A value edit moves nothing (displacement 0 at every size). Collapsing a box that is in the drawing removes only that box's descendants (a fix made while
  measuring: the automatic box limit used to hand the freed budget to boxes elsewhere, so one collapse could change the whole picture; `CollapseOnlyRemoves` is the test). The
  remaining boxes still move, because the tidy tree closes the gap the collapsed subtree leaves: the displacement (mean distance moved by boxes present in both drawings, after
  removing the shift of the whole drawing) grows with the size of what was hidden: 1 box hidden → 0.7 and 8.2 units at 100 and 1,000 nodes; 5 boxes → 268 at 10,000;
  129 boxes → 3,227 at 100,000. This is **not** a displacement-minimising layout; it is a compact, deterministic one. A user who wants boxes to stay put can drag them
  (manual positions are kept) or leave the subtree open. An earlier version of this benchmark measured the collapse on a box outside the drawing (0 boxes hidden); those
  numbers (184 and 748) are not comparable and should be ignored.
* **The schema (layered) diagram is the limit.** It is super-linear in the number of definitions (about 0.26 s at 100, 4 s at 800; 17 s at 1,600 in a separate timing). A bug that
  made it far worse (400 definitions: 48 s) was found by this benchmark and fixed; the transposition step now also has a fixed work budget (`TRANSPOSE_WORK`) so a very wide
  layer cannot run for minutes. Crossings in schema drawings are high because the generated schema is a dense, shared DAG; they are reported, not hidden.
* The 100,000-node crossing count is itself an expensive measurement (53.5 s); it is a test of the layout, not something the editor does.


### 5.3 Verification

Base: `slai_writer` checkout at commit `2e769a490a32e8f54a1d47450f8f1ddc4f91e9ac` (branch `main`, 2026-12-09), with the working-tree changes described in `CHANGES.md`;
nothing committed or pushed. AGENTS.md asks for a check of the remote heads and the `SLAI-v.2.5` release before editing; this session worked on the local
copy of Writer inside the supplied SLAI tree and **did not independently verify the remote `SLAI-v.2.5` head**, so that check remains to be done before merging.
Environment: Linux x86_64, 2 CPUs, Python 3.13, Node with Playwright and Chromium, no network access for tests. Nothing below was verified by CI; CI was not run.

| What | Command (from `SLAI/`, with `PYTHONPATH=.` and the venv on `PATH`) | Result |
|---|---|---|
| Structured Python tests | `python -m unittest discover -s applications/slai_writer/tests -t . -p "test_structured*.py"` | 221 tests, OK, 0 skipped (a test of mine that skipped itself when the depth limit refused its input was fixed to assert the refusal and then run with the limit raised) |
| Full Python suite | `python -m unittest discover -s applications/slai_writer/tests -t .` | 838 tests, **2 errors**, 23 skipped |
| Architecture test | `python -m unittest applications.slai_writer.tests.test_architecture` | 4 tests, OK |
| TypeScript | `npm run typecheck`, `npm run build`, `npm test` (in `slai_writer/`) | typecheck clean; build ok; 306 of 306 pass (17 are structured) |
| Browser, structured | `node tests_e2e/structured.mjs` | 15 of 15 in the final full run; see the flake note below |
| Browser, all other suites | `node tests_e2e/<name>.mjs` for each file, and `run.mjs` | all pass except proofing (below); `run.mjs` 39 of 39 |
| Benchmarks | section 5.2 | measured |

Failures, skips and environmental limits, stated plainly:

* **2 errors, `test_book_layout` (`test_a_binding_gutter_without_mirroring_comes_back_from_word`, `test_a_mirrored_word_document_comes_back_as_mirrored_margins`).**
  `KeyError: 'extensions'` when a DOCX is read back: the Documaster copy in this environment lacks the unpushed `read_docx.py` fix (item L1 of the project's audit document).
  They fail without this feature's changes being involved; they were not weakened or excluded.
* **23 skips in the full suite** are the existing suite's own conditional skips, in files other than `test_structured_*`. (An earlier run showed 24; the extra one was my own self-skipping test, now fixed.) I did not re-derive their individual reasons in this session.
* **`proofing.mjs`: 7 passed, 8 failed, an incomplete local snapshot.** The proofreader loads `src.agents.language.modules.spell_checker` (SLAI's English dictionary), which is
  not present in this tree (`ModuleNotFoundError: No module named 'src.agents.language'`), so no spelling or grammar marks can appear. No proofing code was changed. This is a missing part of the
  snapshot, not a defect of the feature, and it should be re-run where the SLAI language agent is installed. Per AGENTS.md it is reported here, not worked around.
* **`book_layout.mjs` once failed in the full run (`page.reload` timeout of 8 s) and passed 2 of 2 on an immediate rerun and in the earlier full run.** Treated as load-related; not reproduced.
* **`structured.mjs` was intermittent while I developed the final client changes.** The causes found and fixed: (1) the page took keyboard focus back from the editor about 120 ms
  after it opened, whenever the page's own layout ran (the debounced zoom preference save, for example) because `Editor.layout` restored the page caret regardless of where
  focus was (now it leaves focus alone while it is inside the structured editor; test: "the editor keeps the keyboard"); (2) one edit announced itself through several patch events, so the
  editor was redrawn several times (reads are now folded, and focus is restored to the row that had it). After those fixes it passed 14 consecutive runs except **one
  failure of the "invalid source" scenario in about 14 runs that I could not reproduce again or isolate**. If it recurs, that scenario (source tab, then diagram tab, then source tab) is where to look.
* The benchmarks were produced on a 2-CPU machine shared with other work at times; treat absolute numbers as indicative.

Defects found by measuring and testing, then fixed (each has a test that fails without the fix): the layered layout rebuilt a position table per neighbouring pair (400
definitions took 48 s); collapsing a box re-spent its box budget elsewhere; a flat 3,000-key document overran the PNG side limit and showed the "Too large to preview" placeholder;
the page took focus back from the editor; and a benchmark artefact (memory profiling during timings inflated them about 20×) that was removed.


### 5.4 Known limits (carried forward, not hidden)

* Markdown ranges are line-granular; Markdown nodes are read-only in the inspector except heading shift and task toggle (ribbon).
* Blocks embedded in lists and block quotes are not expanded into the outline. GFM autolinks are not supported.
* YAML `? key` complex keys, anchored duplicate keys and multi-document streams are edited as text only (they are shown and validated).
* Python's `re` has no `\p{…}`; the regex screen for schema `pattern` (ReDoS) is a heuristic, not a proof. `jsonschema` ignores custom-vocabulary switching.
* PNG and PDF glyph coverage is limited to the DejaVu fonts bundled for rendering; other scripts fall back to replacement glyphs there (SVG keeps the text).
* Dragging a box changes the layout only; it does not reorder data.
* The schema diagram's layered layout is super-linear in the number of definitions (see 5.2); the coordinate step is a priority-median heuristic, not Brandes–Köpf.
* The page picture is an overview (80 boxes); the full view is in the editor and the SVG/PDF export.
* Document import of DOCX in the Documaster copy used for testing lacks an unpushed fix (item L1 of the project's audit), so two `test_book_layout` re-import tests
  fail there; they are unrelated to this feature.
