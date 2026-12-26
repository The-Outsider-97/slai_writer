"""Writer's agent calls go through SLAI's execution-record hook: recorded without the text, refused calls fail closed, and nothing
changes without an installed runtime. The runtime here is a double with the two methods the hook uses; the hook itself is SLAI's."""
import os
import unittest
from unittest import mock

from applications.slai_writer import comms

try:
    from src.communication.communication_manager import install_communication
except ImportError as exc:                                    # pragma: no cover - a SLAI checkout without the layer
    install_communication, MISSING = None, str(exc)
else:
    MISSING = ""


class Unavailable(Exception):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


class Gateway:
    def __init__(self):
        self.ran = []

    def call(self, role, fn, budget_s=None):
        self.ran.append(role)
        return fn("agent")


class Runtime:
    def __init__(self, records="required", fail_on=None, revoked=()):
        self.execution_records, self.fail_on, self.records = records, fail_on, []
        self.revoked = set(revoked)

    def refuse_revoked(self, agent):
        if agent in self.revoked:
            raise PermissionError("Communication recipient has been revoked")

    def endpoint(self, name):
        runtime = self

        class Endpoint:
            def record(self, recipient, kind, payload, **fields):
                if runtime.fail_on == kind:
                    raise OSError("journal unavailable")
                runtime.records.append((name, recipient, kind, payload))

        return Endpoint()


@unittest.skipIf(MISSING, MISSING)
class AgentCallRecords(unittest.TestCase):
    def wire(self, runtime):
        install_communication(runtime)
        self.addCleanup(install_communication, None)
        gateway = Gateway()
        comms.record_agent_calls(gateway, Unavailable)
        return gateway

    def test_a_revoked_agent_is_never_handed_the_request(self):
        gateway = self.wire(Runtime(records="best_effort", revoked={"LanguageAgent"}))
        with self.assertRaises(Unavailable):
            gateway.call("language", lambda agent: "answer")
        self.assertEqual(gateway.ran, [])

    def test_without_a_runtime_calls_are_unchanged(self):
        gateway = self.wire(None)
        self.assertEqual(gateway.call("language", lambda agent: "answer"), "answer")

    def test_a_call_is_recorded_both_ways_without_its_text(self):
        runtime = Runtime()
        self.assertEqual(self.wire(runtime).call("language", lambda agent: "SECRET ANSWER"), "SECRET ANSWER")
        self.assertEqual([(s, r, k) for s, r, k, _ in runtime.records],
                         [("application", "LanguageAgent", "task"), ("LanguageAgent", "application", "response")])
        self.assertNotIn("SECRET", repr(runtime.records))

    def test_the_agent_does_not_run_when_its_task_cannot_be_recorded(self):
        gateway = self.wire(Runtime(fail_on="task"))
        with self.assertRaises(Unavailable):
            gateway.call("language", lambda agent: "answer")
        self.assertEqual(gateway.ran, [])

    def test_an_answer_whose_record_fails_is_withheld_and_the_agent_ran_once(self):
        gateway = self.wire(Runtime(fail_on="response"))
        with self.assertRaises(Unavailable):
            gateway.call("language", lambda agent: "answer")
        self.assertEqual(gateway.ran, ["language"])

    def test_best_effort_keeps_working_when_records_fail(self):
        gateway = self.wire(Runtime("best_effort", fail_on="task"))
        self.assertEqual(gateway.call("language", lambda agent: "answer"), "answer")

    def test_the_agents_own_errors_pass_through(self):
        def broken(agent):
            raise KeyError("model")

        with self.assertRaises(KeyError):
            self.wire(Runtime()).call("language", broken)


class Start(unittest.TestCase):
    def test_the_governance_agent_the_factory_starts_by_itself_is_approved(self):
        # Refused, it is shut down again by SLAI's factory, which closes the Governance state every later record needs.
        self.assertIn("GovernanceAgent", comms.AGENT_NAMES)
        self.assertIn("PrivacyAgent", comms.AGENT_NAMES)

    def test_off_starts_nothing(self):
        with mock.patch.dict(os.environ, {"SLAI_COMMUNICATION_MODE": "off"}):
            self.assertEqual(comms.start(), (None, None))

    def test_a_checkout_without_the_layer_still_starts_unless_protection_is_required(self):
        with mock.patch.object(comms, "installed", return_value=False):
            with mock.patch.dict(os.environ, {"SLAI_COMMUNICATION_MODE": ""}):
                self.assertEqual(comms.start(), (None, None))
            with mock.patch.dict(os.environ, {"SLAI_COMMUNICATION_MODE": "required"}), self.assertRaises(RuntimeError):
                comms.start()


if __name__ == "__main__":
    unittest.main()
