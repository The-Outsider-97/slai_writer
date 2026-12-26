"""A time limit for the regular expressions a JSON Schema brings with it.

A schema can arrive inside someone else's document, and Python's ``re`` can neither be interrupted nor share the interpreter while it
backtracks: one crafted pattern stops all of Writer. The screen in ``validate`` refuses the known shapes but cannot recognise them all.
So while Writer validates, jsonschema's pattern matching goes through the ``regex`` package, which takes a time limit. Outside
``limited()`` jsonschema behaves exactly as before."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

import regex
from jsonschema import _keywords, _legacy_keywords, _utils

BUDGET_SECONDS = 2.0                         # for all the pattern matching of one validation; ordinary patterns need microseconds
_left: ContextVar[list[float] | None] = ContextVar("slai_writer_pattern_seconds", default=None)


class PatternTimeout(Exception):
    def __init__(self, pattern: str) -> None:
        super().__init__(pattern)
        self.pattern = pattern


def _search(pattern: str, string: str, flags: int = 0) -> Any:
    left = _left.get()
    if left is None:
        return re.search(pattern, string, flags)
    if left[0] <= 0:
        raise PatternTimeout(pattern)
    started = time.monotonic()
    try:
        return regex.search(pattern, string, flags, timeout=left[0], concurrent=True)
    except TimeoutError:
        raise PatternTimeout(pattern) from None
    finally:
        left[0] -= time.monotonic() - started


class _Re:
    """``re`` with a ``search`` that observes the time limit."""

    search = staticmethod(_search)

    def __getattr__(self, name: str) -> Any:
        return getattr(re, name)


for _module in (_keywords, _legacy_keywords, _utils):
    _module.re = _Re()


@contextmanager
def limited(seconds: float | None = None) -> Iterator[None]:
    token = _left.set([BUDGET_SECONDS if seconds is None else seconds])
    try:
        yield
    finally:
        _left.reset(token)
