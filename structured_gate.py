"""The single door to the structured-data service, so Writer starts and works without the packages that feature needs.

``structured_service`` imports ruamel.yaml, markdown-it-py and jsonschema (with its referencing helpers) when it is loaded. Those are optional
packages: Writer starts without them and says exactly what is missing when a structured-data feature needs one (503 ``dependency_missing``),
like every other optional package (see ``dependencies.py``). So the modules that Writer imports at start-up (the operation registry, the AI
assistant, the routes) reach the service only through ``service`` below, which checks for the packages and imports the real module on first use.
"""
from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import Any

from .dependencies import require

STRUCT_KEY = "slai.writer.structured"                 # the extension key; a test checks it equals structured_service.STRUCT_KEY
NEEDED_FOR = "Structured data (JSON, YAML and Markdown diagrams and editing)"
PACKAGES = (("ruamel.yaml", "ruamel.yaml"), ("markdown_it", "markdown-it-py"), ("jsonschema", "jsonschema"),
            ("referencing", "referencing"), ("jsonschema_specifications", "jsonschema-specifications"), ("regex", "regex"))


def load() -> ModuleType:
    """The real ``structured_service`` module, or ``DependencyMissing`` naming the first package that is not installed."""
    for module, package in PACKAGES:
        require(module, needed_for=NEEDED_FOR, package=package)
    return import_module(".structured_service", __package__)


class _Service:
    """Looks every attribute up on the real module, importing it on first use."""

    def __getattr__(self, name: str) -> Any:
        return getattr(load(), name)


service = _Service()
