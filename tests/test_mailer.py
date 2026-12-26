"""Account e-mail leaves the computer only through SLAI's Governance guard. A real SMTP conversation over a local socket; no mocked smtplib."""
from __future__ import annotations

import socketserver
import sys
import threading
import unittest

from ..mailer import SmtpMailer
from ...tools.errors import DependencyMissing

GUARD = "src.agents.governance.effect_boundary"


class _Smtp(socketserver.StreamRequestHandler):
    def handle(self):
        self.server.connections += 1
        self.wfile.write(b"220 local ready\r\n")
        data = False
        for raw in self.rfile:
            line = raw.rstrip(b"\r\n")
            if data:
                if line == b".":
                    data = False
                    self.wfile.write(b"250 stored\r\n")
                else:
                    self.server.lines.append(line)
                continue
            verb = line[:4].upper()
            if verb == b"DATA":
                data = True
                self.wfile.write(b"354 send it\r\n")
            elif verb == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 ok\r\n")


class MailerCase(unittest.TestCase):
    def setUp(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
        self.server.daemon_threads = True
        self.server.connections, self.server.lines = 0, []
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.mailer = SmtpMailer("127.0.0.1", self.server.server_address[1], "", "writer@localhost", False)

    def install_guard(self, mode):
        """Install SLAI's real effect boundary for one test; restore whatever was there."""
        try:
            from src.agents.governance import effect_boundary
        except ImportError as exc:
            self.skipTest(f"SLAI Governance is not importable here: {exc.name}")
        previous = effect_boundary.installed_effect_boundary()
        boundary = effect_boundary.EffectBoundary(None, mode_provider=lambda: mode)
        effect_boundary.install_effect_boundary(boundary)
        self.addCleanup(effect_boundary.install_effect_boundary, previous)
        return boundary

    def test_without_the_guard_module_the_message_is_sent(self):
        loaded = sys.modules.pop(GUARD, None)
        if loaded is not None:
            self.addCleanup(sys.modules.__setitem__, GUARD, loaded)
        self.mailer.send("person@example.org", "Code", "123456")
        self.assertIn(b"123456", self.server.lines)
        self.assertNotIn(GUARD, sys.modules)                       # sending did not import the agent stack

    def test_observe_mode_sends_and_counts_the_effect(self):
        boundary = self.install_guard("observe")
        self.mailer.send("person@example.org", "Code", "123456")
        self.assertEqual(self.server.connections, 1)
        self.assertIn("network_outbound", repr(boundary._cov))

    def test_a_refusal_stops_the_message_before_any_connection(self):
        self.install_guard("enforce")                              # outside a governed scope: SLAI refuses
        with self.assertRaises(DependencyMissing) as caught:
            self.mailer.send("person@example.org", "Code", "123456")
        self.assertIn("Governance", str(caught.exception))
        self.assertEqual((self.server.connections, self.server.lines), (0, []))


if __name__ == "__main__":
    unittest.main()
