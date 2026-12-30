"""Write down exactly what a gate job tested: the three commits, the interpreter, every installed package and the outside tools.

    python record.py --out manifest.json --mode release --expect-slai SHA --expect-documaster SHA --expect-writer SHA --expect-python 3.12   (run from the SLAI checkout)

Exits non-zero if a checkout is not at the commit the run resolved, if another Python than the chosen one answers to ``python`` or, in ``release`` mode, if the interpreter, LibreOffice or any installed
package is not the version in release-pins.json and constraints-release.txt."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path


def output(*command: str) -> str | None:
    if shutil.which(command[0]) is None:
        return None
    run = subprocess.run(command, capture_output=True, text=True, timeout=120)
    return (run.stdout or run.stderr).strip().splitlines()[0] if run.returncode == 0 and (run.stdout or run.stderr).strip() else None


INSTALLERS = {"pip", "setuptools", "wheel"}      # come with the interpreter, which is pinned itself


def constraints(path: Path) -> dict[str, str]:
    lines = (line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {normal(name): version for name, version in (line.split("==", 1) for line in lines if line)}


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def runs_on(version: str, chosen: str) -> bool:
    return f"{version}.".startswith(f"{chosen}.")


def differences(manifest: dict, pins: dict, pinned: dict[str, str], system: str) -> list[str]:
    """What was installed that the release pins do not describe."""
    found = []
    if manifest["python"] != pins["python"][system]:
        found.append(f"Python is {manifest['python']}, pinned {pins['python'][system]}")
    office = re.search(r"\d+(?:\.\d+)+", manifest["libreoffice"] or "")
    if office is None or not f"{office.group()}.".startswith(pins["libreoffice"][system] + "."):
        found.append(f"LibreOffice is {manifest['libreoffice']}, pinned {pins['libreoffice'][system]}")
    for name, version in sorted(manifest["packages"].items()):
        if normal(name) not in INSTALLERS and pinned.get(normal(name)) != version:
            found.append(f"{name} is {version}, pinned {pinned.get(normal(name), 'nowhere')}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--expect-slai", required=True)
    parser.add_argument("--expect-documaster", required=True)
    parser.add_argument("--expect-writer", required=True)
    parser.add_argument("--expect-python", required=True, help="the version the job chose, such as 3.12.10, or 3.12 for any 3.12")
    parser.add_argument("--root", type=Path, default=Path("."), help="the SLAI checkout")
    args = parser.parse_args(argv)
    places = {"slai": args.root, "writer": args.root / "applications" / "slai_writer", "documaster": args.root / "applications" / "Documaster"}
    commits = {name: subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
               for name, path in places.items()}
    office = output("soffice.com", "--version") or output("soffice", "--version")      # on Windows only soffice.com prints to a pipe
    lock = places["writer"] / "package-lock.json"
    manifest = {
        "mode": args.mode, "commits": commits, "python": platform.python_version(), "platform": platform.platform(),
        "packages": {d.metadata["Name"].lower(): d.version for d in distributions()},
        "node": output("node", "--version"), "libreoffice": office,
        "packageLockSha256": hashlib.sha256(lock.read_bytes()).hexdigest() if lock.is_file() else None,
    }
    args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "packages"}, indent=2))
    wrong = [n for n, want in (("slai", args.expect_slai), ("documaster", args.expect_documaster), ("writer", args.expect_writer)) if commits[n] != want]
    for name in wrong:
        print(f"{name} is at {commits[name]}, not at the commit this run resolved", file=sys.stderr)
    if not runs_on(manifest["python"], args.expect_python):
        wrong.append("python")
        print(f"This is Python {manifest['python']} ({sys.executable}), not the {args.expect_python} this job chose", file=sys.stderr)
    here = Path(__file__).parent
    drift = [] if args.mode != "release" else differences(
        manifest, json.loads((here / "release-pins.json").read_text(encoding="utf-8")), constraints(here / "constraints-release.txt"), platform.system())
    for line in drift:
        print(f"Not the release environment: {line}", file=sys.stderr)
    return 1 if wrong or drift else 0


if __name__ == "__main__":
    sys.exit(main())
