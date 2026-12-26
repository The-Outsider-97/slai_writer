"""SLAI Writer's application object, settings, preferences and start-up. The shared mechanics (server, token handshake, config, database,
preferences file, SLAI lookup) come from ``applications.tools``; only what is specific to a writing application is here."""
from __future__ import annotations

import argparse
import hashlib
import logging
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...tools import slai
from ...tools.config import Field, load_section
from ...tools.errors import AppError, LimitExceeded, classify_oserror
from ...tools.server import Identity, LocalServer, Request, ServerOptions, add_server_arguments, refuse_remote_host, serve
from ...tools.storage import Prefs, atomic_write, atomic_write_text, default_data_dir, file_lock
from ...tools.validation import utc_now
from .. import __version__, comms, picker
from ..preferences import BUILTIN_CURSORS, CURSOR_KINDS, CURSOR_PATTERN, PREF_DEFAULTS, PREF_SCHEMA  # noqa: F401 - part of this module's public names
from .. import export as exporter
from ..academic import Academic
from ..accounts import AccountService
from ..assist import Assist
from ..cursors import Cursors
from ..docmaster import DocumasterLink
from ..embeds import Embeds
from ..export import Exchange
from ..library import Library
from ..mailer import make_mailer
from ..plans import NoBilling, Plans
from ..protect import MasterKey
from ..routes import router
from ..session import SessionManager
from ..signing import SigningService
from ..store import WriterStore
from ..workspace import WorkspaceService

SLUG, TITLE, DEFAULT_PORT = "writer", "Writer", 8770
LOG = logging.getLogger("slai.writer.housekeeping")
HERE = Path(__file__).resolve().parent.parent       # the Writer directory (this file is in its app/ package)
DEFAULT_CONFIG = HERE / "configs" / "config.yaml"
DEFAULT_PLANS = HERE / "configs" / "plans.yaml"

APP_FIELDS = {
    "port": Field(DEFAULT_PORT, 1, 65535),
    "max_request_bytes": Field(8 * 1024 * 1024, 16_384, 8 * 1024 * 1024),
    "max_upload_bytes": Field(32 * 1024 * 1024, 1024, 48 * 1024 * 1024),
    "backup_every_days": Field(7, 0, 365),
    "backup_keep": Field(8, 1, 100),
    "recovery_seconds": Field(3, 1, 600),
    "autosave_default_seconds": Field(60, 10, 3600),
    "library_root": Field("", kind=str),
}
ACCOUNT_FIELDS = {
    "session_hours": Field(12, 1, 24 * 14), "remember_days": Field(30, 1, 365), "device_trust_days": Field(30, 1, 365),
    "email_code_minutes": Field(5, 1, 60), "resend_seconds": Field(30, 1, 3600), "max_attempts": Field(5, 3, 20),
    "lockout_minutes": Field(15, 1, 24 * 60), "recovery_delay_hours": Field(24, 0, 24 * 14), "min_password_chars": Field(10, 8, 128),
}
MAIL_FIELDS = {"host": Field("", kind=str), "port": Field(587, 1, 65535), "username": Field("", kind=str), "sender": Field("", kind=str),
               "starttls": Field(True, kind=bool)}
SIGNATURE_FIELDS = {"max_distinct": Field(2, 1, 10), "max_samples": Field(20, 1, 200)}

@dataclass
class Settings:
    port: int
    max_request_bytes: int
    max_upload_bytes: int
    backup_every_days: int
    backup_keep: int
    recovery_seconds: int
    autosave_default_seconds: int
    library_root: str
    accounts: dict[str, Any]
    mail: dict[str, Any]
    signatures: dict[str, Any]
    data_dir: Path
    config_path: Path
    plans_path: Path
    note: str | None = None


def load_settings(config: str | None = None, data_dir: str | None = None, port: int | None = None, plans: str | None = None) -> Settings:
    path = Path(config) if config else DEFAULT_CONFIG
    app_values, note = load_section(path, "app", APP_FIELDS, label="Writer configuration", overrides={"port": port})
    accounts, _ = load_section(path, "accounts", ACCOUNT_FIELDS, label="Writer account settings")
    mail, _ = load_section(path, "mail", MAIL_FIELDS, label="Writer mail settings")
    signatures, _ = load_section(path, "signatures", SIGNATURE_FIELDS, label="Writer signature settings")
    return Settings(accounts=accounts, mail=mail, signatures=signatures, data_dir=Path(data_dir) if data_dir else default_data_dir(SLUG, TITLE),
                    config_path=path, plans_path=Path(plans) if plans else DEFAULT_PLANS, note=note, **app_values)


def default_library_root(settings: Settings) -> Path:
    if settings.library_root:
        return Path(settings.library_root).expanduser()
    docs = Path.home() / "Documents"
    return (docs if docs.exists() else Path.home()) / "SLAI Writer"


class Health:
    """What the background housekeeping (recovery files, autosave, account clean-up) has done, so that a persistent fault is visible
    in the log, in ``capabilities()`` and as a notice, and is never swallowed. The loop stays alive whatever a task raises.

    At most ``MAX_ENTRIES`` detailed entries are kept. Live documents need fewer (two per open document), and ``retain`` drops those of
    closed ones. Should the limit still be reached, the entry that has been quiet longest is folded into an overflow record, never the
    one that is failing now, so its count keeps rising and autosave can still back off and stop."""

    DEGRADED_AFTER = 3          # consecutive failures of one task (per document) before it is reported as degraded
    MAX_ENTRIES = 64
    OVERFLOW_VISIBLE_SECONDS = 900      # how long a degraded entry that had to be dropped keeps the status degraded

    def __init__(self, clock=time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}       # ordered: least recently failed first
        self._totals: dict[str, int] = {}
        self._overflow: dict[str, Any] = {"dropped": 0, "degraded": 0, "task": "", "error": "", "degraded_at": None}

    def ok(self, task: str, subject: str = "") -> None:
        with self._lock:
            entry = self._entries.get((task, subject))
            if entry is not None:
                entry["consecutive"] = 0
                entry["last_ok"] = self._clock()
                if subject:                       # a per-document entry is only kept while it is failing
                    del self._entries[(task, subject)]

    def failed(self, task: str, exc: BaseException, subject: str = "") -> int:
        """Record a failure (and log it with its traceback the first time and whenever the count reaches a multiple of 10); return the
        number of consecutive failures of this task."""
        with self._lock:
            key = (task, subject)
            entry = self._entries.pop(key, None) or {"task": task, "subject": subject, "failures": 0, "consecutive": 0, "last_ok": None}
            self._entries[key] = entry
            entry["failures"] += 1
            entry["consecutive"] += 1
            entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
            entry["last_error_at"] = self._clock()
            count = entry["consecutive"]
            self._totals[task] = self._totals.get(task, 0) + 1
            while len(self._entries) > self.MAX_ENTRIES:
                self._drop_one(keep=key)
        if count == 1 or count % 10 == 0:
            LOG.warning("Writer housekeeping task %r%s failed (%d in a row): %s", task, f" for {subject}" if subject else "", count, exc, exc_info=exc)
        return count

    def _drop_one(self, keep: tuple[str, str]) -> None:
        """Fold one per-document entry into the overflow record (the caller holds the lock): a quiet, not yet degraded one if there is one."""
        droppable = [k for k in self._entries if k[1] and k != keep]
        if not droppable:                         # only reachable with a limit smaller than the number of tasks
            droppable = [next(k for k in self._entries if k != keep)]
        victim = next((k for k in droppable if self._entries[k]["consecutive"] < self.DEGRADED_AFTER), droppable[0])
        entry = self._entries.pop(victim)
        self._overflow["dropped"] += 1
        if entry["consecutive"] >= self.DEGRADED_AFTER:
            self._overflow.update(degraded=self._overflow["degraded"] + 1, task=entry["task"], error=entry["error"], degraded_at=self._clock())

    def retain(self, subjects: set[str]) -> None:
        """Forget the per-document entries of documents that are no longer open. The totals keep their failures."""
        with self._lock:
            for key in [k for k in self._entries if k[1] and k[1] not in subjects]:
                del self._entries[key]

    def consecutive(self, task: str, subject: str = "") -> int:
        with self._lock:
            entry = self._entries.get((task, subject))
            return entry["consecutive"] if entry else 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            failing = [dict(e) for e in self._entries.values() if e["consecutive"]]
            totals, overflow = dict(self._totals), dict(self._overflow)
            at = overflow.pop("degraded_at")
            overflow["active"] = at is not None and self._clock() - at < self.OVERFLOW_VISIBLE_SECONDS
        degraded = overflow["active"] or any(e["consecutive"] >= self.DEGRADED_AFTER for e in failing)
        return {"status": "degraded" if degraded else ("warning" if failing else "ok"), "failing": failing, "totals": totals, "overflow": overflow}

    def degraded(self) -> list[dict[str, Any]]:
        state = self.snapshot()
        found = [e for e in state["failing"] if e["consecutive"] >= self.DEGRADED_AFTER]
        if not found and state["overflow"]["active"]:
            found.append({"task": state["overflow"]["task"], "subject": "", "error": state["overflow"]["error"], "consecutive": self.DEGRADED_AFTER})
        return found


class WriterApp:
    """Everything a request handler needs, passed explicitly instead of through module globals."""

    def __init__(self, settings: Settings, store: WriterStore, prefs: Prefs, root: Path | None, *, mailer: Any = None,
                 plans: Plans | None = None) -> None:
        self.settings = settings
        self.store = store
        self.prefs = prefs
        self.root = root
        self.started = time.time()
        self.sessions = SessionManager(store)
        self.key = MasterKey(settings.data_dir / "master.key")
        self.plans = plans or Plans(settings.plans_path)
        self.billing = NoBilling()
        self.mailer = mailer or make_mailer(settings.mail)
        self.accounts = AccountService(store.db, self.key, self.mailer, settings.accounts)
        self.docmaster = DocumasterLink(root, settings.data_dir).load()
        self.assist = Assist(self)
        self.signing = SigningService(self)
        self.workspace = WorkspaceService(settings.data_dir)
        self.exchange = Exchange(self)
        self.embeds = Embeds(self)
        self.academic = Academic(self)
        self.cursors = Cursors(settings.data_dir / "cursors")
        self.library_view = Library(self)
        self.library = default_library_root(settings)
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.health = Health()

    # -------------------------------------------------------------------------------------------------------- state
    def preferences(self) -> dict[str, Any]:
        return {**PREF_DEFAULTS, **self.prefs.snapshot()}

    # ---- the person's own words, kept across documents (a document's own dictionary lives in the document)
    MAX_USER_WORDS = 5000
    _dictionary_lock = threading.Lock()          # one per process: the read-modify-write below must not interleave between requests

    @staticmethod
    def _parse_dictionary(raw: bytes) -> tuple[list[str], list[str], bool]:
        """``(words, comment lines, damaged)``. Bytes that are not UTF-8 spoil only the lines they are on."""
        try:
            content, damaged = raw.decode("utf-8-sig"), False           # -sig: Windows editors may add a byte order mark
        except UnicodeDecodeError:
            content, damaged = raw.decode("utf-8-sig", errors="replace"), True
        lines = [line.strip() for line in content.splitlines()]
        words = [w for w in lines if w and not w.startswith("#") and "\ufffd" not in w]
        return words, [w for w in lines if w.startswith("#")], damaged

    @staticmethod
    def _dictionary_path(data_dir: Path, profile: str) -> Path:
        """Each account has its own words; people who are not signed in share the guest dictionary."""
        if profile == "guest":
            return data_dir / "user_dictionary.txt"
        return data_dir / "user_dictionaries" / f"{hashlib.sha256(profile.encode('utf-8')).hexdigest()[:32]}.txt"

    def user_dictionary(self, profile: str = "guest") -> list[str]:
        path = WriterApp._dictionary_path(self.settings.data_dir, profile)
        if profile != "guest" and not path.is_file():
            # Before accounts had their own file, every word went into the shared one: an account keeps seeing those words until
            # it adds its first own word, which copies them into its file.
            path = WriterApp._dictionary_path(self.settings.data_dir, "guest")
        cache = self.__dict__.setdefault("_user_words", {})
        cached = cache.get(path)
        try:
            stamp = path.stat().st_mtime_ns
            if cached is None or cached[0] != stamp:
                cache[path] = cached = (stamp, WriterApp._parse_dictionary(path.read_bytes())[0][: WriterApp.MAX_USER_WORDS])
        except FileNotFoundError:
            return []
        except OSError as exc:                   # not cached, so the next check reads the file again
            logging.getLogger("slai.writer.dictionary").warning("Your dictionary could not be read: %s", exc)
            return list(cached[1]) if cached else []
        return list(cached[1])

    def add_user_word(self, word: str, profile: str = "guest") -> list[str]:
        path = WriterApp._dictionary_path(self.settings.data_dir, profile)
        with WriterApp._dictionary_lock, file_lock(path.with_name(path.name + ".lock")):
            raw = b""
            for source in (path, WriterApp._dictionary_path(self.settings.data_dir, "guest")):
                try:
                    raw = source.read_bytes()
                    break
                except FileNotFoundError:
                    continue
                except OSError as exc:           # writing now would replace the words we could not read
                    raise classify_oserror(exc, "read your dictionary") from exc
            words, comments, damaged = WriterApp._parse_dictionary(raw)
            if word not in words and len(words) >= WriterApp.MAX_USER_WORDS:
                raise LimitExceeded(f"Your dictionary is full ({WriterApp.MAX_USER_WORDS} words).")
            if damaged:                          # keep the original bytes before rewriting the file
                atomic_write(path.with_name(f"{path.stem}.damaged-{time.time_ns()}.txt"), raw)
            words = sorted({*words, word})
            atomic_write_text(path, "\n".join([*comments, *words]) + "\n")
            self.__dict__.setdefault("_user_words", {}).pop(path, None)
        return words

    def profile_of(self, req: Request) -> tuple[str, dict[str, Any] | None]:
        """``(profile id, account)``: the signed-in account, or the guest profile."""
        account = self.accounts.account_for(req.headers.get("cookie", ""))
        return (account["id"], account) if account else ("guest", None)

    def plan_of(self, account: dict[str, Any] | None) -> str:
        if not account:
            return "guest"
        return self.accounts.effective_plan(account)

    def notices(self) -> list[dict[str, str]]:
        found: list[dict[str, str]] = []
        if self.settings.note:
            found.append({"kind": "info", "text": self.settings.note})
        if self.prefs.recovered:
            found.append({"kind": "warn", "text": self.prefs.recovered})
        if self.plans.note:
            found.append({"kind": "info", "text": self.plans.note})
        if not slai.sldc_info()["available"]:
            found.append({"kind": "error", "text": "SLAI's SLDC module was not found, so documents can't be opened or saved. Start SLAI Writer inside "
                                                    "the SLAI folder or pass --slai-root."})
        if not self.docmaster.available:
            found.append({"kind": "warn", "text": f"Documaster is unavailable ({self.docmaster.reason}); importing and exporting Word, OpenDocument, "
                                                    "PDF, HTML and Markdown files is off. SLDC documents are unaffected."})
        if self.store.db.upgraded:
            backup = self.store.db.migration_backup
            found.append({"kind": "info", "text": "Your SLAI Writer data was upgraded to the new format." +
                          (f" A copy from before the upgrade is in {backup.parent}." if backup else "")})
        for entry in self.health.degraded():
            what = {"autosave": "Autosave", "recovery": "Crash-recovery copies", "tick": "Background maintenance", "cleanup": "Account clean-up"}.get(entry["task"], entry["task"])
            found.append({"kind": "error" if entry["task"] in ("autosave", "recovery") else "warn",
                          "text": f"{what} keeps failing ({entry['error']}). Your document may not be backed up automatically: save it yourself and check the disk and folder permissions."})
        return found

    def capabilities(self) -> dict[str, Any]:
        return {
            "sldc": bool(slai.sldc_info()["available"]),
            "documaster": self.docmaster.status(),
            "email": self.mailer.status(),
            "billing": self.billing.status(),
            "ai": self.assist.status(),
            "workspace": self.workspace.status(),
            "qr": self.accounts.qr_available(),
            "nativePicker": picker.available(),
            "exportFormats": exporter.available_formats(self.docmaster),
            "crypto": self.signing.available(),
            "housekeeping": self.health.snapshot(),
        }

    def bootstrap(self, req: Request) -> dict[str, Any]:
        profile, account = self.profile_of(req)
        plan = self.plan_of(account)
        return {
            "app": {"name": TITLE, "version": __version__, "slai": slai.status(self.root)},
            "prefs": self.preferences(), "notices": self.notices(), "capabilities": self.capabilities(),
            "account": self.accounts.public(account) if account else None, "profile": profile, "plan": plan,
            "plans": self.plans.catalogue(plan), "storage": {"dataDir": str(self.settings.data_dir), "library": str(self.library)},
            "open": self.sessions.listing(), "now": utc_now(),
        }

    # ------------------------------------------------------------------------------------------------- housekeeping
    def start_housekeeping(self) -> None:
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._loop, name="writer-housekeeping", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        last_clean = 0.0
        delay = 1.0
        while not self.stop.wait(delay):
            delay = 1.0
            try:
                self.tick()
                self.health.ok("tick")
            except Exception as exc:  # noqa: BLE001 - housekeeping must not take the application down; it is recorded, logged and retried with a back-off
                delay = min(60.0, 2.0 ** min(self.health.failed("tick", exc), 6))
            if time.time() - last_clean > 300:
                last_clean = time.time()
                try:
                    self.accounts.cleanup()
                    self.health.ok("cleanup")
                except Exception as exc:  # noqa: BLE001
                    self.health.failed("cleanup", exc)

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        prefs = self.preferences()
        sessions = self.sessions.all()
        self.health.retain({self._subject(s) for s in sessions})
        for session in sessions:
            if not session.dirty or session.last_edit is None:
                continue
            idle = now - session.last_edit
            subject = self._subject(session)
            if idle >= self.settings.recovery_seconds and session.recovery_dirty:
                try:
                    session.write_recovery()
                    self.health.ok("recovery", subject)
                except Exception as exc:  # noqa: BLE001 - one document's fault must not stop the others
                    self.health.failed("recovery", exc, subject)
            on = prefs["autosave"] if session.autosave is None else session.autosave
            interval = prefs["autosave_seconds"]
            if on and session.path is not None and not session.readonly_reason and idle >= min(interval, 600):
                if session.saved_at is None or now - session.saved_at >= interval:
                    if now < getattr(session, "_autosave_retry_at", 0.0):
                        continue
                    try:
                        session.save()
                        self.health.ok("autosave", subject)
                    except AppError as exc:
                        if exc.code == "conflict":
                            note = "Autosave paused: the file was changed by another program. Choose how to combine the two versions."
                            if note not in session.notices:
                                session.notices.append(note)
                            session.autosave = False
                        else:
                            self._autosave_failed(session, exc, subject, now)
                    except Exception as exc:  # noqa: BLE001
                        self._autosave_failed(session, exc, subject, now)

    @staticmethod
    def _subject(session: Any) -> str:
        return str(getattr(session, "doc_id", "") or id(session))

    def _autosave_failed(self, session: Any, exc: BaseException, subject: str, now: float) -> None:
        """Retry an autosave that failed with a growing delay; after a few failures in a row stop trying and tell the person."""
        count = self.health.failed("autosave", exc, subject)
        session._autosave_retry_at = now + min(300.0, 5.0 * 2 ** (count - 1))
        if count >= Health.DEGRADED_AFTER:
            note = f"Autosave paused after {count} failed attempts ({type(exc).__name__}: {exc}). Save the document yourself and check the folder."
            if not any(n.startswith("Autosave paused after") for n in session.notices):
                session.notices.append(note)
            session.autosave = False

    def close(self) -> None:
        self.stop.set()
        for session in self.sessions.all():
            try:
                if session.dirty:
                    session.write_recovery()
            except Exception as exc:  # noqa: BLE001 - closing must finish, but a lost recovery copy is reported
                self.health.failed("recovery", exc, self._subject(session))
        self.assist.close()
        self.docmaster.close()
        self.store.close()


def automatic_backup(store: WriterStore, settings: Settings) -> Path | None:
    if settings.backup_every_days <= 0:
        return None
    folder = store.backups_dir
    existing = sorted(folder.glob("auto-*.sqlite3"), key=lambda p: p.stat().st_mtime) if folder.is_dir() else []
    made: Path | None = None
    if sum(store.counts().values()) and (not existing or time.time() - existing[-1].stat().st_mtime >= settings.backup_every_days * 86400):
        made = store.backup("auto")
        existing.append(made)
    for old in existing[: max(0, len(existing) - settings.backup_keep)]:
        try:
            old.unlink()
        except OSError as exc:
            LOG.warning("Could not remove the old backup %s: %s", old, exc)
    return made


def build_server(settings: Settings, token: str, *, root: Path | None, client_dir: Path | None = None, host: str = "127.0.0.1",
                 mailer: Any = None, plans: Plans | None = None) -> tuple[LocalServer, WriterApp]:
    store = WriterStore(settings.data_dir)
    try:
        prefs = Prefs(settings.data_dir / "prefs.json", PREF_SCHEMA)
        app = WriterApp(settings, store, prefs, root, mailer=mailer, plans=plans)
        options = ServerOptions(token=token, client_dir=client_dir or HERE / "dist", host=host, port=settings.port,
                                tools_web_dir=slai.applications_dir() / "tools" / "web",
                                asset_dirs=(HERE / "assets", slai.shared_assets_dir()), max_body_bytes=settings.max_request_bytes)
        return LocalServer(app, Identity(SLUG, TITLE), router, options), app
    except BaseException:
        store.close()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m applications.slai_writer", description=f"{TITLE}: a local document-authoring application.")
    add_server_arguments(parser, title=TITLE, default_port=DEFAULT_PORT)
    parser.add_argument("--plans", help="path to a plans.yaml (default: configs/plans.yaml)")
    args = parser.parse_args(argv)
    if refuse_remote_host(args.host, TITLE, "your documents"):
        return 2
    root = slai.activate(slai.find_slai_root(args.slai_root))
    try:                                              # before Writer serves a request or loads an agent
        host, communication_notice = comms.start()
    except Exception as exc:  # noqa: BLE001 - only ``required`` mode raises: then Writer does not start unprotected
        print(f"{TITLE} could not start: protected communication is required but not available ({exc}).", file=sys.stderr)
        return 1

    try:
        settings = load_settings(args.config, args.data_dir, args.port, args.plans)
        client_dir = Path(args.client_dir) if args.client_dir else HERE / "dist"
        if not (client_dir / "index.html").is_file():
            print(f"The web client is not built ({client_dir / 'index.html'} is missing). Run `npm install` and `npm run build` in {HERE}.",
                  file=sys.stderr)
            return 2
        token = args.token or secrets.token_urlsafe(32)
        server, app = build_server(settings, token, root=root, client_dir=client_dir, host=args.host)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    except AppError as exc:
        print(f"{exc.message} {exc.hint or ''}".strip(), file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"{TITLE} could not start: {exc.strerror or exc}. Is another copy already running? Try --port.", file=sys.stderr)
        return 1
    try:
        made = automatic_backup(app.store, settings)
    except (AppError, OSError) as exc:
        print(f"notice: the automatic backup was skipped ({getattr(exc, 'message', exc)})", file=sys.stderr)
        made = None
    app.start_housekeeping()

    def close() -> None:
        app.close()                      # agents are shut down here, before their endpoints are removed
        if host is not None:
            host.stop()

    notes = [n["text"] for n in app.notices()] + ([communication_notice] if communication_notice else []) + ([f"Database backed up to {made}"] if made else [])
    details = [("Data", str(settings.data_dir)), ("Library", str(app.library)), ("SLAI", str(root) if root else "not found"),
               ("Config", str(settings.config_path))]
    return serve(server, title=TITLE, version=__version__, url=f"http://127.0.0.1:{server.port}/?token={token}", details=details,
                 notes=notes, open_browser=not args.no_browser, on_close=close)
