"""Fault injection around crash-recovery copies: a copy left by a crash is removed only by something the person did with that copy, and a copy that
cannot be written is reported instead of passing as written."""
from unittest import mock

from .api_helpers import ApiCase


class RecoveryCopies(ApiCase):
    def setUp(self):
        super().setUp()
        for item in self.web.ok("GET", "/api/home")["recovery"]:          # leftovers of an earlier test in this class
            self.web.ok("DELETE", f"/api/recovery/{item['id']}")

    # -------------------------------------------------------------------------------------------------- helpers
    def type_into(self, state, text):
        block = state["blocks"][0]
        return self.web.ok("POST", f"/api/docs/{state['sid']}/ops",
                           {"op": {"op": "text", "block": block["id"], "start": 0, "end": len(block["text"]), "insert": text}, "base": None})

    def vanish(self, sid):
        """The program stops without closing anything: the session is gone, the files it wrote stay."""
        self.app.sessions.sessions.pop(sid)
        self.app.sessions.order.remove(sid)

    def crashed(self, name, words="typed just before the crash"):
        """A saved document, then unsaved words with a recovery copy, then a crash. Returns the document's path."""
        state = self.web.ok("POST", "/api/docs/new", {"name": name, "directory": str(self.docs)})
        self.type_into(state, words)
        self.assertTrue(self.app.sessions.get(state["sid"]).write_recovery())
        self.vanish(state["sid"])
        return state["path"]

    def offered(self):
        return self.web.ok("GET", "/api/home")["recovery"]

    def text_of_copy(self, rid):
        opened = self.web.ok("POST", f"/api/recovery/{rid}/open", {})
        text = opened["blocks"][0]["text"]
        self.vanish(opened["sid"])
        return text

    # ------------------------------------------------------------------------------- opening the saved file instead
    def test_closing_the_saved_file_keeps_the_crash_copy(self):
        path = self.crashed("Closed")
        state = self.web.ok("POST", "/api/docs/open", {"path": path})
        self.web.ok("POST", f"/api/docs/{state['sid']}/close", {})
        self.assertEqual([self.text_of_copy(r["id"]) for r in self.offered()], ["typed just before the crash"])

    def test_saving_the_saved_file_keeps_the_crash_copy(self):
        path = self.crashed("Saved")
        state = self.web.ok("POST", "/api/docs/open", {"path": path})
        self.type_into(state, "something else")
        self.web.ok("POST", f"/api/docs/{state['sid']}/save", {})
        self.assertEqual([self.text_of_copy(r["id"]) for r in self.offered()], ["typed just before the crash"])

    def test_new_unsaved_work_does_not_overwrite_the_crash_copy(self):
        path = self.crashed("Overwritten")
        state = self.web.ok("POST", "/api/docs/open", {"path": path})
        self.type_into(state, "a second attempt")
        self.assertTrue(self.app.sessions.get(state["sid"]).write_recovery())
        self.vanish(state["sid"])
        self.assertEqual(sorted(self.text_of_copy(r["id"]) for r in self.offered()), ["a second attempt", "typed just before the crash"])

    def test_discarding_new_edits_keeps_the_crash_copy(self):
        path = self.crashed("Discarded")
        state = self.web.ok("POST", "/api/docs/open", {"path": path})
        self.type_into(state, "never mind")
        self.web.ok("POST", f"/api/docs/{state['sid']}/close", {"discard": True})
        self.assertEqual([self.text_of_copy(r["id"]) for r in self.offered()], ["typed just before the crash"])

    # ----------------------------------------------------------------------------------- working on the copy itself
    def test_a_recovered_copy_is_replaced_by_its_successor_and_removed_by_saving(self):
        self.crashed("Recovered")
        opened = self.web.ok("POST", f"/api/recovery/{self.offered()[0]['id']}/open", {})
        self.assertEqual(self.offered(), [], "a copy that is open is not offered again")
        self.type_into(opened, "recovered and continued")
        self.assertTrue(self.app.sessions.get(opened["sid"]).write_recovery())
        self.assertEqual(len(list(self.app.store.recovery_dir.glob("*.sldc"))), 1, "one copy of one piece of unsaved work")
        self.web.ok("POST", f"/api/docs/{opened['sid']}/save-as", {"name": "Recovered kept", "directory": str(self.docs)})
        self.assertEqual(list(self.app.store.recovery_dir.glob("*")), [])

    # ------------------------------------------------------------------------------------------- when writing fails
    def test_a_copy_that_cannot_be_written_is_reported_and_tried_again(self):
        state = self.web.ok("POST", "/api/docs/new", {"name": "Full disk", "directory": str(self.docs)})
        self.type_into(state, "words at risk")
        session = self.app.sessions.get(state["sid"])
        full = mock.patch(f"{type(session).__module__}.atomic_write", side_effect=OSError(28, "No space left on device"))
        with full:
            for attempt in range(1, 4):
                self.app.tick(session.last_edit + 30 + attempt)
        failing = [e for e in self.app.health.snapshot()["failing"] if e["task"] == "recovery"]
        self.assertEqual([e["consecutive"] for e in failing], [3])
        self.assertTrue(session.recovery_dirty, "it must be tried again")
        self.app.tick(session.last_edit + 40)
        self.assertEqual([e for e in self.app.health.snapshot()["failing"] if e["task"] == "recovery"], [])
        self.assertFalse(session.recovery_dirty)
        self.web.ok("POST", f"/api/docs/{state['sid']}/close", {"discard": True})
