"""The editor's check never waits behind SLAI's first load: Writer's own findings come at once, and the full pass follows when loading is done."""
import threading
import time
import types
import unittest
from pathlib import Path

from applications.slai_writer.assist import Assist
from .helpers import Workbench


SLAI_ROOT = Path(__file__).resolve().parents[3]                              # where the word lists Writer reads directly are


class FirstLoad(Workbench):
    def setUp(self):
        super().setUp()
        self.app.root = SLAI_ROOT

    def slow_assist(self):
        """An Assist whose two SLAI loads block until released (the loads are replaced; everything else is real)."""
        assist = Assist(self.app)
        release, calls = threading.Event(), []

        def load_spelling():
            calls.append("spelling")
            release.wait(10)
            assist._spell = types.SimpleNamespace(check=lambda word: types.SimpleNamespace(is_correct=True, checkable=True, suggestions=[]))
            return assist._spell

        def load_grammar():
            calls.append("grammar")
            release.wait(10)
            assist._grammar = object()
            return assist._grammar

        assist._checker, assist._grammar_engines = load_spelling, load_grammar
        self.addCleanup(release.set)
        return assist, release, calls

    def test_writers_own_findings_are_returned_while_slai_loads(self):
        session = self.new_session(text="Teh report is ready.")
        assist, release, calls = self.slow_assist()
        started = time.monotonic()
        out = assist.proofread(session, wait=False)
        again = assist.proofread(session, wait=False)
        self.assertLess(time.monotonic() - started, 5)                       # neither request sat behind the blocked load
        self.assertIn("Teh", [issue["text"] for issue in out["issues"]])
        self.assertEqual(out["retryAfter"], 5)
        self.assertIn("still loading", out["reason"])
        self.assertNotIn("SLAI spell checker", out["providers"])
        self.assertEqual(again["retryAfter"], 5)
        release.set()
        assist._loader.join(10)
        self.assertEqual(calls, ["spelling", "grammar"])                     # one load, however many requests arrived

    def test_after_loading_the_next_check_uses_slai(self):
        session = self.new_session(text="Teh report is ready.")
        assist, release, _ = self.slow_assist()
        assist.proofread(session, ("spelling",), wait=False)
        release.set()
        assist._loader.join(10)
        out = assist.proofread(session, ("spelling",), wait=False)
        self.assertIn("SLAI spell checker", out["providers"])
        self.assertIsNone(out["retryAfter"])

    def test_a_supplied_checker_is_never_treated_as_loading(self):
        session = self.new_session(text="Teh report is ready.")
        assist = Assist(self.app, spell_factory=lambda: types.SimpleNamespace(check=lambda w: types.SimpleNamespace(is_correct=True, checkable=True, suggestions=[])))
        self.assertFalse(assist._loading({"spelling", "grammar"}))


if __name__ == "__main__":
    unittest.main()
