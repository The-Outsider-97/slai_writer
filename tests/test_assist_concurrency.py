"""An accepted suggestion, and a word added to a document's dictionary, take effect exactly once however requests overlap.

The overlap is made deterministic by holding the document lock while the requests start: whatever a request reads or checks before it takes
the lock, both requests have read by the time either writes."""
import threading
import time
import unittest

from applications.tools.errors import AppError
from applications.slai_writer.assist import Assist
from .helpers import Workbench


def overlap(session, *calls):
    """Run ``calls`` in threads that are all in flight before any of them can write; return the errors they raised."""
    errors: list[Exception] = []

    def run(call):
        try:
            call()
        except AppError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(c,)) for c in calls]
    with session.lock:
        for t in threads:
            t.start()
        time.sleep(0.2)
    for t in threads:
        t.join(10)
    return errors


class SuggestionAndDictionaryConcurrency(Workbench):
    def propose_insert(self, assist, session, addition):
        block = session.doc["blocks"][0]
        end = len(block["text"])
        assist.proposals["p1"] = {"id": "p1", "sid": session.sid, "hunks": [
            {"id": "h1", "block": block["id"], "start": end, "end": end, "original": "", "replacement": addition, "status": "pending", "unverified": []}]}
        return block["id"]

    def text_of(self, session, block_id):
        return next(b["text"] for b in session.doc["blocks"] if b["id"] == block_id)

    def test_two_requests_accepting_one_insertion_insert_it_once(self):
        session, assist = self.new_session(text="First sentence."), Assist(self.app)
        block = self.propose_insert(assist, session, " Added once.")
        before = session.version
        errors = overlap(session, *[lambda: assist.apply(session, "p1", ["h1"])] * 2)
        self.assertEqual(self.text_of(session, block), "First sentence. Added once.")
        self.assertEqual(session.version, before + 1)
        self.assertEqual(len(errors), 1, errors)
        session.undo(None)
        self.assertEqual(self.text_of(session, block), "First sentence.")
        session.redo(None)
        self.assertEqual(self.text_of(session, block), "First sentence. Added once.")

    def test_a_retry_after_success_changes_nothing(self):
        session, assist = self.new_session(text="First sentence."), Assist(self.app)
        block = self.propose_insert(assist, session, " Added once.")
        assist.apply(session, "p1", ["h1"])
        version = session.version
        with self.assertRaises(AppError):
            assist.apply(session, "p1", ["h1"])
        self.assertEqual((session.version, self.text_of(session, block)), (version, "First sentence. Added once."))

    def test_one_stale_change_leaves_the_whole_suggestion_unapplied(self):
        session, assist = self.new_session(text="First sentence."), Assist(self.app)
        block = self.propose_insert(assist, session, " Added once.")
        assist.proposals["p1"]["hunks"].append({"id": "h2", "block": block, "start": 0, "end": 5, "original": "Other", "replacement": "Second",
                                                "status": "pending", "unverified": []})
        version = session.version
        with self.assertRaises(AppError):
            assist.apply(session, "p1", ["h1", "h2"])
        self.assertEqual((session.version, self.text_of(session, block)), (version, "First sentence."))
        self.assertEqual({h["status"] for h in assist.proposals["p1"]["hunks"]}, {"pending"})

    def test_words_added_to_the_document_dictionary_together_are_all_kept(self):
        session, assist = self.new_session(text="x"), Assist(self.app)
        words = [f"neologism{c}" for c in "abcdefghij"]
        errors = overlap(session, *[lambda w=w: assist.add_to_dictionary(session, w, "document") for w in words])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(session.doc["extensions"]["slai.writer"]["dictionary"]), words)


if __name__ == "__main__":
    unittest.main()
