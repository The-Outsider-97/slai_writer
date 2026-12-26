"""Edits that read the document before writing it (sources, references list, locks) keep both changes when requests overlap."""
import unittest

from applications.tools.errors import Conflict
from applications.slai_writer.academic import Academic

from .helpers import Workbench
from .test_assist_concurrency import overlap


class OverlappingSourceEdits(Workbench):
    def setUp(self):
        super().setUp()
        self.academic = Academic(self.app)

    def statuses(self, session):
        return ((session.doc.get("extensions") or {}).get("slai.writer") or {}).get("source_status") or {}

    def add(self, session, title):
        return self.academic.put_source(session, {"kind": "citation", "title": title, "authors": ["Ada Lovelace"], "year": "1843"})["id"]

    def test_two_checks_at_once_are_both_recorded(self):
        session = self.new_session(text="Body.")
        first, second = self.add(session, "First work"), self.add(session, "Second work")
        errors = overlap(session, lambda: self.academic.mark_checked(session, first, "a"), lambda: self.academic.mark_checked(session, second, "b"))
        self.assertEqual(errors, [])
        self.assertEqual({k: v["status"] for k, v in self.statuses(session).items()}, {first: "checked", second: "checked"})

    def test_two_sources_added_at_once_both_keep_their_status(self):
        session = self.new_session(text="Body.")
        errors = overlap(session, lambda: self.add(session, "One"), lambda: self.add(session, "Two"))
        self.assertEqual(errors, [])
        self.assertEqual(len(session.doc["references"]), 2)
        self.assertEqual(len(self.statuses(session)), 2)

    def test_two_requests_for_a_reference_list_make_one(self):
        session = self.new_session(text="Body.")
        self.add(session, "Only work")
        errors = overlap(session, *[lambda: self.academic.bibliography(session, only_cited=False)] * 2)
        self.assertEqual(errors, [])
        self.assertEqual([b["text"] for b in session.doc["blocks"]].count("References"), 1)

    def test_a_source_edited_during_the_registry_check_is_not_marked_as_matching_it(self):
        session = self.new_session(text="Body.")
        entry = {"kind": "citation", "title": "A work", "authors": ["Ada Lovelace"], "year": "1843", "doi": "10.1000/x"}
        source = self.academic.put_source(session, entry)["id"]
        self.app.preferences = lambda: {"lookup_online": True}

        def registry(doi):                                  # stands in for api.crossref.org: the person edits while it answers
            self.academic.put_source(session, {**entry, "title": "Another work"}, source)
            return {"message": {"title": ["A work"], "issued": {"date-parts": [[1843]]}, "author": [{"family": "Lovelace"}]}}

        self.academic._fetch = registry
        with self.assertRaises(Conflict):
            self.academic.verify_doi(session, source)
        self.assertEqual(self.statuses(session)[source]["status"], "user")


if __name__ == "__main__":
    unittest.main()
