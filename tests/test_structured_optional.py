"""Writer starts and works without the packages structured data needs (ruamel.yaml, markdown-it-py, jsonschema), and says what is missing."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

SCRIPT = r'''
import sys
BLOCKED = ("ruamel", "markdown_it", "jsonschema", "referencing", "jsonschema_specifications", "regex")


class Blocker:                                    # an import of a blocked package fails exactly as if it were not installed
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, Blocker())
from applications.slai_writer import dependencies
_find_spec = dependencies.find_spec
dependencies.find_spec = lambda name, *a: None if name.split(".")[0] in BLOCKED else _find_spec(name, *a)
from applications.slai_writer import ops, routes, assist                     # start-up: registers every operation and route
from applications.slai_writer import structured_ops, structured_gate
from applications.tools.errors import DependencyMissing
assert "applications.slai_writer.structured_service" not in sys.modules, "the service was imported at start-up"
assert structured_ops.is_structured({"extensions": {structured_gate.STRUCT_KEY: {}}})
assert not structured_ops.is_structured({"type": "paragraph"})
try:
    structured_gate.service.validate_ext({})
except DependencyMissing as exc:
    message = str(exc)
    assert "ruamel.yaml" in message and "pip install" in message, message
else:
    raise AssertionError("a structured-data call without its packages must raise DependencyMissing")
print("ok")
'''


class StartsWithoutThePackages(unittest.TestCase):
    def test_starts_without_the_packages(self):
        with self.subTest("start up and the message"):
            done = subprocess.run([sys.executable, "-c", SCRIPT], cwd=ROOT, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr[-2000:])
            self.assertIn("ok", done.stdout)
        with self.subTest("the gate key is the service key"):
            from applications.slai_writer import structured_gate, structured_service
            self.assertEqual(structured_gate.STRUCT_KEY, structured_service.STRUCT_KEY)
            self.assertIs(structured_gate.load(), structured_service)


if __name__ == "__main__":
    unittest.main()
