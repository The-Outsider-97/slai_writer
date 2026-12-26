"""The housekeeping health record stays bounded without losing what is failing now, and the person's dictionary survives simultaneous
additions, unreadable and damaged files, and restarts."""
import logging
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from applications.tools import storage
from applications.tools.errors import LimitExceeded, StorageError
from applications.slai_writer.app.runtime import Health, WriterApp
from applications.slai_writer.session import MAX_OPEN


class HealthBounds(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.now = 1000.0
        self.health = Health(clock=lambda: self.now)

    def fail(self, subject, times=Health.DEGRADED_AFTER, task="autosave"):
        return [self.health.failed(task, OSError("disk full"), subject) for _ in range(times)]

    def test_every_open_document_fits(self):
        self.assertLessEqual(2 * MAX_OPEN, Health.MAX_ENTRIES)

    def test_a_hundred_degraded_documents_stay_within_the_bound_and_visible(self):
        for d in range(100):
            self.assertEqual(self.fail(f"doc-{d}"), [1, 2, 3], f"doc-{d} must keep counting when the record is full")
        state = self.health.snapshot()
        self.assertEqual(len(state["failing"]), Health.MAX_ENTRIES)
        self.assertEqual((state["overflow"]["dropped"], state["overflow"]["degraded"]), (36, 36))
        self.assertEqual(state["totals"]["autosave"], 300)
        self.assertEqual(state["status"], "degraded")

    def test_the_document_failing_now_keeps_backing_off_when_the_record_is_full(self):
        for d in range(Health.MAX_ENTRIES):
            self.fail(f"old-{d}")
        self.assertEqual(self.fail("new", 6), [1, 2, 3, 4, 5, 6])

    def test_a_dropped_incident_stays_visible_and_then_expires(self):
        for d in range(Health.MAX_ENTRIES + 1):
            self.fail(f"doc-{d}")
        for d in range(Health.MAX_ENTRIES + 1):
            self.health.ok("autosave", f"doc-{d}")
        self.assertEqual(self.health.snapshot()["status"], "degraded")
        self.assertIn("disk full", self.health.degraded()[0]["error"])
        self.now += Health.OVERFLOW_VISIBLE_SECONDS + 1
        self.assertEqual((self.health.snapshot()["status"], self.health.degraded()), ("ok", []))

    def test_closed_documents_are_forgotten_but_counted(self):
        self.fail("open"), self.fail("closed"), self.health.failed("tick", OSError("x"))
        self.health.retain({"open"})
        state = self.health.snapshot()
        self.assertEqual(sorted((e["task"], e["subject"]) for e in state["failing"]), [("autosave", "open"), ("tick", "")])
        self.assertEqual(state["totals"]["autosave"], 2 * Health.DEGRADED_AFTER)

    def test_concurrent_failures_are_all_counted(self):
        threads = [threading.Thread(target=self.fail, args=(f"doc-{d}", 50)) for d in range(100)]
        [t.start() for t in threads], [t.join() for t in threads]
        state = self.health.snapshot()
        self.assertEqual(state["totals"]["autosave"], 5000)
        self.assertLessEqual(len(state["failing"]), Health.MAX_ENTRIES)


class UserDictionary(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "data"
        self.app = self.start(self.folder)
        self.path = self.folder / "user_dictionary.txt"

    def start(self, folder):
        app = WriterApp.__new__(WriterApp)
        app.settings = types.SimpleNamespace(data_dir=folder)
        return app

    def test_sixty_simultaneous_additions_are_all_kept_across_a_restart(self):
        barrier, errors = threading.Barrier(60), []

        def add(i):
            barrier.wait()
            try:
                self.app.add_user_word(f"word{i:02d}")
            except Exception as exc:  # noqa: BLE001 - the test reports whatever a request would have raised
                errors.append(exc)

        threads = [threading.Thread(target=add, args=(i,)) for i in range(60)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(self.start(self.folder).user_dictionary(), [f"word{i:02d}" for i in range(60)])
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_duplicates_comments_and_byte_order_mark(self):
        self.folder.mkdir(parents=True)
        self.path.write_bytes(b"\xef\xbb\xbf# mine\nalpha\n")
        self.app.add_user_word("alpha")
        self.assertEqual(self.app.user_dictionary(), ["alpha"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), "# mine\nalpha\n")

    def test_a_damaged_file_is_still_read_and_its_bytes_are_kept(self):
        self.folder.mkdir(parents=True)
        original = b"alpha\n\xff\xfe\nbravo\n"
        self.path.write_bytes(original)
        self.assertEqual(self.app.user_dictionary(), ["alpha", "bravo"])
        self.assertEqual(self.app.add_user_word("charlie"), ["alpha", "bravo", "charlie"])
        self.assertEqual([p.read_bytes() for p in self.folder.glob("user_dictionary.damaged-*.txt")], [original])

    def test_an_unreadable_file_is_never_overwritten(self):
        self.app.add_user_word("alpha")
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(StorageError):
                self.app.add_user_word("bravo")
        self.assertEqual(self.app.user_dictionary(), ["alpha"])

    def test_a_write_that_fails_before_the_replacement_leaves_the_old_words(self):
        self.app.add_user_word("alpha")
        with mock.patch.object(storage.os, "fsync", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(StorageError):
                self.app.add_user_word("bravo")
        self.assertEqual(self.start(self.folder).user_dictionary(), ["alpha"])
        self.assertEqual(list(self.folder.glob(".tmp-*")), [])

    def test_a_full_dictionary_refuses_instead_of_dropping_the_new_word(self):
        with mock.patch.object(WriterApp, "MAX_USER_WORDS", 2):
            self.app.add_user_word("alpha"), self.app.add_user_word("bravo")
            with self.assertRaises(LimitExceeded):
                self.app.add_user_word("zulu")
            self.assertEqual(self.app.add_user_word("alpha"), ["alpha", "bravo"])

    def test_two_data_folders_stay_separate(self):
        other = self.start(self.folder.parent / "other")
        self.app.add_user_word("alpha"), other.add_user_word("bravo")
        self.assertEqual((self.app.user_dictionary(), other.user_dictionary()), (["alpha"], ["bravo"]))

    def test_accounts_do_not_see_each_others_words(self):
        self.app.add_user_word("guestword", "guest")
        self.app.add_user_word("anna", "account-a")
        self.app.add_user_word("bram", "account-b")
        self.assertEqual(self.app.user_dictionary("account-a"), ["anna", "guestword"])      # what was shared before stays visible
        self.assertEqual(self.app.user_dictionary("account-b"), ["bram", "guestword"])
        self.assertEqual(self.app.user_dictionary(), ["guestword"])
        self.app.add_user_word("later", "guest")
        self.assertNotIn("later", self.app.user_dictionary("account-a"))
        self.assertEqual([p.name for p in self.folder.glob("user_dictionaries/*.txt") if "account" in p.name], [])   # no id in a file name

    def test_additions_from_separate_processes_are_all_kept(self):
        code = ("import sys,types\nfrom pathlib import Path\nfrom applications.slai_writer.app.runtime import WriterApp\n"
                "app=WriterApp.__new__(WriterApp); app.settings=types.SimpleNamespace(data_dir=Path(sys.argv[1]))\n"
                "for i in range(25): app.add_user_word(f'w{sys.argv[2]}x{i:02d}')\n")
        root = Path(__file__).resolve().parents[3]
        procs = [subprocess.Popen([sys.executable, "-c", code, str(self.folder), str(n)], cwd=root) for n in range(4)]
        self.assertEqual([p.wait(120) for p in procs], [0, 0, 0, 0])
        self.assertEqual(len(self.start(self.folder).user_dictionary()), 100)


if __name__ == "__main__":
    unittest.main()
