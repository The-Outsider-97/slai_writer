"""The release gate tests exact versions only: a pin that is not exact is refused, and an environment that differs from the pins fails."""
import importlib.util
import json
import unittest
from pathlib import Path

CI = Path(__file__).resolve().parents[1] / "ci"


def load(name):
    spec = importlib.util.spec_from_file_location(f"writer_ci_{name}", CI / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolve, record = load("resolve"), load("record")
PINS = json.loads((CI / "release-pins.json").read_text(encoding="utf-8"))


class ReleasePins(unittest.TestCase):
    def manifest(self, system, **changes):
        packages = {**record.constraints(CI / "constraints-release.txt"), "pip": "99"}
        return {"python": PINS["python"][system], "libreoffice": f"LibreOffice {PINS['libreoffice'][system]}.2 0123abcd", "packages": packages, **changes}

    def test_release_pins(self):
        with self.subTest("the committed pins are exact and reach every job"):
            [target] = resolve.targets("release", PINS)
            self.assertEqual({k: target[k] for k in ("slai", "documaster", "playwright", "axe", "python", "node", "windows")},
                             {k: PINS[k] for k in ("slai", "documaster", "playwright", "axe", "python", "node", "windows")})
            self.assertEqual(PINS["windows"]["libreoffice-fresh"], PINS["libreoffice"]["Windows"])
        with self.subTest("a branch a range or a missing version is refused"):
            for change in ({"slai": "SLAI-v.2.5"}, {"documaster": "d9073a7"}, {"node": "22"}, {"playwright": "latest"}, {"python": {"Linux": "3.12.16"}},
                           {"windows": {"libreoffice-fresh": "26.8.3"}}, {"libreoffice": {"Linux": "24.2", "Windows": "26.8.3"}}):
                with self.subTest(change), self.assertRaises(ValueError):
                    resolve.targets("release", {**PINS, **change})
        with self.subTest("another python than the chosen one is noticed"):
            self.assertTrue(record.runs_on("3.12.10", "3.12.10") and record.runs_on("3.12.10", "3.12"))
            self.assertFalse(record.runs_on("3.13.18", "3.12") or record.runs_on("3.12.1", "3.12.10") or record.runs_on("3.1.2", "3.12"))
        with self.subTest("package names are compared as pip compares them"):
            packages = {"PyYAML": "1", "ruamel.yaml": "2", "pdfminer_six": "3"}
            manifest = self.manifest("Linux", packages=packages)
            self.assertEqual(record.differences(manifest, PINS, {"pyyaml": "1", "ruamel-yaml": "2", "pdfminer-six": "3"}, "Linux"), [])

    def test_only_the_pinned_environment_passes(self):
        pinned = record.constraints(CI / "constraints-release.txt")
        for system in ("Linux", "Windows"):
            self.assertEqual(record.differences(self.manifest(system), PINS, pinned, system), [])
            packages = self.manifest(system)["packages"]
            for change in ({"python": "3.12.1"}, {"libreoffice": None}, {"libreoffice": "LibreOffice 24.2.70.1"}, {"packages": {**packages, "pypdf": "7.3.1"}},
                           {"packages": {**packages, "unlisted": "1.0"}}):
                with self.subTest(system=system, change=list(change)):
                    self.assertEqual(len(record.differences(self.manifest(system, **change), PINS, pinned, system)), 1)


if __name__ == "__main__":
    unittest.main()
