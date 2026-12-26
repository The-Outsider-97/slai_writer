"""E-mail transport for verification and recovery codes.

Writer sends mail only through an SMTP server the person configures (``configs/config.yaml`` -> ``mail``; the password comes from the
``SLAI_WRITER_SMTP_PASSWORD`` environment variable). With no server configured the transport is *unavailable*, and everything that
needs e-mail (sign-up, password reset, secure recovery) says so instead of pretending a message was sent. No code is ever shown on
screen or written to a log as a stand-in for e-mail.
"""
from __future__ import annotations

import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from typing import Any, Protocol

from ..tools.errors import DependencyMissing


def _guard_outbound(host: str) -> None:
    """Ask SLAI Governance before anything leaves this computer. Its guard exists only once the Governance agent has installed it, which
    imports this module; so if it is not loaded there is nothing to ask, and Writer does not import the agent stack to find that out."""
    boundary = sys.modules.get("src.agents.governance.effect_boundary")
    if boundary is None:
        return
    try:
        boundary.guard_effect("network_outbound", host, personal=True)
    except PermissionError as exc:
        raise DependencyMissing("SLAI Governance did not allow this e-mail to be sent.",
                                hint="Nothing was sent or created. Check SLAI's governance settings.") from exc
    except Exception as exc:
        # GovernanceDenied and revoked authorisations are SLAI errors; anything the guard raises means: do not send.
        raise DependencyMissing(f"SLAI Governance could not authorise this e-mail ({type(exc).__name__}).",
                                hint="Nothing was sent or created. Check SLAI's governance settings.") from exc


class Mailer(Protocol):
    def status(self) -> dict[str, Any]: ...
    def send(self, to: str, subject: str, body: str) -> None: ...


class UnavailableMailer:
    reason = ("E-mail delivery is not configured on this computer, so verification codes cannot be sent. "
              "Set mail.host and mail.sender in configs/config.yaml (see docs/OPERATIONS.md).")

    def status(self) -> dict[str, Any]:
        return {"configured": False, "reason": self.reason}

    def send(self, to: str, subject: str, body: str) -> None:
        raise DependencyMissing(self.reason, hint="You can continue as a guest: documents work fully offline without an account.")


class SmtpMailer:
    def __init__(self, host: str, port: int, username: str, sender: str, starttls: bool) -> None:
        self.host, self.port, self.username, self.sender, self.starttls = host, port, username, sender, starttls

    def status(self) -> dict[str, Any]:
        return {"configured": True, "host": self.host, "port": self.port, "reason": None}

    def send(self, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = self.sender, to, subject
        message.set_content(body)
        password = os.environ.get("SLAI_WRITER_SMTP_PASSWORD", "")
        _guard_outbound(self.host)
        try:
            with smtplib.SMTP(self.host, self.port, timeout=20) as smtp:
                if self.starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if self.username:
                    smtp.login(self.username, password)
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException) as exc:
            raise DependencyMissing(f"The verification e-mail could not be sent ({type(exc).__name__}).",
                                    hint="Check the mail settings and your network, then try again. Nothing was created.") from exc


def make_mailer(settings: dict[str, Any]) -> Mailer:
    if settings.get("host") and settings.get("sender"):
        return SmtpMailer(settings["host"], settings["port"], settings.get("username", ""), settings["sender"], settings.get("starttls", True))
    return UnavailableMailer()
