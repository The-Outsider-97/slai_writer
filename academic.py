"""Academic writing: sources, citations, footnotes, bibliography, contents and cross-references.

The rule for sources is absolute: **Writer never makes a source up.** Every field of a bibliography entry is something a person typed, an
import carried over, or a registry returned when asked; nothing is filled in, "completed" or guessed. Missing information stays missing
(an entry without a year is shown as "n.d.", without authors by its title). Each source carries a status that is shown wherever the
source appears and checked before export:

* ``user``     typed in by the author (the default; Writer has not checked it);
* ``imported`` carried in with an imported document;
* ``checked``  the author states they compared it with the real work (recorded with the date);
* ``registry`` its DOI was looked up in the Crossref registry when the author asked, and the title matched;
* ``ai``       suggested by an assistant. Writer's own assistant is never asked to produce sources, so this appears only if a person marks one.

The language agent can only propose edits to wording (see assist.py); it cannot add, change or delete a source.
"""
from __future__ import annotations

import copy
import difflib
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable

from ..tools.errors import BadRequest, Conflict, DependencyMissing, NotFound
from ..tools.validation import utc_now
from . import toc_presets
from .session import DocumentSession, exclusive
from .citation_engine import CitationEngine, SOURCE_TYPES
from .names import parse, surname

STATUSES = ("user", "imported", "checked", "registry", "ai")
STATUS_LABELS = {"user": "Provided by you", "imported": "Imported with the document", "checked": "Checked by you", "registry": "Verified in the DOI registry",
                 "ai": "AI-suggested, not verified"}
DOI = re.compile(r"^10\.\d{4,9}/\S{1,180}$")
FOOTNOTE_ANCHOR = "​"
TOC_EXTENSION = "slai.sldc.toc"
REFERENCES_EXTENSION = "slai.sldc.references"
CROSSREF = "https://api.crossref.org/works/"
_FIELDS = ("key", "title", "container", "publisher", "volume", "issue", "pages", "note", "authors", "editors",
           "organization", "source_type", "isbn", "edition", "published", "year", "doi", "url", "accessed")


def _statuses(doc: dict[str, Any]) -> dict[str, Any]:
    return ((doc.get("extensions") or {}).get("slai.writer") or {}).get("source_status") or {}


def _surname(author: str) -> str:
    return surname(author)


def _authors_of(entry: dict[str, Any]) -> list[str]:
    """The authors as typed, or the organisation as one whole name when the source has no personal author."""
    authors = entry.get("authors") or []
    return list(authors) if authors else ["{" + str(entry["organization"]) + "}"] if entry.get("organization") else []


def in_text(entry: dict[str, Any], others: Iterable[dict[str, Any]] = ()) -> str:
    """The in-text mark, built only from the entry's own fields. When another source has the same first author's family name and the same year but a
    different given name, the initial is added (J. Smith, 2020; A. Smith, 2020), as APA 7 asks, so two people are never mistaken for one."""
    authors = _authors_of(entry)
    year = str(entry.get("year") or "n.d.")
    if not authors:
        title = entry.get("title", "")
        short = title if len(title) <= 40 else title[:37].rstrip() + "…"
        return f"({short}, {year})"
    people = [parse(a) for a in authors]
    names = [p.family for p in people]
    first = people[0]
    if not first.literal and first.initials:
        for other in others:
            if other.get("id") == entry.get("id") or str(other.get("year") or "n.d.") != year:
                continue
            rivals = [parse(a) for a in _authors_of(other)[:1]]
            if any(not r.literal and r.family.casefold() == first.family.casefold() and r.initials and r.initials[:1] != first.initials[:1] for r in rivals):
                names[0] = f"{first.initials[0].upper()}. {first.family}"
                break
    who = names[0] if len(names) == 1 else f"{names[0]} & {names[1]}" if len(names) == 2 else f"{names[0]} et al."
    return f"({who}, {year})"


def reference_line(entry: dict[str, Any]) -> str:
    """One bibliography line in Writer's simple author-year layout (not a claim of conformity to APA, MLA or any style guide)."""
    parts = []
    authors = [parse(a).display() for a in _authors_of(entry)]
    if authors:
        parts.append((", ".join(authors[:-1]) + (", & " if len(authors) > 2 else " & " if len(authors) == 2 else "") + authors[-1]) if len(authors) > 1 else authors[0])
    parts.append(f"({entry.get('year') or 'n.d.'})")
    title = entry.get("title", "").rstrip(".")
    lead = " ".join(parts)
    line = lead + (" " if len(parts) == 1 else ". ") + title + "."
    if entry.get("container"):
        vol = entry.get("volume", "")
        issue = f"({entry['issue']})" if entry.get("issue") else ""
        pages = f", {entry['pages']}" if entry.get("pages") else ""
        line += f" {entry['container']}" + (f", {vol}{issue}" if vol or issue else "") + pages + "."
    if entry.get("publisher"):
        line += f" {entry['publisher']}."
    if entry.get("doi"):
        line += f" https://doi.org/{entry['doi']}"
    elif entry.get("url"):
        line += f" {entry['url']}"
    return line


def clean_entry(data: dict[str, Any]) -> dict[str, Any]:
    """Validate what a person typed. Nothing is added; a bad value is an error, not corrected."""
    entry: dict[str, Any] = {"kind": "citation"}
    title = (data.get("title") or "").strip()
    if not title:
        raise BadRequest("A source needs at least a title.")
    entry["title"] = title[:1000]
    authors = data.get("authors") or []
    if isinstance(authors, str):
        authors = [a.strip() for a in re.split(r"[;\n]", authors) if a.strip()]
    if not isinstance(authors, list) or len(authors) > 100 or not all(isinstance(a, str) and 0 < len(a.strip()) <= 200 for a in authors):
        raise BadRequest("Authors must be names, one per line (up to 100).")
    if authors:
        entry["authors"] = [a.strip() for a in authors]
    year = str(data.get("year") or "").strip()
    if year:
        if not re.fullmatch(r"\d{4}", year) or not 1000 <= int(year) <= time.gmtime().tm_year + 1:
            raise BadRequest("The year must be four digits, such as 2021.")
        entry["year"] = int(year)
    doi = (data.get("doi") or "").strip()
    if doi:
        doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi, flags=re.I)
        if not DOI.fullmatch(doi):
            raise BadRequest("That is not a valid DOI. It looks like 10.1000/xyz123.")
        entry["doi"] = doi
    url = (data.get("url") or "").strip()
    if url:
        if not re.match(r"^https?://[^\s/]+\S*$", url) or len(url) > 2000 or "@" in url.split("/")[2]:
            raise BadRequest("The link must start with http:// or https:// and must not contain a password.")
        entry["url"] = url
    accessed = (data.get("accessed") or "").strip()
    if accessed:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", accessed):
            raise BadRequest("The access date must look like 2024-05-31.")
        entry["accessed"] = accessed
    editors = data.get("editors") or []
    if isinstance(editors, str):
        editors = [a.strip() for a in re.split(r"[;\n]", editors) if a.strip()]
    if not isinstance(editors, list) or len(editors) > 100 or not all(isinstance(a, str) and 0 < len(a.strip()) <= 200 for a in editors):
        raise BadRequest("Editors must be names, one per line (up to 100).")
    if editors:
        entry["editors"] = [e.strip() for e in editors]
    kind = (data.get("source_type") or "").strip()
    if kind:
        if kind not in SOURCE_TYPES:
            raise BadRequest("Choose a supported citation source type.")
        entry["source_type"] = kind
    published = (data.get("published") or "").strip()
    if published:
        if not re.fullmatch(r"\d{4}(?:-\d{2}){0,2}", published):
            raise BadRequest("Publication date must be YYYY, YYYY-MM or YYYY-MM-DD.")
        entry["published"] = published
    for key, limit in (("container", 500), ("publisher", 300), ("volume", 40), ("issue", 40), ("pages", 40),
                       ("note", 2000), ("key", 128), ("organization", 300), ("isbn", 40), ("edition", 40)):
        value = (data.get(key) or "").strip()
        if value:
            entry[key] = value[:limit]
    return entry


def _linked_mark(refs_by_id: dict[str, dict[str, Any]], span: dict[str, Any]) -> str:
    ids = span.get("refs", [span["ref"]])
    try:
        engine = CitationEngine(refs_by_id.values())
        index = engine.register(ids, locator=span.get("locator"), label=span.get("label", "page"))
        return engine.cite(index, narrative=span.get("mode") == "narrative")
    except DependencyMissing:
        return in_text(refs_by_id[span["ref"]], refs_by_id.values())


class Academic:
    def __init__(self, app: Any, fetch: Callable[[str], dict[str, Any]] | None = None) -> None:
        self.app = app
        self._fetch = fetch or self._crossref

    # ------------------------------------------------------------------------------------------------------ listing
    def sources(self, session: DocumentSession) -> dict[str, Any]:
        doc = session.doc
        status = _statuses(doc)
        citation_refs = [r for r in doc.get("references", []) or [] if r.get("kind") == "citation"]
        previews: dict[str, tuple[str, str]] = {}
        if citation_refs:
            try:
                engine = CitationEngine(citation_refs)
                marks = {r["id"]: engine.register([r["id"]]) for r in citation_refs}
                lines = {sid: line for sid, line, _ in engine.bibliography()}
                previews = {sid: (engine.cite(index), lines.get(sid, "")) for sid, index in marks.items()}
            except DependencyMissing:
                pass  # Keep the explicitly labelled legacy previews offline.
        counts: dict[str, int] = {}
        for block in doc["blocks"]:
            for span in block.get("spans", []):
                if span.get("type") == "ref":
                    for sid in span.get("refs", [span["ref"]]):
                        counts[sid] = counts.get(sid, 0) + 1
        out = []
        for ref in doc.get("references", []) or []:
            entry = {"id": ref["id"], "kind": ref["kind"], "uses": counts.get(ref["id"], 0)}
            if ref["kind"] == "citation":
                st = status.get(ref["id"], {"status": "user"})
                preview_cite, preview_line = previews.get(ref["id"], (in_text(ref, citation_refs), reference_line(ref)))
                entry.update({"data": {k: ref[k] for k in _FIELDS if k in ref}, "status": st["status"], "statusLabel": STATUS_LABELS[st["status"]],
                              "statusDate": st.get("date"), "inText": preview_cite, "line": preview_line,
                              "problems": self._problems(ref)})
            else:
                entry.update({"text": ref.get("text", "")})
            out.append(entry)
        return {"sources": out, "statuses": STATUS_LABELS, "unverified": [s["id"] for s in out if s["kind"] == "citation" and s["status"] in ("ai",)]}

    @staticmethod
    def _problems(ref: dict[str, Any]) -> list[str]:
        found = []
        if not ref.get("authors") and not ref.get("organization"):
            found.append("No author is recorded.")
        for field in ("authors", "editors"):
            found += [p.note for p in (parse(n) for n in ref.get(field) or []) if p.note]
        if not ref.get("year"):
            found.append("No year is recorded (shown as n.d.).")
        if not (ref.get("doi") or ref.get("url") or ref.get("publisher") or ref.get("container")):
            found.append("There is no publisher, journal, DOI or link, so a reader cannot find this source.")
        return found

    # ---------------------------------------------------------------------------------------------------- changing
    @exclusive
    def put_source(self, session: DocumentSession, data: dict[str, Any], source_id: str | None = None, status: str = "user") -> dict[str, Any]:
        if status not in ("user", "imported", "ai"):
            raise BadRequest("A source starts as provided by you, imported, or AI-suggested. Checked and verified are earned (see Check / Verify).")
        entry = clean_entry(data)
        entry["id"] = source_id or ("src_" + secrets.token_hex(8))
        previous = self._ref(session, source_id) if source_id else None
        ops: list[dict[str, Any]] = [{"op": "reference_put", "reference": entry}]
        # Keep existing in-text citations linked AND current when a source is
        # edited. Never overwrite a person's manually customized citation.
        # Descending offsets avoid shifting another citation in the same block.
        catalog = {r["id"]: r for r in session.doc.get("references", []) if r["kind"] == "citation"}
        catalog[entry["id"]] = entry
        if catalog:
            for block in session.doc["blocks"]:
                spans = sorted((s for s in block.get("spans", []) if s.get("type") == "ref" and
                                all(sid in catalog for sid in s.get("refs", [s.get("ref")]))),
                               key=lambda s: s["start"], reverse=True)
                for span in spans:
                    start, end = span["start"], span["end"]
                    old_mark = block["text"][start:end]
                    new_mark = _linked_mark(catalog, span)
                    if old_mark == new_mark:
                        continue
                    ops.extend([
                        {"op": "span", "block": block["id"], "start": start, "end": end, "kind": "ref", "clear": True},
                        {"op": "text", "block": block["id"], "start": start, "end": end, "insert": new_mark},
                        {"op": "span", "block": block["id"], "start": start, "end": start + len(new_mark),
                         "kind": "ref", **{k: v for k, v in span.items()
                                          if k in ("ref", "refs", "mode", "locator", "label")}},
                    ])
        patch = session.apply({"op": "batch", "ops": ops, "label": "source"}, None)
        sid = patch["result"]["results"][0]["reference"]
        statuses = dict(_statuses(session.doc))
        if source_id is None or statuses.get(sid, {}).get("status") in (None, "user"):
            statuses[sid] = {"status": status, "date": utc_now()}
        elif source_id:                                              # editing a checked / verified source drops that claim: it was checked as it was
            statuses[sid] = {"status": "user", "date": utc_now(), "note": "Edited after it was checked."}
        session.apply({"op": "ext_set", "values": {"source_status": statuses}}, None)
        managed = next((b for b in session.doc["blocks"] if b.get("extensions", {}).get(REFERENCES_EXTENSION, {}).get("role") == "title"), None)
        if managed:
            meta = managed["extensions"][REFERENCES_EXTENSION]
            self.bibliography(session, only_cited=meta.get("only_cited", True), heading=managed["text"])
        return {"id": sid, "status": statuses[sid]["status"], "inText": in_text(entry, [r for r in session.doc.get("references", []) or [] if r.get("kind") == "citation"]), "state": session.state()}

    @exclusive
    def delete_source(self, session: DocumentSession, source_id: str) -> dict[str, Any]:
        if not any(r["id"] == source_id for r in session.doc.get("references", []) or []):
            raise NotFound("That source no longer exists.")
        patch = session.apply({"op": "reference_delete", "id": source_id}, None)
        statuses = {k: v for k, v in _statuses(session.doc).items() if k != source_id}
        session.apply({"op": "ext_set", "values": {"source_status": statuses or None}}, None)
        return patch

    @exclusive
    def mark_checked(self, session: DocumentSession, source_id: str, note: str) -> dict[str, Any]:
        """The author says they compared the entry with the real work. Writer records the statement and the date; it cannot verify it."""
        ref = self._ref(session, source_id)
        if ref["kind"] != "citation":
            raise BadRequest("Only sources can be checked.")
        statuses = dict(_statuses(session.doc))
        statuses[source_id] = {"status": "checked", "date": utc_now(), "note": (note or "")[:300]}
        return session.apply({"op": "ext_set", "values": {"source_status": statuses}}, None)

    def _ref(self, session: DocumentSession, source_id: str) -> dict[str, Any]:
        ref = next((r for r in session.doc.get("references", []) or [] if r["id"] == source_id), None)
        if ref is None:
            raise NotFound("That source no longer exists.")
        return ref

    # ---------------------------------------------------------------------------------------------------- registry
    def _crossref(self, doi: str) -> dict[str, Any]:
        request = urllib.request.Request(CROSSREF + urllib.parse.quote(doi, safe="/"), headers={"User-Agent": "SLAI-Writer/1.0 (local; DOI check on request)"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:             # noqa: S310 - fixed https host, explicit user action
                return json.loads(response.read(2_000_000).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"status": "not_found"}
            raise DependencyMissing(f"The DOI registry answered with an error ({exc.code}).") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise DependencyMissing("The DOI registry could not be reached (no network, or it is blocked). Nothing was changed.",
                                    hint="Checking a DOI needs an internet connection. You can still mark a source as checked yourself.") from exc

    def verify_doi(self, session: DocumentSession, source_id: str) -> dict[str, Any]:
        """Ask the Crossref registry about this source's DOI - only when the person asks, and only if they allowed online lookups."""
        if not self.app.preferences().get("lookup_online"):
            raise DependencyMissing("Online DOI checks are switched off.", hint="Turn on 'Check DOIs online' in Settings. Only the DOI is sent to api.crossref.org.")
        ref = self._ref(session, source_id)
        if not ref.get("doi"):
            raise BadRequest("This source has no DOI to check.")
        data = self._fetch(ref["doi"])
        if data.get("status") == "not_found":
            return {"match": False, "found": False, "message": "The registry has no record of this DOI. Check it for typing mistakes.", "state": None}
        message = data.get("message") or {}
        titles = message.get("title") or []
        registry_title = titles[0] if titles else ""
        ratio = difflib.SequenceMatcher(None, re.sub(r"\W+", " ", ref["title"]).lower().strip(), re.sub(r"\W+", " ", registry_title).lower().strip()).ratio()
        years = [message.get(k, {}).get("date-parts", [[None]])[0][0] for k in ("issued", "published-print", "published-online") if message.get(k)]
        registry_year = next((y for y in years if y), None)
        family = {a.get("family", "").lower() for a in message.get("author", []) if a.get("family")}
        ours = {_surname(a).lower() for a in ref.get("authors", [])}
        report = {"found": True, "registryTitle": registry_title, "registryYear": registry_year, "registryAuthors": sorted(family)[:20],
                  "titleSimilarity": round(ratio, 2), "yearMatches": (str(registry_year) == str(ref.get("year", ""))[:4]) if (registry_year and ref.get("year")) else None,
                  "authorsMatch": (not ours or bool(ours & family)) if family else None}
        report["match"] = ratio >= 0.85 and report["yearMatches"] is not False and report["authorsMatch"] is not False
        if report["match"]:
            with session.lock:                                  # the registry was asked without the lock: the entry may have changed since
                if self._ref(session, source_id) != ref:
                    raise Conflict("This source was edited while it was being checked. Check it again.", details={"kind": "stale_input"})
                statuses = dict(_statuses(session.doc))
                statuses[source_id] = {"status": "registry", "date": utc_now(), "note": "Crossref"}
                session.apply({"op": "ext_set", "values": {"source_status": statuses}}, None)
            report["message"] = "The registry record matches this entry."
        else:
            report["message"] = "The registry record does not match this entry closely enough. Compare them and correct the entry; it was not marked as verified."
        return report

    # ------------------------------------------------------------------------------------------------- inserting
    @exclusive
    def cite(self, session: DocumentSession, block_id: str, at: int, source_id: str, *, base: int | None = None,
             sources: list[str] | None = None, mode: str = "parenthetical", locator: str | None = None,
             label: str = "page") -> dict[str, Any]:
        """Insert a semantically linked CSL citation, with optional group and locator."""
        ids = sources or [source_id]
        if not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
            raise BadRequest("Choose between 1 and 20 distinct citation sources.")
        if mode not in ("parenthetical", "narrative"):
            raise BadRequest("Choose a narrative or parenthetical citation.")
        if locator is not None and (not locator.strip() or len(locator) > 100):
            raise BadRequest("Enter a locator up to 100 characters.")
        refs = [self._ref(session, sid) for sid in ids]
        if any(r["kind"] != "citation" for r in refs):
            raise BadRequest("Choose sources, not footnotes.")
        try:
            engine = CitationEngine([ref for ref in session.doc.get("references", []) if ref.get("kind") == "citation"])
            index = engine.register(ids, locator=locator, label=label)
            mark = engine.cite(index, narrative=(mode == "narrative"))
        except DependencyMissing:
            if len(ids) > 1 or locator or mode != "parenthetical":
                raise
            mark = in_text(refs[0], [r for r in session.doc.get("references", []) if r.get("kind") == "citation"])
        citation_span: dict[str, Any] = {"op": "span", "block": block_id, "start": at,
            "end": at + len(mark), "kind": "ref", "ref": ids[0]}
        if len(ids) > 1:
            citation_span["refs"] = ids
        if locator:
            citation_span.update({"locator": locator, "label": label})
        if mode != "parenthetical":
            citation_span["mode"] = mode
        ops = [{"op": "text", "block": block_id, "start": at, "end": at, "insert": mark}, citation_span]
        return session.apply({"op": "batch", "ops": ops, "label": "citation"}, base)

    @exclusive
    def footnote(self, session: DocumentSession, block_id: str, at: int, text: str, *, base: int | None = None) -> dict[str, Any]:
        text = (text or "").strip()
        if not text or len(text) > 20_000:
            raise BadRequest("Write the footnote text (up to 20,000 characters).")
        fid = "fn" + secrets.token_hex(4)
        ops = [{"op": "reference_put", "reference": {"id": fid, "kind": "footnote", "text": text}},
               {"op": "text", "block": block_id, "start": at, "end": at, "insert": FOOTNOTE_ANCHOR},
               {"op": "span", "block": block_id, "start": at, "end": at + 1, "kind": "ref", "ref": fid}]
        patch = session.apply({"op": "batch", "ops": ops, "label": "footnote"}, base)
        return {**patch, "footnote": fid}

    @exclusive
    def bibliography(self, session: DocumentSession, *, only_cited: bool = True, after: str | None = None, heading: str = "References") -> dict[str, Any]:
        """Insert or regenerate one managed reference list in a single undoable transaction.

        The heading has a semantic page break, so it survives edits and
        repagination without introducing spacer paragraphs or empty pages.
        """
        listing = self.sources(session)
        entries = [s for s in listing["sources"] if s["kind"] == "citation" and (s["uses"] or not only_cited)]
        if not entries:
            raise BadRequest("There are no cited sources to list yet.")
        entries.sort(key=lambda s: s["line"].lower())
        warnings = []
        weak = [s for s in entries if s["status"] in ("ai",)]
        if weak:
            warnings.append(f"{len(weak)} source(s) are AI-suggested and not verified. Check them against the real works before you publish.")
        warnings += [f"“{s['data']['title'][:50]}”: {p}" for s in entries for p in s["problems"][:1]]
        render: list[tuple[str, str, list[dict[str, Any]]]]
        try:
            formatter = CitationEngine([self._ref(session, s["id"]) for s in entries])
            for s in entries:
                formatter.register([s["id"]])
            render = formatter.bibliography()
        except DependencyMissing:
            warnings.append("citeproc-py is not installed: references use the legacy author–year layout, not verified APA 7.")
            render = [(s["id"], s["line"], []) for s in entries]
        existing = [(index, block) for index, block in enumerate(session.doc["blocks"])
                    if isinstance(block.get("extensions", {}).get(REFERENCES_EXTENSION), dict)]
        previous_heading = next((b for _, b in existing if b["extensions"][REFERENCES_EXTENSION].get("role") == "title"), None)
        managed_id = (previous_heading or {}).get("extensions", {}).get(REFERENCES_EXTENSION, {}).get("id") or secrets.token_hex(12)
        head = previous_heading["id"] if previous_heading else f"b{secrets.token_hex(8)}"
        if existing:
            # Preserve the section's original anchor and heading identity.
            anchor_index = min(i for i, _ in existing)
            before = [b for b in session.doc["blocks"][:anchor_index]
                      if not b.get("extensions", {}).get(REFERENCES_EXTENSION)]
            after = before[-1]["id"] if before else None
        ops: list[dict[str, Any]] = []
        if existing:
            ops.append({"op": "block_delete", "blocks": [b["id"] for _, b in existing]})
        ops.append({"op": "block_insert", "after": after, "block": {
            "id": head, "type": "heading", "text": heading,
            "attributes": {"level": 1, "align": "center", "page_break_before": True, "line_height": 2},
            "spans": [{"type": "format", "start": 0, "end": len(heading), "bold": True}],
            "extensions": {REFERENCES_EXTENSION: {"id": managed_id, "role": "title", "only_cited": only_cited}},
        }})
        prev = head
        for source_id, line, spans in render:
            entry_id = f"b{secrets.token_hex(8)}"
            generated = {
                "id": entry_id, "type": "paragraph", "text": line,
                "attributes": {"line_height": 2, "indent_mm": 12.7, "first_line_indent_mm": -12.7},
                "extensions": {REFERENCES_EXTENSION: {"id": managed_id, "role": "entry", "source": source_id}},
            }
            if spans:
                generated["spans"] = spans
            ops.append({"op": "block_insert", "after": prev, "block": generated})
            prev = entry_id
        session.apply({"op": "batch", "ops": ops, "label": "update references" if existing else "insert references"}, None)
        return {"heading": head, "entries": len(entries), "warnings": warnings, "state": session.state()}

    @exclusive
    def remove_bibliography(self, session: DocumentSession) -> dict[str, Any]:
        """Remove generated blocks without deleting sources or in-text marks."""
        ids = [b["id"] for b in session.doc["blocks"] if b.get("extensions", {}).get(REFERENCES_EXTENSION)]
        if not ids:
            raise BadRequest("There is no generated References section to remove.")
        session.apply({"op": "block_delete", "blocks": ids, "label": "remove references"}, None)
        return {"removed": len(ids), "state": session.state()}

    def contents(self, session: DocumentSession, after: str | None, title: str = "Contents", depth: int = 3,
                 preset: str = "standard", *, show_page_numbers: bool = True, leader_dots: bool = True,
                 refresh_mode: str = "automatic", look: dict[str, Any] | None = None) -> dict[str, Any]:
        """Insert a managed, refreshable TOC as one undoable document transaction.

        Its metadata is an inert namespaced SLDC block extension, so readers can
        preserve it even if they do not know how to regenerate a contents list.
        """
        with session.lock:
            return self._contents(session, after, title, depth, toc_id=secrets.token_hex(12), preset=preset,
                                  show_page_numbers=show_page_numbers, leader_dots=leader_dots, refresh_mode=refresh_mode, look=look)

    def refresh_contents(self, session: DocumentSession, toc_id: str, *, depth: int | None = None,
                         title: str | None = None, preset: str | None = None,
                         entry: dict[str, Any] | None = None, show_page_numbers: bool | None = None,
                         leader_dots: bool | None = None, refresh_mode: str | None = None,
                         look: dict[str, Any] | None = None) -> dict[str, Any]:
        """Replace only the generated blocks of one TOC; preserve surrounding content."""
        with session.lock:
            blocks = session.doc["blocks"]
            owned = [(index, b) for index, b in enumerate(blocks)
                     if b.get("extensions", {}).get(TOC_EXTENSION, {}).get("id") == toc_id]
            titles = [(i, b) for i, b in owned if b["extensions"][TOC_EXTENSION].get("role") == "title"]
            if len(titles) != 1 or not owned:
                raise BadRequest("This table of contents no longer exists or has invalid metadata.")
            index, title_block = titles[0]
            settings = title_block["extensions"][TOC_EXTENSION]
            after = blocks[index - 1]["id"] if index else None
            return self._contents(session, after, title if title is not None else title_block["text"],
                                  depth if depth is not None else settings["depth"],
                                  toc_id=toc_id, remove=[b["id"] for _, b in owned],
                                  preset=preset if preset is not None else settings.get("preset", "standard"),
                                  old_blocks=[b for _, b in owned], entry=entry,
                                  show_page_numbers=show_page_numbers if show_page_numbers is not None else settings.get("show_page_numbers", True),
                                  leader_dots=leader_dots if leader_dots is not None else settings.get("leader_dots", True),
                                  refresh_mode=refresh_mode if refresh_mode is not None else settings.get("refresh_mode", "automatic"),
                                  look=look)

    def remove_contents(self, session: DocumentSession, toc_id: str) -> dict[str, Any]:
        """Remove the generated TOC in one undoable transaction without touching headings."""
        with session.lock:
            owned = [b["id"] for b in session.doc["blocks"]
                     if b.get("extensions", {}).get(TOC_EXTENSION, {}).get("id") == toc_id]
            if not owned:
                raise BadRequest("This table of contents no longer exists.")
            session.apply({"op": "block_delete", "blocks": owned}, None)
            return {"removed": len(owned), "state": session.state()}

    def _contents(self, session: DocumentSession, after: str | None, title: str, depth: int,
                  toc_id: str, remove: list[str] | None = None, preset: str = "standard",
                  old_blocks: list[dict[str, Any]] | None = None,
                  entry: dict[str, Any] | None = None, *, show_page_numbers: bool = True,
                  leader_dots: bool = True, refresh_mode: str = "automatic",
                  look: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(depth, int) or not 1 <= depth <= 6:
            raise BadRequest("TOC depth must be between 1 and 6.")
        if preset not in ("standard", "compact", "academic"):
            raise BadRequest("Choose a supported TOC preset.")
        look = look or {}
        if not isinstance(look, dict) or set(look) - toc_presets.LOOK_KEYS:
            raise BadRequest("TOC look settings are " + ", ".join(sorted(toc_presets.LOOK_KEYS)) + ".")
        if type(show_page_numbers) is not bool or type(leader_dots) is not bool:
            raise BadRequest("TOC page-number and leader-dot settings must be booleans.")
        if refresh_mode not in ("automatic", "manual"):
            raise BadRequest("Choose automatic or manual TOC refresh.")
        if not isinstance(title, str) or not title.strip() or len(title) > 80:
            raise BadRequest("TOC title must contain 1–80 characters.")
        generated_ids = {b["id"] for b in session.doc["blocks"]
                         if b.get("extensions", {}).get(TOC_EXTENSION)}
        headings = [h for h in session.outline() if h["level"] <= depth and h["text"].strip()
                    and h["block"] not in generated_ids]
        if not headings:
            raise BadRequest("There are no headings to list yet.")
        if len(headings) > 4998 or (remove and len(remove) > 5000):
            raise BadRequest("This document has too many headings for one TOC update.")
        if remove and after in remove:
            raise BadRequest("Cannot replace a TOC with an invalid insertion anchor.")
        old_title = next((b for b in old_blocks or [] if b["extensions"][TOC_EXTENSION]["role"] == "title"), None)
        old_entries = {b["extensions"][TOC_EXTENSION]["heading"]: b for b in old_blocks or []
                       if b["extensions"][TOC_EXTENSION]["role"] == "entry"}
        overrides = copy.deepcopy(old_title["extensions"][TOC_EXTENSION].get("overrides", {})) if old_title else {}
        for heading, previous in old_entries.items():
            old_text = previous["extensions"][TOC_EXTENSION].get("source_text")
            if old_text is not None and previous["text"] != old_text:
                overrides.setdefault(heading, {})["label"] = previous["text"]
        # Drop overrides to headings no longer in the document; avoids stale cross-references.
        present = {h["block"] for h in session.outline()}
        overrides = {k: v for k, v in overrides.items() if k in present}
        if entry is not None:
            if not isinstance(entry, dict) or set(entry) - {"heading", "label", "hidden"}:
                raise BadRequest("Invalid TOC entry customization.")
            target = entry.get("heading")
            if not isinstance(target, str) or target not in present:
                raise BadRequest("The selected TOC heading no longer exists.")
            if "hidden" in entry and not isinstance(entry["hidden"], bool):
                raise BadRequest("TOC entry visibility must be true or false.")
            label = entry.get("label")
            if "label" in entry and label is not None and (
                not isinstance(label, str) or not label.strip() or len(label) > 500
            ):
                raise BadRequest("A custom TOC entry label must contain 1–500 characters.")
            custom = overrides.setdefault(target, {})
            if "hidden" in entry:
                if entry["hidden"]:
                    custom["hidden"] = True
                else:
                    custom.pop("hidden", None)
            if "label" in entry:
                if label is None:
                    custom.pop("label", None)
                else:
                    custom["label"] = label.strip()
            if not custom:
                del overrides[target]
        wants_look = bool(look) or (old_title is not None and toc_presets.EXTENSION in old_title.get("extensions", {}))
        settings: dict[str, Any] | None = None
        level_props: dict[int, dict[str, Any]] = {}
        title_props_new: dict[str, Any] = {}
        restyle = False
        if wants_look:
            try:
                over_levels = toc_presets.check_levels(look.get("levels"))
                over_title = toc_presets.check_title(look.get("title"))
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc
            chosen = look.get("preset")
            if chosen is not None and chosen not in toc_presets.PRESETS:
                raise BadRequest("Choose one of the twelve contents styles.")
            current = dict((old_title or {}).get("extensions", {}).get(toc_presets.EXTENSION) or
                           {"preset": "custom", "leader": "dots" if leader_dots else "none", "page_align": "right", "hyperlinks": True, "numbered": False})
            spec = toc_presets.PRESETS[chosen] if chosen else None
            try:
                layout = toc_presets.check_layout(look)
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc

            def pick(key: str, default: Any) -> Any:
                if look.get(key) is not None:
                    return look[key]
                if spec is not None and chosen != "custom" and key in ("leader", "page_align", "numbered"):
                    return spec[key]
                return current.get(key, default)
            settings = {"preset": "custom" if (over_levels or over_title) else (chosen or current.get("preset", "custom")),
                        "leader": pick("leader", "dots"), "page_align": pick("page_align", "right"),
                        "hyperlinks": pick("hyperlinks", True), "numbered": pick("numbered", False)}
            if settings["leader"] not in toc_presets.LEADERS or settings["page_align"] not in toc_presets.ALIGNS:
                raise BadRequest("Choose dots, dashes, a solid line or no leader, and page numbers on the right, after the title or on the left.")
            if type(settings["hyperlinks"]) is not bool or type(settings["numbered"]) is not bool:
                raise BadRequest("TOC hyperlink and numbering settings must be booleans.")
            # the layout of an entry: what was stored, a gallery look's own position when one is chosen, then what the request says
            for key in ("page_position", "custom_tab_mm", "number_align", "number_column_mm", "leader_char", "leader_gap_pt", "text_align"):
                if key in current:
                    settings[key] = current[key]
            if spec is not None and chosen != "custom" and "page_position" not in layout:
                settings["page_position"] = spec["page_align"]                                  # choosing a look brings its own place for the numbers
                for key in ("custom_tab_mm", "number_align", "number_column_mm"):
                    settings.pop(key, None)
            for key, value in layout.items():
                if value is None:
                    settings.pop(key, None)
                else:
                    settings[key] = value
            position = settings.get("page_position") or toc_presets.LEGACY_POSITION.get(settings["page_align"], "right")
            settings["page_position"] = position
            settings["page_align"] = position if position in toc_presets.ALIGNS else "right"   # what older versions read
            if position == "custom" and "custom_tab_mm" not in settings:
                settings["custom_tab_mm"] = 120.0
            if position != "hidden":
                if "page_position" in layout or "page_align" in look:
                    show_page_numbers = True                                                      # choosing a place for the numbers shows them again
            else:
                show_page_numbers = False
            if "leader" in look and look["leader"] == "custom" and "leader_char" not in settings:
                settings["leader_char"] = "·"
            leader_dots = settings["leader"] != "none"
            if spec is not None:
                preset = spec["core"]
            restyle = bool(chosen) or bool(over_levels) or bool(over_title)
            named_now = session.doc.get("styles", {}).get("paragraph", {})
            base_ready = spec is not None and chosen != "custom"
            title_props_new = dict(spec["title"]) if base_ready else dict(named_now.get("TOC Title") or {"font_size_pt": 20, "bold": True, "space_after_pt": 12})
            for n in range(1, 7):
                fallback = {"font_size_pt": max(8, round(11 - (n - 1) * 0.35, 2)), "space_after_pt": 3, **({"bold": True} if n == 1 else {})}
                level_props[n] = dict(spec["levels"][n - 1]) if base_ready else dict(named_now.get(f"TOC Level {n}") or fallback)
                if "text_align" in layout:                                                        # one alignment for the text of every level, unless a level has its own
                    if layout["text_align"] in (None, "left"):
                        level_props[n].pop("align", None)
                    else:
                        level_props[n]["align"] = layout["text_align"]
                    restyle = True
                level_props[n].update(over_levels.get(n, {}))
            title_props_new.update(over_title)
        ops: list[dict[str, Any]] = []
        # TOC levels are ordinary named paragraph styles. The existing Style
        # Manager can change their typography and inheritance without a second
        # TOC-specific style engine.
        named = session.doc.get("styles", {}).get("paragraph", {})
        if wants_look:
            wanted = {"TOC Title": title_props_new, **{f"TOC Level {n}": level_props[n] for n in range(1, 7)}}
            for name, props in wanted.items():
                if (restyle or name not in named) and props and named.get(name) != props:
                    ops.append({"op": "style_define", "kind": "paragraph", "name": name, "props": props})
        if not wants_look and "TOC Title" not in named:
            title_props: dict[str, Any] = {"font_size_pt": 20, "bold": True, "space_after_pt": 12}
            if "Body Text" in named:
                title_props["based_on"] = "Body Text"
            ops.append({"op": "style_define", "kind": "paragraph", "name": "TOC Title", "props": title_props})
        for level in range(1, depth + 1) if not wants_look else ():
            name = f"TOC Level {level}"
            if name not in named:
                props: dict[str, Any] = {"font_size_pt": max(8, round(11 - (level - 1) * 0.35, 2)),
                                         "space_after_pt": {"compact": 0, "standard": 3, "academic": 5}[preset]}
                if "Body Text" in named:
                    props["based_on"] = "Body Text"
                if level == 1:
                    props["bold"] = True
                ops.append({"op": "style_define", "kind": "paragraph", "name": name, "props": props})
        if remove:
            ops.append({"op": "block_delete", "blocks": remove})
        head = old_title["id"] if old_title else "toc_" + secrets.token_hex(12)          # a table keeps the ids of its blocks when it is brought up to date
        new_title: dict[str, Any] = {"id": head, "type": "paragraph", "text": title,
            "extensions": {TOC_EXTENSION: {"id": toc_id, "role": "title", "depth": depth,
                                           "preset": preset, "overrides": overrides,
                                           "show_page_numbers": show_page_numbers, "leader_dots": leader_dots,
                                           "refresh_mode": refresh_mode}}}
        if settings is not None:
            new_title["extensions"][toc_presets.EXTENSION] = settings
        if old_title and not (wants_look and restyle):
            for attr in ("attributes", "style"):
                if attr in old_title:
                    new_title[attr] = copy.deepcopy(old_title[attr])
        elif wants_look:
            new_title["style"] = "TOC Title"
        else:
            new_title["attributes"] = {"space_after_pt": 12}
            new_title["style"] = "TOC Title"
        ops.append({"op": "block_insert", "after": after, "block": new_title})
        prev = head
        numbers: dict[str, str] = {}
        if settings is not None and settings["numbered"]:
            counters = [0] * 6
            for item in headings:                                                      # numbered like an outline from the headings themselves (hidden ones count)
                counters[item["level"] - 1] += 1
                counters[item["level"]:] = [0] * (6 - item["level"])
                numbers[item["block"]] = ".".join(str(c) for c in counters[:item["level"]] if c)
        for item in headings:
            override = overrides.get(item["block"], {})
            if override.get("hidden") is True:
                continue
            source = item["text"].strip()
            label = override.get("label", f"{numbers[item['block']]} {source}" if item["block"] in numbers else source)
            previous = old_entries.get(item["block"])
            new_id = previous["id"] if previous else "toc_" + secrets.token_hex(12)
            if settings is not None:
                keep_own = previous is not None and not restyle                           # a new look replaces direct formatting; bringing a table up to date keeps it
                attributes = copy.deepcopy(previous.get("attributes", {})) if keep_own and previous else {}
            else:
                spacing = {"compact": (3, 0), "standard": (6, 3), "academic": (7, 5)}[preset]
                attributes = copy.deepcopy(previous.get("attributes", {})) if previous else {
                    "indent_mm": spacing[0] * (item["level"] - 1), "space_after_pt": spacing[1]}
            entry: dict[str, Any] = {
                "id": new_id, "type": "paragraph", "text": label,
                "style": f"TOC Level {item['level']}",
                "attributes": attributes,
                "extensions": {TOC_EXTENSION: {"id": toc_id, "role": "entry", "heading": item["block"],
                                               "source_text": label, "level": item["level"]}}}
            if not attributes:
                entry.pop("attributes")
            kept = [dict(sp) for sp in (previous or {}).get("spans", []) if sp.get("type") != "xref"] if previous and previous["text"] == label and not restyle else []
            if settings is None or settings["hyperlinks"]:
                kept.append({"type": "xref", "start": 0, "end": len(label), "target": item["block"]})
            if kept:
                entry["spans"] = kept                                                   # formatting the writer gave words inside an entry survives an update
            own = previous.get("style") if previous else None
            if own and (settings is None or (not own.startswith("TOC Level") and not restyle)):
                entry["style"] = own                                                   # a style the writer chose by hand stays
            ops.append({"op": "block_insert", "after": prev, "block": entry})
            prev = new_id
        # The session validates the final document and records exactly one undo step.
        patch = session.apply({"op": "batch", "ops": ops, "label": "refresh contents" if remove else "insert contents"}, None)
        return {"heading": head, "tocId": toc_id, "entries": len(headings) - sum(1 for h in headings if overrides.get(h["block"], {}).get("hidden")),
                "generatedAtRevision": session.revision_no,
                "note": "Automatic refresh follows heading edits when enabled; manual Update contents remains available.",
                "patch": patch, "state": session.state()}

    def cross_reference(self, session: DocumentSession, block_id: str, start: int, end: int, target: str, *, base: int | None = None) -> dict[str, Any]:
        """The offsets come from what the person saw, so the request carries that version: if the text moved since, it is refused (409), never applied elsewhere."""
        return session.apply({"op": "span", "block": block_id, "start": start, "end": end, "kind": "xref", "target": target}, base)

    # -------------------------------------------------------------------------------------------------- pre-export
    def audit(self, session: DocumentSession) -> list[dict[str, Any]]:
        """Findings for the export check: unverified sources that are cited, and cited sources that are missing."""
        found = []
        listing = self.sources(session)
        for s in listing["sources"]:
            if s["kind"] != "citation":
                continue
            if s["status"] == "ai" and s["uses"]:
                found.append({"severity": "error", "code": "ai_source", "message": f"“{s['data']['title'][:60]}” is an AI-suggested source that has not been verified.", "block": None})
            elif s["uses"] and s["status"] in ("user", "imported") and s["problems"]:
                found.append({"severity": "info", "code": "source_incomplete", "message": f"“{s['data']['title'][:60]}”: {s['problems'][0]}", "block": None})
        return found
