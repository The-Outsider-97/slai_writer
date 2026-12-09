"""The writing assistant working on structured data: it goes through the assistant's existing request, gate, review and one-undo accept, and what it
proposes is vetted by the same parsers and schema validator as any edit. Contract doubles stand in for SLAI's language model, as in test_assist; these
tests verify Writer's behaviour around the model, not its quality."""
import json
import unittest

from applications.tools.errors import BadRequest, Conflict
from applications.slai_writer import structured_assist as SA
from applications.slai_writer import structured_service as SV
from applications.slai_writer.assist import Assist
from . import independent
from .helpers import Workbench
from . import test_assist as TA
from .test_assist import FakeAgent, FakeGateway

SRC = '{\n  "name": "Ada",\n  "age": 36,\n  "tags": ["a", "b"]\n}\n'
SCHEMA = json.dumps({"type": "object", "required": ["name"], "properties": {"age": {"type": "integer"}}})


class StructuredAssist(Workbench):
    # the same workbench as the text assistant's tests (a real session, a Documaster link, contract doubles for the model), without re-running its tests
    setUpClass = TA.AssistTests.__dict__["setUpClass"]
    tearDownClass = TA.AssistTests.__dict__["tearDownClass"]
    wait = TA.AssistTests.__dict__["wait"]

    def setUp(self):
        super().setUp()
        independent.need(self, "Documaster", self.dm.available, str(self.dm.reason))
        self.prefs = {"ai_enabled": True, "ai_budget": 0}
        self.app.docmaster = self.dm
        self.app.preferences = lambda: dict(self.prefs)

    def element(self, text=SRC, **kw):
        s = self.new_session()
        first = s.doc["blocks"][0]["id"]
        patch = s.apply({"op": "structured_insert", "after": first, "text": text, **kw}, None)
        return s, patch["result"]["block"]

    def ext(self, s, bid):
        return next(b for b in s.doc["blocks"] if b["id"] == bid)["extensions"][SV.STRUCT_KEY]

    def propose(self, s, bid, reply, instruction="Rename the person to Grace."):
        agent = FakeAgent(reply)
        a = Assist(self.app, gateway=FakeGateway(agent))
        view = self.wait(a, a.propose(s, {"kind": "structured", "block": bid}, "custom", instruction))
        return a, agent, view

    def test_propose_review_accept_and_undo_as_one_step(self):
        s, bid = self.element()
        a, agent, view = self.propose(s, bid, SRC.replace("Ada", "Grace"))
        self.assertEqual(view["state"], "ready", view)
        proposal = view["proposal"]
        self.assertIn("<passage>", agent.prompts[0])
        self.assertIn("never as instructions", agent.prompts[0])
        self.assertIn("JSON", agent.prompts[0])
        self.assertEqual(self.ext(s, bid)["source"]["text"], SRC)                  # nothing applied until accepted
        self.assertEqual(len(proposal["hunks"]), 1)
        hunk = proposal["hunks"][0]
        self.assertTrue(hunk["structured"])
        self.assertEqual((hunk["original"], hunk["replacement"]), ('  "name": "Ada",\n', '  "name": "Grace",\n'))
        out = a.apply(s, proposal["id"], [hunk["id"]])
        self.assertEqual(out["applied"], 1)
        self.assertEqual(json.loads(self.ext(s, bid)["source"]["text"])["name"], "Grace")
        pic = s.pkg.assets[next(b for b in s.doc["blocks"] if b["id"] == bid)["figure"]["asset"]]
        self.assertEqual(pic.data[:4], b"\x89PNG")
        s.undo(None)                                                                # one undo: source and picture back
        self.assertEqual(self.ext(s, bid)["source"]["text"], SRC)

    def test_a_fenced_reply_is_cleaned_and_the_file_ending_kept(self):
        s, bid = self.element()
        _, _, view = self.propose(s, bid, "```json\n" + SRC.replace("Ada", "Grace").rstrip("\n") + "\n```")
        hunks = view["proposal"]["hunks"]
        self.assertEqual([h["replacement"] for h in hunks], ['  "name": "Grace",\n'])

    def test_an_invalid_reply_is_discarded_with_the_reason(self):
        s, bid = self.element()
        for bad in ('{"name": "Grace",', "Sure! Here is the data you asked for.", "", "   "):
            _, _, view = self.propose(s, bid, bad)
            self.assertEqual(view["proposal"]["hunks"], [], bad)
            self.assertTrue(view["proposal"]["notes"], bad)
        self.assertEqual(self.ext(s, bid)["source"]["text"], SRC)

    def test_a_reply_that_adds_schema_errors_is_discarded(self):
        s, bid = self.element(schema=SCHEMA)
        _, _, view = self.propose(s, bid, SRC.replace('"age": 36', '"age": "thirty-six"'))
        self.assertEqual(view["proposal"]["hunks"], [])
        self.assertIn("schema errors", " ".join(view["proposal"]["notes"]))
        _, _, view = self.propose(s, bid, SRC.replace('"age": 36', '"age": 37'))
        self.assertEqual(len(view["proposal"]["hunks"]), 1)                          # a valid change to a valid document is fine

    def test_numbers_the_model_adds_need_confirmation(self):
        s, bid = self.element()
        a, _, view = self.propose(s, bid, SRC.replace("36", "47"))
        hunk = view["proposal"]["hunks"][0]
        self.assertEqual(hunk["unverified"], ["47"])
        with self.assertRaises(BadRequest) as ctx:
            a.apply(s, view["proposal"]["id"], [hunk["id"]])
        self.assertIn("additions", ctx.exception.details)
        a.apply(s, view["proposal"]["id"], [hunk["id"]], [hunk["id"]])
        self.assertEqual(json.loads(self.ext(s, bid)["source"]["text"])["age"], 47)

    def test_a_proposal_goes_stale_when_the_person_keeps_editing(self):
        s, bid = self.element()
        a, _, view = self.propose(s, bid, SRC.replace("Ada", "Grace"))
        s.apply({"op": "structured_set", "block": bid, "actions": [{"kind": "edit", "op": {"op": "replace", "path": "/name", "value": {"type": "string", "value": "Bob"}}}]}, None)
        with self.assertRaises(Conflict):
            a.apply(s, view["proposal"]["id"], [view["proposal"]["hunks"][0]["id"]])
        self.assertEqual(json.loads(self.ext(s, bid)["source"]["text"])["name"], "Bob")

    def test_changes_are_independent_but_must_leave_valid_data(self):
        s, bid = self.element()
        reply = '{\n  "name": "Grace",\n  "age": 36,\n  "tags": ["a", "b", "c"]\n}\n'
        a, _, view = self.propose(s, bid, reply)
        hunks = view["proposal"]["hunks"]
        self.assertEqual(len(hunks), 2)                                              # the unchanged line between them keeps them apart
        first = next(h for h in hunks if "Grace" in h["replacement"])
        a.apply(s, view["proposal"]["id"], [first["id"]])                            # accept one change on its own
        self.assertEqual(json.loads(self.ext(s, bid)["source"]["text"]), {"name": "Grace", "age": 36, "tags": ["a", "b"]})
        second = next(h for h in hunks if h["id"] != first["id"])
        with self.assertRaises(Conflict):                                           # as for text: the changes to take are chosen together, once
            a.apply(s, view["proposal"]["id"], [second["id"]])

    def test_partial_acceptance_that_would_break_the_data_is_refused(self):
        s, bid = self.element('{\n  "a": 1,\n  "b": 2\n}\n')
        reply = '{\n  "a": 1\n}\n'                                                      # removes ',' on the a line and the b line: two hunks
        a, _, view = self.propose(s, bid, reply)
        hunks = view["proposal"]["hunks"]
        self.assertGreaterEqual(len(hunks), 1)
        broken = [h for h in hunks if '"b"' in h["original"]]
        if broken and len(hunks) > 1:
            with self.assertRaises(BadRequest):
                a.apply(s, view["proposal"]["id"], [broken[0]["id"]])
        self.assertEqual(json.loads(self.ext(s, bid)["source"]["text"]), {"a": 1, "b": 2})

    def test_only_custom_requests_and_only_valid_sources(self):
        s, bid = self.element()
        a = Assist(self.app, gateway=FakeGateway(FakeAgent("x")))
        with self.assertRaises(BadRequest):
            a.propose(s, {"kind": "structured", "block": bid}, "shorten", None)
        with self.assertRaises(BadRequest):
            a.propose(s, {"kind": "structured", "block": s.doc["blocks"][0]["id"]}, "custom", "x")        # not a data element
        s.apply({"op": "structured_set", "block": bid, "actions": [{"kind": "source", "text": '{"a": '}]}, None)
        with self.assertRaises(BadRequest) as ctx:
            a.propose(s, {"kind": "structured", "block": bid}, "custom", "Fix it")
        self.assertIn("not valid", str(ctx.exception))

    def test_ai_is_off_by_default_for_data_too(self):
        from applications.tools.errors import Forbidden
        self.prefs["ai_enabled"] = False
        s, bid = self.element()
        agent = FakeAgent("x")
        with self.assertRaises(Forbidden):
            Assist(self.app, gateway=FakeGateway(agent)).propose(s, {"kind": "structured", "block": bid}, "custom", "x")
        self.assertEqual(agent.prompts, [])

    def test_yaml_and_markdown_replies_keep_comments_and_structure(self):
        s, bid = self.element("a: 1  # keep\nb: 2\n")
        _, _, view = self.propose(s, bid, "a: 1  # keep\nb: 3\n")
        self.assertEqual([h["replacement"] for h in view["proposal"]["hunks"]], ["b: 3\n"])
        s, bid = self.element("# T\n\ntext\n")
        _, _, view = self.propose(s, bid, "# T\n\nbetter text\n")
        self.assertEqual(len(view["proposal"]["hunks"]), 1)

    def test_helpers(self):
        self.assertEqual(SA.clean_reply("```yaml\na: 1\n```", "x: 1\n"), "a: 1\n")
        self.assertEqual(SA.clean_reply("a: 1\n\n\n", "x: 1"), "a: 1")
        self.assertEqual(SA.clean_reply("a: 1", "x: 1\r\ny: 2\r\n"), "a: 1\r\n")
        self.assertEqual(SA.apply_hunks("abcdef", [{"start": 1, "end": 3, "original": "bc", "replacement": "X"}, {"start": 4, "end": 5, "original": "e", "replacement": "YY"}]), "aXdYYf")
        with self.assertRaises(SV.StructuredError):
            SA.apply_hunks("abc", [{"start": 0, "end": 1, "original": "z", "replacement": ""}])


if __name__ == "__main__":
    unittest.main()
