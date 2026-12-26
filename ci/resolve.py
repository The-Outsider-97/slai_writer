"""Decide which sibling commits this run of the integration gate tests, once, so that every job of the run tests the same ones.

    python ci/resolve.py --mode both|release|latest [--pins ci/release-pins.json]

``release`` uses the exact commits in the pins file; ``latest`` resolves the maintained branches named there. Prints (and, under GitHub
Actions, writes as the ``targets`` output) a JSON list of ``{"mode", "slai", "documaster", "playwright", "axe", "python", "node", "windows"}``."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPOSITORIES = {"slai": "https://github.com/The-Outsider-97/SLAI.git", "documaster": "https://github.com/The-Outsider-97/Documaster.git"}
SHA = re.compile(r"[0-9a-f]{40}")


def head(url: str, branch: str) -> str:
    out = subprocess.run(["git", "ls-remote", "--exit-code", url, f"refs/heads/{branch}"], check=True, capture_output=True, text=True, timeout=60)
    return out.stdout.split()[0]


def check_tools(pins: dict) -> None:
    """Every tool of the release gate is an exact version, for each operating system it is chosen for."""
    exact = {"playwright": pins.get("playwright"), "axe": pins.get("axe"), "node": pins.get("node")}
    exact |= {f"python.{name}": (pins.get("python") or {}).get(name) for name in ("Linux", "Windows")}
    exact |= {f"windows.{name}": (pins.get("windows") or {}).get(name) for name in ("libreoffice-fresh", "poppler")}
    exact |= {f"libreoffice.{name}": (pins.get("libreoffice") or {}).get(name) for name in ("Linux", "Windows")}
    for name, value in exact.items():
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(value or "")):
            raise ValueError(f"release pin '{name}' must be an exact version, not {value!r}")


def targets(mode: str, pins: dict, resolve=head) -> list[dict[str, str]]:
    found = []
    if mode in ("both", "release"):
        for name in REPOSITORIES:
            if not SHA.fullmatch(str(pins.get(name, ""))):
                raise ValueError(f"release pin '{name}' must be a full 40-character commit SHA, not {pins.get(name)!r}")
        check_tools(pins)
        found.append({"mode": "release", **{k: pins[k] for k in ("slai", "documaster", "playwright", "axe", "python", "node", "windows")}})
    if mode in ("both", "latest"):
        found.append({"mode": "latest", **{n: resolve(url, pins["latest"][n]) for n, url in REPOSITORIES.items()}, "playwright": "latest", "axe": "latest",
                      "python": {"Linux": "3.12", "Windows": "3.12"}, "node": "22", "windows": {}})
    if not found:
        raise ValueError(f"unknown mode {mode!r}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", default="both", choices=("both", "release", "latest"))
    parser.add_argument("--pins", type=Path, default=Path(__file__).with_name("release-pins.json"))
    args = parser.parse_args(argv)
    result = json.dumps(targets(args.mode, json.loads(args.pins.read_text(encoding="utf-8"))))
    print(result)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"targets={result}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
