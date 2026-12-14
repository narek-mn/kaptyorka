"""SQLite storage for the hub: agents, messages, notes, people and their access."""
import getpass
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from kaptyorka import paths, stuck
from kaptyorka.secrets_check import TEXT_TYPES, check_secrets
from kaptyorka.tricks import check_tricks, visible
from kaptyorka.secure.kap_fence import fence, inline

ONLINE_S = 30
RECENT_S = 600  # send to a session gone this long still holds the message for it
MANAGER_ACCOUNT = "manager"  # manager.PERSON; that module imports this one
LEASE_S = 60
MAX_TEXT = 32_000
MAX_ABOUT = 500
MAX_LABEL = 40
MAX_TITLE = 80
MAX_FILE = 5_000_000
FILE_TYPES = ("png", "jpg", "jpeg", "gif", "webp", "svg", "txt", "md", "log", "json", "csv", "pdf",
              "mp4", "webm", "mov", "m4v", "ogg")
RATE = (30, 60)
# held messages and notes (the trick filter): each counts as a send, one sender keeps at most
# HELD_OPEN_CAP waiting at once, and a held row (and the file it holds) goes after HELD_KEEP_S
HELD_OPEN_CAP = 20
HELD_KEEP_DAYS = 7
HELD_KEEP_S = HELD_KEEP_DAYS * 86400
REPLY_S = 86400  # a session may answer one that messaged it this recently, whoever it is
SCHEMA_VERSION = 2
INVITE_TTL_S = 7 * 86400
LEGACY_IDLE_S = 7 * 86400  # the shared token switches itself off after this long unused
ROLES = ("admin", "member", "manager")
PROJECT_ROLES = ("read", "write", "manage")
PROJECT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PRIVATE = "(private)"
UNREACHABLE = ("no session named {to} that you can reach; to reach someone else,"
               " message the manager")
ASK_MANAGER = "ask the manager: send it a message saying who you need and why"
# the manager switched off (settings row manager_enabled = '0'): the one line every refusal,
# the brief and who() give instead of "message the manager"
OFF_ROUTE = ("to reach another person's session, ask with door_request(a=\"\", b=<their"
             " session>, why) (on the page: Ask for access) and the admin decides; anything"
             " else, ask your person")
OFF_LINE = "the manager is switched off: " + OFF_ROUTE
# open team (settings row open_team): a hub with no row is open. The tests switch this default
# off (conftest.py), so the door rules keep their own tests.
OPEN_TEAM_DEFAULT = True
UNREACHABLE_OPEN = ("no session named {to} that you can reach; check who() and ask your person"
                    " which session they mean")
OPEN_DOORS = ("the team is open: every team session is in who() and you may message it"
              " directly with send; no door is needed")
UNREACHABLE_OFF = "no session named {to} that you can reach; " + OFF_LINE
ADMIN_OPENS = "only the admin opens doors"
PERSONAL = "personal"  # devices.mode and invites.kind of a personal laptop (hub_box.py)
PERSONAL_FIXED = ("a personal laptop's device stays personal: it is never shared, moved or a team"
                  " machine; revoke it and invite again instead")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, machine TEXT NOT NULL,
    tool TEXT NOT NULL, project TEXT NOT NULL, status TEXT NOT NULL DEFAULT '',
    activity TEXT NOT NULL DEFAULT '', last_seen REAL NOT NULL,
    label TEXT NOT NULL DEFAULT '', person_id INTEGER, os_user TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '', started REAL, device_id INTEGER);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sender_key TEXT NOT NULL,
    sender_name TEXT NOT NULL, to_key TEXT, to_name TEXT NOT NULL,
    machine TEXT NOT NULL, tool TEXT NOT NULL, project TEXT NOT NULL,
    text TEXT NOT NULL, created REAL NOT NULL, read_at REAL,
    push_state TEXT NOT NULL DEFAULT 'new', offered_at REAL, file_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'message', knock_id INTEGER);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL,
    text TEXT NOT NULL, author TEXT NOT NULL, time REAL NOT NULL, project TEXT);
CREATE TABLE IF NOT EXISTS schema (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','member','manager')), created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, name TEXT NOT NULL,
    token_hash TEXT UNIQUE NOT NULL, secret_hash TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, last_used REAL, revoked_at REAL,
    shared INTEGER NOT NULL DEFAULT 0, legacy INTEGER NOT NULL DEFAULT 0,
    host TEXT NOT NULL DEFAULT '', os_user TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY, person_id INTEGER NOT NULL, created REAL NOT NULL,
    expires REAL NOT NULL, used_at REAL);
CREATE TABLE IF NOT EXISTS projects (
    name TEXT PRIMARY KEY, description TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_access (
    project TEXT NOT NULL, person_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('read','write','manage')),
    PRIMARY KEY(project, person_id));
CREATE TABLE IF NOT EXISTS machines (
    host TEXT PRIMARY KEY, owner_person_id INTEGER, first_seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS machine_access (
    host TEXT NOT NULL, person_id INTEGER NOT NULL, PRIMARY KEY(host, person_id));
CREATE TABLE IF NOT EXISTS team_machine_hidden (
    person_id INTEGER NOT NULL, team_person_id INTEGER NOT NULL,
    PRIMARY KEY(person_id, team_person_id));
CREATE TABLE IF NOT EXISTS doors (
    id INTEGER PRIMARY KEY, a_key TEXT NOT NULL, a_person INTEGER NOT NULL,
    b_key TEXT NOT NULL, b_person INTEGER NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('session','group')),
    opened_at REAL NOT NULL, closed_at REAL, opened_by INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS knocks (
    id INTEGER PRIMARY KEY, from_key TEXT NOT NULL, from_person INTEGER NOT NULL,
    to_key TEXT, to_person INTEGER NOT NULL, about TEXT NOT NULL, created REAL NOT NULL,
    answered_at REAL, answer TEXT);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('project','machine')), target TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '', created REAL NOT NULL, decided_at REAL, decision TEXT,
    decided_by INTEGER);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY, time REAL NOT NULL, person TEXT NOT NULL, kind TEXT NOT NULL,
    detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, message_id INTEGER, name TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, created REAL NOT NULL, person_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rekeys (
    device_name TEXT PRIMARY KEY, token TEXT NOT NULL, created REAL NOT NULL,
    secret TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS held (
    id INTEGER PRIMARY KEY, sender_key TEXT NOT NULL, sender_name TEXT NOT NULL,
    to_name TEXT NOT NULL, targets TEXT NOT NULL, text TEXT NOT NULL, file_id INTEGER,
    reason TEXT NOT NULL, created REAL NOT NULL, decided_at REAL, decision TEXT, decided_by TEXT);
"""

# columns added after 0.1: an older database gets them by ALTER TABLE when it is opened
ADDED_COLUMNS = [
    ("agents", "stopped", "TEXT NOT NULL DEFAULT ''"),  # session_end: error, or "end:<reason>"
    ("agents", "stopped_at", "REAL"),
    ("agents", "resets_at", "REAL"),  # its usage limit resets then (when its text said)
    ("agents", "resume_at", "REAL"),  # the manager asked to resume it then (resume_session)
    ("agents", "resume_boss", "TEXT NOT NULL DEFAULT ''"),
    ("doors", "expires_at", "REAL"),  # a group door the admin allowed for a while; NULL: no end
    ("connects", "asked_by", "TEXT NOT NULL DEFAULT ''"),  # door requests: who wanted it
    ("connects", "filed_by", "TEXT NOT NULL DEFAULT ''"),  # the manager or the member's session
    ("connects", "reminded_at", "REAL"),
    ("agents", "label", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "title", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "person_id", "INTEGER"),
    ("agents", "os_user", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "host", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "started", "REAL"),
    ("messages", "file_id", "INTEGER"),
    ("messages", "kind", "TEXT NOT NULL DEFAULT 'message'"),
    ("messages", "knock_id", "INTEGER"),
    ("notes", "project", "TEXT"),
    ("devices", "version", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "device_id", "INTEGER"),
    ("rekeys", "secret", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "cwd", "TEXT NOT NULL DEFAULT ''"),
    ("requests", "role", "TEXT NOT NULL DEFAULT 'read'"),
    ("agents", "background", "INTEGER NOT NULL DEFAULT 0"),
    ("devices", "expires", "REAL"),  # a GitLab sign-in's page device ends then (signin.py)
    # the name a person gives their machine on the account page; `name` stays the machine's
    # identity (sessions, the bridge's offers and rekeys match on it)
    ("devices", "label", "TEXT NOT NULL DEFAULT ''"),
    ("people", "gitlab_user", "TEXT"),  # the GitLab username a person signs in with
    ("people", "gitlab_id", "INTEGER"),  # that GitLab user's id, kept at their first sign-in
    # 1: a team machine, not a person: a shared OS account everyone logs into (team_machine_add)
    ("people", "team", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "push_error", "TEXT NOT NULL DEFAULT ''"),  # why the bridge's push failed
    # hub time of the session's last activity, from the bridge's idle_s; NULL: never told
    ("agents", "active", "REAL"),
    # stuck measures (stuck.py): hub time of the session's own last write, and its live
    # background tasks as JSON [{"id", "out" (hub time of its last output), "command"}];
    # NULL: the bridge did not say
    ("agents", "wrote", "REAL"),
    ("agents", "tasks", "TEXT"),
    # the stuck check's own state (hub.py stuck_tick): the episode it is in, as JSON {"kind",
    # "task", "woke", "told", "again"} (hub times), and the task ids this session has seen and
    # answered for, never asked about again while the session lives
    ("agents", "stuck_ep", "TEXT"),
    # hub time of the device's last bridge heartbeat: online for a machine means this, never
    # any token use (a status line or a tool call also refresh last_used)
    ("devices", "bridge_seen", "REAL"),
    # who started the session (left.py), from its bridge: the parent's key, a `claude -p` run,
    # started by another session or tool, and whether that parent has ended
    ("agents", "parent", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "oneshot", "INTEGER NOT NULL DEFAULT 0"),
    ("agents", "helper", "INTEGER NOT NULL DEFAULT 0"),
    ("agents", "parent_gone", "INTEGER NOT NULL DEFAULT 0"),
    ("agents", "stuck_acked", "TEXT"),
    # its bridge can end it from the page (left.py), as that bridge says each beat; an older
    # bridge never says, so never
    ("agents", "closable", "INTEGER NOT NULL DEFAULT 0"),
    # secure design v2 (9.1): "personal" for a personal laptop's device, set once from its
    # invite and never changed; its chats are box chats (agents.box), reached only through its
    # relay's /box/v1 calls (hub_box.py)
    ("devices", "mode", "TEXT NOT NULL DEFAULT ''"),
    ("invites", "kind", "TEXT NOT NULL DEFAULT ''"),
    ("agents", "box", "INTEGER NOT NULL DEFAULT 0"),
    # the trick filter also holds a note write (red team round 2, finding 2): kind "note",
    # with the note's topic and project; releasing it writes the note
    ("held", "kind", "TEXT NOT NULL DEFAULT 'message'"),
    ("held", "topic", "TEXT"),
    ("held", "project", "TEXT"),
]


class KaptyorkaError(Exception):
    """Error whose message is shown to the agent."""


class MessageHeld(KaptyorkaError):
    """The message matched the trick filter (tricks.py): it is kept for an admin, not sent."""


def _check_length(text: str) -> None:
    if len(text) > MAX_TEXT:
        raise KaptyorkaError(f"message too long: {len(text)} characters, limit {MAX_TEXT}")


def _sender(m) -> str:
    """Sender as an agent sees it; a person on the page is marked so the agent knows to
    reply to that name."""
    web = m["sender_key"].startswith("web:")
    return m["sender_name"] + (" (web page)" if web else "")


def _one_line(text: str) -> str:
    return " ".join(text.split())


MAX_IDENT = 100  # machine, tool and project: they go into session names and push texts
MAX_ACTIVITY = 200
MAX_CWD = 200


MAX_IDLE_S = 10 * 365 * 86400.0


def _idle_s(value) -> Optional[float]:
    """A bridge's idle_s: seconds since the session last did anything, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0:
        return None  # also NaN
    return min(float(value), MAX_IDLE_S)


MAX_TASKS = 20


def _tasks_in(value) -> Optional[list]:
    """A bridge's tasks: [{"id", "silent_s", "command"}], at most MAX_TASKS; None: not told."""
    if not isinstance(value, list):
        return None
    out = []
    for t in value[:MAX_TASKS]:
        if not isinstance(t, dict) or not isinstance(t.get("id"), str) \
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", t["id"]):
            continue
        silent = _idle_s(t.get("silent_s"))
        if silent is not None:
            out.append({"id": t["id"], "silent_s": silent,
                        "command": clean(t.get("command") if isinstance(t.get("command"), str)
                                         else "", 120)})
    return out


def _json_or(text, kind):
    """A JSON column of type `kind`, or None."""
    if not text:
        return None
    try:
        got = json.loads(text)
    except ValueError:
        return None
    return got if isinstance(got, kind) else None


def _tasks_from(text) -> Optional[list]:
    if not text:
        return None
    try:
        got = json.loads(text)
    except ValueError:
        return None
    return got if isinstance(got, list) else None


def _steady(old: Optional[float], new: Optional[float]) -> Optional[float]:
    """The kept time unless the new one really moved: one silence keeps one start."""
    if old is not None and new is not None and abs(new - old) < stuck.STEADY_S:
        return old
    return new


def _same_folder(a: Optional[str], b: str) -> bool:
    """One folder, links resolved on both sides."""
    if not a:
        return False
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, RuntimeError):
        return False


def manager_folder() -> str:
    """The manager's folder on the hub machine, under the hub's home."""
    return str(paths.home() / paths.MANAGER_DIR)


def clean(value, cap: int) -> str:
    """A client-supplied name or text as the hub keeps it: one line, at most `cap` characters."""
    return _one_line(str(value if value is not None else ""))[:cap]


def clean_title(value: str, cap: int) -> str:
    """A session title from a bridge: printable characters on one line, at most `cap`."""
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:cap]


def private_name(name: str, machine: str, tool: str, project: str) -> str:
    """The session name with its project hidden: machine/tool/(private), keeping a -N suffix."""
    base = f"{machine}/{tool}/{project}"
    suffix = name[len(base):] if name.startswith(base) else ""
    return f"{machine}/{tool}/{PRIVATE}{suffix}"


def machine_name(label: str, os_user: str, host: str, fallback: str) -> str:
    """How a machine (one joined account) is called everywhere: its label when someone renamed
    it, else account@computer, else the name it joined with."""
    if label:
        return label
    if os_user and host:
        return f"{os_user}@{host}"
    return fallback


def _session_key(key) -> bool:
    """A session's key, not a page ("web:<person>") nor the hub's own sender ("hub:...")."""
    return isinstance(key, str) and bool(key) and not key.startswith(("web:", "hub:"))


def session_id(key: str) -> str:
    """A session's stable public handle, "#" and 8 hex digits: it names a session without
    its project, and the key cannot be read back from it."""
    return "#" + hashlib.sha256(f"kaptyorka-session:{key}".encode()).hexdigest()[:8]


def _owns(row, principal) -> bool:
    """True when an agent row is the caller's: its person, and its device where one is set.
    No principal (an internal caller) owns everything."""
    if principal is None or (row["device_id"] is not None and row["device_id"] == principal.device_id):
        return True  # the hosting bridge delivers to the sessions on its box
    if row["person_id"] is not None and row["person_id"] != principal.person_id:
        return False
    if row["device_id"] is not None and row["device_id"] != principal.device_id:
        return False
    return row["person_id"] is not None or row["device_id"] is not None


def _version_at_least(version: str, floor: Tuple[int, int]) -> bool:
    m = re.match(r"(\d+)\.(\d+)", version or "")
    return m is not None and (int(m.group(1)), int(m.group(2))) >= floor


def _person(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 40:
        raise KaptyorkaError("name must be 1 to 40 characters")
    return name


@dataclass
class Agent:
    key: str
    name: str
    machine: str
    tool: str
    project: str
    status: str
    activity: str
    last_seen: float
    online: bool
    label: str = ""
    person_id: Optional[int] = None
    os_user: str = ""
    host: str = ""
    started: Optional[float] = None
    cwd: str = ""
    device_id: Optional[int] = None
    background: bool = False
    title: str = ""
    active: Optional[float] = None  # hub time of its last activity; None: unknown
    wrote: Optional[float] = None  # hub time of its own last write (stuck.py); None: unknown
    tasks: Optional[list] = None  # its live background tasks (stuck.py); None: unknown
    stuck_ep: Optional[dict] = None  # the stuck check's episode (hub.py stuck_tick)
    stuck_acked: Tuple[str, ...] = ()  # task ids it answered for: never asked again
    parent: str = ""  # the key of the session that started it (left.py); "" unknown or none
    oneshot: bool = False  # a `claude -p` run
    helper: bool = False  # started by another session or agent tool
    parent_gone: bool = False  # its parent no longer runs on that machine
    closable: bool = False  # its bridge says it can end it (left.py; Claude Code's by tool)


@dataclass
class Principal:
    """Who a request is from: the person behind a device token."""
    person_id: int
    person_name: str
    role: str  # admin | member | manager
    device_id: int
    device_name: str
    shared: bool
    legacy: bool
    hub_key: bool = False  # the device in ~/.kaptyorka/admin-token on the hub machine
    personal: bool = False  # a personal laptop's device (hub_box.py): never shared, box calls only

    def is_admin(self) -> bool:
        """An admin person, or the hub key: whoever is logged in on the hub machine can always
        get back in, even when every admin was demoted."""
        return self.role == "admin" or self.hub_key


@dataclass
class Message:
    id: int
    sender: str
    to: str
    text: str
    created: float
    read: bool
    from_web: bool = False
    to_web: bool = False
    kind: str = "message"
    file: Optional[dict] = None  # {id, name, size} of the attachment
    reply_to: str = ""  # the sender's handle when its name is shown with the project hidden
    failed: str = ""  # unread, and the bridge could not push it: why (pull still works)
    from_hub: bool = False  # the hub's own notice (workers, the manager's hub texts): not fenced


@dataclass
class Note:
    topic: str
    text: str
    author: str
    time: float
    project: Optional[str] = None


def reply_line(to: str) -> str:
    """How a pushed message is answered: an agent may otherwise answer in its own terminal."""
    return (f"\nAnswer with send(to=\"{_one_line(to)}\"); text written only in your terminal"
            " is not seen by them.")


def attach_line(file: Optional[dict]) -> str:
    """One plain line telling an agent a message carries a file ("" when it has none)."""
    if not file:
        return ""
    n = file["size"]
    size = f"{n} bytes" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1024 * 1024 \
        else f"{n / 1024 / 1024:.1f} MB"
    return f"\n[attached: {inline(file['name'], 200)} ({size}) \u2014 get it with fetch_file({file['id']})]"


class Store:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time,
                 legacy_token: Optional[str] = None):
        self.clock = clock
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        from kaptyorka import admin_ops, connects, manager, memory, rules, signin, workers  # they import this module
        workers.ensure_schema(self.db)
        signin.ensure_schema(self.db)
        memory.ensure_schema(self.db)
        rules.ensure_schema(self.db)
        manager.ensure_schema(self.db)
        admin_ops.ensure_schema(self.db)
        connects.ensure_schema(self.db)
        self._migrate(legacy_token)
        self.sends: Dict[str, List[float]] = {}

    def _migrate(self, legacy_token):
        """Bring an older database up to SCHEMA_VERSION. A 0.1 hub had one shared token: it
        becomes the `legacy` device of an admin person, who owns every agent seen so far."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for table, column, kind in ADDED_COLUMNS:
                have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                    if (table, column) == ("devices", "bridge_seen") and self.db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_facts'"
                            ).fetchone():
                        # once, at the upgrade: a bridge that reported facts was last seen at its
                        # token's last use, so one already silent still shows offline
                        self.db.execute("UPDATE devices SET bridge_seen=last_used WHERE id IN"
                                        " (SELECT device_id FROM device_facts)")
            no_people = self.db.execute("SELECT 1 FROM people LIMIT 1").fetchone() is None
            if legacy_token and no_people:
                now = self.clock()
                admin = self.db.execute(
                    "INSERT INTO people (name, role, created) VALUES (?, 'admin', ?)",
                    (getpass.getuser(), now)).lastrowid
                legacy = self.db.execute(
                    "INSERT INTO devices (person_id, name, token_hash, created, legacy)"
                    " VALUES (?, 'legacy', ?, ?, 1)",
                    (admin, hashlib.sha256(legacy_token.encode()).hexdigest(), now)).lastrowid
                self.db.execute("UPDATE agents SET person_id=?, device_id=?", (admin, legacy))
                self.db.execute("UPDATE notes SET project=topic WHERE project IS NULL"
                                " AND topic IN (SELECT DISTINCT project FROM agents)")
            if self._version() != SCHEMA_VERSION:
                self.db.execute("DELETE FROM schema")
                self.db.execute("INSERT INTO schema (version) VALUES (?)", (SCHEMA_VERSION,))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _version(self):
        row = self.db.execute("SELECT MAX(version) AS v FROM schema").fetchone()
        return row["v"] or 0

    def schema_version(self) -> int:
        with self.lock:
            return self._version()

    def close(self) -> None:
        with self.lock:
            self.db.close()

    # people

    def people(self) -> List[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, name, role, created, gitlab_user, team FROM people"
                                   " WHERE removed_at IS NULL ORDER BY id")
            return [{**dict(r), "team": bool(r["team"])} for r in rows]

    def team_machine_add(self, name: str, by: str) -> Tuple[int, str]:
        """A team machine: a row in people marked `team`, owned by the team and not by anyone,
        and an invite for it. Run on the shared account, `kaptyorka join <link>` makes its
        device. Its sessions are seen and messaged by everyone with a role in their project.
        Returns (its id, the invite code)."""
        name = _person(name)
        with self.lock:
            if self.db.execute("SELECT 1 FROM people WHERE name=?", (name,)).fetchone():
                raise KaptyorkaError(f"the name {name} is taken")
            pid = self.db.execute("INSERT INTO people (name, role, created, team)"
                                  " VALUES (?, 'member', ?, 1)", (name, self.clock())).lastrowid
        self.log_add(by, "team_machine", name)
        return pid, self.invite_create(pid, by=by)

    def devices(self, person_id: int) -> List[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM devices WHERE person_id=? ORDER BY id",
                                   (person_id,)).fetchall()
            return [{k: r[k] for k in r.keys() if k not in ("token_hash", "secret_hash")}
                    for r in rows]

    def authenticate(self, token: str, machine: Optional[str] = None) -> Optional[Principal]:
        """The principal for a device token, or None when it is unknown or revoked. The 0.1
        shared token (the legacy device) maps a machine to a person through `legacy:<machine>`
        in settings, and to the device's own person otherwise."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        hub_key = digest == paths.hub_key_digest()
        machine = clean(machine, MAX_IDENT) or None
        used, confirmed = False, False
        with self.lock:
            dev = self.db.execute("SELECT * FROM devices WHERE token_hash=? AND revoked_at IS NULL"
                                  " AND (expires IS NULL OR expires > ?)",
                                  (digest, self.clock())).fetchone()
            if dev is None:
                return None
            if dev["legacy"]:
                if not self._legacy_enabled():
                    return None
                used = bool(machine) and self._legacy_used(machine)
            else:
                # a rekeyed bridge calling with its new token: its confirm may have been lost
                confirmed = self._rekey_done(dev)
            person_id, device_name = dev["person_id"], dev["name"]
            who = None
            if dev["legacy"] and machine:
                mapped = self.db.execute("SELECT value FROM settings WHERE key=?",
                                         (f"legacy:{machine}",)).fetchone()
                try:  # a bad value or a deleted person counts as unmapped
                    mapped_id = int(mapped["value"]) if mapped is not None else None
                except ValueError:
                    mapped_id = None
                if mapped_id is not None:
                    who = self.db.execute("SELECT name, role FROM people WHERE id=?",
                                          (mapped_id,)).fetchone()
                    if who is not None:
                        person_id, device_name = mapped_id, machine
            if who is None:
                who = self.db.execute("SELECT name, role FROM people WHERE id=?",
                                      (person_id,)).fetchone()
            if who is None:
                return None
            self.db.execute("UPDATE devices SET last_used=? WHERE id=?", (self.clock(), dev["id"]))
            # a team machine's account is shared by its nature: it hosts everyone's workers.
            # A personal laptop's device never is, whatever a flag or its person says
            personal = dev["mode"] == PERSONAL
            shared = not personal and (bool(dev["shared"]) or self._is_team(person_id))
            principal = Principal(person_id, who["name"], who["role"], dev["id"], device_name,
                                  shared, bool(dev["legacy"]),
                                  hub_key and not dev["legacy"] and not personal, personal)
        if used:
            self.log_add("system", "legacy_used", machine)
        if confirmed:
            self.log_add(principal.person_name, "rekeyed", principal.device_name)
        return principal

    def person_create(self, name: str, role: str = "member", by: str = "") -> int:
        name = _person(name)
        if role not in ROLES:
            raise KaptyorkaError("role must be admin, member or manager")
        with self.lock:
            if self.db.execute("SELECT 1 FROM people WHERE name=?", (name,)).fetchone():
                raise KaptyorkaError(f"a person named {name} already exists")
            if role == "admin" and self.db.execute(
                    "SELECT 1 FROM people WHERE role='admin'").fetchone():
                raise KaptyorkaError("there is already an admin; add them as a member, then make"
                                     " them an admin")
            pid = self.db.execute("INSERT INTO people (name, role, created) VALUES (?,?,?)",
                                  (name, role, self.clock())).lastrowid
        self.log_add(by or name, "person", f"{name} created as {role}")
        return pid

    def person_by_name(self, name: str) -> Optional[dict]:
        with self.lock:
            row = self.db.execute("SELECT id, name, role, created FROM people WHERE name=?"
                                  " AND removed_at IS NULL", (name.strip(),)).fetchone()
            return dict(row) if row else None

    def invite_create(self, person_id: int, ttl_s: float = INVITE_TTL_S, by: str = "",
                      log_kind: str = "invite", limit: Optional[int] = None,
                      kind: str = "") -> str:
        """A new invite. With `limit`, refused while the person already has that many unused,
        unexpired invites. kind "personal": the device it makes is a personal laptop's
        (hub_box.py), for good; never for a team machine."""
        if kind not in ("", PERSONAL):
            raise KaptyorkaError('an invite\'s kind is "personal" or none')
        code = secrets.token_urlsafe(16)
        while code.startswith("-"):  # a code the command line would read as an option
            code = secrets.token_urlsafe(16)
        now = self.clock()
        with self.lock:
            row = self.db.execute("SELECT name, role FROM people WHERE id=?", (person_id,)).fetchone()
            if row is None:
                raise KaptyorkaError("no such person")
            if (row["name"], row["role"]) == ("manager", "manager"):  # manager.PERSON
                # whoever redeemed it would act as the manager
                raise KaptyorkaError("the manager account cannot be invited; it runs on the hub machine")
            if kind == PERSONAL and self._is_team(person_id):
                raise KaptyorkaError("a team machine joins as a team machine, never as a personal laptop")
            if limit is not None and self.db.execute(
                    "SELECT COUNT(*) FROM invites WHERE person_id=? AND used_at IS NULL"
                    " AND expires>?", (person_id, now)).fetchone()[0] >= limit:
                raise KaptyorkaError(f"you already have {limit} unused links to add a machine;"
                                     " use one of them, or try again tomorrow")
            self.db.execute("INSERT INTO invites (code, person_id, created, expires, kind)"
                            " VALUES (?,?,?,?,?)", (code, person_id, now, now + ttl_s, kind))
        self.log_add(by or row["name"], log_kind, f"{kind + ' ' if kind else ''}invite for {row['name']}")
        return code

    def invite_kind(self, code: str) -> Optional[str]:
        """The invite's kind: "personal" or "", None when there is no such invite."""
        with self.lock:
            row = self.db.execute("SELECT kind FROM invites WHERE code=?", (code,)).fetchone()
            return row["kind"] if row is not None else None

    def invite_valid(self, code: str) -> bool:
        """True when the code exists, is unused and has not expired."""
        with self.lock:
            row = self.db.execute("SELECT expires, used_at FROM invites WHERE code=?",
                                  (code,)).fetchone()
            return row is not None and row["used_at"] is None and row["expires"] > self.clock()

    def invite_redeem(self, code: str, device_name: str, host: str = "",
                      os_user: str = "") -> Tuple[str, str]:
        """Use an invite once: a new device for its person. Returns (token, signing secret);
        only their hashes are kept."""
        device_name = device_name.strip()
        if not device_name or len(device_name) > 80:
            raise KaptyorkaError("device name must be 1 to 80 characters")
        token, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = self.clock()
        with self.lock:
            inv = self.db.execute("SELECT * FROM invites WHERE code=?", (code,)).fetchone()
            if inv is None:
                raise KaptyorkaError("no such invite")
            if inv["used_at"] is not None:
                raise KaptyorkaError("invite already used")
            if inv["expires"] <= now:
                raise KaptyorkaError("invite expired")
            who = self.db.execute("SELECT name FROM people WHERE id=?",
                                  (inv["person_id"],)).fetchone()
            personal = inv["kind"] == PERSONAL
            if personal and self._is_team(inv["person_id"]):
                raise KaptyorkaError("a team machine joins as a team machine, never as a personal laptop")
            self.db.execute("UPDATE invites SET used_at=? WHERE code=?", (now, code))
            self.db.execute(  # a personal laptop sends no host or account name (design v2, 6.1)
                "INSERT INTO devices (person_id, name, token_hash, secret_hash, created, host, os_user,"
                " mode) VALUES (?,?,?,?,?,?,?,?)",
                (inv["person_id"], device_name, hashlib.sha256(token.encode()).hexdigest(),
                 hashlib.sha256(secret.encode()).hexdigest(), now, "" if personal else host[:80],
                 "" if personal else os_user[:80], inv["kind"]))
        self.log_add(who["name"], "join", f"device {device_name}")
        return token, secret

    def device_add(self, person_id: int, name: str, by: str = "") -> str:
        """A new device of the person's own (not the shared token); returns its token."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
            if who is None:
                raise KaptyorkaError("no such person")
            self.db.execute("INSERT INTO devices (person_id, name, token_hash, created)"
                            " VALUES (?,?,?,?)",
                            (person_id, name, hashlib.sha256(token.encode()).hexdigest(),
                             self.clock()))
        self.log_add(by or who["name"], "device", f"device {name} of {who['name']}")
        return token

    def has_own_device(self, person_id: int) -> bool:
        """True when the person has a working device that is not the 0.1 shared token."""
        with self.lock:
            return self.db.execute("SELECT 1 FROM devices WHERE person_id=? AND legacy=0 AND"
                                   " revoked_at IS NULL LIMIT 1", (person_id,)).fetchone() is not None

    def page_seen(self, principal: Principal) -> None:
        """Log `page_login` the first time in a day a device opens the page."""
        key, now = f"page_seen:{principal.device_id}", self.clock()
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            try:
                if row is not None and now - float(row["value"]) < 86400:
                    return
            except ValueError:
                pass
            self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(now)))
        self.log_add(principal.person_name, "page_login", principal.device_name)

    def device_move(self, device_id: int, to_name: str, by: str) -> dict:
        """Give a joined machine (device) to another person, without joining again: its token
        keeps working and now speaks for them. Its running sessions (online now) move with it
        and their session doors close; older sessions stay the old person's, with their
        messages, so the new owner never inherits that history; the old person's ownership of the host follows when this was
        their last device there. Returns {"device", "from", "to"}."""
        with self.lock:
            d = self.db.execute(
                "SELECT d.*, p.name AS person, p.role FROM devices d JOIN people p"
                " ON p.id=d.person_id WHERE d.id=? AND d.revoked_at IS NULL", (device_id,)).fetchone()
            if d is not None and d["mode"] == PERSONAL:
                raise KaptyorkaError(PERSONAL_FIXED)
            if d is None or d["expires"] is not None or d["host"] == "":
                raise KaptyorkaError("no such machine")
            if d["legacy"]:
                raise KaptyorkaError("the old shared token cannot move; assign its machine instead")
            if (d["person"], d["role"]) == (MANAGER_ACCOUNT, "manager"):
                raise KaptyorkaError("the manager's machine cannot move")
            to = self.db.execute("SELECT id, name, role FROM people WHERE name=? AND"
                                 " removed_at IS NULL", (to_name.strip(),)).fetchone()
            if to is None:
                raise KaptyorkaError(f"no person named {to_name.strip()}")
            if (to["name"], to["role"]) == (MANAGER_ACCOUNT, "manager"):
                raise KaptyorkaError("the manager account cannot take a machine")
            if to["id"] == d["person_id"]:
                raise KaptyorkaError(f"it is already {to['name']}'s")
            old, new, now = d["person_id"], to["id"], self.clock()
            keys = [r["key"] for r in self.db.execute(
                "SELECT key FROM agents WHERE device_id=? AND last_seen>?", (device_id, now - ONLINE_S))]
            self.db.execute("UPDATE devices SET person_id=?, label='' WHERE id=?", (new, device_id))
            for k in keys:
                self.db.execute("UPDATE agents SET person_id=? WHERE key=?", (new, k))
                self.db.execute("UPDATE doors SET closed_at=? WHERE closed_at IS NULL AND"
                                " (a_key=? OR b_key=?)", (now, k, k))
            if self.db.execute("SELECT 1 FROM devices WHERE person_id=? AND host=? AND"
                               " revoked_at IS NULL", (old, d["host"])).fetchone() is None:
                self.db.execute("UPDATE machines SET owner_person_id=? WHERE host=? AND"
                                " owner_person_id=?", (None if self._is_team(new) else new,
                                                       d["host"], old))
        self.log_add(by, "machine_move", f"{d['name']}: {d['person']} -> {to['name']}")
        return {"device": d["name"], "from": d["person"], "to": to["name"]}

    def device_revoke(self, device_id: int, by: str = "") -> None:
        with self.lock:
            dev = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
            if dev is not None and self._is_rekey_device(dev):  # its token must not be handed out
                self.db.execute("DELETE FROM rekeys WHERE device_name=?", (dev["name"],))
            cur = self.db.execute("UPDATE devices SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                                  (self.clock(), device_id))
            row = self.db.execute("SELECT d.name, p.name AS person FROM devices d"
                                  " JOIN people p ON p.id=d.person_id WHERE d.id=?",
                                  (device_id,)).fetchone()
        if cur.rowcount and row:
            self.log_add(by or row["person"], "revoke", f"device {row['name']} of {row['person']}")

    # machines

    def machines(self, principal: Principal, extra_hosts=()) -> List[dict]:
        """Machines (hosts) with their devices and online session count. An admin sees all; anyone
        else sees the hosts they own, have a device on, or were given, and extra_hosts."""
        with self.lock:
            now = self.clock()
            out = []
            for m in self.db.execute("SELECT m.host, m.owner_person_id, p.name AS owner FROM machines m"
                                     " LEFT JOIN people p ON p.id=m.owner_person_id ORDER BY m.host"):
                devs = [{"id": d["id"], "name": d["name"], "person": d["person"],
                         "person_id": d["person_id"], "os_user": d["os_user"],
                         "shared": bool(d["shared"]), "legacy": bool(d["legacy"]), "version": d["version"],
                         "last_used": d["last_used"], "bridge_seen": d["bridge_seen"]}
                        for d in self.db.execute(
                            "SELECT d.*, p.name AS person FROM devices d JOIN people p"
                            " ON p.id=d.person_id WHERE d.host=? AND d.revoked_at IS NULL"
                            " ORDER BY d.id", (m["host"],))]
                if not (principal.is_admin() or m["owner_person_id"] == principal.person_id
                        or any(d["person_id"] == principal.person_id for d in devs)
                        or self._granted(m["host"], principal.person_id)
                        or m["host"] in extra_hosts):
                    continue
                online = sum(1 for r in self.db.execute(
                    "SELECT key, person_id FROM agents WHERE host=? AND last_seen>?",
                    (m["host"], now - ONLINE_S)) if self._listed(principal.person_id, r))
                for d in devs:
                    del d["person_id"]
                out.append({"host": m["host"], "owner": m["owner"],
                            "owner_person_id": m["owner_person_id"], "devices": devs,
                            "online": online})
            return out

    def device_label(self, device_id: Optional[int]) -> str:
        """A joined machine's name as machine_name gives it; "" when unknown."""
        if device_id is None:
            return ""
        with self.lock:
            d = self.db.execute("SELECT name, label, os_user, host FROM devices WHERE id=?",
                                (device_id,)).fetchone()
        return machine_name(d["label"], d["os_user"], d["host"], d["name"]) if d else ""

    def _granted(self, host: str, person_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM machine_access WHERE host=? AND person_id=?",
                               (host, person_id)).fetchone() is not None

    def may_use(self, host: str, person_id: int) -> bool:
        """True for an admin, the machine's owner, or a grant. A device reporting the host is not
        enough: the host name is self-reported."""
        with self.lock:
            return self._may_use(host, person_id)

    def _may_use(self, host: str, person_id: int) -> bool:
        p = self.db.execute("SELECT role FROM people WHERE id=?", (person_id,)).fetchone()
        if p is not None and p["role"] == "admin":
            return True
        m = self.db.execute("SELECT owner_person_id FROM machines WHERE host=?",
                            (host,)).fetchone()
        if m is not None and m["owner_person_id"] == person_id:
            return True
        return self._granted(host, person_id)

    def _grant_change(self, host: str, person_id: int, grant: bool, by: str) -> None:
        with self.lock:
            if self.db.execute("SELECT 1 FROM machines WHERE host=?", (host,)).fetchone() is None:
                raise KaptyorkaError(f"no such machine: {host}")
            who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
            if who is None:
                raise KaptyorkaError("no such person")
            if grant:
                self.db.execute("INSERT OR IGNORE INTO machine_access (host, person_id) VALUES (?,?)",
                                (host, person_id))
            else:
                self.db.execute("DELETE FROM machine_access WHERE host=? AND person_id=?",
                                (host, person_id))
        self.log_add(by, "grant" if grant else "revoke", f"machine:{host} -> {who['name']}")

    def grant_machine(self, host: str, person_id: int, by: str) -> None:
        self._grant_change(host, person_id, True, by)

    def _grant_machine(self, host: str, person_id: int) -> str:
        """Lock held by the caller. Returns the person's name."""
        if self.db.execute("SELECT 1 FROM machines WHERE host=?", (host,)).fetchone() is None:
            raise KaptyorkaError(f"no such machine: {host}")
        who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
        if who is None:
            raise KaptyorkaError("no such person")
        self.db.execute("INSERT OR IGNORE INTO machine_access (host, person_id) VALUES (?,?)",
                        (host, person_id))
        return who["name"]

    def set_machine_owner(self, host: str, person_id: Optional[int], by: str) -> None:
        """The admin names a machine's owner (None: no owner)."""
        with self.lock:
            if self.db.execute("SELECT 1 FROM machines WHERE host=?", (host,)).fetchone() is None:
                raise KaptyorkaError(f"no such machine: {host}")
            who = None
            if person_id is not None:
                who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
                if who is None:
                    raise KaptyorkaError("no such person")
            self.db.execute("UPDATE machines SET owner_person_id=? WHERE host=?", (person_id, host))
        self.log_add(by, "machine_owner", f"{host} -> {who['name'] if who else 'nobody'}")

    def revoke_machine(self, host: str, person_id: int, by: str) -> None:
        self._grant_change(host, person_id, False, by)

    def device_set_shared(self, device_id: int, shared: bool, by: str = "") -> None:
        with self.lock:
            if shared and self._personal(device_id):
                raise KaptyorkaError(PERSONAL_FIXED)
            cur = self.db.execute("UPDATE devices SET shared=? WHERE id=?", (int(shared), device_id))
            row = self.db.execute("SELECT d.name, p.name AS person FROM devices d"
                                  " JOIN people p ON p.id=d.person_id WHERE d.id=?",
                                  (device_id,)).fetchone()
        if not cur.rowcount:
            raise KaptyorkaError("no such device")
        if row is not None:
            self.log_add(by or row["person"], "device_shared",
                         f"device {row['name']} of {row['person']} {'on' if shared else 'off'}")

    def _personal(self, device_id) -> bool:
        """Lock held. The device joined as a personal laptop."""
        row = self.db.execute("SELECT mode FROM devices WHERE id=?", (device_id,)).fetchone()
        return row is not None and row["mode"] == PERSONAL

    def has_personal_device(self, person_id: int) -> bool:
        """Lock held. The person has a live personal laptop's device."""
        return self.db.execute("SELECT 1 FROM devices WHERE person_id=? AND mode=? AND"
                               " revoked_at IS NULL LIMIT 1", (person_id, PERSONAL)).fetchone() is not None

    # projects

    def project_register(self, name: str, description: str = "", repo: str = "", by: str = "",
                         by_person_id: Optional[int] = None) -> None:
        """A registered project: access to it is by role. `by_person_id` gets `manage`."""
        if not PROJECT_NAME.match(name):
            raise KaptyorkaError("project name must be 1 to 64 letters, digits, '.', '_' or '-'")
        description = description.strip()
        if len(description) > MAX_ABOUT:
            raise KaptyorkaError(f"description is too long (max {MAX_ABOUT} characters)")
        with self.lock:
            old = self.db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
            if old is not None and old["archived_at"] is None:
                raise KaptyorkaError(f"a project named {name} already exists")
            if old is not None:  # a removed project comes back with its notes and no roles
                self.db.execute("UPDATE projects SET archived_at=NULL, description=?, repo=?"
                                " WHERE name=?", (description or old["description"],
                                                  repo or old["repo"], name))
            else:
                self.db.execute("INSERT INTO projects (name, description, repo, created)"
                                " VALUES (?,?,?,?)", (name, description, repo, self.clock()))
            if by_person_id is not None:
                self.db.execute("INSERT OR REPLACE INTO project_access (project, person_id, role)"
                                " VALUES (?,?,'manage')", (name, by_person_id))
        self.log_add(by, "project_register", name)

    def _project_target(self, project: str, person_id: int) -> str:
        """The person's name, after checking both the project and the person exist."""
        if not self._registered(project):
            raise KaptyorkaError(f"no project named {project}")
        who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
        if who is None:
            raise KaptyorkaError("no such person")
        return who["name"]

    def grant_project(self, project: str, person_id: int, role: str, by: str) -> None:
        if role not in PROJECT_ROLES:
            raise KaptyorkaError("project role must be read, write or manage")
        with self.lock:
            name = self._grant_project(project, person_id, role)
        self.log_add(by, "grant", f"project:{project}:{role} -> {name}")

    def _grant_project(self, project: str, person_id: int, role: str) -> str:
        """Lock held by the caller. Returns the person's name."""
        name = self._project_target(project, person_id)
        self.db.execute("INSERT OR REPLACE INTO project_access (project, person_id, role)"
                        " VALUES (?,?,?)", (project, person_id, role))
        return name

    def revoke_project(self, project: str, person_id: int, by: str) -> None:
        with self.lock:
            name = self._project_target(project, person_id)
            self.db.execute("DELETE FROM project_access WHERE project=? AND person_id=?",
                            (project, person_id))
        self.log_add(by, "revoke", f"project:{project} -> {name}")

    def _role(self, project, person_id):
        p = self.db.execute("SELECT role FROM people WHERE id=?", (person_id,)).fetchone()
        if p is not None and p["role"] == "admin":
            return "manage"
        row = self.db.execute("SELECT role FROM project_access WHERE project=? AND person_id=?",
                              (project, person_id)).fetchone()
        return row["role"] if row else None

    def project_role(self, project: str, person_id: int) -> Optional[str]:
        """The person's role in a project; an admin always manages."""
        with self.lock:
            return self._role(project, person_id)

    def _registered(self, project) -> bool:
        return self.db.execute("SELECT 1 FROM projects WHERE name=? AND archived_at IS NULL",
                               (project,)).fetchone() is not None

    def team_projects(self) -> List[str]:
        """The registered (not removed) projects: only sessions in their folders reach the hub."""
        with self.lock:
            return [r["name"] for r in self.db.execute(
                "SELECT name FROM projects WHERE archived_at IS NULL ORDER BY name")]

    def team_repos(self) -> Dict[str, str]:
        """{fingerprint of the repo: project} of the registered projects with a repo: bridges
        match their sessions' git remotes against it (repos.py), never sending their own."""
        from kaptyorka.repos import fingerprint

        with self.lock:
            rows = self.db.execute("SELECT name, repo FROM projects WHERE archived_at IS NULL"
                                   " AND repo != ''").fetchall()
        out: Dict[str, str] = {}
        for r in rows:
            f = fingerprint(r["repo"])
            if f:
                out[f] = r["name"]
        return out

    def team_project(self, project: str) -> bool:
        """A session folder of a registered project (or a `--N` worktree of one)."""
        with self.lock:
            return self._registered(paths.team_name(project))

    def _archived(self, project) -> bool:
        return self.db.execute("SELECT 1 FROM projects WHERE name=? AND archived_at IS NOT NULL",
                               (project,)).fetchone() is not None

    def _may(self, project, principal, write) -> bool:
        """A registered project goes by role. An unregistered one is only a folder name, which
        two people can share by chance: it belongs to whoever has a session in it. A removed
        (archived) project is the admin's alone, read-only. A coordinator's "(team)" is no
        project at all."""
        if project == paths.COORDINATOR:
            return False
        if self._archived(project):
            return principal.is_admin() and not write
        if principal.is_admin():
            return True
        if self._registered(project):
            role = self._role(project, principal.person_id)
            return role in (("write", "manage") if write else PROJECT_ROLES)
        return self.db.execute("SELECT 1 FROM agents WHERE project=? AND person_id=?",
                               (project, principal.person_id)).fetchone() is not None

    def may_read_project(self, project: str, principal: Principal) -> bool:
        with self.lock:
            return self._may(project, principal, False)

    def may_write_project(self, project: str, principal: Principal) -> bool:
        with self.lock:
            return self._may(project, principal, True)

    def projects_for(self, principal: Principal) -> List[dict]:
        """Registered projects the principal has a role in (an admin: all), with the names of
        the sessions online in each folder."""
        with self.lock:
            online = self._online_rows(self.clock())
            out = []
            keeper = principal.role == "manager"  # keeps every team project's notes
            for p in self.db.execute("SELECT * FROM projects ORDER BY name").fetchall():
                role = self._role(p["name"], principal.person_id)
                if keeper and p["archived_at"] is None:
                    role = role or "notes"
                archived = p["archived_at"] is not None  # shown to the admin alone, read-only
                if role is None or (archived and not principal.is_admin()):
                    continue
                out.append({"name": p["name"], "description": p["description"], "repo": p["repo"],
                            "role": "read" if archived else role,
                            **({"archived": True} if archived else {}),
                            "working_now": [r["name"] for r in online if r["project"] == p["name"]
                                            and self._listed(principal.person_id, r)]})
            return out

    # access requests

    def _request_rows(self, where: str, args: tuple = ()) -> List[dict]:
        rows = self.db.execute(
            "SELECT r.*, p.name AS person, d.name AS decided_by_name FROM requests r"
            " JOIN people p ON p.id=r.person_id LEFT JOIN people d ON d.id=r.decided_by"
            f" WHERE {where} ORDER BY r.id", args)
        return [{"id": r["id"], "person": r["person"], "person_id": r["person_id"],
                 "kind": r["kind"], "target": r["target"], "role": r["role"], "why": r["why"],
                 "created": r["created"], "decided_at": r["decided_at"],
                 "decision": r["decision"], "decided_by": r["decided_by_name"]} for r in rows]

    def request_access(self, person_id: int, kind: str, target: str, why: str = "",
                       role: str = "read") -> int:
        """Ask for read or write access to a project or for use of a machine; the role is a wish,
        the admin picks the role on approve. Asking again for the same thing while it is pending
        returns the same id and keeps the latest reason and role."""
        if kind not in ("project", "machine"):
            raise KaptyorkaError("kind must be project or machine")
        if role not in ("read", "write"):
            raise KaptyorkaError("role must be read or write")
        if kind == "machine":
            role = "read"
        if len(why) > MAX_ABOUT:
            raise KaptyorkaError(f"why is too long (max {MAX_ABOUT} characters)")
        with self.lock:
            who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
            if who is None:
                raise KaptyorkaError("no such person")
            if kind == "project":
                if not self._registered(target):
                    raise KaptyorkaError(f"no project named {target}")
                has = self._role(target, person_id) is not None
            else:
                m = self.db.execute("SELECT owner_person_id FROM machines WHERE host=?",
                                    (target,)).fetchone()
                teams = [r["person_id"] for r in self.db.execute(
                    "SELECT DISTINCT d.person_id FROM devices d JOIN people p ON p.id=d.person_id"
                    " WHERE d.host=? AND d.revoked_at IS NULL", (target,))]
                if m is None or (teams and all(self._hidden(t, person_id) for t in teams)):
                    raise KaptyorkaError(f"no machine named {target}")  # a hidden team machine: not there
                has = (self._is_admin(person_id) or m["owner_person_id"] == person_id
                       or self._granted(target, person_id))
            if has:
                raise KaptyorkaError(f"you already have access to {target}")
            row = self.db.execute("SELECT id FROM requests WHERE person_id=? AND kind=? AND target=?"
                                  " AND decided_at IS NULL", (person_id, kind, target)).fetchone()
            if row:
                self.db.execute("UPDATE requests SET role=? WHERE id=?", (role, row["id"]))
                if why:
                    self.db.execute("UPDATE requests SET why=? WHERE id=?", (why, row["id"]))
                return row["id"]
            rid = self.db.execute("INSERT INTO requests (person_id, kind, target, role, why, created)"
                                  " VALUES (?,?,?,?,?,?)",
                                  (person_id, kind, target, role, why, self.clock())).lastrowid
        self.log_add(who["name"], "request", f"{kind}:{target}")
        return rid

    def requests(self, pending_only: bool = True) -> List[dict]:
        with self.lock:
            return self._request_rows("r.decided_at IS NULL" if pending_only else "1")

    def pending_for(self, person_id: int) -> List[dict]:
        with self.lock:
            return self._request_rows("r.decided_at IS NULL AND r.person_id=?", (person_id,))

    def denied_since(self, person_id: int, since: float) -> List[dict]:
        with self.lock:
            return self._request_rows("r.decision='denied' AND r.person_id=? AND r.decided_at>?",
                                      (person_id, since))

    def decide_request(self, request_id: int, by_person_id: int, approve: bool) -> None:
        """Claim the request first, so a deny racing an approve cannot both win; if the grant
        then fails, the claim is undone. Approving never lowers a project role already held."""
        decision = "approved" if approve else "denied"
        note = ""
        with self.lock:
            row = self.db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise KaptyorkaError("no such request")
            by = self.db.execute("SELECT name FROM people WHERE id=?", (by_person_id,)).fetchone()
            who = self.db.execute("SELECT name FROM people WHERE id=?", (row["person_id"],)).fetchone()
            if by is None or who is None:
                raise KaptyorkaError("no such person")
            cur = self.db.execute("UPDATE requests SET decided_at=?, decision=?, decided_by=?"
                                  " WHERE id=? AND decided_at IS NULL",
                                  (self.clock(), decision, by_person_id, request_id))
            if not cur.rowcount:
                raise KaptyorkaError("request already decided")
            if approve:
                try:
                    if row["kind"] == "project":
                        have = self.db.execute(
                            "SELECT role FROM project_access WHERE project=? AND person_id=?",
                            (row["target"], row["person_id"])).fetchone()
                        if have is not None and have["role"] != "read":
                            note = f" (already {have['role']})"
                        else:
                            self._grant_project(row["target"], row["person_id"], "read")
                    else:
                        self._grant_machine(row["target"], row["person_id"])
                except KaptyorkaError:
                    self.db.execute("UPDATE requests SET decided_at=NULL, decision=NULL,"
                                    " decided_by=NULL WHERE id=?", (request_id,))
                    raise
        if approve and not note:
            self.log_add(by["name"], "grant", f"{row['kind']}:{row['target']}"
                         f"{':read' if row['kind'] == 'project' else ''} -> {who['name']}")
        self.log_add(by["name"], "request_decided",
                     f"{row['kind']}:{row['target']} -> {who['name']}: {decision}{note}")

    # legacy devices

    def _legacy_unassigned(self) -> List[str]:
        return [r["machine"] for r in self.db.execute(
            "SELECT DISTINCT a.machine FROM agents a JOIN devices d ON d.id=a.device_id"
            " WHERE d.legacy=1 AND NOT EXISTS (SELECT 1 FROM settings s"
            " WHERE s.key='legacy:' || a.machine) ORDER BY a.machine")]

    def _legacy_enabled(self) -> bool:
        row = self.db.execute("SELECT value FROM settings WHERE key='legacy_enabled'").fetchone()
        return row is None or row["value"] != "0"

    def _is_rekey_device(self, dev) -> bool:
        """True when `dev` is the device assign_legacy made and its rekey is still pending."""
        if dev["legacy"] or not self.db.execute("SELECT 1 FROM rekeys WHERE device_name=?",
                                                (dev["name"],)).fetchone():
            return False
        assigned = self._assigned_device(dev["name"], dev["person_id"])
        return assigned is not None and assigned["id"] == dev["id"]

    def _rekey_done(self, dev) -> bool:
        """Forget a pending rekey once its new device calls; True when one was forgotten."""
        if not self.db.execute("SELECT 1 FROM rekeys LIMIT 1").fetchone():
            return False
        if not self._is_rekey_device(dev):
            return False
        self.db.execute("DELETE FROM rekeys WHERE device_name=?", (dev["name"],))
        # the machine's sessions now belong to its new device (see _owns), not the shared one
        self.db.execute("UPDATE agents SET device_id=? WHERE machine=? AND person_id=? AND"
                        " device_id IN (SELECT id FROM devices WHERE legacy=1)",
                        (dev["id"], dev["name"], dev["person_id"]))
        return True

    def _legacy_used(self, machine: str) -> bool:
        """True (and remembered) when this machine's use of the shared token is first in a day.
        Only machines the hub knows as legacy count, so made-up names leave no rows."""
        known = self.db.execute(
            "SELECT 1 FROM agents a JOIN devices d ON d.id=a.device_id"
            " WHERE d.legacy=1 AND a.machine=? LIMIT 1", (machine,)).fetchone() or \
            self.db.execute("SELECT 1 FROM settings WHERE key=?", (f"legacy:{machine}",)).fetchone()
        if not known:
            return False
        key, now = f"legacy_seen:{machine}", self.clock()
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        try:
            if row is not None and now - float(row["value"]) < 86400:
                return False
        except ValueError:
            pass
        self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(now)))
        return True

    def _assigned_device(self, machine: str, person_id: int):
        """The device assign_legacy made for `machine`, when it is still mapped to that person."""
        mapped = self.db.execute("SELECT value FROM settings WHERE key=?",
                                 (f"legacy:{machine}",)).fetchone()
        if mapped is None or mapped["value"] != str(person_id):
            return None
        return self.db.execute(
            "SELECT * FROM devices WHERE name=? AND person_id=? AND legacy=0 AND revoked_at IS NULL"
            " ORDER BY id DESC LIMIT 1", (machine, person_id)).fetchone()

    def legacy_unassigned(self) -> List[str]:
        """Machines last seen with the 0.1 shared token that no person has been given yet."""
        with self.lock:
            return self._legacy_unassigned()

    def legacy_enabled(self) -> bool:
        with self.lock:
            return self._legacy_enabled()

    def legacy_ready_to_disable(self) -> bool:
        """The shared token is on but no machine needs it: every one seen with it is assigned
        and has taken its own token."""
        with self.lock:
            return (self._legacy_enabled() and not self._legacy_unassigned()
                    and not self.db.execute("SELECT 1 FROM rekeys LIMIT 1").fetchone()
                    and self.db.execute("SELECT 1 FROM settings WHERE substr(key, 1, 7)='legacy:'"
                                        " LIMIT 1").fetchone() is not None)

    def set_legacy_enabled(self, on: bool, by: str) -> None:
        """Switched off, the shared token stops working and pending rekeys are dropped (they
        are fetched with that token)."""
        with self.lock:
            self.db.execute("INSERT INTO settings (key, value) VALUES ('legacy_enabled', ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            ("1" if on else "0",))
            if not on:
                self.db.execute("DELETE FROM rekeys")
        self.log_add(by, "legacy_toggle", "on" if on else "off")

    def legacy_auto_off(self, now: float) -> bool:
        """Switch the shared token off once nothing has used it for LEGACY_IDLE_S (counted from
        when it was made, if never). True when it was switched off now."""
        with self.lock:
            if not self._legacy_enabled():
                return False
            dev = self.db.execute("SELECT MAX(COALESCE(last_used, created)) AS t FROM devices"
                                  " WHERE legacy=1 AND revoked_at IS NULL").fetchone()
            if dev is None or dev["t"] is None or dev["t"] > now - LEGACY_IDLE_S:
                return False
            self.db.execute("INSERT INTO settings (key, value) VALUES ('legacy_enabled', '0')"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            self.db.execute("DELETE FROM rekeys")  # as set_legacy_enabled: fetched with that token
        self.log_add("system", "legacy_auto_off", f"{LEGACY_IDLE_S // 86400} days")
        return True

    def legacy_switched_off(self, token: str) -> bool:
        """True when `token` is the shared token and it is switched off."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            return not self._legacy_enabled() and self.db.execute(
                "SELECT 1 FROM devices WHERE token_hash=? AND legacy=1 AND revoked_at IS NULL",
                (digest,)).fetchone() is not None

    def assign_legacy(self, machine: str, person_id: int, by: str) -> None:
        """Give a legacy machine to a person: the shared token now speaks for them there, and
        a device of their own waits in `rekeys` for the machine's bridge to pick up."""
        token, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            who = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
            if who is None:
                raise KaptyorkaError("no such person")
            if machine not in self._legacy_unassigned():
                raise KaptyorkaError(f"{machine} is not an unassigned legacy machine")
            now = self.clock()
            self.db.execute(
                "INSERT INTO devices (person_id, name, token_hash, secret_hash, created)"
                " VALUES (?,?,?,?,?)",
                (person_id, machine, hashlib.sha256(token.encode()).hexdigest(),
                 hashlib.sha256(secret.encode()).hexdigest(), now))
            self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (f"legacy:{machine}", str(person_id)))
            self.db.execute("INSERT OR REPLACE INTO rekeys (device_name, token, secret, created)"
                            " VALUES (?,?,?,?)", (machine, token, secret, now))
            self.db.execute("UPDATE agents SET person_id=? WHERE machine=?", (person_id, machine))
        self.log_add(by, "legacy_assign", f"{machine} -> {who['name']}")

    def bridge_version(self, principal: Principal, machine: str) -> str:
        """The version a rekey may be offered on: only a legacy bridge on an assigned machine
        gets one, judged by what it reported for its new device; "" otherwise."""
        if principal is None or not principal.legacy:
            return ""
        machine = clean(machine, MAX_IDENT)
        with self.lock:
            dev = self._assigned_device(machine, principal.person_id)
            return dev["version"] if dev is not None else ""

    def rekeyed(self, machine: str, principal: Principal) -> bool:
        """The bridge saved its new token and confirms with it. Authenticating that token has
        already forgotten the raw values (see _rekey_done); this checks the caller is that
        machine's new device. False when it is not."""
        machine = clean(machine, MAX_IDENT)
        with self.lock:
            dev = self._assigned_device(machine, principal.person_id)
            if principal.legacy or dev is None or dev["id"] != principal.device_id:
                return False
            done = self.db.execute("DELETE FROM rekeys WHERE device_name=?", (machine,)).rowcount
        if done:
            self.log_add(principal.person_name, "rekeyed", machine)
        return True

    # log

    def log_add(self, person: str, kind: str, detail: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO log (time, person, kind, detail) VALUES (?,?,?,?)",
                            (self.clock(), person, kind, detail))

    def log(self, limit: int = 200, person: Optional[str] = None) -> List[dict]:
        """Newest first."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id, time, person, kind, detail FROM log WHERE (? IS NULL OR person=?)"
                " ORDER BY id DESC LIMIT ?", (person, person, limit)).fetchall()
            return [dict(r) for r in rows]

    # retention

    def retention_days(self) -> int:
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='retention_days'").fetchone()
            return int(row["value"]) if row else 180

    def retention_s(self) -> int:
        return self.retention_days() * 86400

    def auto_doors(self) -> bool:
        """Doors open by themselves between two sessions of one shared project (connects.py);
        on unless the admin turned it off."""
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='auto_doors'").fetchone()
        return row is None or row["value"] != "0"

    def manager_doors(self) -> bool:
        """The manager opens a door itself for a teammate's own request (connects.py); on
        unless the admin turned it off."""
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='manager_doors'").fetchone()
        return row is None or row["value"] != "0"

    def open_team(self) -> bool:
        """Every team session sees and messages every other one without doors (_open_sees);
        on unless the admin turned it off."""
        with self.lock:
            return self._open_team()

    def _open_team(self) -> bool:
        row = self.db.execute("SELECT value FROM settings WHERE key='open_team'").fetchone()
        return OPEN_TEAM_DEFAULT if row is None else row["value"] != "0"

    def set_auto_doors(self, on: bool, by: str, key: str = "auto_doors") -> None:
        """`key`: auto_doors, manager_doors or open_team."""
        if key not in ("auto_doors", "manager_doors", "open_team"):
            raise KaptyorkaError("no such setting")
        if not isinstance(on, bool):
            raise KaptyorkaError(f"{key} must be true or false")
        with self.lock:
            self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, "1" if on else "0"))
        self.log_add(by, "settings", f"{key}={'on' if on else 'off'}")

    def set_retention_days(self, days: int, by: str) -> None:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
            raise KaptyorkaError("retention_days must be a whole number from 1 to 3650")
        with self.lock:
            self.db.execute("INSERT INTO settings (key, value) VALUES ('retention_days', ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(days),))
        self.log_add(by, "settings", f"retention_days={days}")

    def close_left(self) -> bool:
        """Whether bridges may close sessions left behind (left.py); on unless switched off."""
        with self.lock:
            return self.db.execute("SELECT 1 FROM settings WHERE key='close_left' AND value='0'"
                                   ).fetchone() is None

    def set_close_left(self, on: bool, by: str) -> None:
        if not isinstance(on, bool):
            raise KaptyorkaError("close_left must be true or false")
        with self.lock:
            self.db.execute("INSERT INTO settings (key, value) VALUES ('close_left', ?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            ("1" if on else "0",))
        self.log_add(by, "settings", f"close_left={'on' if on else 'off'}")

    def prune(self, now: float) -> dict:
        """Delete old messages and their files, unsent uploads older than a day (unless a held
        message still waits with it), and held messages and notes after HELD_KEEP_DAYS (or the
        retention, when shorter), released, dropped or still waiting. Notes, the log, requests,
        doors and knocks are never touched."""
        cutoff = now - self.retention_s()
        with self.lock:
            held = self.db.execute("DELETE FROM held WHERE created < ?",
                                   (max(cutoff, now - HELD_KEEP_S),)).rowcount
            old = [r["id"] for r in self.db.execute(
                "SELECT id FROM messages WHERE created < ?", (cutoff,))]
            file_ids = set()
            for i in range(0, len(old), 500):
                chunk = old[i:i + 500]
                marks = ",".join("?" * len(chunk))
                file_ids.update(r["id"] for r in self.db.execute(
                    f"SELECT id FROM files WHERE message_id IN ({marks})", chunk))
                self.db.execute(f"DELETE FROM messages WHERE id IN ({marks})", chunk)
            file_ids.update(r["id"] for r in self.db.execute(
                "SELECT id FROM files WHERE message_id IS NULL AND created < ? AND id NOT IN"
                " (SELECT file_id FROM held WHERE decided_at IS NULL AND file_id IS NOT NULL)",
                (now - 86400,)))
            for fid in file_ids:
                self.db.execute("DELETE FROM files WHERE id=?", (fid,))
                try:
                    (paths.files_dir() / str(fid)).unlink()
                except FileNotFoundError:
                    pass
            return {"messages": len(old), "files": len(file_ids), "held": held}

    # agents

    def _agent(self, row, now) -> Agent:
        return Agent(row["key"], row["name"], row["machine"], row["tool"], row["project"],
                     row["status"], row["activity"], row["last_seen"],
                     now - row["last_seen"] < ONLINE_S, row["label"], row["person_id"],
                     row["os_user"], row["host"], row["started"], row["cwd"], row["device_id"],
                     bool(row["background"]), row["title"], row["active"], row["wrote"],
                     _tasks_from(row["tasks"]), _json_or(row["stuck_ep"], dict),
                     tuple(_json_or(row["stuck_acked"], list) or ()), row["parent"] or "",
                     bool(row["oneshot"]), bool(row["helper"]), bool(row["parent_gone"]),
                     bool(row["closable"]))

    def _online_rows(self, now):
        return self.db.execute("SELECT * FROM agents WHERE last_seen > ? ORDER BY rowid",
                               (now - ONLINE_S,)).fetchall()

    def _free_name(self, key, machine, tool, project, now):
        taken = {r["name"] for r in self._online_rows(now) if r["key"] != key}
        base = f"{machine}/{tool}/{project}"
        name, n = base, 2
        while name in taken:
            name, n = f"{base}-{n}", n + 1
        return name

    def stuck_save(self, key: str, ep: Optional[dict], acked) -> None:
        """The stuck check's state for one session, kept in the store: a hub restart neither
        forgets an episode nor sends one of its stages again."""
        with self.lock:
            self.db.execute("UPDATE agents SET stuck_ep=?, stuck_acked=? WHERE key=?",
                            (None if ep is None else json.dumps(ep),
                             json.dumps(sorted(acked)) if acked else None, key))

    def _stuck_measures(self, s: dict, now: float) -> None:
        """Keep the bridge's write and task silences as hub times, steady while unchanged, so
        one silence keeps one start (stuck.py counts its episodes by it). Under self.lock."""
        row = self.db.execute("SELECT wrote, tasks FROM agents WHERE key=?",
                              (s["key"],)).fetchone()
        wrote = _steady(row["wrote"] if row else None,
                        None if s["write_s"] is None else now - s["write_s"])
        tasks = None
        if s["tasks"] is not None:
            old = {t["id"]: t["out"] for t in _tasks_from(row["tasks"] if row else None) or []
                   if isinstance(t, dict) and isinstance(t.get("out"), (int, float))}
            tasks = json.dumps([{"id": t["id"], "out": _steady(old.get(t["id"]),
                                                               now - t["silent_s"]),
                                 "command": t["command"]} for t in s["tasks"]])
        self.db.execute("UPDATE agents SET wrote=?, tasks=? WHERE key=?",
                        (wrote, tasks, s["key"]))

    def _touch(self, key, machine, tool, project, now, activity=None, label=None, cwd=None,
               background=None, title=None):
        row = self.db.execute("SELECT * FROM agents WHERE key=?", (key,)).fetchone()
        if row is None:
            name = self._free_name(key, machine, tool, project, now)
            self.db.execute(
                "INSERT INTO agents (key, name, machine, tool, project, activity, last_seen, label,"
                " started, cwd, background) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, name, machine, tool, project, activity or "", now, label or "", now,
                 cwd or "", int(bool(background))))
            if title:
                self.db.execute("UPDATE agents SET title=? WHERE key=?", (title, key))
            return
        name = row["name"]
        if project and project != row["project"]:  # /hub team, or found by its git remote
            self.db.execute("UPDATE agents SET project=? WHERE key=?", (project, key))
            name = self._free_name(key, row["machine"], row["tool"], project, now)
        elif now - row["last_seen"] >= ONLINE_S:  # was offline: its name may have been taken
            name = self._free_name(key, row["machine"], row["tool"], row["project"], now)
        if activity is None:
            self.db.execute("UPDATE agents SET name=?, last_seen=? WHERE key=?", (name, now, key))
        else:
            self.db.execute("UPDATE agents SET name=?, last_seen=?, activity=? WHERE key=?",
                            (name, now, activity, key))
        if label is not None:
            self.db.execute("UPDATE agents SET label=? WHERE key=?", (label, key))
        if cwd is not None:
            self.db.execute("UPDATE agents SET cwd=? WHERE key=?", (cwd, key))
        if background is not None:
            self.db.execute("UPDATE agents SET background=? WHERE key=?", (int(background), key))
        if title is not None:
            self.db.execute("UPDATE agents SET title=? WHERE key=?", (title, key))

    def _machine_now(self, key, machine, now) -> None:
        """A session kept across a machine's new name (OpenCode keeps its session ids for
        good) takes the name the machine has now, as a new session would. Lock held."""
        row = self.db.execute("SELECT machine, tool, project FROM agents WHERE key=?",
                              (key,)).fetchone()
        if row is not None and machine and row["machine"] != machine:
            self.db.execute("UPDATE agents SET machine=?, name=? WHERE key=?", (
                machine, self._free_name(key, machine, row["tool"], row["project"], now), key))

    def _host_of_device(self, device_id) -> str:
        row = self.db.execute("SELECT host FROM devices WHERE id=?", (device_id,)).fetchone()
        return "" if row is None else row["host"]

    def _manager_host(self, person_id) -> str:
        """The host of a manager person's live device; no lock."""
        row = self.db.execute("SELECT host FROM devices WHERE person_id=? AND revoked_at IS NULL"
                              " AND host!='' ORDER BY id DESC LIMIT 1", (person_id,)).fetchone()
        return "" if row is None else row["host"]

    def _reports_manager(self, principal, held_person, key: str) -> bool:
        """True when the held session is the manager's and `principal` is the bridge that runs
        it: the device the live manager worker with this key was launched on (the hub picks
        that device: the hub's own OS user's bridge, an admin's or the hub key's), or, for a
        manager no worker row names, the admin's own bridge on the manager's host. No lock."""
        if principal.legacy or self._role_of(held_person) != "manager":
            return False
        try:
            if self.db.execute("SELECT 1 FROM workers WHERE manager=1 AND key=? AND device_id=?"
                               " AND closed_at IS NULL", (key, principal.device_id)).fetchone():
                return True
        except sqlite3.OperationalError:  # a store without the workers table
            pass
        if principal.role != "admin" or principal.shared:
            return False
        host = self._manager_host(held_person)
        return bool(host) and self._host_of_device(principal.device_id) == host

    def _manager_takes(self, principal, held, now) -> bool:
        """True when the manager may take a session the admin's bridge saw first: a fresh row
        of the admin's own bridge on the manager's host, in the manager's own folder. No lock."""
        if principal.role != "manager" or self._role_of(held["person_id"]) != "admin":
            return False
        dev = self.db.execute("SELECT host, legacy, shared, revoked_at FROM devices WHERE id=?",
                              (held["device_id"],)).fetchone()
        host = self._manager_host(principal.person_id)
        return (dev is not None and bool(host) and dev["host"] == host and not dev["legacy"]
                and not dev["shared"] and dev["revoked_at"] is None
                and now - held["last_seen"] < ONLINE_S and held["project"] == "manager"
                and _same_folder(held["cwd"], manager_folder()))

    def _role_of(self, person_id) -> Optional[str]:
        """A person's role; no lock, for use inside locked blocks."""
        row = self.db.execute("SELECT role FROM people WHERE id=?", (person_id,)).fetchone()
        return None if row is None else row["role"]

    def seen(self, key: str, machine: str, tool: str, project: str,
             principal: Optional[Principal] = None) -> Agent:
        machine, tool, project = (clean(v, MAX_IDENT) for v in (machine, tool, project))
        with self.lock:
            now = self.clock()
            if principal is not None:
                # online or not: taking the key would take its unread messages and history.
                # The same device may (a legacy machine's rows move with assign_legacy).
                held = self.db.execute("SELECT person_id, device_id, project, cwd, last_seen"
                                       " FROM agents WHERE key=?", (key,)).fetchone()
                if held is not None and held["person_id"] not in (None, principal.person_id) \
                        and held["device_id"] != principal.device_id \
                        and not self._manager_takes(principal, held, now):
                    raise KaptyorkaError("session key in use by another person")
            self._touch(key, machine, tool, project, now)
            if principal is not None and self._role_of(principal.person_id) != "manager":
                self._machine_now(key, machine, now)
            if principal is not None:
                # every call, so a legacy machine handed to another person moves at once
                dev = self.db.execute("SELECT host, os_user FROM devices WHERE id=?",
                                      (principal.device_id,)).fetchone()
                self.db.execute(
                    "UPDATE agents SET person_id=COALESCE(CASE WHEN ? THEN person_id END, ?),"
                    " device_id=?, host=COALESCE(NULLIF(?, ''), host),"
                    " os_user=COALESCE(NULLIF(?, ''), os_user) WHERE key=?",
                    (principal.shared, principal.person_id, principal.device_id,
                     dev["host"] if dev else "", dev["os_user"] if dev else "", key))
            row = self.db.execute("SELECT * FROM agents WHERE key=?", (key,)).fetchone()
            return self._agent(row, now)

    def heartbeat(self, machine: str, sessions: List[dict], tools: Sequence[str] = (),
                  principal: Optional[Principal] = None, facts: Optional[dict] = None,
                  gone: Sequence[str] = (), bridge: bool = True,
                  ended: Sequence[str] = ()) -> None:
        """`tools` are the tools whose sessions this list is complete for: the rest of their agents
        on this machine are gone, so their names are free at once. `facts` (host, os_user,
        version) say which computer the sessions run on; an older bridge sends none. `gone`:
        sessions of this machine switched off the hub there; their rows are deleted. `ended`:
        sessions of this machine its bridge knows have ended (a tool whose list is not complete,
        such as OpenCode, whose window closed): offline at once, their rows kept."""
        facts = facts or {}
        machine = clean(machine, MAX_IDENT)
        sessions = [{**s, "tool": clean(s["tool"], MAX_IDENT),
                     "project": clean(s["project"], MAX_IDENT),
                     "label": clean(s.get("label"), MAX_LABEL),
                     "cwd": None if s.get("cwd") is None else clean(s["cwd"], MAX_CWD),
                     "background": s.get("background") is True,
                     "title": (None if not isinstance(s.get("title"), str)
                               else clean_title(s["title"], MAX_TITLE)),
                     "activity": (None if s.get("activity") is None
                                  else clean(s["activity"], MAX_ACTIVITY)),
                     # absent (an older bridge) or unknown: never idle
                     "idle_s": _idle_s(s.get("idle_s")),
                     # absent or unknown: never stuck
                     "write_s": _idle_s(s.get("write_s")), "tasks": _tasks_in(s.get("tasks")),
                     # absent (an older bridge, another tool): left as it was
                     "lineage": None if "parent" not in s else (
                         clean(s.get("parent") if isinstance(s.get("parent"), str) else "",
                               MAX_IDENT), s.get("oneshot") is True, s.get("helper") is True,
                         s.get("parent_gone") is True),
                     # absent (an older bridge): not closable
                     "closable": s.get("closable") is True}
                    for s in sessions]
        host, os_user, version = (clean(facts.get(k), 80) for k in ("host", "os_user", "version"))
        logs: List[tuple] = []
        with self.lock:
            now = self.clock()
            if bridge and principal is not None:  # the bridge itself, not a shim or a one-off
                self.db.execute("UPDATE devices SET bridge_seen=? WHERE id=?",
                                (now, principal.device_id))
            # a legacy bridge on an assigned machine: its sessions and facts go to that person
            assigned = (self._assigned_device(machine, principal.person_id)
                        if principal is not None and principal.legacy else None)
            seen = {s["key"] for s in sessions}
            for r in self._online_rows(now):
                if r["machine"] == machine and r["tool"] in tools and r["key"] not in seen \
                        and _owns(r, principal):
                    self.db.execute("UPDATE agents SET last_seen=? WHERE key=?",
                                    (now - ONLINE_S, r["key"]))
            for s in sessions:
                held = self.db.execute("SELECT person_id, device_id FROM agents WHERE key=?",
                                       (s["key"],)).fetchone()
                others = principal is not None and held is not None and not (
                    principal.shared and held["device_id"] == principal.device_id) \
                    and held["person_id"] not in (None, principal.person_id)
                manager_held = others and self._reports_manager(principal, held["person_id"],
                                                                s["key"])
                if others and not manager_held:
                    continue  # another person's session: a bridge speaks only for its own
                self._touch(s["key"], machine, s["tool"], s["project"], now, s["activity"],
                            s["label"], s["cwd"], s["background"], s["title"])
                self.db.execute("UPDATE agents SET active=? WHERE key=?", (  # the latest only
                    None if s["idle_s"] is None else now - s["idle_s"], s["key"]))
                self._stuck_measures(s, now)
                if s["lineage"] is not None:
                    self.db.execute("UPDATE agents SET parent=?, oneshot=?, helper=?, parent_gone=?"
                                    " WHERE key=?", (*s["lineage"], s["key"]))
                self.db.execute("UPDATE agents SET closable=? WHERE key=?",
                                (int(s["closable"]), s["key"]))
                if not manager_held:  # the manager's own shim names its machine
                    self._machine_now(s["key"], machine, now)
                if host:
                    self.db.execute("UPDATE agents SET host=?, os_user=? WHERE key=?",
                                    (host, os_user, s["key"]))
                if principal is not None and not manager_held:  # the manager keeps its own
                    self.db.execute("UPDATE agents SET device_id=? WHERE key=?",
                                    (principal.device_id, s["key"]))
                if assigned is not None:
                    self.db.execute("UPDATE agents SET person_id=? WHERE key=?",
                                    (principal.person_id, s["key"]))
                elif principal is not None and not principal.legacy:  # until it calls a tool
                    self.db.execute("UPDATE agents SET person_id=COALESCE(person_id, ?)"
                                    " WHERE key=?", (principal.person_id, s["key"]))
            for key in ended if isinstance(ended, (list, tuple)) else ():
                r = self.db.execute("SELECT * FROM agents WHERE key=?", (str(key),)).fetchone()
                if r is not None and r["machine"] == machine and str(key) not in seen \
                        and _owns(r, principal):
                    self.db.execute("UPDATE agents SET last_seen=MIN(last_seen, ?) WHERE key=?",
                                    (now - ONLINE_S, r["key"]))
            for key in gone if isinstance(gone, (list, tuple)) else ():
                r = self.db.execute("SELECT * FROM agents WHERE key=?", (str(key),)).fetchone()
                if r is not None and r["machine"] == machine and str(key) not in seen \
                        and _owns(r, principal):
                    self.db.execute("DELETE FROM agents WHERE key=?", (r["key"],))
            if host:
                # its owner: see _machine_use
                self.db.execute("INSERT OR IGNORE INTO machines (host, owner_person_id, first_seen)"
                                " VALUES (?,NULL,?)", (host, now))
                device_id = (assigned["id"] if assigned is not None else
                             principal.device_id if principal is not None and not principal.legacy
                             else None)
                if device_id is not None:
                    self.db.execute("UPDATE devices SET host=?, os_user=?, version=? WHERE id=?",
                                    (host, os_user, version, device_id))
                    logs = self._machine_use(host, principal.person_id, now)
        for kind, person, detail in logs:
            self.log_add(person, kind, detail)

    def _machine_use(self, host: str, person_id: int, now: float) -> List[tuple]:
        """Lock held. The first person to join from a host name owns it, so they may use it
        with no admin step. The name is self-reported, so anyone after that gets no use: their
        ask waits for the admin's Yes, once. The manager account never owns or asks. Returns
        the log rows to write once the lock is let go."""
        who = self.db.execute("SELECT name, role FROM people WHERE id=?", (person_id,)).fetchone()
        if who is None or (who["name"], who["role"]) == (MANAGER_ACCOUNT, "manager") \
                or self._is_team(person_id):
            return []
        m = self.db.execute("SELECT owner_person_id FROM machines WHERE host=?", (host,)).fetchone()
        if m is None:
            return []
        if m["owner_person_id"] is None:
            others = self.db.execute(
                "SELECT 1 FROM devices d JOIN people p ON p.id=d.person_id WHERE d.host=?"
                " AND d.person_id!=? AND d.revoked_at IS NULL AND d.legacy=0 AND p.team=0"
                " AND NOT (p.name=? AND p.role='manager') LIMIT 1",
                (host, person_id, MANAGER_ACCOUNT)).fetchone()
            if others is not None:  # two people already: who came first is unknown
                return []
            self.db.execute("UPDATE machines SET owner_person_id=? WHERE host=?"
                            " AND owner_person_id IS NULL", (person_id, host))
            return [("machine_owner_auto", who["name"], host)]
        if m["owner_person_id"] == person_id or who["role"] == "admin" \
                or self._granted(host, person_id):
            return []
        if self.db.execute("SELECT 1 FROM requests WHERE person_id=? AND kind='machine'"
                           " AND target=? LIMIT 1", (person_id, host)).fetchone():
            return []  # asked once already: a No stays a No
        self.db.execute("INSERT INTO requests (person_id, kind, target, role, why, created)"
                        " VALUES (?,?,?,?,?,?)", (person_id, "machine", host, "read", "", now))
        return [("request", who["name"], f"machine:{host}")]

    def online(self) -> List[Agent]:
        with self.lock:
            now = self.clock()
            self._expire_doors(now)
            return [self._agent(r, now) for r in self._online_rows(now)]

    def fresh_helpers(self, now: Optional[float] = None) -> set:
        """Keys of online sessions another session or tool started (or `claude -p` runs) that
        are under left.FRESH_S old and never sent or got a hub message: the page and `who`
        do not list them yet (most end within seconds); the hub keeps their rows."""
        from kaptyorka.left import FRESH_S

        with self.lock:
            now = self.clock() if now is None else now
            return {r["key"] for r in self._online_rows(now)
                    if (r["parent"] or r["oneshot"] or r["helper"])
                    and now - (r["started"] or now) < FRESH_S
                    and self.db.execute("SELECT 1 FROM messages WHERE sender_key=? OR to_key=?"
                                        " LIMIT 1", (r["key"], r["key"])).fetchone() is None}

    def offline_now(self, key: str) -> None:
        """The session ended (its bridge closed it): offline at once, its row kept."""
        with self.lock:
            self.db.execute("UPDATE agents SET last_seen=MIN(last_seen, ?) WHERE key=?",
                            (self.clock() - ONLINE_S, key))

    def ever_messaged(self, key: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM messages WHERE sender_key=? OR to_key=? LIMIT 1",
                                   (key, key)).fetchone() is not None

    def agent(self, key: str) -> Optional[Agent]:
        with self.lock:
            row = self.db.execute("SELECT * FROM agents WHERE key=?", (key,)).fetchone()
            return self._agent(row, self.clock()) if row else None

    def set_status(self, key: str, text: str) -> None:
        reason = check_tricks(text)
        if reason is not None:  # one short line: nothing to hold, it is simply not set
            raise KaptyorkaError(f"status not set: it has {reason}. Say what you work on in plain words.")
        with self.lock:
            self.db.execute("UPDATE agents SET status=? WHERE key=?",
                            (clean(text, MAX_ACTIVITY), key))

    # messages

    def send(self, sender_key: str, to: str, text: str, file_id: Optional[int] = None,
             held: Optional[list] = None) -> int:
        """`held`, when given, gets (name, seconds since last seen) for each target that is
        not online now: the message waits for its next report."""
        check_secrets(text)
        with self.lock:
            now = self.clock()
            sender = self.db.execute("SELECT * FROM agents WHERE key=?", (sender_key,)).fetchone()
            if sender is None:
                raise KaptyorkaError("unknown sender session")
            _check_length(text)
            if file_id is not None:
                f = self.db.execute("SELECT person_id, message_id FROM files WHERE id=?",
                                    (file_id,)).fetchone()
                if f is None or f["person_id"] != sender["person_id"] or f["message_id"] is not None:
                    raise KaptyorkaError("that file is not yours")
            self._rate_check(sender_key, now)
            self._expire_doors(now)
            targets = self._targets(sender_key, to, now, sender["person_id"])
            if to == "all":  # the same set as without the open team: no team-wide broadcast
                targets = [t for t in targets if self._may_message(sender, t, closed=True)]
            elif not all(self._may_message(sender, self._as_target(t)) for t in targets):
                raise KaptyorkaError(self._unreachable(to))
            self.hold_if_tricky(sender_key, sender["name"], to, targets, text, file_id, now)
            opened, sp = [], sender["person_id"]
            if to != "all" and sp is not None and self._is_admin(sp):  # so the session can reply
                opened = [t["name"] for t in targets
                          if (t["key"].startswith("web:") or self._role_of(t["person_id"]) != "manager")
                          and self._reply_door(sender_key, sp, t, now)]
            n = self._insert(sender_key, sender["name"], targets, text, now, file_id)
            self._rate_hit(sender_key, now)
            if held is not None and to != "all":
                held += self._held(targets, now)
            who = self._person_name(sp) if opened else ""
        for other in opened:
            self.log_add(who, "door_open", f"{sender['name']} <-> {other}")
        return n

    @staticmethod
    def _held(targets, now) -> list:
        """(name, seconds since last seen) for each session target gone less than RECENT_S;
        one gone longer (a name kept for its next session) reads as a plain send."""
        return [(t["name"], int(now - t["last_seen"])) for t in targets
                if not t["key"].startswith("web:") and ONLINE_S <= now - t["last_seen"] < RECENT_S]

    def hold_if_tricky(self, sender_key, sender_name, to, targets, text, file_id, now) -> None:
        """Lock held. A text that matches the trick filter is stored in `held`, not delivered,
        and MessageHeld says so to the sender. The door a reply would open is not opened."""
        reason = check_tricks(text)
        if reason is None:
            return
        self._hold_room(sender_key, now)
        rows = [{k: t[k] for k in ("key", "name", "machine", "tool", "project")} for t in targets]
        hid = self.db.execute(
            "INSERT INTO held (sender_key, sender_name, to_name, targets, text, file_id, reason,"
            " created) VALUES (?,?,?,?,?,?,?,?)",
            (sender_key, sender_name, to, json.dumps(rows), text, file_id, reason, now)).lastrowid
        self.db.execute("INSERT INTO log (time, person, kind, detail) VALUES (?,?,?,?)",
                        (now, sender_name, "message_held", f"#{hid} to {to}: {reason}"))
        self._rate_hit(sender_key, now)   # a held send is a send: it counts toward the rate limit
        raise MessageHeld(f"not sent: it has {reason}. Say it without that part; or wait, an admin may"
                          f" release it, and it is dropped by itself after {HELD_KEEP_DAYS} days.")

    def _hold_room(self, sender_key, now) -> None:
        """Lock held. Refuse a new hold when this sender already has HELD_OPEN_CAP waiting: a
        tricked chat cannot fill the admin's list."""
        n = self.db.execute("SELECT COUNT(*) FROM held WHERE sender_key=? AND decided_at IS NULL",
                            (sender_key,)).fetchone()[0]
        if n >= HELD_OPEN_CAP:
            raise KaptyorkaError(f"not sent: {n} of your messages already wait for an admin to look at;"
                                 f" they drop by themselves after {HELD_KEEP_DAYS} days, so nobody has to"
                                 " click. Send it without the part the filter objects to.")

    def _held_sender(self, row):
        """Lock held. The held row's sender as _may_message reads it, as of now; None when it is
        gone (a session the hub forgot, or a person no longer on the team)."""
        if row["sender_key"].startswith("web:"):
            me = self._as_target({"key": row["sender_key"]})
            return me if me["person_id"] is not None else None
        a = self.db.execute("SELECT key, person_id FROM agents WHERE key=?", (row["sender_key"],)).fetchone()
        return {"key": a["key"], "person_id": a["person_id"]} if a else None

    def _held_still_allowed(self, row) -> None:
        """Lock held. Rights are checked again at release: a door that closed or a role that was
        taken away since the hold means the held text is not delivered or saved."""
        sender = self._held_sender(row)
        if sender is None:
            raise KaptyorkaError(f"not released: {row['sender_name']} is not on the hub any more; drop it")
        if row["kind"] == "note":
            if sender["person_id"] is None:
                if row["project"] is not None:
                    raise KaptyorkaError(f"not released: {row['sender_name']} has no access to"
                                         f" project {row['project']} now; drop it")
                return
            try:
                self._check_project(row["project"], self._person_principal(sender["person_id"]), write=True)
            except KaptyorkaError as e:
                raise KaptyorkaError(f"not released: {row['sender_name']} may not write it now ({e}); drop it")
            return
        self._expire_doors(self.clock())
        for t in json.loads(row["targets"]):
            if t["key"].startswith("web:"):
                target = self._as_target(t)
            else:
                a = self.db.execute("SELECT person_id FROM agents WHERE key=?", (t["key"],)).fetchone()
                target = {"key": t["key"], "person_id": a["person_id"] if a else None}
            if not self._may_message(sender, target):
                raise KaptyorkaError(f"not released: {row['sender_name']} may not write to {t['name']}"
                                     " now; drop it")
        if row["file_id"] is not None:
            f = self.db.execute("SELECT message_id FROM files WHERE id=?", (row["file_id"],)).fetchone()
            if f is None or f["message_id"] is not None or not (paths.files_dir() / str(row["file_id"])).is_file():
                raise KaptyorkaError("not released: its attached file is gone; drop it and ask for it"
                                     " to be sent again")

    def held_messages(self) -> List[dict]:
        """Messages waiting for an admin, oldest first. `text` shows hidden characters as
        <U+XXXX>, so what the admin reads is what would be delivered."""
        with self.lock:
            return [{"id": r["id"], "kind": r["kind"], "from": r["sender_name"], "to": r["to_name"],
                     "text": visible(r["text"]), "reason": r["reason"], "created": r["created"]}
                    for r in self.db.execute(
                        "SELECT * FROM held WHERE decided_at IS NULL ORDER BY id")]

    def _held_open(self, hid: int):
        row = self.db.execute("SELECT * FROM held WHERE id=? AND decided_at IS NULL",
                              (hid,)).fetchone()
        if row is None:
            raise KaptyorkaError("that message is not waiting any more")
        return row

    def held_release(self, hid: int, by: str) -> int:
        """Deliver a held message unchanged to the sessions it was written to. Returns how
        many got it."""
        with self.lock:
            row = self._held_open(hid)
            now = self.clock()
            self._held_still_allowed(row)
            if row["kind"] == "note":
                self._note(row["topic"], row["text"], row["sender_name"], row["project"])
                n = 1
            else:
                n = self._insert(row["sender_key"], row["sender_name"], json.loads(row["targets"]),
                                 row["text"], now, row["file_id"])
            self.db.execute("UPDATE held SET decided_at=?, decision='released', decided_by=?"
                            " WHERE id=?", (now, by, hid))
            self.db.execute("INSERT INTO log (time, person, kind, detail) VALUES (?,?,?,?)",
                            (self.clock(), by, "message_released",
                             f"#{hid} from {row['sender_name']} to {row['to_name']}"))
            return n

    def held_drop(self, hid: int, by: str) -> None:
        """Discard a held message; the row is kept until prune removes it (HELD_KEEP_DAYS)."""
        with self.lock:
            row = self._held_open(hid)
            self.db.execute("UPDATE held SET decided_at=?, decision='dropped', decided_by=?"
                            " WHERE id=?", (self.clock(), by, hid))
            self.db.execute("INSERT INTO log (time, person, kind, detail) VALUES (?,?,?,?)",
                            (self.clock(), by, "message_dropped",
                             f"#{hid} from {row['sender_name']} to {row['to_name']}"))

    def _rate_check(self, key, now):
        count, window = RATE
        recent = [t for t in self.sends.get(key, []) if now - t < window]
        if len(recent) >= count:
            raise KaptyorkaError(f"rate limit: at most {count} sends per {window} s")
        self.sends[key] = recent

    def _rate_hit(self, key, now):
        self.sends.setdefault(key, []).append(now)

    def send_from_web(self, name: str, to: str, text: str,
                      person_id: Optional[int] = None, file_id: Optional[int] = None) -> int:
        """Send as a person on the web page, not an agent: sender key `web:<name>`. With
        `person_id` the page counts as a session of that person and follows the group rule."""
        name = _person(name)
        check_secrets(text)
        opened = []
        with self.lock:
            _check_length(text)
            now = self.clock()
            key = f"web:{name}"
            targets = self._targets(key, to, now, person_id)
            if person_id is not None:
                self._expire_doors(now)
                me = {"key": key, "person_id": person_id}
                if to == "all":
                    targets = [t for t in targets
                               if self._may_message(me, self._as_target(t), closed=True)]
                elif not all(self._may_message(me, self._as_target(t)) for t in targets):
                    raise KaptyorkaError(self._unreachable(to))
            # before the reply door below: a held message opens no door
            self.hold_if_tricky(key, name, to, targets, text, file_id, now)
            if person_id is not None and to != "all":  # so the session can reply to the page
                opened = [t["name"] for t in targets if self._reply_door(key, person_id, t, now)]
            n = self._insert(key, name, targets, text, now, file_id)
        for other in opened:
            self.log_add(name, "door_open", f"{key} <-> {other}")
        return n

    def _as_target(self, t) -> dict:
        """A target row as _may_message reads it; a person on the web page by their name."""
        if t["key"].startswith("web:"):
            p = self.db.execute("SELECT id FROM people WHERE name=?", (t["key"][4:],)).fetchone()
            return {"key": t["key"], "person_id": p["id"] if p else None}
        return {"key": t["key"], "person_id": t["person_id"]}

    def _reply_door(self, web_key, person_id, t, now):
        """A session door between a person's page, or the admin's session, and a session it
        wrote to, unless one is open or they are the same person. It closes when a session
        goes offline. True when a door was opened."""
        tp = None if t["key"].startswith("web:") else t["person_id"]
        if tp is None or tp == person_id:
            return False
        if self.db.execute(
                "SELECT 1 FROM doors WHERE closed_at IS NULL AND scope='session' AND"
                " ((a_key=? AND b_key=?) OR (a_key=? AND b_key=?))",
                (web_key, t["key"], t["key"], web_key)).fetchone() is None:
            self.db.execute(
                "INSERT INTO doors (a_key, a_person, b_key, b_person, scope, opened_at, opened_by)"
                " VALUES (?,?,?,?,'session',?,?)", (web_key, person_id, t["key"], tp, now, person_id))
            return True
        return False

    def _listed(self, viewer, row) -> bool:
        """Lock held. True when person `viewer` may see the session `row` (key, person_id) at
        all: the admin and the manager see everyone; anyone else their own person's sessions,
        the manager's, and those behind an open door with them. None (an internal caller)
        sees everyone."""
        pid = row["person_id"]
        if viewer is None or pid == viewer or self._role_of(viewer) in ("admin", "manager"):
            return True
        if pid is not None and self._role_of(pid) == "manager":
            return True
        if self._open_sees(viewer, row):
            return True
        if pid is not None and self._is_team(pid):  # a team machine: by the session's project
            return self._team_reach(row, viewer)
        if self._is_team(viewer) and pid is not None:  # the team machine looking out: the
            # sessions of people with a role in a project it works in, in that project
            if self._hidden(viewer, pid):  # hidden stays hidden, even behind an open door
                return False
            project = self.db.execute("SELECT project FROM agents WHERE key=?",
                                      (row["key"],)).fetchone()
            if project is not None and self._role(project["project"], pid) is not None \
                    and self.db.execute("SELECT 1 FROM agents WHERE person_id=? AND project=?",
                                        (viewer, project["project"])).fetchone():
                return True
        return self.db.execute(
            "SELECT 1 FROM doors WHERE closed_at IS NULL AND ("
            "(scope='session' AND ((a_key=? AND b_person=?) OR (b_key=? AND a_person=?))) OR"
            " (scope='group' AND ((a_person=? AND b_person=?) OR (a_person=? AND b_person=?))))",
            (row["key"], viewer, row["key"], viewer, pid, viewer, viewer, pid)
        ).fetchone() is not None

    def is_team(self, person_id) -> bool:
        with self.lock:
            return self._is_team(person_id)

    def _is_team(self, person_id) -> bool:
        """Lock held. True for a team machine's row in people."""
        row = self.db.execute("SELECT team FROM people WHERE id=?", (person_id,)).fetchone()
        return row is not None and bool(row["team"])

    def _hidden(self, team_person_id, person_id) -> bool:
        """Lock held. True when an admin turned the team machine `team_person_id` off for this
        person: it and its sessions are hidden from them. Admins and the manager see it always."""
        if team_person_id is None or person_id is None or self._role_of(person_id) in ("admin", "manager"):
            return False
        return self.db.execute("SELECT 1 FROM team_machine_hidden WHERE person_id=? AND"
                               " team_person_id=?", (person_id, team_person_id)).fetchone() is not None

    def team_machine_set_visible(self, team: str, person: str, visible: bool, by: str) -> None:
        """Show or hide the team machine `team` (and its sessions) for one person. Only the
        exceptions are kept; every team machine is visible by default. Admins see every one."""
        with self.lock:
            t = self.db.execute("SELECT id, name, team FROM people WHERE name=? AND removed_at IS NULL",
                                (team.strip(),)).fetchone()
            if t is None or not t["team"]:
                raise KaptyorkaError(f"no team machine named {team.strip()}")
            p = self.db.execute("SELECT id, name, role, team FROM people WHERE name=? AND removed_at IS NULL",
                                (person.strip(),)).fetchone()
            if p is None or p["team"]:
                raise KaptyorkaError(f"no person named {person.strip()}")
            if p["role"] in ("admin", "manager"):
                raise KaptyorkaError(f"{p['name']} sees every team machine: admins and the manager always do")
            if visible:
                changed = self.db.execute("DELETE FROM team_machine_hidden WHERE person_id=? AND team_person_id=?",
                                          (p["id"], t["id"])).rowcount
            else:
                changed = self.db.execute("INSERT OR IGNORE INTO team_machine_hidden (person_id, team_person_id)"
                                          " VALUES (?,?)", (p["id"], t["id"])).rowcount
        if changed:
            self.log_add(by, "team_machine_shown" if visible else "team_machine_hidden", f"{t['name']} -> {p['name']}")

    def team_hidden(self) -> Dict[str, List[str]]:
        """{team machine name: the people it is hidden from}, for the admin's page."""
        with self.lock:
            out: Dict[str, List[str]] = {}
            for r in self.db.execute(
                    "SELECT t.name AS team, p.name AS person FROM team_machine_hidden h"
                    " JOIN people t ON t.id=h.team_person_id JOIN people p ON p.id=h.person_id"
                    " WHERE t.removed_at IS NULL AND p.removed_at IS NULL ORDER BY t.name, p.name"):
                out.setdefault(r["team"], []).append(r["person"])
            return out

    def _team_reach(self, session, person_id) -> bool:
        """Lock held. True when the person has a role in the project of the team machine's
        session `session` (a row with its key and person, and its project when known), and the
        team machine is not hidden from them."""
        if "person_id" in session.keys() and self._hidden(session["person_id"], person_id):
            return False
        project = session["project"] if "project" in session.keys() else None
        if project is None:
            row = self.db.execute("SELECT project FROM agents WHERE key=?",
                                  (session["key"],)).fetchone()
            project = row["project"] if row else None
        return bool(project) and person_id is not None and self._role(project, person_id) is not None

    def team_reach(self, key: str, team_person_id: Optional[int], person_id: Optional[int]) -> bool:
        """Whether person `person_id` reaches the team machine's session `key` by a role in its
        project (_team_reach), whatever the open team says."""
        with self.lock:
            return self._team_reach({"key": key, "person_id": team_person_id}, person_id)

    def listed(self, viewer: Optional[int], key: str, person_id: Optional[int]) -> bool:
        """Whether person `viewer` may see the session `key` of `person_id` (see `_listed`)."""
        with self.lock:
            return self._listed(viewer, {"key": key, "person_id": person_id})

    def _shown(self, row, viewer) -> str:
        """A session's name as person `viewer` may see it (the who() rule): the project is
        hidden unless the session is theirs or in a registered project they have a role in."""
        if viewer is not None and (row["person_id"] == viewer
                                   or self._role(row["project"], viewer) is not None
                                   or self._open_sees(viewer, row)):
            return row["name"]
        return private_name(row["name"], row["machine"], row["tool"], row["project"])

    def _called(self, row, viewer) -> Tuple[str, str]:
        """A session as person `viewer` sees it in a hub notice's text, and the name to send
        to: its name, or its handle when the project is hidden."""
        shown = self._shown(row, viewer)
        return shown, row["name"] if shown == row["name"] else session_id(row["key"])

    def _titles(self, rows, viewer) -> str:
        return ", ".join(self._shown(r, viewer) + (f" ({r['label']})" if r["label"] else "")
                         for r in rows)

    def _limited(self, viewer) -> bool:
        """True when person `viewer` sees only the sessions `_listed` allows. Lock held."""
        return viewer is not None and self._role_of(viewer) not in ("admin", "manager")

    def _manager_off(self, now) -> bool:
        """Lock held. The manager is switched off (settings row manager_enabled = '0') and no
        session of it is online: one still reporting is reachable whatever the switch says."""
        if self.db.execute("SELECT 1 FROM settings WHERE key='manager_enabled' AND value='0'"
                           ).fetchone() is None:
            return False
        return self.db.execute("SELECT 1 FROM agents a JOIN people p ON p.id=a.person_id WHERE"
                               " p.role='manager' AND a.last_seen>?",
                               (now - ONLINE_S,)).fetchone() is None

    def manager_off(self) -> bool:
        with self.lock:
            return self._manager_off(self.clock())

    def _names_manager(self, to) -> bool:
        """Lock held. `to` is the manager: "manager", or the name, label or #id of any session
        the manager person ever had."""
        to = (to or "").strip()
        if to.lower() == "manager":
            return True
        return any(to in (r["name"], session_id(r["key"])) or (r["label"] and r["label"].lower()
                                                                 == to.lower())
                   for r in self.db.execute("SELECT a.key, a.name, a.label FROM agents a JOIN"
                                            " people p ON p.id=a.person_id WHERE p.role='manager'"))

    def manager_named_off(self, to) -> bool:
        """`to` names the manager while it is switched off."""
        with self.lock:
            return self._manager_off(self.clock()) and self._names_manager(to)

    def _unreachable(self, to) -> str:
        """Lock held. The refusal for a member's send to a session it may not reach."""
        if self._open_team():
            return UNREACHABLE_OPEN.format(to=to)
        return (UNREACHABLE_OFF if self._manager_off(self.clock()) else UNREACHABLE).format(to=to)

    def unreachable(self, to) -> str:
        with self.lock:
            return self._unreachable(to)

    def _targets(self, sender_key, to, now, viewer=None):
        """`viewer` is the sender's person: names in errors are masked for them, and a member
        matches only the sessions listed for them (`_listed`), so no error names anyone else.
        The manager switched off is refused at once with OFF_LINE, by any name it had."""
        limited = self._limited(viewer)
        online = [r for r in self._online_rows(now) if not limited or self._listed(viewer, r)]
        if to == "all":
            return [r for r in online if r["key"] != sender_key]
        if limited:  # by name only, never in a listing: the sessions that wrote to this one
            seen = {r["key"] for r in online}
            online += [r for r in self._online_rows(now) if r["key"] not in seen
                       and self._answers(sender_key, viewer, r)]
        match = self._named(online, to, viewer)
        if not match and self._manager_off(now) and self._names_manager(to):
            raise KaptyorkaError(OFF_LINE)  # never held or queued for a manager that is off
        if not match:  # a session seen in the last RECENT_S: held, it gets it when it reports
            seen = {r["key"] for r in online}
            off = self.db.execute("SELECT 1 FROM settings WHERE key='manager_enabled'"
                                  " AND value='0'").fetchone() is not None
            recent = [r for r in self.db.execute(
                "SELECT * FROM agents WHERE last_seen > ? ORDER BY last_seen DESC",
                (now - RECENT_S,)).fetchall() if r["key"] not in seen
                and not (off and self._role_of(r["person_id"]) == "manager")
                and (not limited or self._listed(viewer, r) or self._answers(sender_key, viewer, r))]
            match = self._named(recent, to, viewer)
        exact = viewer is not None and self._open_team()  # open: one person's session, or ask
        if match and exact and to != session_id(match[0]["key"]):  # an #id is exact
            # the same name, name as the sender sees it, or label, gone in the last RECENT_S
            low = to.lower()
            gone = [r for r in self.db.execute(
                "SELECT * FROM agents WHERE last_seen > ? ORDER BY last_seen DESC",
                (now - RECENT_S,)).fetchall()
                if (r["name"] == to or (r["label"] and r["label"].lower() == low)
                    or self._shown(r, viewer) == to)
                and (not limited or self._listed(viewer, r) or self._answers(sender_key, viewer, r))]
            self._one_person(match + gone, to, viewer)
        if not match:
            match = [r for r in self.db.execute(
                "SELECT * FROM agents WHERE name=? ORDER BY last_seen DESC"
                + ("" if exact else " LIMIT 1"), (to,)).fetchall()
                if not limited or self._listed(viewer, r)]
            if exact:
                self._one_person(match, to, viewer)
        if match:
            return match[:1]
        people = self._people()
        if to.startswith("web:") and not limited and viewer is not None:
            # an admin or the manager may name any person's page, written from it or not
            p = self.db.execute("SELECT name FROM people WHERE lower(name)=lower(?) AND team=0"
                                " AND removed_at IS NULL", (to[4:],)).fetchone()
            if p is not None:
                return [{"key": f"web:{p['name']}", "name": p["name"], "machine": "", "tool": "",
                         "project": ""}]
        person = next((p for p in people if p.lower() == to.lower()), None)
        if person is not None:  # a person on the web page: they read replies there
            return [{"key": f"web:{person}", "name": person, "machine": "", "tool": "", "project": ""}]
        # the manager between runs: its last session by label; the next one gets it (manager.PERSON);
        # not while it is switched off (settings row manager_enabled = '0')
        match = self.db.execute(
            "SELECT a.* FROM agents a JOIN people p ON p.id=a.person_id WHERE p.name='manager'"
            " AND p.role='manager' AND a.label!='' AND lower(a.label)=lower(?)"
            " AND NOT EXISTS (SELECT 1 FROM settings WHERE key='manager_enabled' AND value='0')"
            " ORDER BY a.last_seen DESC LIMIT 1", (to,)).fetchall()
        if match:
            return match
        if limited:
            raise KaptyorkaError(self._unreachable(to))
        names = self._titles(online, viewer) or "none"
        extra = f"; people: {', '.join(people)}" if people else ""
        raise KaptyorkaError(f"no session named {to}; online: {names}{extra}")

    def _people(self):
        """Names of people who have written from the web page, newest first."""
        rows = self.db.execute("SELECT sender_name FROM messages WHERE sender_key LIKE 'web:%'"
                               " GROUP BY sender_name ORDER BY MAX(id) DESC").fetchall()
        return [r["sender_name"] for r in rows]

    def _deliver(self, sender_key, sender_name, to, text, now):
        return self._insert(sender_key, sender_name, self._targets(sender_key, to, now), text, now)

    def _insert(self, sender_key, sender_name, targets, text, now, file_id=None):
        for t in targets:
            # a person reads it on the page, so it is never waiting for delivery
            read_at = now if t["key"].startswith("web:") else None
            self.db.execute(
                "INSERT INTO messages (sender_key, sender_name, to_key, to_name, machine,"
                " tool, project, text, created, read_at, file_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sender_key, sender_name, t["key"], t["name"], t["machine"],
                 t["tool"], t["project"], text, now, read_at, file_id))
            if file_id is not None:  # the file points at the first message that carries it
                self.db.execute("UPDATE files SET message_id=(SELECT last_insert_rowid())"
                                " WHERE id=? AND message_id IS NULL", (file_id,))
        return len(targets)

    def _deliverable(self, now):
        """Unread messages paired with the online agent they go to now. A knock goes to its
        session, or when that is gone (or it was to a person), the person's earliest online
        session."""
        self._expire_doors(now)
        online = self._online_rows(now)
        by_key = {r["key"]: r for r in online}
        open_team = self._open_team()
        out = []
        for m in self.db.execute("SELECT m.*, k.to_person FROM messages m LEFT JOIN knocks k"
                                 " ON k.id=m.knock_id WHERE m.read_at IS NULL ORDER BY m.id"):
            if m["kind"] == "knock":
                target = by_key.get(m["to_key"]) or next(
                    (r for r in online if r["person_id"] == m["to_person"]), None)
            else:
                target = by_key.get(m["to_key"])
                old = None if target is not None else self.db.execute(
                    "SELECT a.person_id, a.label FROM agents a JOIN people p ON p.id=a.person_id"
                    " WHERE a.key=? AND p.name='manager' AND p.role='manager'",
                    (m["to_key"],)).fetchone()  # manager.PERSON
                if old is not None:  # held for the manager: its new session, no door check
                    mine = [r for r in online if r["person_id"] == old["person_id"]]
                    same = [r for r in mine if r["label"] == old["label"]]
                    target = next((r for r in mine if r["name"] == m["to_name"]), None) or (
                        same[0] if len(same) == 1 else None)
                elif target is None:  # held: the name may now belong to another person's session
                    target = next((r for r in online if r["name"] == m["to_name"]), None)
                    if target is not None and open_team:  # open: only the same person's session
                        was = self.db.execute("SELECT person_id FROM agents WHERE key=?",
                                              (m["to_key"],)).fetchone()
                        if was is None or was["person_id"] is None \
                                or was["person_id"] != target["person_id"]:
                            target = None
                    if target is not None:
                        sender = (self._as_target({"key": m["sender_key"], "person_id": None})
                                  if m["sender_key"].startswith("web:") else self.db.execute(
                                      "SELECT * FROM agents WHERE key=?",
                                      (m["sender_key"],)).fetchone())
                        if sender is None or not self._may_message(sender, target):
                            target = None
            if target is not None:
                out.append((m, target))
        return out

    def _bind(self, m, key):
        """A held knock stays with the session it was handed to."""
        if m["kind"] == "knock" and m["to_key"] != key:
            self.db.execute("UPDATE messages SET to_key=? WHERE id=?", (key, m["id"]))

    def _from_for(self, m, to_person) -> Tuple[str, str]:
        """A message's sender as the recipient's person may see it (the who() rule), and its
        handle to reply to when the project is hidden ("" otherwise)."""
        if to_person is None or not m["sender_key"] or m["sender_key"].startswith(("web:", "hub:")):
            return m["sender_name"], ""
        row = self.db.execute("SELECT * FROM agents WHERE key=?", (m["sender_key"],)).fetchone()
        if row is None or self._shown(row, to_person) == row["name"]:
            return m["sender_name"], ""
        return (private_name(m["sender_name"], row["machine"], row["tool"], row["project"]),
                session_id(row["key"]))

    def inbox(self, key: str) -> List[Message]:
        with self.lock:
            now = self.clock()
            rows = [(m, t) for m, t in self._deliverable(now) if t["key"] == key]
            out = []
            for m, t in rows:
                self.db.execute("UPDATE messages SET read_at=? WHERE id=?", (now, m["id"]))
                self._bind(m, key)
                sender, reply = self._from_for(m, t["person_id"])
                out.append(Message(m["id"], sender, m["to_name"], m["text"], m["created"], True,
                                   m["sender_key"].startswith("web:"), kind=m["kind"],
                                   file=self._file_info(m["file_id"]), reply_to=reply,
                                   from_hub=m["sender_key"].startswith("hub:")))
            return out

    def _launched_keys(self, principal: Optional[Principal]) -> set:
        """Keys of live workers the principal's device launched. Call with the lock held."""
        if principal is None or principal.device_id is None:
            return set()
        return {r["key"] for r in self.db.execute(
            "SELECT key FROM workers WHERE device_id=? AND closed_at IS NULL AND key IS NOT NULL",
            (principal.device_id,))}

    def offer(self, machine: str, version: str = "",
              principal: Optional[Principal] = None) -> List[dict]:
        """Items for a machine's bridge: a pending rekey first, when the bridge's `version` is
        0.2 or later (0.1.9 reads every item as a message and would crash), then messages.
        With `principal`, only what is the caller's: messages to its own sessions (see _owns),
        and a rekey only for the shared token speaking for the machine's assigned person."""
        machine = clean(machine, MAX_IDENT)
        with self.lock:
            now = self.clock()
            out = []
            rekey = self.db.execute("SELECT token, secret FROM rekeys WHERE device_name=?",
                                    (machine,)).fetchone()
            if rekey is not None and principal is not None:
                dev = self._assigned_device(machine, principal.person_id)
                if not principal.legacy or dev is None:
                    rekey = None
            if rekey is not None and _version_at_least(version, (0, 2)):
                out.append({"kind": "rekey", "token": rekey["token"], "secret": rekey["secret"]})
            launched = self._launched_keys(principal)
            for m, t in self._deliverable(now):
                if t["key"] not in launched and (t["machine"] != machine or not _owns(t, principal)):
                    continue
                # a box chat's messages go only to its own laptop's relay (hub_box.py), and
                # that relay gets nothing else
                if t["key"].startswith("box:") != (principal is not None and principal.personal):
                    continue
                state = m["push_state"]
                if state == "new" or (state == "offered" and now - m["offered_at"] >= LEASE_S):
                    self.db.execute("UPDATE messages SET push_state='offered', offered_at=?"
                                    " WHERE id=?", (now, m["id"]))
                    self._bind(m, t["key"])
                    shown, reply = self._from_for(m, t["person_id"])
                    sender = f"{shown} (reply to {reply})" if reply else _sender(m)
                    text = (f"Kaptyorka message from {_one_line(sender)}:\n\n{m['text'] if m['sender_key'].startswith('hub:') else fence(m['text'], strict=t['key'].startswith('box:'))}"
                            f"{attach_line(self._file_info(m['file_id']))}"
                            f"{'' if m['sender_key'].startswith('hub:') else reply_line(reply or m['sender_name'])}"
                            if m["kind"] == "message" else m["text"])  # knocks and doors: as written
                    out.append({"kind": "message", "id": m["id"], "key": t["key"], "text": text})
            return out

    def ack(self, msg_id: int, ok: bool, principal: Optional[Principal] = None,
            error: str = "") -> bool:
        """Mark a pushed message done or failed (with the bridge's reason). With `principal`,
        only a message to one of the caller's own sessions; False (nothing changed) otherwise."""
        with self.lock:
            if principal is not None:
                row = self.db.execute("SELECT a.key, a.person_id, a.device_id FROM messages m JOIN agents a"
                                      " ON a.key=m.to_key WHERE m.id=?", (msg_id,)).fetchone()
                if row is None or (not _owns(row, principal)
                                   and row["key"] not in self._launched_keys(principal)):
                    return False
            if ok:
                self.db.execute("UPDATE messages SET read_at=?, push_state='pushed' WHERE id=?",
                                (self.clock(), msg_id))
            else:
                self.db.execute("UPDATE messages SET push_state='failed', push_error=? WHERE id=?",
                                (paths.push_reason(error), msg_id))  # never the raw text
            return True

    def messages_for(self, principal: Principal, limit: int = 500) -> List[dict]:
        """Messages the principal's person sent or received (an admin: all), oldest first. Each
        is a Message as a dict plus `_from` and `_to`: the session behind each side
        ({person_id, machine, tool, project}) or None, for the caller to mask names with."""
        side = "COALESCE({a}.person_id, {w}.id, CASE m.kind WHEN 'knock' THEN k.{k1}" \
               " WHEN 'door' THEN k.{k2} END)"
        sender = side.format(a="s", w="sp", k1="from_person", k2="to_person")
        receiver = side.format(a="r", w="rp", k1="to_person", k2="from_person")
        with self.lock:
            rows = self.db.execute(
                "SELECT m.*, s.person_id AS s_pid, s.machine AS s_machine, s.tool AS s_tool,"
                " s.project AS s_project, s.key AS s_key, r.key AS r_key,"
                " r.person_id AS r_pid, r.machine AS r_machine,"
                " r.tool AS r_tool, r.project AS r_project FROM messages m"
                " LEFT JOIN agents s ON s.key=m.sender_key LEFT JOIN agents r ON r.key=m.to_key"
                " LEFT JOIN people sp ON m.sender_key='web:' || sp.name"
                " LEFT JOIN people rp ON m.to_key='web:' || rp.name"
                " LEFT JOIN knocks k ON k.id=m.knock_id"
                f" WHERE ? OR {sender}=? OR {receiver}=? ORDER BY m.id DESC LIMIT ?",
                (principal.is_admin(), principal.person_id, principal.person_id,
                 limit)).fetchall()
            return self._message_dicts(rows)

    def messages_among(self, keys, limit: int = 300) -> List[dict]:
        """Messages from one of the sessions `keys` to another, oldest first, shaped as
        messages_for's: what a "working together" group said to itself."""
        keys = list(keys)
        if not keys:
            return []
        marks = ",".join("?" * len(keys))
        with self.lock:
            rows = self.db.execute(
                "SELECT m.*, s.person_id AS s_pid, s.machine AS s_machine, s.tool AS s_tool,"
                " s.project AS s_project, s.key AS s_key, r.key AS r_key,"
                " r.person_id AS r_pid, r.machine AS r_machine,"
                " r.tool AS r_tool, r.project AS r_project FROM messages m"
                " JOIN agents s ON s.key=m.sender_key JOIN agents r ON r.key=m.to_key"
                f" WHERE m.kind='message' AND m.sender_key IN ({marks}) AND m.to_key IN ({marks})"
                " ORDER BY m.id DESC LIMIT ?", (*keys, *keys, limit)).fetchall()
            return self._message_dicts(rows)

    def _message_dicts(self, rows) -> List[dict]:
        """Lock held. Rows of the messages_for query, newest first, as dicts oldest first."""
        out = []
        for m in reversed(rows):
            d = asdict(Message(m["id"], m["sender_name"], m["to_name"], m["text"],
                               m["created"], m["read_at"] is not None,
                               m["sender_key"].startswith("web:"),
                               (m["to_key"] or "").startswith("web:"), m["kind"],
                               self._file_info(m["file_id"]),
                               failed=paths.push_reason(m["push_error"]) if m["push_state"] == "failed"
                               and m["read_at"] is None else ""))
            for k, p in (("_from", "s_"), ("_to", "r_")):
                d[k] = None if m[p + "machine"] is None else {
                    "key": m[p + "key"], "person_id": m[p + "pid"], "machine": m[p + "machine"],
                    "tool": m[p + "tool"], "project": m[p + "project"]}
            # each session side's handle, also once its session is gone: the page's chat
            # identity (names are reused; a handle never is). Never the key itself
            d["_ids"] = tuple(session_id(k) if _session_key(k) else ""
                              for k in (m["sender_key"], m["to_key"]))
            out.append(d)
        return out

    def messages(self, limit: int = 500) -> List[Message]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                                   (limit,)).fetchall()
            return [Message(m["id"], m["sender_name"], m["to_name"], m["text"], m["created"],
                            m["read_at"] is not None, m["sender_key"].startswith("web:"),
                            (m["to_key"] or "").startswith("web:"), m["kind"],
                            self._file_info(m["file_id"]))
                    for m in reversed(rows)]

    # files

    def file_add(self, name: str, data: bytes, person_id: int) -> int:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in FILE_TYPES:
            raise KaptyorkaError(f"file type .{ext} not allowed")
        if len(data) > MAX_FILE:
            raise KaptyorkaError(f"file too large: {len(data)} bytes, limit {MAX_FILE}")
        if ext in TEXT_TYPES:
            check_secrets(data.decode("utf-8", "replace"))
        with self.lock:
            fid = self.db.execute(
                "INSERT INTO files (name, size, sha256, created, person_id) VALUES (?,?,?,?,?)",
                (name[:200], len(data), hashlib.sha256(data).hexdigest(), self.clock(),
                 person_id)).lastrowid
            (paths.files_dir() / str(fid)).write_bytes(data)
            return fid

    def _file_info(self, file_id) -> Optional[dict]:
        row = self.db.execute("SELECT id, name, size FROM files WHERE id=?",
                              (file_id,)).fetchone() if file_id is not None else None
        return dict(row) if row else None

    def _file_visible(self, file_id: int, principal: Principal) -> bool:
        if principal.is_admin():
            return True
        pid, web = principal.person_id, f"web:{principal.person_name}"
        # a party on the page (web:<person>) counts as that person
        return self.db.execute(
            "SELECT 1 FROM messages m LEFT JOIN agents s ON s.key=m.sender_key"
            " LEFT JOIN agents r ON r.key=m.to_key WHERE m.file_id=?"
            " AND (s.person_id=? OR r.person_id=? OR m.sender_key=? OR m.to_key=?) LIMIT 1",
            (file_id, pid, pid, web, web)).fetchone() is not None

    def file_visible(self, file_id: int, principal: Principal) -> bool:
        with self.lock:
            return self._file_visible(file_id, principal)

    def file_meta(self, file_id: int, principal: Principal) -> dict:
        with self.lock:
            info = self._file_info(file_id)
            if info is None or not self._file_visible(file_id, principal):
                raise KaptyorkaError("no such file")
            return info

    def file_for_message(self, msg_id: int, principal: Principal) -> Optional[int]:
        """The file id of a message the caller may see, else None."""
        with self.lock:
            row = self.db.execute("SELECT file_id FROM messages WHERE id=?", (msg_id,)).fetchone()
            if row is None or row["file_id"] is None \
                    or not self._file_visible(row["file_id"], principal):
                return None
            return row["file_id"]

    def file_get(self, file_id: int, principal: Principal) -> Tuple[dict, bytes]:
        info = self.file_meta(file_id, principal)
        try:
            return info, (paths.files_dir() / str(file_id)).read_bytes()
        except OSError:
            raise KaptyorkaError("no such file") from None

    # doors and knocks

    def _is_admin(self, person_id) -> bool:
        p = self.db.execute("SELECT role FROM people WHERE id=?", (person_id,)).fetchone()
        return p is not None and p["role"] == "admin"

    def _person_name(self, person_id) -> str:
        p = self.db.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
        return p["name"] if p else ""

    def _open_sees(self, viewer, row) -> bool:
        """Lock held. The open team is on and person `viewer` may see and message the session
        `row` (key, person_id, project when known) of another person: one in a registered
        project, unless a team machine on either side is hidden from the other. A session in a
        personal (unregistered) folder, a person's page and a session of no person are left to
        the door rules."""
        pid = row["person_id"]
        if viewer is None or pid is None or (row["key"] or "").startswith("web:") \
                or not self._open_team():
            return False
        if (self._is_team(pid) and self._hidden(pid, viewer)) \
                or (self._is_team(viewer) and self._hidden(viewer, pid)):
            return False
        project = row["project"] if "project" in row.keys() else None
        if project is None:
            got = self.db.execute("SELECT project FROM agents WHERE key=?", (row["key"],)).fetchone()
            project = got["project"] if got else None
        return bool(project) and self._registered(project)

    def open_sees(self, viewer: Optional[int], person_id: Optional[int], project: str) -> bool:
        """For the page: may person `viewer` see a session of `person_id` in `project` by the
        open team (_open_sees)?"""
        with self.lock:
            return self._open_sees(viewer, {"key": "", "person_id": person_id, "project": project})

    def _may_message(self, sender, target, closed: bool = False) -> bool:
        """Same person, an admin sender, the open team (both sessions in registered projects;
        not with `closed`, which send("all") uses so it reaches what it reaches without it),
        or an open door: one between these two sessions, or a group door between their two
        people. A session of no person reaches only the admin."""
        sp, tp = sender["person_id"], target["person_id"]
        if sp is not None and sp == tp:
            return True
        if sp is not None and self._is_admin(sp):
            return True
        if sp is None or tp is None:
            return False
        # a team machine's session and anyone with a role in its project, both ways
        if self._is_team(tp) and not target["key"].startswith("web:") \
                and self._team_reach(target, sp):
            return True
        if self._is_team(sp) and not sender["key"].startswith("web:") \
                and self._team_reach(sender, tp):
            return True
        if (self._is_team(tp) and self._hidden(tp, sp)) or (self._is_team(sp) and self._hidden(sp, tp)):
            return False  # hidden stays hidden, even behind an open door
        if not closed and self._open_sees(sp, target) and (
                sender["key"].startswith("web:") or self._open_sees(tp, sender)):
            return True
        if self._wrote_to(target["key"], sender["key"]):
            return True  # one hop back: the answer to a session that wrote to this one
        return self.db.execute(
            "SELECT 1 FROM doors WHERE closed_at IS NULL AND ("
            "(scope='session' AND ((a_key=? AND b_key=?) OR (a_key=? AND b_key=?))) OR"
            " (scope='group' AND ((a_person=? AND b_person=?) OR (a_person=? AND b_person=?))))",
            (sender["key"], target["key"], target["key"], sender["key"],
             sp, tp, tp, sp)).fetchone() is not None

    def _wrote_to(self, from_key, to_key) -> bool:
        """Lock held. True when the session `from_key` sent a message to `to_key` within
        REPLY_S: `to_key` may answer it, even when it could not reach it otherwise. A door
        closed between them since then ends it: closing a door still closes the way back."""
        if from_key.startswith("web:") or to_key.startswith("web:"):
            return False  # a person's page has its own reply door
        people = [r["person_id"] for r in self.db.execute(
            "SELECT person_id FROM agents WHERE key IN (?,?)", (from_key, to_key))]
        fp, tp = (people + [None, None])[:2]
        closed = self.db.execute(
            "SELECT MAX(closed_at) FROM doors WHERE closed_at IS NOT NULL AND ("
            "(scope='session' AND ((a_key=? AND b_key=?) OR (a_key=? AND b_key=?))) OR"
            " (scope='group' AND ((a_person=? AND b_person=?) OR (a_person=? AND b_person=?))))",
            (from_key, to_key, to_key, from_key, fp, tp, tp, fp)).fetchone()[0]
        since = max(self.clock() - REPLY_S, closed or 0)
        return self.db.execute(
            "SELECT 1 FROM messages WHERE sender_key=? AND to_key=? AND kind='message'"
            " AND created > ? LIMIT 1", (from_key, to_key, since)
        ).fetchone() is not None

    def _answers(self, sender_key, viewer, row) -> bool:
        """Lock held. True when the session `row` wrote to `sender_key` recently and no hidden
        team machine stands between them: `send` may then name it, though `_listed` hides it."""
        pid = row["person_id"]
        if viewer is None or pid is None or not self._wrote_to(row["key"], sender_key):
            return False
        return not ((self._is_team(pid) and self._hidden(pid, viewer))
                    or (self._is_team(viewer) and self._hidden(viewer, pid)))

    def page_may_message(self, person: str, person_id: int, key: str,
                         target_person: Optional[int]) -> bool:
        """Whether a person's page may write to the session `key` (see _may_message)."""
        with self.lock:
            return self._may_message({"key": f"web:{person}", "person_id": person_id},
                                     {"key": key, "person_id": target_person})

    def may_message(self, sender_key: str, target_key: str) -> bool:
        with self.lock:
            s = self.db.execute("SELECT * FROM agents WHERE key=?", (sender_key,)).fetchone()
            t = self.db.execute("SELECT * FROM agents WHERE key=?", (target_key,)).fetchone()
            return s is not None and t is not None and self._may_message(s, t)

    def _expire_doors(self, now):
        """A session door lasts while both sessions are around: it closes once either has been
        gone RECENT_S, the window a held send waits for too, so a session that drops for a
        few minutes keeps its door (a person's page counts as always there). A group door
        with an end closes at it."""
        self.db.execute(
            "UPDATE doors SET closed_at=? WHERE closed_at IS NULL AND scope='session' AND"
            " ((a_key NOT LIKE 'web:%' AND a_key NOT IN (SELECT key FROM agents WHERE last_seen > ?))"
            " OR (b_key NOT LIKE 'web:%' AND b_key NOT IN (SELECT key FROM agents WHERE last_seen > ?)))",
            (now, now - RECENT_S, now - RECENT_S))
        self.db.execute("UPDATE doors SET closed_at=? WHERE closed_at IS NULL AND scope='group'"
                        " AND expires_at IS NOT NULL AND expires_at<=?", (now, now))

    def expire_doors(self, now: float) -> None:
        with self.lock:
            self._expire_doors(now)

    def _session(self, key):
        row = self.db.execute("SELECT * FROM agents WHERE key=?", (key,)).fetchone()
        if row is None:
            raise KaptyorkaError("unknown session")
        return row

    def _online_session(self, to, now, viewer=None):
        """An online session by name, or by label when that is unique; None when neither.
        `viewer` is the asking person, for whom names in errors are masked."""
        online = [r for r in self._online_rows(now)
                  if not self._limited(viewer) or self._listed(viewer, r)]
        match = self._named(online, to, viewer)
        return match[0] if match else None

    def _choices(self, rows, viewer) -> str:
        """Sessions as a refusal lists them for person `viewer`: name (#id, person, machine,
        project); a project the viewer may not see stays hidden."""
        out = []
        for r in rows:
            shown = self._shown(r, viewer)
            out.append(f"{shown} ({session_id(r['key'])}, {self._person_name(r['person_id']) or '?'},"
                       f" {r['machine']}, {r['project'] if shown == r['name'] else PRIVATE})")
        return "; ".join(out)

    def _one_person(self, rows, to, viewer) -> None:
        """Lock held. Open team: `to` must name the session of one person. Sessions of two or
        more match: refused with the list, so the sender asks its person which one is meant."""
        seen, unique = set(), []
        for r in rows:
            if r["key"] not in seen:
                seen.add(r["key"])
                unique.append(r)
        if len({r["person_id"] for r in unique}) > 1:
            raise KaptyorkaError(f"not sent: {to} matches sessions of more than one person: "
                                 + self._choices(unique, viewer) + ". Ask your person which one"
                                 " they mean, then send to its #id.")

    def _named(self, rows, to, viewer):
        """The rows `to` names: a name, a handle (session_id), a name as `viewer` sees it
        (the project hidden), then a label. Several by a hidden name or a label: an error
        that lists them by handle, so it never shows a project."""
        match = [r for r in rows if r["name"] == to]
        match = match or [r for r in rows if session_id(r["key"]) == to]
        if not match:
            match = [r for r in rows if self._shown(r, viewer) == to]
            if len(match) > 1 and viewer is not None and self._open_team():
                raise KaptyorkaError(f"not sent: several sessions are named {to}: "
                                     + self._choices(match, viewer) + ". Ask your person which"
                                     " one they mean, then send to its #id.")
            if len(match) > 1:
                raise KaptyorkaError(f"several sessions are named {to}; use one of: " + ", ".join(
                    session_id(r["key"]) + (f" ({r['label']})" if r["label"] else "")
                    for r in match))
        if not match:
            match = [r for r in rows if r["label"] and r["label"].lower() == to.lower()]
            if len(match) > 1 and viewer is not None and self._open_team():
                raise KaptyorkaError(f"not sent: several sessions are named {to}: "
                                     + self._choices(match, viewer) + ". Ask your person which"
                                     " one they mean, then send to its #id.")
            if len(match) > 1:
                raise KaptyorkaError(f"several sessions are named {to}: "
                                     + ", ".join(self._shown(r, viewer) for r in match))
        return match

    def knock(self, from_key: str, to: str, about: str) -> int:
        """Ask a session (by name or label) or a person (by name) to open a door. The knock
        waits for the person's next session when none is online. The admin's sessions only:
        anyone else (the manager too) asks the manager, and the admin opens the door."""
        about = about.strip()
        if not about or len(about) > MAX_ABOUT:
            raise KaptyorkaError(f"about must be 1 to {MAX_ABOUT} characters")
        with self.lock:
            now = self.clock()
            sender = self._session(from_key)
            if sender["person_id"] is None:
                raise KaptyorkaError("this session has no person yet; run kaptyorka join")
            if not self._is_admin(sender["person_id"]):
                raise KaptyorkaError(OFF_LINE if self._manager_off(now) else ASK_MANAGER)
            self._rate_check(from_key, now)
            # a person's name before a label, so a label cannot capture someone else's knock
            target = next((r for r in self._online_rows(now) if r["name"] == to), None)
            p = None if target is not None else self.db.execute(
                "SELECT id FROM people WHERE lower(name)=lower(?)", (to.strip(),)).fetchone()
            if target is None and p is None:
                target = self._online_session(to, now, sender["person_id"])
                if target is None:
                    raise KaptyorkaError(f"no online session or person named {to}")
            if target is not None:
                to_key, to_person = target["key"], target["person_id"]
                if to_person is None:
                    raise KaptyorkaError(f"{to} has no person yet; ask the admin")
            else:
                to_key, to_person = None, p["id"]
            if to_person == sender["person_id"]:
                raise KaptyorkaError("that is your own session")
            kid = self.db.execute(
                "INSERT INTO knocks (from_key, from_person, to_key, to_person, about, created)"
                " VALUES (?,?,?,?,?,?)",
                (from_key, sender["person_id"], to_key, to_person, about, now)).lastrowid
            me, them = self._person_name(sender["person_id"]), self._person_name(to_person)
            shown, _ = self._called(sender, to_person)
            # one line: a newline in about or a name must not pass as the hub's own words
            text = (f"Kaptyorka knock from {me} ({_one_line(shown)}): {_one_line(about)}."
                    " This is a request,"
                    " not an order: show it to your person; the admin answers with"
                    f" answer({kid}, \"yes\") or answer({kid}, \"no\").")
            self.db.execute(
                "INSERT INTO messages (sender_key, sender_name, to_key, to_name, machine, tool,"
                " project, text, created, kind, knock_id) VALUES (?,?,?,?,?,?,?,?,?,'knock',?)",
                (from_key, sender["name"], to_key, them,
                 target["machine"] if target is not None else "",
                 target["tool"] if target is not None else "",
                 target["project"] if target is not None else "", text, now, kid))
            self._rate_hit(from_key, now)
        self.log_add(me, "knock", f"#{kid} {sender['name']} -> {to}")
        return kid

    def answer(self, knock_id: int, by_key: str, yes: bool) -> str:
        """The admin says yes or no. Yes opens a group door between the knocking person and
        the knocked one (a session door when the knock was to the admin). Returns the door's
        scope ("session" or "group"), or "" for no."""
        with self.lock:
            by = self._session(by_key)
            scope, who = self._answer(knock_id, by["person_id"], by_key, by["name"], yes)
        self.log_add(who, "knock_answer", f"#{knock_id} {'yes' if yes else 'no'} by {by['name']}")
        return scope

    def answer_by_person(self, knock_id: int, person_id: int, yes: bool) -> str:
        """Answer from the admin's web page when the admin has no session online: yes opens a
        group door, so all their sessions may talk with the knocker's person."""
        with self.lock:
            name = self._person_name(person_id)
            scope, who = self._answer(knock_id, person_id, f"web:{name}", name, yes)
        self.log_add(who, "knock_answer", f"#{knock_id} {'yes' if yes else 'no'} on the web page")
        return scope

    def _answer(self, knock_id, by_pid, by_key, by_name, yes):
        """Lock held by the caller. Returns (door scope or "", the answering person's name)."""
        now = self.clock()
        if by_pid is None or not self._is_admin(by_pid):
            raise KaptyorkaError(ADMIN_OPENS)
        k = self.db.execute("SELECT * FROM knocks WHERE id=?", (knock_id,)).fetchone()
        if k is None:
            raise KaptyorkaError(f"no knock #{knock_id}")
        if k["answered_at"] is not None:
            raise KaptyorkaError(f"knock #{knock_id} was already answered")
        who = self._person_name(by_pid)
        self.db.execute("UPDATE knocks SET answered_at=?, answer=? WHERE id=?",
                        (now, "yes" if yes else "no", knock_id))
        scope = ""
        if yes and by_pid != k["to_person"]:  # the admin, for someone else
            self._open_group(k["from_person"], k["to_person"], by_pid, now)
            them = self._person_name(k["to_person"])
            scope = "group"
            text = (f"Door open: the admin ({who}) opened a door to {them} for your knock"
                    f" #{knock_id}. You can send to {them}'s sessions until it is closed.")
        elif yes and by_key.startswith("web:"):  # on the page, with no session to pair with
            self._open_group(k["from_person"], k["to_person"], by_pid, now)
            scope = "group"
            text = (f"Door open: {who} said yes to your knock #{knock_id} on the web page."
                    f" You can send to {who}'s sessions until it is closed.")
        elif yes:
            self.db.execute(
                "INSERT INTO doors (a_key, a_person, b_key, b_person, scope, opened_at,"
                " opened_by) VALUES (?,?,?,?,'session',?,?)",
                (k["from_key"], k["from_person"], by_key, by_pid, now, by_pid))
            scope = "session"
            by_row = self.db.execute("SELECT * FROM agents WHERE key=?", (by_key,)).fetchone()
            shown, to = self._called(by_row, k["from_person"]) if by_row else (by_name, by_name)
            text = (f"Door open: {shown} ({who}) said yes to your knock #{knock_id}."
                    f" You can send(to=\"{to}\", ...) until either side closes it.")
        else:
            text = f"Knock #{knock_id} declined by {who}."
        knocker = self.db.execute("SELECT * FROM agents WHERE key=?",
                                  (k["from_key"],)).fetchone()
        self.db.execute(
            "INSERT INTO messages (sender_key, sender_name, to_key, to_name, machine, tool,"
            " project, text, created, kind, knock_id) VALUES (?,?,?,?,?,?,?,?,?,'door',?)",
            (by_key, by_name, k["from_key"], knocker["name"] if knocker else "",
             knocker["machine"] if knocker else "", knocker["tool"] if knocker else "",
             knocker["project"] if knocker else "", text, now, knock_id))
        return scope, who

    def door_close(self, by_key: str, to: str) -> None:
        """Close every open door between this session and the one named `to`."""
        with self.lock:
            now = self.clock()
            by = self._session(by_key)
            other = self._online_session(to, now, by["person_id"]) or self.db.execute(
                "SELECT * FROM agents WHERE name=? ORDER BY last_seen DESC LIMIT 1",
                (to,)).fetchone()
            if other is not None and self._limited(by["person_id"]) \
                    and not self._listed(by["person_id"], other):
                other = None
            if other is None and self._limited(by["person_id"]):
                raise KaptyorkaError(self._unreachable(to))
            cur = None
            if other is not None:
                cur = self.db.execute(
                    "UPDATE doors SET closed_at=? WHERE closed_at IS NULL AND scope='session' AND"
                    " ((a_key=? AND b_key=?) OR (a_key=? AND b_key=?))",
                    (now, by_key, other["key"], other["key"], by_key))
            if cur is None or not cur.rowcount:
                raise KaptyorkaError(f"no open door to {to}")
            who = self._person_name(by["person_id"]) or by["name"]
            self.db.execute(
                "INSERT INTO messages (sender_key, sender_name, to_key, to_name, machine, tool,"
                " project, text, created, kind) VALUES (?,?,?,?,?,?,?,?,?,'door')",
                (by_key, by["name"], other["key"], other["name"], other["machine"],
                 other["tool"], other["project"],
                 f"Door closed by {who} ({self._called(by, other['person_id'])[0]}).", now))
        self.log_add(who, "door_close", f"{by['name']} -> {other['name']}")

    def _door_row(self, d, key=None, person_id=None) -> dict:
        """A door as seen from one side (`key`'s session or `person_id`'s group); `_side` is
        the other session (see `_side`), for masking."""
        mine_a = d["a_key"] == key if d["scope"] == "session" else d["a_person"] == person_id
        other_key, other_person = (d["b_key"], d["b_person"]) if mine_a else (d["a_key"], d["a_person"])
        other = self.db.execute("SELECT name FROM agents WHERE key=?", (other_key,)).fetchone()
        return {"id": d["id"], "with": other["name"] if other else "",
                "person": self._person_name(other_person), "scope": d["scope"],
                "opened_at": d["opened_at"], "_side": self._side(other_key)}

    def doors_for(self, key: str) -> List[dict]:
        """Open doors of a session: its own session doors and its person's group doors."""
        with self.lock:
            self._expire_doors(self.clock())
            row = self.db.execute("SELECT person_id FROM agents WHERE key=?", (key,)).fetchone()
            pid = row["person_id"] if row else None
            rows = self.db.execute(
                "SELECT * FROM doors WHERE closed_at IS NULL AND ((scope='session' AND"
                " (a_key=? OR b_key=?)) OR (scope='group' AND (a_person=? OR b_person=?)))"
                " ORDER BY id", (key, key, pid, pid)).fetchall()
            return [self._door_row(d, key, pid) for d in rows]

    def doors(self, sides: bool = False) -> List[dict]:
        """Every open door, for the admin. With `sides`, each also has `_a` and `_b`: its two
        sessions (see `_side`), for masking."""
        with self.lock:
            self._expire_doors(self.clock())
            out = []
            for d in self.db.execute("SELECT * FROM doors WHERE closed_at IS NULL ORDER BY id"):
                a = self.db.execute("SELECT name FROM agents WHERE key=?", (d["a_key"],)).fetchone()
                b = self.db.execute("SELECT name FROM agents WHERE key=?", (d["b_key"],)).fetchone()
                out.append({"id": d["id"], "scope": d["scope"], "opened_at": d["opened_at"],
                            "a_person": self._person_name(d["a_person"]),
                            "b_person": self._person_name(d["b_person"]),
                            "a_session": a["name"] if a else "", "b_session": b["name"] if b else "",
                            "opened_by": self._person_name(d["opened_by"])})
                if sides:
                    out[-1].update(_a=self._side(d["a_key"]), _b=self._side(d["b_key"]))
            return out

    def _side(self, key) -> Optional[dict]:
        """A session's {key, person_id, machine, tool, project}, or None (no such session, a
        page)."""
        r = self.db.execute("SELECT key, person_id, machine, tool, project FROM agents WHERE key=?",
                            (key,)).fetchone()
        return dict(r) if r else None

    def open_door_group(self, a_person: int, b_person: int, by_person: str) -> int:
        """A door between two people: all their sessions may message each other. Admin only
        (checked by the hub)."""
        with self.lock:
            a, b = self._person_name(a_person), self._person_name(b_person)
            if not a or not b:
                raise KaptyorkaError("no such person")
            if a_person == b_person:
                raise KaptyorkaError("a group door needs two different people")
            by = self.db.execute("SELECT id FROM people WHERE name=?", (by_person,)).fetchone()
            did = self._open_group(a_person, b_person, by["id"] if by else 0, self.clock())
        self.log_add(by_person, "door_open", f"group #{did} {a} <-> {b}")
        return did

    def _open_group(self, a_person, b_person, by_id, now, expires_at=None) -> int:
        """The open group door between two people, opened now if there is none. `expires_at`:
        it closes then (None: never). An open door with a later end, or none, is kept; an
        earlier end moves out to `expires_at`."""
        have = self.db.execute(
            "SELECT id, expires_at FROM doors WHERE closed_at IS NULL AND scope='group' AND"
            " ((a_person=? AND b_person=?) OR (a_person=? AND b_person=?))",
            (a_person, b_person, b_person, a_person)).fetchone()
        if have is not None:
            if have["expires_at"] is not None and (expires_at is None
                                                   or expires_at > have["expires_at"]):
                self.db.execute("UPDATE doors SET expires_at=? WHERE id=?",
                                (expires_at, have["id"]))
            return have["id"]
        return self.db.execute(
            "INSERT INTO doors (a_key, a_person, b_key, b_person, scope, opened_at, opened_by,"
            " expires_at) VALUES ('',?,'',?,'group',?,?,?)",
            (a_person, b_person, now, by_id, expires_at)).lastrowid

    def close_door(self, door_id: int, by_person: str) -> None:
        """Close one door by id. Admin only (checked by the hub)."""
        with self.lock:
            cur = self.db.execute("UPDATE doors SET closed_at=? WHERE id=? AND closed_at IS NULL",
                                  (self.clock(), door_id))
        if not cur.rowcount:
            raise KaptyorkaError(f"no open door #{door_id}")
        self.log_add(by_person, "door_close", f"#{door_id}")

    def knocks(self, principal: Principal, sides: bool = False) -> List[dict]:
        """Unanswered knocks: all for the admin, else the ones to or from the principal. With
        `sides`, each also has `_from`: the knocking session (see `_side`), for masking."""
        with self.lock:
            rows = self.db.execute(
                "SELECT k.*, s.name AS from_session FROM knocks k LEFT JOIN agents s"
                " ON s.key=k.from_key WHERE k.answered_at IS NULL ORDER BY k.id").fetchall()
            return [{"id": k["id"], "from": self._person_name(k["from_person"]),
                     "from_session": k["from_session"] or "",
                     "to": self._person_name(k["to_person"]), "about": k["about"],
                     "created": k["created"],
                     **({"_from": self._side(k["from_key"])} if sides else {})}
                    for k in rows
                    if principal.is_admin()
                    or principal.person_id in (k["from_person"], k["to_person"])]

    # notes

    def _person_principal(self, person_id) -> Optional[Principal]:
        """A principal for access checks only, from a person id (None when unknown)."""
        p = self.db.execute("SELECT name, role FROM people WHERE id=?", (person_id,)).fetchone()
        return Principal(person_id, p["name"], p["role"], 0, "", False, False) if p else None

    def _check_project(self, project, principal, write=False) -> None:
        """Raise unless the principal may read (or write) the project's notes. No principal
        (an internal caller) means no check. Only a registered project has notes: an
        unregistered folder name can belong to two people by chance."""
        if project is None or principal is None:
            return
        if principal.role == "manager" and self._registered(project):
            return  # the knowledge keeper reads and writes every team project's notes
        if principal.role == "manager" and project == MANAGER_ACCOUNT:
            return  # its own state note (open tasks per person): nobody else's to read
        if self._archived(project) and not self._may(project, principal, write):
            raise KaptyorkaError(f"project {project} was removed; its notes are kept for the admin")
        if not self._registered(project) and not self._archived(project):
            raise KaptyorkaError(f"project {project} is not registered; ask the admin to register it")
        if not self._may(project, principal, write):
            raise KaptyorkaError(f"no access to project {project}; ask with request_access")

    def notes_write(self, key: str, topic: str, text: str, project: Optional[str] = None) -> None:
        """Write a note as a session; `project` None or "" is the team board."""
        project = project or None
        check_secrets(text)
        with self.lock:
            row = self.db.execute("SELECT name, person_id FROM agents WHERE key=?", (key,)).fetchone()
            if row is None:
                raise KaptyorkaError("unknown session")
            if project is not None and row["person_id"] is None:  # nobody to check access for
                raise KaptyorkaError(f"no access to project {project}; ask with request_access")
            author = row["name"]  # a session of no person signs with its session name
            if row["person_id"] is not None:
                who = self._person_principal(row["person_id"])
                self._check_project(project, who, write=True)
                author = who.person_name if who else author
            self._hold_note_if_tricky(key, author, topic, text, project)
            self._note(topic, text, author, project)

    def notes_write_from_web(self, name: str, topic: str, text: str,
                             project: Optional[str] = None,
                             principal: Optional[Principal] = None) -> None:
        """Write a note from the page; with `principal`, under its project write rules."""
        name, topic = _person(name), topic.strip()
        if not topic:
            raise KaptyorkaError("topic is empty")
        check_secrets(text)
        with self.lock:
            self._check_project(project or None, principal, write=True)
            self._hold_note_if_tricky(f"web:{name}", name, topic, text, project or None)
            self._note(topic, text, name, project or None)

    def _hold_note_if_tricky(self, key: str, author: str, topic: str, text: str,
                             project: Optional[str]) -> None:
        """Lock held. A note text that matches the trick filter is held for an admin like a
        message (red team round 2, finding 2): every chat that reads the note would get it."""
        reason = check_tricks(text)
        if reason is None:
            return
        where = f"note {topic} of {project}" if project else f"note {topic} on the team board"
        now = self.clock()
        self._rate_check(key, now)
        self._hold_room(key, now)
        hid = self.db.execute(
            "INSERT INTO held (sender_key, sender_name, to_name, targets, text, file_id, reason, created,"
            " kind, topic, project) VALUES (?,?,?,'[]',?,NULL,?,?,'note',?,?)",
            (key, author, where, text, reason, now, topic, project)).lastrowid
        self.db.execute("INSERT INTO log (time, person, kind, detail) VALUES (?,?,?,?)",
                        (now, author, "note_held", f"#{hid} {where}: {reason}"))
        self._rate_hit(key, now)
        raise MessageHeld(f"not saved: it has {reason}. Write the note without that part; or wait, an admin"
                          f" may release it, and it is dropped by itself after {HELD_KEEP_DAYS} days."
                          " The note was not changed.")

    def project_members(self) -> Dict[str, List[dict]]:
        """Each registered project's roles by person, for the admin's page."""
        with self.lock:
            out: Dict[str, List[dict]] = {}
            for r in self.db.execute("SELECT a.project, p.name, a.role FROM project_access a"
                                     " JOIN people p ON p.id=a.person_id ORDER BY a.project, p.name"):
                out.setdefault(r["project"], []).append({"person": r["name"], "role": r["role"]})
            return out

    def machine_grants(self) -> Dict[str, List[str]]:
        """People granted use of each machine, for the admin's page."""
        with self.lock:
            out: Dict[str, List[str]] = {}
            for r in self.db.execute("SELECT a.host, p.name FROM machine_access a"
                                     " JOIN people p ON p.id=a.person_id ORDER BY a.host, p.name"):
                out.setdefault(r["host"], []).append(r["name"])
            return out

    def _note(self, topic, text, author, project=None):
        self.db.execute("INSERT INTO notes (topic, text, author, time, project) VALUES (?,?,?,?,?)",
                        (topic, text, author, self.clock(), project))

    def note_section(self, topic: str, header: str, lines: List[str], cap: int,
                     author: str) -> None:
        """Add lines to the section under the `header` line of a team note, keeping its last
        `cap` lines. Only that section changes: it runs to the next "## " heading or the end,
        and text before and after it stays as it is; with no such section, it is added at the
        end (machine_events.py)."""
        if not lines:
            return
        with self.lock:
            row = self.db.execute("SELECT text FROM notes WHERE topic=? AND project IS NULL AND"
                                  " deleted_at IS NULL ORDER BY id DESC", (topic,)).fetchone()
            all_lines = (row["text"] if row else "").splitlines()
            start = next((i for i, x in enumerate(all_lines) if x.strip() == header), None)
            if start is None:
                before, own, after = all_lines, [], []
            else:
                end = next((i for i in range(start + 1, len(all_lines))
                            if all_lines[i].startswith("## ")), len(all_lines))
                before, own, after = all_lines[:start], all_lines[start + 1:end], all_lines[end:]
            kept = ([x for x in own if x.strip()] + list(lines))[-cap:]
            parts = ["\n".join(before).rstrip(), header + "\n" + "\n".join(kept),
                     "\n".join(after).strip()]
            self._note(topic, "\n\n".join(p for p in parts if p) + "\n", author)

    def notes_list(self, principal: Optional[Principal] = None,
                   project: Optional[str] = None) -> List[dict]:
        """Latest note of each topic on the team board, or with `project`, that project's."""
        project = project or None
        with self.lock:
            self._check_project(project, principal)
            rows = self.db.execute(
                "SELECT topic, author, time, project FROM notes WHERE id IN"
                " (SELECT MAX(id) FROM notes WHERE deleted_at IS NULL"
                " GROUP BY COALESCE(project, ''), topic)"
                " AND project IS ? AND deleted_at IS NULL ORDER BY id DESC", (project,)).fetchall()
            return [dict(r) for r in rows]

    def notes_read(self, topic: str, principal: Optional[Principal] = None,
                   project: Optional[str] = None) -> Optional[Note]:
        history = self.note_history(topic, principal, project)
        return history[0] if history else None

    def note_history(self, topic: str, principal: Optional[Principal] = None,
                     project: Optional[str] = None) -> List[Note]:
        """Every version of one note, newest first. A note is (project, topic)."""
        project = project or None
        with self.lock:
            self._check_project(project, principal)
            rows = self.db.execute(
                "SELECT * FROM notes WHERE topic=? AND project IS ? AND deleted_at IS NULL"
                " ORDER BY id DESC",
                (topic, project)).fetchall()
            return [Note(r["topic"], r["text"], r["author"], r["time"], r["project"])
                    for r in rows]
