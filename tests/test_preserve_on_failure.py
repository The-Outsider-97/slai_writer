"""What a person wrote survives a failure, a refusal and a clash with another program, and a protected document stays protected in version
history. All but two of these tests failed before the defect they describe was fixed."""
import sqlite3
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from applications.slai_writer.assist import Assist
from applications.slai_writer.session import DocumentSession, load_bytes, sldc
from applications.tools.errors import AppError, BadRequest, Forbidden
from .helpers import Workbench

PASSWORD = "correct horse battery"


class Preserve(Workbench):
    def replace(self, session, text):
        block = session.doc["blocks"][-1]
        session.apply({"op": "text", "block": block["id"], "start": 0, "end": len(block["text"]), "insert": text}, None)

    def text_of(self, session):
        return session.doc["blocks"][-1]["text"]

    def clash(self, password=None):
        """``session`` with an unsaved edit, and a file that another program has changed since."""
        session = self.new_session(text="common ancestor")
        session.password = password
        session.save()
        other = DocumentSession(self.store, load_bytes(session.path.read_bytes(), password), path=session.path, profile="guest", password=password)
        self.replace(other, "THEIR WORDS")
        other.save(force=True)
        self.replace(session, "my words")
        return session

    def versions(self, session, password=None):
        """{kind: [text]} of the version history, read with ``password``."""
        found = {}
        for row in self.store.snapshots(session.doc_id):
            package = load_bytes(Path(row["file"]).read_bytes(), password)
            found.setdefault(row["kind"], []).append(package.document["blocks"][-1]["text"])
        return found

    # ---- clashes with another program
    def test_the_other_version_of_a_protected_document_is_sealed_in_version_history(self):
        session = self.clash(PASSWORD)
        self.assertTrue(session.resolve_external("merge", accept_conflicts=True)["applied"])
        rows = self.store.snapshots(session.doc_id)
        self.assertIn("merge", {r["kind"] for r in rows})
        for row in rows:
            self.assertTrue(row["encrypted"], row["kind"])
            self.assertNotIn(b"THEIR WORDS", Path(row["file"]).read_bytes())
            with self.assertRaises(Forbidden):
                load_bytes(Path(row["file"]).read_bytes(), None)
        self.assertEqual(self.versions(session, PASSWORD)["merge"], ["THEIR WORDS"])

    def test_a_merge_whose_other_version_cannot_be_kept_changes_nothing(self):
        session = self.clash()
        version = session.version
        with mock.patch.object(self.store, "add_snapshot", side_effect=sqlite3.OperationalError("database or disk is full")):
            with self.assertRaises(sqlite3.OperationalError):
                session.resolve_external("merge", accept_conflicts=True)
        self.assertEqual((self.text_of(session), session.version, bool(session.undo_stack)), ("my words", version, True))

    def test_overwriting_the_other_programs_version_keeps_it_in_version_history(self):
        session = self.clash()
        session.resolve_external("overwrite")
        self.assertEqual(load_bytes(session.path.read_bytes(), None).document["blocks"][-1]["text"], "my words")
        self.assertIn("THEIR WORDS", self.versions(session)["merge"])

    def test_a_damaged_file_can_still_be_overwritten(self):
        session = self.clash()
        session.path.write_bytes(b"not a document any more")
        session.resolve_external("overwrite")
        self.assertEqual(load_bytes(session.path.read_bytes(), None).document["blocks"][-1]["text"], "my words")

    def test_nothing_replaces_the_text_when_it_cannot_be_kept_first(self):
        session = self.clash()
        saved = self.store.snapshots(session.doc_id)[0]["id"]
        for act in (lambda: session.resolve_external("reload"), lambda: session.restore_snapshot(saved)):
            with mock.patch.object(session, "to_bytes", side_effect=BadRequest("cannot be written")), self.assertRaises(BadRequest):
                act()
            self.assertEqual((self.text_of(session), session.dirty, bool(session.undo_stack)), ("my words", True, True))

    # ---- saving
    def test_a_written_file_is_reported_as_saved_when_only_the_library_entry_fails(self):
        for name in ("touch_recent", "add_snapshot"):
            with self.subTest(name):
                session = self.new_session(text=f"text {name}", name=name)
                session.last_snapshot_at = 0.0
                with mock.patch.object(self.store, name, side_effect=sqlite3.OperationalError("database or disk is full")), \
                        self.assertLogs("slai.writer.session", "WARNING"):
                    self.assertTrue(session.save()["saved"])
                self.assertFalse(session.dirty)
                self.assertEqual(load_bytes(session.path.read_bytes(), None).document["blocks"][-1]["text"], f"text {name}")
                self.assertTrue(any("is saved, but" in n for n in session.notices))
                session.save()
                self.assertFalse(any("is saved, but" in n for n in session.notices), "the notice goes away once it works again")

    def test_save_as_is_complete_when_only_the_library_entry_fails(self):
        session = self.new_session(text="kept")
        target = self.root / "docs" / "elsewhere.sldc"
        with mock.patch.object(self.store, "claim", side_effect=sqlite3.OperationalError("locked")), self.assertLogs("slai.writer.session", "WARNING"):
            self.assertTrue(session.save_as(target)["saved"])
        self.assertEqual((session.path, session.dirty), (target, False))

    # ---- read-only and signed documents
    def test_comments_on_a_read_only_document_are_refused_not_lost(self):
        session = self.new_session(text="hello world")
        thread = session.add_comment(session.doc["blocks"][-1]["id"], "note", "me", 0, 5)["comments"][0]["id"]
        session.save()
        session.readonly_reason = "read-only"
        for act in (lambda: session.reply_comment(thread, "reply", "me"), lambda: session.set_comment_status(thread, "resolved", "me")):
            with self.assertRaises(Forbidden):
                act()
        self.assertFalse(session.dirty)

    def signed(self, session):
        signer = sldc().Ed25519Signer.generate()
        session.apply_signature(signer, purpose="approval", statement=None)
        session.save()
        return [s["id"] for s in session.pkg.signatures]

    def test_an_edit_that_is_refused_or_changes_nothing_leaves_the_signature(self):
        session = self.new_session(text="signed words")
        signatures = self.signed(session)
        version, revision = session.version, session.revision_no
        with self.assertRaises(AppError):
            session.apply({"op": "text", "block": "no-such-block", "start": 0, "end": 0, "insert": "x"}, None)
        self.assertEqual(([s["id"] for s in session.pkg.signatures], session.version, session.revision_no, session.dirty), (signatures, version, revision, False))
        self.replace(session, "edited words")
        self.assertEqual((session.pkg.signatures, session.revision_no), ([], revision + 1))

    def test_a_merge_that_is_only_previewed_leaves_the_signature(self):
        session = self.clash()
        signer = sldc().Ed25519Signer.generate()
        session.apply_signature(signer, purpose="approval", statement=None)
        self.assertFalse(session.resolve_external("merge")["applied"])
        self.assertEqual(len(session.pkg.signatures), 1)
        self.assertTrue(session.resolve_external("merge", accept_conflicts=True)["applied"])
        self.assertEqual(session.pkg.signatures, [])
        self.assertTrue(any(r["signed"] for r in self.store.snapshots(session.doc_id)), "the signed revision is in version history")


class SwitchedOffWhileRunning(Workbench):
    """The permission to use assistance holds for every paragraph handed over, not only for the first."""

    def start(self, on_call):
        self.prefs = {"ai_enabled": True}
        self.calls = []

        def call(_role, fn, _budget=None):
            self.calls.append(1)
            on_call()
            return fn(types.SimpleNamespace(generate_text=lambda _prompt, max_length=0: "Better text."))
        self.app.preferences = lambda: self.prefs
        self.app.docmaster = types.SimpleNamespace(available=True)
        assist = Assist(self.app, gateway=types.SimpleNamespace(call=call))
        assist._gate = lambda *_a: None                                   # the Privacy decision has its own tests
        session = self.new_session(text="One two three. Four five six.")
        session.apply({"op": "split", "block": session.doc["blocks"][-1]["id"], "at": 15}, None)
        return session, assist

    def finished(self, assist, job):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(t.name == "writer-assist" for t in threading.enumerate()):
            time.sleep(0.01)
        return assist.job(job["id"])

    def test_no_more_text_is_handed_over_after_assistance_is_switched_off(self):
        session, assist = self.start(lambda: self.prefs.update(ai_enabled=False))
        job = self.finished(assist, assist.propose(session, {"kind": "document"}, "formal", None))
        self.assertEqual((len(self.calls), job["state"], job["proposal"]), (1, "failed", None))
        self.assertIn("switched off", job["error"])

    def test_a_cancelled_request_never_becomes_ready(self):
        session, assist = self.start(lambda: None)
        build = assist.build_proposal

        def cancelled_while_building(*args):
            assist.cancel(next(iter(assist.jobs)))
            return build(*args)
        assist.build_proposal = cancelled_while_building
        job = self.finished(assist, assist.propose(session, {"kind": "document"}, "formal", None))
        self.assertEqual((job["state"], job["proposal"], assist.proposals), ("cancelled", None, {}))


if __name__ == "__main__":
    unittest.main()
