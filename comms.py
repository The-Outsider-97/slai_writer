"""SLAI Writer under SLAI's protected communication (``src.communication``).

Writer composes nothing itself: its launcher asks the shared host composition to start, as every SLAI launcher does, and its calls to SLAI
agents are recorded with the same execution hook. With ``communication.mode`` off (SLAI's default) nothing changes. A record says which
agent was called and how the call ended, never what the text was. Document edits are not agent messages and are not recorded here: they
happen only in ``DocumentSession.apply``, after the person accepted them."""
from __future__ import annotations

import os
from importlib import import_module
from typing import Any

from .dependencies import installed

# The roles Documaster's gateway can load, under the names SLAI's factory gives those agents. The factory also starts the Governance
# agent before the first of them; if that one is not approved, SLAI shuts it down again and closes the Governance state it shares.
AGENT_NAMES = tuple(f"{role.title()}Agent" for role in
                    ("language", "reader", "privacy", "safety", "quality", "observability", "handler", "planning", "governance"))


def _available() -> bool:
    if not (installed("applications.tools.communication") and installed("src.communication.communication_host")):
        return False
    # SLAI checkouts whose host has no GLOBAL_CONFIG read their settings through the agent stack, which needs torch.
    return hasattr(import_module("src.communication.communication_host"), "GLOBAL_CONFIG") or installed("torch")


def start() -> tuple[Any | None, str | None]:
    """``(host, notice)``; call ``host.stop()`` when Writer closes. Raises in ``required`` mode when a prerequisite is missing."""
    if _available():
        from ..tools.communication import start_for_application
        return start_for_application(extra_agents=AGENT_NAMES)
    # A SLAI checkout from before this layer, or one that needs libraries Writer does not: only a person who asked for it needs to hear that it is not there.
    wanted = os.environ.get("SLAI_COMMUNICATION_MODE", "").strip().lower()
    if wanted == "required":
        raise RuntimeError("this SLAI checkout cannot provide protected communication")
    return None, "Protected communication is off: this SLAI checkout cannot provide it." if wanted == "diagnostic" else None


def record_agent_calls(gateway: Any, unavailable: type[Exception]) -> None:
    """Record every call made through ``gateway``. A call whose record is refused, or in ``required`` mode cannot be written, is reported
    as ``unavailable`` (the person's text is not handed on, or the answer is withheld), so Writer falls back to its own tools and says why."""
    if not installed("src.communication.communication_integration"):
        return
    from src.communication.communication_integration import APPLICATION_PRINCIPAL, observe_execution

    plain = gateway.call

    def call(role: str, fn: Any, budget_s: float | None = None) -> Any:
        from_agent: list[BaseException] = []
        try:
            with observe_execution(f"{role.title()}Agent", {}, caller=APPLICATION_PRINCIPAL):
                try:
                    return plain(role, fn, budget_s)
                except BaseException as exc:
                    from_agent.append(exc)
                    raise
        except Exception as exc:
            if from_agent and exc is from_agent[0]:
                raise
            reason = f"its communication record was refused or could not be written ({type(exc).__name__})"
            raise unavailable(f"The {role} agent was not used: {reason}", details={"role": role, "reason": reason}) from exc

    gateway.call = call
