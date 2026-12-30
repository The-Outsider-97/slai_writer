"""What a person wrote survives a failure, a refusal and a clash with another program, and a protected document stays protected in version
history."""
import sqlite3
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from applications.slai_writer.assist import Assist
from applications.slai_writer.session import UNSEALED_NOTE, DocumentSession, load_bytes, open_file, sldc
from applications.slai_writer.store import WriterStore
from applications.tools.errors import AppError, BadRequest, Forbidden
from .helpers import Workbench

PASSWORD = "correct horse battery"


def zipped(path):
    """The members of an SLDC file, unpacked: what someone without the password can read in it."""
    with zipfile.ZipFile(path) as archive:
        return [archive.read(name) for name in archive.namelist()]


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

    # ---- versions stored without the password by an older Writer
    def old_history(self):
        """A protected document whose history was written the way Writer did before 24 December 2026: the other side of a merge is plain.

        Returns the session (opened from the file with its password), and every plain version as {id: bytes of its package}."""
        session = self.clash(PASSWORD)
        self.assertTrue(session.resolve_external("merge", accept_conflicts=True)["applied"])
        session.save()
        plain = {}
        for note in ("first", "second"):
            package = load_bytes(session.path.read_bytes(), PASSWORD)
            package.document["blocks"][-1]["text"] = f"PLAIN {note}"
            data = sldc().dumps_package(package)
            row = self.store.add_snapshot(session.doc_id, data, kind="merge", label=f"Other version: {note}", revision_id=sldc().revision_id(package),
                                          revision_no=1, words=0, signed=False, encrypted=False)
            plain[row["id"]] = data
        return open_file(self.store, session.path, profile="guest", password=PASSWORD), plain

    def assert_nothing_lost(self, session, plain):
        """Every version still opens, with exactly the package it held."""
        for sid, data in plain.items():
            package = load_bytes(self.store.snapshot_bytes(sid), PASSWORD)
            self.assertEqual(sldc().dumps_package(package), data)

    def plain_files(self):
        return [p for p in self.store.snapshot_dir.rglob("*.sldc") if b"PLAIN " in b"".join(zipped(p))]

    def test_old_plain_versions_of_a_protected_document_are_sealed_when_the_person_asks(self):
        session, plain = self.old_history()
        count = len(self.store.snapshots(session.doc_id))
        self.assertIn(UNSEALED_NOTE, session.notices)
        [found] = self.store.unsealed_histories("guest", lambda path: False)
        self.assertEqual((found["title"], found["plain"], found["versions"]), (session.title, 2, count))
        self.assertEqual(len(self.plain_files()), 2)
        with self.subTest("a wrong or missing password changes nothing"):
            for wrong in (None, "", "not the password"):
                with self.assertRaises(Forbidden):
                    session.seal_history(wrong)
            self.assertEqual(len(self.store.unsealed_snapshots(session.doc_id)), 2)
        with self.subTest("nothing about a version's text is logged"), self.assertLogs("slai.writer.session", "WARNING") as logs, \
                mock.patch.object(self.store, "seal_snapshot", side_effect=OSError("PLAIN first")):
            self.assertEqual(session.seal_history(PASSWORD), {"sealed": 0, "failed": 2, "plainFilesLeft": 0})
        self.assertNotIn("PLAIN", "".join(logs.output))
        self.assertIn(UNSEALED_NOTE, session.notices)
        self.assertEqual(session.seal_history(PASSWORD), {"sealed": 2, "failed": 0, "plainFilesLeft": 0})
        self.assertEqual((self.plain_files(), self.store.unsealed_histories("guest", lambda path: True)), ([], []))
        self.assertEqual(len(self.store.snapshots(session.doc_id)), count)
        self.assertNotIn(UNSEALED_NOTE, session.notices)
        for sid in plain:
            with self.assertRaises(Forbidden):
                load_bytes(self.store.snapshot_bytes(sid), None)
        self.assert_nothing_lost(session, plain)
        self.assertEqual(session.seal_history(PASSWORD)["sealed"], 0, "a second time there is nothing left to do")
        with self.assertRaises(BadRequest):
            self.new_session(name="open").seal_history(PASSWORD)

    def test_sealing_that_is_interrupted_loses_no_version_and_can_be_finished(self):
        def crash(*_args, **_kwargs):
            raise KeyboardInterrupt

        session, plain = self.old_history()
        with self.subTest("after the sealed file was written, before the row names it"):
            with mock.patch.object(self.store.db, "execute", side_effect=crash), self.assertRaises(KeyboardInterrupt):
                session.seal_history(PASSWORD)
            self.assertEqual(len(self.store.unsealed_snapshots(session.doc_id)), 2)
            self.assert_nothing_lost(session, plain)
        with self.subTest("before the plain file is removed"):
            with mock.patch.object(Path, "unlink", side_effect=crash), self.assertRaises(KeyboardInterrupt):
                session.seal_history(PASSWORD)
            self.assertEqual(len(self.plain_files()), 2)
            self.assertEqual(self.store.unsealed_snapshots(session.doc_id), [])
            self.assert_nothing_lost(session, plain)
        with self.subTest("another program holds the plain file"), mock.patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(session.seal_history(PASSWORD)["plainFilesLeft"], 2)
        self.assertEqual(session.seal_history(PASSWORD), {"sealed": 0, "failed": 0, "plainFilesLeft": 0})
        self.assertEqual(self.plain_files(), [])
        self.assert_nothing_lost(session, plain)

    def test_a_database_backup_from_before_sealing_still_finds_every_version(self):
        session, plain = self.old_history()
        backup = self.store.backup("before")
        session.seal_history(PASSWORD)
        self.store.close()
        (self.root / "data" / "writer.sqlite3").write_bytes(backup.read_bytes())
        self.store = WriterStore(self.root / "data")
        self.addCleanup(self.store.db.close)
        self.assertEqual(len(self.store.unsealed_snapshots(session.doc_id)), 2, "the restored rows are the old ones")
        self.assert_nothing_lost(session, plain)
        self.assertEqual(self.store.unsealed_snapshots(session.doc_id), [])

    def test_no_action_on_a_protected_document_writes_a_version_without_the_password(self):
        session = self.clash(PASSWORD)
        session.resolve_external("overwrite")
        session.create_version("named")
        session.last_snapshot_at = 0.0
        self.replace(session, "saved again")
        session.save()
        self.replace(session, "before restoring")
        session.restore_snapshot(self.store.snapshots(session.doc_id)[-1]["id"])
        self.replace(session, "never saved")
        session.resolve_external("reload")
        session.apply_signature(sldc().Ed25519Signer.generate(), purpose="approval", statement=None)
        self.replace(session, "after signing")
        self.assertGreaterEqual({r["kind"] for r in self.store.snapshots(session.doc_id)}, {"auto", "manual", "merge", "signed"})
        self.assertEqual(self.store.unsealed_snapshots(session.doc_id), [])
        for file in self.store.snapshot_dir.rglob("*.sldc"):
            with self.assertRaises(Forbidden):
                load_bytes(file.read_bytes(), None)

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
