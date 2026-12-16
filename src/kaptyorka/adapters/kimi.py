"""Kimi Code CLI (`kimi`, npm @moonshot-ai/kimi-code): sessions from kaptyorka's own hook
records, messages at the end of a turn through the Stop hook (pull, like Cursor), close by
SIGTERM.

What Kimi Code 2.8.1 does, read in its source and seen on the real one (tests/test_kimi_slow.py;
the undocumented parts each have a Dep in compat.py):
- A session exists only from its first message (or /new); a new window shows "No session yet".
- Every hook gets session_id, cwd and, once it has one, session_title on stdin (documented).
  Hooks run as `sh -c <command>` children of the kimi process, whose title is `kimi-code`.
- locks/sessions/<id>.lock is held only while the session writes and let go 3 s after it goes
  idle (SessionRunGateService), so it says "busy", never "running": the running sessions come
  from the hooks here, each with the pid of its kimi process.
- SIGTERM ends a TUI with no SessionEnd hook; /exit and /new fire SessionEnd.
- A Stop hook that answers permissionDecision "deny" starts a new turn with its reason as the
  user's message. The turn it starts gets no Stop hook at all (Kimi skips Stop for every
  continuation turn once one ran), so the end of that turn is seen when its lock goes.
- A subagent's turns fire TurnStarted and Stop under the session's id with turn ids of their
  own (both 0 in a session's first turn); its TurnStarted alone says so (origin_name
  "subagent"). Its wire.jsonl is flushed too late to tell at Stop time.
- A UserPromptSubmit hook that blocks a prompt leaves the TUI stuck ("Cannot /new while
  streaming"), so /hub is answered with a message the turn carries, never a block.
- /title (alias /rename) sets state.json `title` with titleKind custom; before that the title
  is the first prompt (replaceable) or one Kimi generated; "New Session" or none is no title.
Kimi Code 2.9.0, read against 2.8.1 in its source: the same hook events and stdin, session
files, process title, sign-in file, flags and mcp.json; its lock JSON gains a `liveness` field,
its TUI opens full-screen, and its trust screen asks "Trust this project?".

Key: kimi:<session id>; project = basename of the session's cwd.
"""
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from kaptyorka.adapters import orca
from kaptyorka.adapters.base import DeliveryError, Session, is_our_hook, merge_json, write_atomic

TITLE = "kimi-code"  # the process title Kimi sets (apps/kimi-code/src/constant/app.ts)
SHELLS = ("sh", "bash", "dash", "zsh", "fish")
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")  # Kimi's own: session_<uuid>
UNTITLED = ("", "New Session")  # Kimi's isUntitled(): no title yet
EXIT_WAIT_S = 5  # end(): how long a signalled kimi has to exit before "not closed"
LOCK_GRACE_S = 5  # Kimi lets a session's lock go 3 s after it went idle
GONE_KEEP_S = 600  # an ended session is told to the hub (ended_keys) for this long
PRUNE_S = 86400  # records of ended sessions are deleted after this long
SUB_KEEP_S = 3600  # a subagent whose end was never heard is forgotten after this long
HOOK_TIMEOUT_S = 10  # Kimi's per-hook timeout; ours answer within hook.TIMEOUT_S (/hub team 8 s)
# (Kimi hook event, our command name). Each one keeps the session's record current; the
# prompt hook also answers /hub and brings the hub's messages and start brief, the stop hook
# delivers what waits for the session.
EVENTS = (("SessionStart", "start"), ("UserPromptSubmit", "prompt"), ("TurnStarted", "turn"),
          ("Stop", "stop"), ("Interrupt", "interrupt"), ("StopFailure", "failure"),
          ("PermissionRequest", "permission"), ("PermissionResult", "permitted"),
          ("SessionEnd", "end"), ("SessionHeartbeat", "beat"))
NAMES = tuple(name for _, name in EVENTS)
START = "# kaptyorka start: kaptyorka's Kimi hooks; `kaptyorka leave` removes this block"
END = "# kaptyorka end"
NEW_FILE, NO_NEWLINE = " (new file)", " (+newline)"  # how to undo the append byte for byte
LEGACY = ("kaptyorka supports Kimi Code CLI, not the old Python Kimi CLI (kimi-cli, ~/.kimi),"
          " which is archived. Install Kimi Code CLI: npm install -g @moonshot-ai/kimi-code"
          " (https://moonshotai.github.io/kimi-code), then join again.")


def kimi_home(home: Optional[Path] = None) -> Path:
    """$KIMI_CODE_HOME, else ~/.kimi-code (documented: configuration/env-vars)."""
    env = os.environ.get("KIMI_CODE_HOME")
    return Path(env) if env else (home or Path.home()) / ".kimi-code"


def records_dir() -> Path:
    """kaptyorka's own record of each Kimi session its hooks saw: <session id>.json."""
    from kaptyorka import paths

    return paths.home() / "kimi"


def valid_id(sid: object) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID.match(sid)) and sid not in (".", "..")


# --- processes -----------------------------------------------------------------------------

def _comm(pid: int) -> str:
    try:
        if sys.platform.startswith("linux"):
            return Path(f"/proc/{pid}/comm").read_text().strip()
        r = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5)
        return os.path.basename(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return ""


def _parent(pid: int) -> int:
    try:
        if sys.platform.startswith("linux"):
            stat = Path(f"/proc/{pid}/stat").read_text()
            return int(stat[stat.rindex(")") + 2:].split()[1])
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5)
        return int(r.stdout.strip() or 0)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def proc_start(pid: int) -> str:
    """When the process started, as a string to compare: /proc's start ticks on Linux, `ps`'s
    lstart elsewhere; "" when unknown."""
    try:
        if sys.platform.startswith("linux"):
            stat = Path(f"/proc/{pid}/stat").read_text()
            return stat[stat.rindex(")") + 2:].split()[19]  # field 22; the name may hold spaces
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5)
        return " ".join(r.stdout.split())
    except (OSError, IndexError, subprocess.SubprocessError):
        return ""


def _ended(pid: int) -> bool:
    from kaptyorka.adapters.opencode import _ended as ended

    return ended(pid)


def kimi_pid(start: Optional[int] = None) -> int:
    """The kimi process this one runs under: the nearest ancestor titled kimi-code, else the
    nearest one that is not a shell (a hook runs as `sh -c <command>`); 0 when none."""
    pid, fallback = start or os.getppid(), 0
    for _ in range(4):
        if pid <= 1:
            break
        comm = _comm(pid)
        if comm == TITLE:
            return pid
        if not fallback and comm and os.path.basename(comm) not in SHELLS:
            fallback = pid
        pid = _parent(pid)
    return fallback


def proven(rec: dict) -> bool:
    """The record's process still runs and is the same one (its start time), not a zombie."""
    pid = rec.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or _ended(pid):
        return False
    started = rec.get("pid_start")
    return not started or proc_start(pid) == started


# --- the records the hooks keep --------------------------------------------------------------

class _Locked:
    """One process at a time changes the records (hooks of one session may run at once)."""

    def __enter__(self):
        d = records_dir()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.f = open(d / ".lock", "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def record(event: str, data: dict, now: Optional[float] = None,
           pid: Optional[Callable[[], int]] = None) -> Optional[dict]:
    """Keep the session's record from one hook (event = our command name); the record, or None
    when the input names no session. Never raises on odd input."""
    sid = data.get("session_id")
    if event not in NAMES or not valid_id(sid):
        return None
    now = time.time() if now is None else now
    path = records_dir() / f"{sid}.json"
    with _Locked():
        rec = _load(path)
        if event == "start" or not _int(rec.get("pid")) or rec.get("ended"):
            # a new or resumed session (perhaps in another process): its process, and turn
            # numbers start again there
            p = (pid or kimi_pid)()
            rec.update({"pid": p, "pid_start": proc_start(p) if p else "", "opened": now,
                        "state": "idle", "turn": None, "done": -1, "subs": [], "t": now})
            rec.pop("ended", None)
        if isinstance(data.get("cwd"), str) and data["cwd"]:
            rec["cwd"] = data["cwd"]
        if isinstance(data.get("session_title"), str):
            rec["title"] = data["session_title"]
        turn, state = _int(data.get("turn_id")), rec.get("state")
        done = _int(rec.get("done"))
        done = -1 if done is None else done
        # a subagent's turns fire TurnStarted and Stop under the session's id, with turn ids of
        # its own; only its TurnStarted says so (origin_name "subagent"). While one runs, the
        # next turn end is taken for its: never the session's state, never a delivery.
        subs = [x for x in rec.get("subs") or [] if isinstance(x, (int, float)) and now - x < SUB_KEEP_S]
        sub = False
        if event == "turn" and data.get("origin_name") == "subagent":
            subs.append(now)
            rec["t"] = now
        elif event in ("stop", "interrupt", "failure") and subs:
            subs.pop(0)
            sub = True
            rec["t"] = now
        elif event == "turn":
            if turn is None or turn > done:
                # a TurnStarted that arrives after its own Stop (the hooks run at once) is old
                rec.update({"state": "busy", "turn": turn, "busy_at": now, "t": now})
        elif event in ("stop", "interrupt", "failure"):  # StopFailure names no turn
            ended = turn if turn is not None else _int(rec.get("turn"))
            if ended is not None:
                rec["done"] = max(ended, done)
            if turn is None or _int(rec.get("turn")) is None or turn >= rec["turn"]:
                rec["state"] = "idle"
            rec["t"] = now
        elif event == "permission":
            if state == "busy":
                rec["state"] = "waiting"
            rec["t"] = now
        elif event == "permitted":
            if state == "waiting":
                rec["state"] = "busy"
            rec["t"] = now
        elif event == "end":
            rec.update({"ended": now, "state": "idle"})
        elif event == "beat":
            rec["seen"] = now
        else:  # start, prompt
            rec["t"] = now
        rec["subs"] = subs
        write_atomic(path, json.dumps(rec))
        return {**rec, "sub": sub}


def mark(sid: str, **fields) -> None:
    """Set fields on a session's record, if it has one (the prompt hook's own notes)."""
    if not valid_id(sid):
        return
    path = records_dir() / f"{sid}.json"
    with _Locked():
        rec = _load(path)
        if rec:
            write_atomic(path, json.dumps({**rec, **fields}))


def load_records() -> Dict[str, dict]:
    d = records_dir()
    out = {}
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        if valid_id(f.stem):
            rec = _load(f)
            if rec:
                out[f.stem] = rec
    return out


def _live(recs: Dict[str, dict]) -> Dict[str, dict]:
    """The records of sessions that run now: not ended, their process proven."""
    return {sid: r for sid, r in recs.items() if not r.get("ended") and proven(r)}


def session_key(pid: int, cwd: str) -> Optional[str]:
    """The MCP shim's session: the live session whose kimi process is pid. One kimi process
    shows one session at a time; more than one (a `kimi web` server) is told apart by the
    folder, else not at all. Read again on each call: /new changes it in the same process."""
    mine = {sid: r for sid, r in _live(load_records()).items() if r.get("pid") == pid}
    if len(mine) > 1:
        mine = {sid: r for sid, r in mine.items() if r.get("cwd") == cwd}
    if len(mine) != 1:
        return None
    return f"kimi:{next(iter(mine))}"


def session_cwd(key: str) -> str:
    sid = key.partition(":")[2]
    return str(load_records().get(sid, {}).get("cwd") or "") if valid_id(sid) else ""


# --- what Kimi itself keeps --------------------------------------------------------------------

def session_dir(home: Path, sid: str) -> Optional[Path]:
    """sessions/<workspace id>/<session id>/ (documented: configuration/data-locations)."""
    found = sorted((home / "sessions").glob(f"*/{sid}"))
    return found[0] if found else None


def session_title(state: dict, fallback: str = "") -> str:
    """The session's title from its state.json: a /title, Kimi's generated one or the first
    prompt; "" for none ("New Session")."""
    from kaptyorka.adapters.claude import clean_title

    title = state.get("title") if isinstance(state.get("title"), str) else fallback
    title = clean_title(title)
    return "" if title in UNTITLED else title


def lock_file(home: Path, sid: str) -> Path:
    return home / "locks" / "sessions" / f"{sid}.lock"


def _mtime(path: Optional[Path]) -> Optional[float]:
    try:
        return path.stat().st_mtime if path else None
    except OSError:
        return None


def activity(rec: dict, home: Path, now: float) -> Tuple[str, Optional[float], Optional[float]]:
    """(activity, idle_s, write_s) of a live session. Busy or waiting comes from the hooks;
    a busy turn whose lock went is over (a Stop-continued turn has no Stop hook)."""
    sid = rec.get("sid", "")
    state = rec.get("state") if rec.get("state") in ("busy", "idle", "waiting") else "idle"
    folder = session_dir(home, sid) if sid else None
    wire = _mtime(folder / "agents" / "main" / "wire.jsonl") if folder else None
    t = rec.get("t") if isinstance(rec.get("t"), (int, float)) else now
    if state != "idle" and now - float(rec.get("busy_at") or t) > LOCK_GRACE_S \
            and lock_file(home, sid).parent.is_dir() and not lock_file(home, sid).exists():
        state = "idle"
    last = max(float(t), wire or 0.0)
    idle_s = round(max(0.0, now - last), 1)
    write_s = round(max(0.0, now - (wire or float(t))), 1) if state != "idle" else None
    return state, idle_s, write_s


# --- config ------------------------------------------------------------------------------------

def toml_str(value: str) -> str:
    """A TOML basic string: quote, backslash and control characters escaped."""
    out = []
    for c in value:
        if c in '"\\':
            out.append("\\" + c)
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04X}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def hooks_block(kaptyorka: str) -> str:
    """Our [[hooks]] tables (only event, command and timeout: Kimi refuses any other field)."""
    lines = [START]
    for event, name in EVENTS:
        lines += ["[[hooks]]", f"event = {toml_str(event)}",
                  f"command = {toml_str(f'{shlex.quote(kaptyorka)} hook kimi {name}')}",
                  f"timeout = {HOOK_TIMEOUT_S}", ""]
    return "\n".join(lines) + END + "\n"


HEADER = re.compile(r"^\s*\[")
MULTI = ('"""', "'''")


def _command(line: str) -> Optional[str]:
    """The value of a `command = "..."` line (a TOML basic string, read as JSON), else None."""
    m = re.match(r'\s*command\s*=\s*(".*")\s*(?:#.*)?$', line.rstrip("\r\n"))
    if not m:
        return None
    try:
        value = json.loads(m.group(1))
    except ValueError:
        return m.group(1)[1:-1]
    return value if isinstance(value, str) else None


def _ours(line: str, names: Tuple[str, ...] = NAMES) -> bool:
    command = _command(line)
    return command is not None and is_our_hook(command, "kimi", names)


def drop_block(text: str) -> Tuple[str, bool]:
    """The text without our marked block, the separator we added before it restored; else
    without any [[hooks]] table that runs `kaptyorka hook kimi` (Kimi rewrote the file).
    (text, changed)."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.startswith(START)), None)
    end = next((i for i, line in enumerate(lines) if start is not None and i > start
                and line.rstrip("\r\n") == END), None)
    if start is not None and end is not None:
        mark_line = lines[start].rstrip("\r\n")
        head = "".join(lines[:start])
        if mark_line.endswith(NEW_FILE):
            head = ""
        elif mark_line.endswith(NO_NEWLINE):
            head = head[:-2] if head.endswith("\n\n") else head
        elif head.endswith("\n\n"):
            head = head[:-1]
        return head + "".join(lines[end + 1:]), True
    # no marked block: drop our tables one by one, wherever they are
    out, i, changed, quoted = [], 0, False, None
    while i < len(lines):
        line = lines[i]
        if quoted is None and line.strip() == "[[hooks]]":
            j = i + 1
            while j < len(lines) and not HEADER.match(lines[j]) and not lines[j].startswith(
                    ("# kaptyorka", )):
                j += 1
            if any(_ours(x) for x in lines[i + 1:j]):
                changed = True
                i = j
                continue
        for q in MULTI:  # never read a header inside a multi-line string
            if line.count(q) % 2:
                quoted = None if quoted == q else (q if quoted is None else quoted)
        out.append(line)
        i += 1
    return "".join(out), changed


def _root_hooks_key(text: str) -> bool:
    """A `hooks = ...` key at the top of the file: [[hooks]] tables after it would not load."""
    for line in text.splitlines():
        if HEADER.match(line):
            return False
        if re.match(r"\s*hooks\s*=", line):
            return True
    return False


def add_block(text: Optional[str], kaptyorka: str) -> Tuple[str, bool]:
    """config.toml with our block at its end, replacing an older one. (text, changed)."""
    block = hooks_block(kaptyorka)
    if text is not None and _has_block(text, block):
        return text, False
    base = "" if text is None else drop_block(text)[0]
    if text is None or (base == "" and START + NEW_FILE in text):
        new = block.replace(START, START + NEW_FILE, 1)  # undo deletes the file
    elif base == "":
        new = block
    elif base.endswith("\n"):
        new = base + "\n" + block
    else:
        new = base + "\n\n" + block.replace(START, START + NO_NEWLINE, 1)
    return new, new != text


def _has_block(text: str, block: str) -> bool:
    """Our current block is there, whatever its START line's suffix, and no stray copy."""
    body = block.split("\n", 1)[1]  # all after the START line
    at = [i for i, line in enumerate(text.splitlines(keepends=True)) if line.startswith(START)]
    if len(at) != 1:
        return False
    lines = text.splitlines(keepends=True)
    if not "".join(lines[at[0] + 1:]).startswith(body):
        return False
    return not drop_block("".join(lines[:at[0]]))[1]  # no unmarked copy of ours above it


def _bare(data) -> object:
    """mcp.json's content without an empty mcpServers (dropping ours may drop that too)."""
    if isinstance(data, dict) and data.get("mcpServers") == {}:
        return {k: v for k, v in data.items() if k != "mcpServers"}
    return data


def _mcp_note() -> Path:
    """What mcp.json held before kaptyorka first changed it: {"text": its bytes or null}, so
    leaving restores it byte for byte (merge_json writes its own JSON layout)."""
    from kaptyorka import paths

    return paths.home() / "kimi-mcp-before.json"  # beside the records, never among them


def configured(home: Path) -> bool:
    """Read-only: our MCP entry and every hook are in place (doctor)."""
    k = kimi_home(home)
    try:
        servers = json.loads((k / "mcp.json").read_text()).get("mcpServers")
        toml = (k / "config.toml").read_text()
    except (OSError, ValueError, AttributeError):
        return False
    lines = toml.splitlines()
    return (isinstance(servers, dict) and isinstance(servers.get("kaptyorka"), dict)
            and all(any(_ours(line, (name,)) for line in lines) for name in NAMES))


def legacy(which: Callable[[str], Optional[str]] = shutil.which,
           home: Optional[Path] = None) -> bool:
    """The `kimi` on PATH is the archived Python Kimi CLI (kimi-cli): a Python script, as pip,
    pipx and uv install it, or a path naming kimi-cli/kimi_cli. Kimi Code CLI is a Node script
    (npm) or a native binary. With no `kimi` at all: only ~/.kimi, no ~/.kimi-code."""
    exe = which("kimi")
    if not exe:
        h = home or Path.home()
        return (h / ".kimi").is_dir() and not kimi_home(h).exists()
    real = os.path.realpath(exe)
    if re.search(r"(?:^|/)kimi[-_]cli(?:/|$)", real):  # its pipx or uv tool folder
        return True
    try:
        with open(real, "rb") as f:
            first = f.readline(200)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


class KimiAdapter:
    tool = "kimi"
    prefix = "kimi"
    restart_note = "Kimi: start a new session (/new) or restart kimi, so it loads the kaptyorka hooks"

    def __init__(self, home: Optional[Path] = None, log: Callable[[str], None] = print,
                 which: Callable[[str], Optional[str]] = shutil.which):
        self.home = home or Path.home()
        self.log = log
        self.which = which
        self.ended_keys: set = set()  # sessions of the last sessions() that ended (bridge)

    @property
    def dir(self) -> Path:
        return kimi_home(self.home)

    def installed(self) -> bool:
        return self.which("kimi") is not None or self.dir.exists()

    def logged_in(self, run: Callable) -> Optional[bool]:
        """True when Kimi has its own sign-in file (credentials/kimi-code.json, only looked at,
        never read) or config.toml names an API key; else unknown (there is no status command)."""
        if (self.dir / "credentials" / "kimi-code.json").exists():
            return True
        try:
            toml = (self.dir / "config.toml").read_text()
        except OSError:
            return None
        return True if re.search(r"^\s*api_key(?:_env)?\s*=", toml, re.M) else None

    def sessions(self) -> List[Session]:
        from kaptyorka.adapters.claude import clean_title

        now = time.time()
        recs = load_records()
        live = _live(recs)
        per_pid: Dict[int, int] = {}
        for r in live.values():
            per_pid[r["pid"]] = per_pid.get(r["pid"], 0) + 1
        out = []
        for sid, rec in sorted(live.items()):
            cwd = str(rec.get("cwd") or "")
            if not cwd:
                continue
            folder = session_dir(self.dir, sid)
            state = _load(folder / "state.json") if folder else {}
            act, idle_s, write_s = activity({**rec, "sid": sid}, self.dir, now)
            title = session_title(state, clean_title(rec.get("title")))
            # one kimi process showing one session, in a terminal: SIGTERM ends just it; never
            # an app's chat (Orca's chat view runs `kimi acp`, orca.py)
            closable = (per_pid[rec["pid"]] == 1 and _comm(rec["pid"]) == TITLE
                        and not orca.chat(rec["pid"]))
            out.append(Session(f"kimi:{sid}", self.tool, os.path.basename(cwd.rstrip("/")), act,
                               cwd=cwd, title=title, idle_s=idle_s, write_s=write_s,
                               closable=closable))
        gone = set()
        for sid, rec in recs.items():
            if sid in live:
                continue
            when = rec.get("ended") if isinstance(rec.get("ended"), (int, float)) else \
                rec.get("seen") or rec.get("t") or 0
            if now - float(when) < GONE_KEEP_S:
                gone.add(f"kimi:{sid}")
            elif now - float(when) > PRUNE_S:
                (records_dir() / f"{sid}.json").unlink(missing_ok=True)
        self.ended_keys = gone
        return out

    def deliver(self, key: str, text: str) -> None:
        """Pull only, except a session alone in a process of Orca's chat view (`kimi acp`,
        orca.py), which gets the message through Orca at once."""
        sid = key.partition(":")[2]
        live = _live(load_records()) if valid_id(sid) else {}
        pid = live.get(sid, {}).get("pid")
        if pid and sum(1 for r in live.values() if r.get("pid") == pid) == 1:
            if orca.send(orca.chat(pid), text):
                return
        raise DeliveryError("kimi: pull only; its Stop hook brings the message at the end of"
                            " the session's next turn")

    def end(self, key: str) -> None:
        """End a terminal session from outside (the page's close): SIGTERM to its kimi process,
        proven by its start time and title and showing only this session, then wait up to
        EXIT_WAIT_S for it to exit. The conversation stays (`kimi -S <id>` resumes it). Raises
        ValueError when nothing was ended."""
        sid = key.partition(":")[2]
        if not valid_id(sid):
            raise ValueError(f"not a Kimi session id: {key}")
        live = _live(load_records())
        rec = live.get(sid)
        if rec is None:
            raise ValueError("not running in Kimi on this machine")
        pid = rec["pid"]
        if sum(1 for r in live.values() if r.get("pid") == pid) != 1:
            raise ValueError("its Kimi process holds more than one session; close it there")
        if _comm(pid) != TITLE:
            raise ValueError("its process is not a Kimi terminal session")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + EXIT_WAIT_S
        while not _ended(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not _ended(pid):
            raise ValueError("its Kimi process did not exit")

    # --- wiring ------------------------------------------------------------------------------

    def configure(self, kaptyorka: str) -> List[str]:
        if legacy(self.which, self.home):
            self.log(f"Kimi: {LEGACY}")
            return []
        lines = []
        entry = {"command": kaptyorka, "args": ["mcp"], "deferred": False}

        def add_mcp(data: dict) -> bool:
            servers = data.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                return False
            if servers.get("kaptyorka") == entry:
                return False
            servers["kaptyorka"] = entry
            return True

        path = self.dir / "mcp.json"
        note = _mcp_note()
        if not note.exists():
            try:
                before: Optional[str] = path.read_text()
            except FileNotFoundError:
                before = None
            except OSError:
                before = ""  # unreadable: merge_json reports it; nothing to restore
            try:
                had = json.loads(before or "{}").get("mcpServers", {}).get("kaptyorka")
            except (ValueError, AttributeError):
                had = None
            if before != "" and had is None:
                note.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_atomic(note, json.dumps({"path": str(path), "text": before}))
        result = merge_json(path, add_mcp)
        if result == "broken":
            self.log(f"left alone, not valid JSON: {path}")
        elif result == "changed":
            lines.append(f"Kimi: kaptyorka MCP server added to {path}")
        return lines + self.install_hub(kaptyorka)

    def install_hub(self, kaptyorka: str) -> List[str]:
        """The hooks, appended to config.toml as one marked block (Kimi keeps it when it rewrites
        the file). Also run at bridge start, so an update brings new ones."""
        if legacy(self.which, self.home):
            return []
        path = self.dir / "config.toml"
        try:
            text: Optional[str] = path.read_text()
        except FileNotFoundError:
            text = None
        except OSError as e:
            self.log(f"could not read {path}: {e}")
            return []
        if text is not None and _root_hooks_key(text):
            self.log(f"left alone: {path} sets `hooks =` itself; add kaptyorka's hooks by hand")
            return []
        new, changed = add_block(text, kaptyorka)
        if not changed:
            return []
        write_atomic(path, new)
        return [f"Kimi: kaptyorka hooks added to {path}"]

    def unconfigure(self) -> List[str]:
        lines = []
        path = self.dir / "config.toml"
        try:
            text = path.read_text()
        except OSError:
            text = None
        if text is not None:
            new, changed = drop_block(text)
            if changed:
                if new == "" and START + NEW_FILE in text:
                    path.unlink()
                else:
                    write_atomic(path, new)
                lines.append(f"Kimi: kaptyorka hooks removed from {path}")

        def drop_mcp(data: dict) -> bool:
            servers = data.get("mcpServers")
            if not isinstance(servers, dict) or "kaptyorka" not in servers:
                return False
            del servers["kaptyorka"]
            if not servers:
                del data["mcpServers"]
            return True

        mcp = self.dir / "mcp.json"
        result = merge_json(mcp, drop_mcp)
        if result == "broken":
            self.log(f"left alone, not valid JSON: {mcp}")
        elif result == "changed":
            self._restore_mcp(mcp)
            lines.append(f"Kimi: kaptyorka MCP server removed from {mcp}")
        _mcp_note().unlink(missing_ok=True)
        return lines

    def _restore_mcp(self, mcp: Path) -> None:
        """mcp.json as it was before kaptyorka changed it, byte for byte, when nothing else in
        it changed since; a file kaptyorka made is deleted."""
        note = _load(_mcp_note())
        if note.get("path") != str(mcp):
            return
        try:
            now = json.loads(mcp.read_text())
            if note.get("text") is None:
                if now == {}:
                    mcp.unlink()
            elif isinstance(note["text"], str) and _bare(json.loads(note["text"])) == _bare(now):
                write_atomic(mcp, note["text"])
        except (OSError, ValueError):
            pass
