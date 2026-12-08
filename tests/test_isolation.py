"""A saved document holds the document: nothing about the program that made it (its session token, folders, notes kept on this computer,
spelling-service messages) travels inside the file or its recovery copy."""
import io
import zipfile

from .api_helpers import TOKEN, ApiCase


class WhatTravelsInTheFile(ApiCase):
    def test_a_saved_package_and_its_recovery_copy_hold_no_program_state(self):
        state = self.web.ok("POST", "/api/docs/new", {"name": "Isolated", "directory": str(self.docs)})
        sid, block = state["sid"], state["blocks"][0]["id"]
        self.web.ok("POST", f"/api/docs/{sid}/ops", {"op": {"op": "text", "block": block, "start": 0, "end": 0, "insert": "Only these wrods."}, "base": None})
        self.web.api("POST", f"/api/docs/{sid}/notes", {"block": block, "start": 0, "end": 4, "anchorText": "Only", "body": "PRIVATE-NOTE-9317"})
        self.web.api("POST", f"/api/docs/{sid}/proof", {"blocks": [block], "kinds": ["spelling", "grammar"]})
        session = self.app.sessions.get(sid)
        self.assertTrue(session.write_recovery())
        recovery = session.recovery_path().read_bytes()
        self.web.ok("POST", f"/api/docs/{sid}/save", {})
        forbidden = [TOKEN, "PRIVATE-NOTE-9317", str(self.root), self.root.as_posix(), "Traceback", "slai.writer.housekeeping", sid]
        for label, data in (("saved file", open(state["path"], "rb").read()), ("recovery copy", recovery)):
            with zipfile.ZipFile(io.BytesIO(data)) as package:
                content = "\n".join(package.read(name).decode("utf-8", "replace") for name in package.namelist())
            self.assertIn("Only these wrods.", content, label)
            for secret in forbidden:
                self.assertNotIn(secret, content, f"{label} contains {secret!r}")
