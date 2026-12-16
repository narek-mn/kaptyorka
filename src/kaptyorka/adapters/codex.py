"""Codex: sessions and push through the shared app-server daemon's control socket.

The socket speaks WebSocket over a Unix socket, one JSON-RPC message per text frame.
The TUI uses the daemon only when started as `codex --remote unix://` (the alias `join` adds).
"""
import shlex
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from kaptyorka import __version__
from kaptyorka.adapters import orca
from kaptyorka.adapters.base import (DeliveryError, Session, add_alias, connect_unix, drop_hooks, is_our_hook,
                                     login_output, merge_json, remove_alias, write_atomic)

TIMEOUT_S = 5
RESTART_EVERY_S = 60
ALIAS = "alias codex='codex --remote unix://'"
START, END = "# kaptyorka start", "# kaptyorka end"
APPROVE = "codex: approve the kaptyorka hooks once with /hooks in Codex"
EVENTS = (("SessionStart", "start"), ("UserPromptSubmit", "prompt"), ("Stop", "stop"))
SKILL_MARK = "<!-- written by kaptyorka; it rewrites this file -->"
# Codex has no custom slash commands (custom prompts are gone): a skill, typed `$hub on`. The
# prompt hook answers it before the model sees it; the text below is only for when it did not.
SKILL = f"""\
---
name: hub
description: Show or switch whether this Codex session is on the kaptyorka hub. Type $hub, $hub on, $hub off or $hub team [project|off].
---
{SKILL_MARK}
kaptyorka's prompt hook answers `$hub`, `$hub on`, `$hub off` and `$hub team` before you see them. You see
this because it did not run. Tell the user, word for word: "kaptyorka: $hub did not run, because
Codex has not approved the kaptyorka hooks yet; approve them with /hooks and try again."
Run nothing yourself.
"""
SKILL_POLICY = "# written by kaptyorka\npolicy:\n  allow_implicit_invocation: false\n"


def codex_home(home: Optional[Path] = None) -> Path:
    env = os.environ.get("CODEX_HOME")
    return Path(env) if env else (home or Path.home()) / ".codex"


def default_socket(home: Optional[Path] = None) -> Path:
    return codex_home(home) / "app-server-control" / "app-server-control.sock"


def login_state(out: str, returncode: int = 0) -> Optional[bool]:
    """`codex login status` (all on stderr): "Not logged in" and exit 1 when logged out; exit 0
    with "Logged in using ..." or, for an API key, "API key configured - <part of the key>".
    Anything else (an error) is unknown. Keep only this yes or no from the output."""
    if "Not logged in" in out:
        return False
    if returncode == 0 and ("Logged in" in out or "API key configured" in out):
        return True
    return None


class RpcError(Exception):
    """The app-server answered with a JSON-RPC error."""


class Rpc:
    """One connection to the control socket, bounded by one deadline; initialized on open."""

    def __init__(self, path: Path, timeout: float = TIMEOUT_S):
        self.deadline = time.monotonic() + timeout
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        self.next_id = 0
        try:
            connect_unix(self.s, path)
            self.s.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                           b"Connection: Upgrade\r\nSec-WebSocket-Key: "
                           + base64.b64encode(os.urandom(16))
                           + b"\r\nSec-WebSocket-Version: 13\r\n\r\n")
            self.buf = b""
            while b"\r\n\r\n" not in self.buf:
                self.buf += self._recv()
            head, self.buf = self.buf.split(b"\r\n\r\n", 1)
            if not head.startswith(b"HTTP/1.1 101"):
                raise ConnectionError(f"no websocket upgrade: {head[:80]!r}")
            self.call("initialize", {"clientInfo": {"name": "kaptyorka", "version": __version__}})
            self._send(1, json.dumps({"jsonrpc": "2.0", "method": "initialized"}).encode())
        except BaseException:
            self.s.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.s.close()

    def _recv(self) -> bytes:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("codex app-server did not answer in time")
        self.s.settimeout(left)
        data = self.s.recv(65536)
        if not data:
            raise ConnectionError("codex app-server closed the connection")
        return data

    def _send(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        if n < 126:
            head = bytes([0x80 | opcode, 0x80 | n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", n)
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.s.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

    def _need(self, n: int) -> None:
        while len(self.buf) < n:
            self.buf += self._recv()

    def _frame(self):
        """(fin, opcode, payload) of the next frame from the server."""
        self._need(2)
        n, off = self.buf[1] & 0x7F, 2
        if n == 126:
            self._need(4)
            n, off = struct.unpack(">H", self.buf[2:4])[0], 4
        elif n == 127:
            self._need(10)
            n, off = struct.unpack(">Q", self.buf[2:10])[0], 10
        mask = self.buf[off:off + 4] if self.buf[1] & 0x80 else b""
        off += len(mask)
        self._need(off + n)
        b0, payload, self.buf = self.buf[0], self.buf[off:off + n], self.buf[off + n:]
        if mask:
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        return b0 & 0x80, b0 & 0x0F, payload

    def _message(self) -> dict:
        data = b""
        while True:
            fin, opcode, payload = self._frame()
            if opcode == 8:
                raise ConnectionError("codex app-server closed the connection")
            if opcode == 9:
                self._send(10, payload)  # pong
            elif opcode in (0, 1):
                data += payload
                if fin:
                    return json.loads(data)

    def call(self, method: str, params: dict):
        """The result of one request; RpcError on a JSON-RPC error."""
        self.next_id += 1
        rid = self.next_id
        self._send(1, json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                                  "params": params}).encode())
        while True:
            msg = self._message()
            if msg.get("id") != rid or "method" in msg:
                continue  # a notification or a request from the server
            if "error" in msg:
                err = msg["error"]
                raise RpcError(f"{method}: {err.get('message', err) if isinstance(err, dict) else err}")
            if "result" not in msg:
                raise RpcError(f"{method}: no result")
            return msg["result"]


def _loaded_threads(rpc: Rpc) -> List[dict]:
    """Threads loaded in the daemon, newest first, each with its id, cwd and updatedAt.

    thread/read, not thread/list: a thread is in thread/list only after its first turn is saved.
    """
    threads = []
    for tid in rpc.call("thread/loaded/list", {})["data"]:
        try:
            t = rpc.call("thread/read", {"threadId": tid})["thread"]
        except RpcError:
            continue  # unloaded between the two calls
        if t.get("cwd"):
            threads.append(t)
    return sorted(threads, key=lambda t: t.get("updatedAt") or 0, reverse=True)


def _idle(updated) -> Optional[float]:
    """Seconds since a thread's updatedAt (Unix seconds; milliseconds taken too); None if absent."""
    if isinstance(updated, bool) or not isinstance(updated, (int, float)) or updated <= 0:
        return None
    return max(0.0, time.time() - (updated / 1000 if updated > 1e11 else updated))


def _activity(status) -> str:
    """The thread's `status` (app-server protocol v2 ThreadStatus, codex rust-v0.166.0
    app-server-protocol/src/protocol/v2/thread.rs:1697-1718): {"type": "idle"}, {"type":
    "active", "activeFlags": [...]} (waiting on an approval or the user's input), "notLoaded",
    "systemError". As kaptyorka's activity words: busy, waiting, idle, or "" when unknown."""
    kind = status.get("type") if isinstance(status, dict) else status
    if kind == "active":
        return "waiting" if (status.get("activeFlags") or []) else "busy"
    return "idle" if kind == "idle" else ""


def _lineage(t: dict) -> "tuple[str, bool, bool]":
    """(parent key, one-shot, started by another session or tool): a subagent's
    `parentThreadId`, `source` "exec" for `codex exec` (thread_data.rs:32-44, 221-222)."""
    parent = t.get("parentThreadId")
    parent = f"codex:{parent}" if isinstance(parent, str) and parent else ""
    return parent, t.get("source") == "exec", bool(parent)


def thread_title(t: dict) -> str:
    """The name Codex shows for a thread: its `name`, which holds both a /rename and the title
    Codex's TUI generates after the first prompt (it saves that with thread/name/set only while
    the thread has no name). Checked in codex rust-v0.166.0: Thread.name, "Optional user-facing
    thread title", app-server-protocol/src/protocol/v2/thread_data.rs:285-286; automatic titles,
    tui/src/app/event_dispatch.rs:3043-3058; /rename, tui/src/chatwidget/slash_dispatch.rs:927.
    Its resume list shows `preview` (usually the first prompt's text) for a thread with no name
    (tui/src/resume_picker.rs:1104-1105); that is never sent: it is what someone typed, not a
    name. "" for none."""
    from kaptyorka.adapters.claude import clean_title

    return clean_title(t.get("name"))


LOCK = re.compile(r"/thread-writer-locks/([0-9A-Za-z-]{1,64})\.lock$")


def _codex_pids() -> List[int]:
    if sys.platform.startswith("linux"):
        pids = []
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and Path(f"/proc/{d}/comm").read_text().strip() == "codex":
                    pids.append(int(d))
            except OSError:
                continue
        return pids
    try:
        r = subprocess.run(["pgrep", "-x", "codex"], capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in r.stdout.split()]


def _held_threads(pid: int) -> List[str]:
    """The threads a codex process has loaded: an app-server holds
    $CODEX_HOME/thread-writer-locks/<thread id>.lock open for each (seen on 0.166.0). Its open
    files from /proc on Linux, lsof elsewhere."""
    names = []
    try:
        if sys.platform.startswith("linux"):
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    names.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
                except OSError:
                    continue
        else:
            r = subprocess.run(["lsof", "-a", "-p", str(pid), "-Fn"], capture_output=True,
                               text=True, timeout=TIMEOUT_S)
            names = [line[1:] for line in r.stdout.splitlines() if line.startswith("n")]
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({m.group(1) for n in names for m in [LOCK.search(n)] if m})


def chat_thread(pid: int) -> Optional[str]:
    """The thread of the Orca chat this `codex app-server` serves (orca.py: one process per
    chat): the oldest thread it holds, since thread ids are UUIDv7, ordered by when they were
    made, and a subagent's thread is made after its parent's. None before it loaded one."""
    threads = _held_threads(pid)
    return threads[0] if threads else None


def orca_chats() -> "Dict[str, tuple]":
    """key -> (orca.Chat, folder) of each Codex process of Orca's chat view."""
    from kaptyorka.identity import proc_cwd

    out = {}
    for pid in _codex_pids():
        c = orca.chat(pid)
        if not c:
            continue
        tid = chat_thread(pid)
        try:
            cwd = proc_cwd(pid)
        except (OSError, StopIteration):
            continue  # it just exited
        if tid:
            out[f"codex:{tid}"] = (c, cwd)
    return out


def session_key(pid: int, cwd: str) -> Optional[str]:
    """identity.RESOLVERS["codex"]: in Orca's chat view, the thread its own `codex app-server`
    holds (chat_thread); else the newest loaded thread in the shim's cwd (the MCP server's
    parent is the daemon, not the TUI, so the pid says nothing). None without a daemon."""
    if orca.chat(pid):
        tid = chat_thread(pid)
        return f"codex:{tid}" if tid else None
    try:
        with Rpc(default_socket()) as rpc:
            here = [t for t in _loaded_threads(rpc)
                    if os.path.realpath(t["cwd"]) == os.path.realpath(cwd)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RpcError):
        return None
    return f"codex:{here[0]['id']}" if here else None


LIMITS_S = 300  # Codex's usage read asks its backend: at most every 5 minutes

class CodexAdapter:
    tool = "codex"
    prefix = "codex"
    restart_note = "Codex: open a new terminal and restart Codex to pick up kaptyorka"

    def __init__(self, home: Optional[Path] = None, socket_path: Optional[Path] = None,
                 log: Callable[[str], None] = print):
        self.home = home or Path.home()
        self.socket_path = socket_path or default_socket(self.home)
        self.log = log
        self._started_at: Optional[float] = None
        self._daemon = ""  # last daemon state logged: up, started, did not start: <why>

    def installed(self) -> bool:
        return shutil.which("codex") is not None

    def logged_in(self, run: Callable) -> Optional[bool]:
        out = login_output("codex", ["login", "status"], run, any_exit=True)
        return login_state(out or "")  # the exit code is not kept: the text decides

    def _state(self, state: str) -> None:
        if state != self._daemon:
            self._daemon = state
            if state != "up":
                self.log(f"codex: app-server daemon {state}")

    def _start_daemon(self) -> None:
        now = time.monotonic()
        if self._started_at is not None and now - self._started_at < RESTART_EVERY_S:
            return
        self._started_at = now
        cmd = ["codex", "app-server", "daemon", "start"]
        if sys.platform.startswith("linux") and shutil.which("systemd-run"):
            # its own scope: a bridge restart (KillMode=control-group) must not kill the daemon
            cmd = ["systemd-run", "--user", "--scope", "--quiet"] + cmd
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S * 3,
                               start_new_session=True)
        except (OSError, subprocess.SubprocessError) as e:
            self._state(f"did not start: {e}")
            return
        if r.returncode:
            self._state(f"did not start: {(r.stderr or r.stdout).strip()}")
        else:
            self._state("started")

    def sessions(self) -> List[Session]:
        chats = orca_chats()  # Orca's chat view: an app-server of its own, not the daemon
        try:
            with Rpc(self.socket_path) as rpc:
                threads = _loaded_threads(rpc)
            self._state("up")
        except (FileNotFoundError, ConnectionRefusedError):
            self._start_daemon()  # the bridge keeps the daemon running
            threads = []
        threads = [t for t in threads if f"codex:{t['id']}" not in chats]
        live = {f"codex:{t['id']}" for t in threads}
        out = []
        for t in threads:
            parent, oneshot, helper = _lineage(t)
            # updatedAt is not judged as a last step (unverified during a long turn): no write_s
            out.append(Session(f"codex:{t['id']}", self.tool, os.path.basename(t["cwd"].rstrip("/")),
                               _activity(t.get("status")), cwd=t["cwd"], title=thread_title(t),
                               idle_s=_idle(t.get("updatedAt")), parent=parent, oneshot=oneshot,
                               helper=helper, parent_gone=bool(parent) and parent not in live))
        for key, (_, cwd) in sorted(chats.items()):
            out.append(Session(key, self.tool, os.path.basename(cwd.rstrip("/")), "", cwd=cwd))
        return out

    def account_limits(self) -> Optional[dict]:
        """Codex's own usage read for this OS account's login (app-server
        `account/rateLimits/read`, rust-v0.166.0 v2/account.rs:345-375, 694-788: rateLimits
        with primary/secondary windows of usedPercent and resetsAt, ordinaryUsageAllowed), at
        most every LIMITS_S; None without a daemon or an answer."""
        now = time.monotonic()
        last = getattr(self, "_limits", None)
        if last is not None and now - last[0] < LIMITS_S:
            return last[1]
        got = None
        try:
            with Rpc(self.socket_path) as rpc:
                got = rpc.call("account/rateLimits/read", {"excludeResetCreditDetails": True})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RpcError):
            got = None
        self._limits = (now, got)
        return got

    def deliver(self, key: str, text: str) -> None:
        tid = key.partition(":")[2]
        if not tid:
            raise DeliveryError(f"not a codex session key: {key}")
        chat = orca_chats().get(key)
        if chat is not None:  # Orca's chat view shows only what Orca sends it
            if orca.send(chat[0], text):
                return
            raise DeliveryError(f"codex session {key}: {orca.PULL}")
        try:
            with Rpc(self.socket_path) as rpc:
                if tid not in rpc.call("thread/loaded/list", {})["data"]:
                    raise DeliveryError(f"codex session {key}: not loaded in the app-server")
                try:  # during a running turn the app-server steers it: an error is a refusal
                    rpc.call("turn/start", {"threadId": tid,
                                            "input": [{"type": "text", "text": text}]})
                except RpcError as e:
                    raise DeliveryError(f"codex session {key} refused: {e}") from e
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RpcError) as e:
            raise DeliveryError(f"codex session {key}: {e}") from e

    def _trust(self, kaptyorka: str, outside: str) -> Optional[str]:
        """Trust entries for our hooks from the daemon's hooks/list; None if it cannot tell."""
        ours = {f"{shlex.quote(kaptyorka)} hook codex {name}" for _, name in EVENTS}
        try:
            with Rpc(self.socket_path) as rpc:
                listed = [h for entry in rpc.call("hooks/list", {})["data"]
                          for h in entry.get("hooks", []) if h.get("command") in ours]
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RpcError):
            return None
        if len({h["command"] for h in listed}) != len(ours):
            return None
        trust = ""
        for h in listed:
            table = f"[hooks.state.{json.dumps(h['key'])}]"
            if table in outside:  # Codex's own entry from /hooks: a second table breaks the file
                if h.get("trustStatus") != "trusted":
                    return None
                continue
            trust += f'{table}\ntrusted_hash = {json.dumps(h["currentHash"])}\n'
        return trust

    def install_hub(self, kaptyorka: str) -> List[str]:
        """The `$hub` skill; the hooks answer it and show the state at session start. Also run
        at bridge start. A hub skill someone else wrote is left alone."""
        folder = codex_home(self.home) / "skills" / "hub"
        try:
            old = (folder / "SKILL.md").read_text() if (folder / "SKILL.md").exists() else None
            if old is not None and SKILL_MARK not in old:
                self.log(f"left alone, not written by kaptyorka: {folder / 'SKILL.md'}")
                return []
            policy = folder / "agents" / "openai.yaml"
            if old == SKILL and policy.exists() and policy.read_text() == SKILL_POLICY:
                return []
            policy.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(folder / "SKILL.md", SKILL)
            write_atomic(policy, SKILL_POLICY)
        except OSError as e:
            self.log(f"could not write {folder}: {e}")
            return []
        return [f"Codex: $hub skill written to {folder}"]

    def configure(self, kaptyorka: str) -> List[str]:
        lines = self.install_hub(kaptyorka)
        conf = codex_home(self.home)

        index: Dict[str, int] = {}  # event -> our group's index in hooks.json

        def add_hooks(data: dict) -> bool:
            hooks = data.setdefault("hooks", {})
            changed = False
            for event, name in EVENTS:
                group: Dict = {"hooks": [{"type": "command",
                                          "command": f"{shlex.quote(kaptyorka)} hook codex {name}"}]}
                if event == "SessionStart":
                    group = {"matcher": "startup|resume", **group}
                groups = hooks.setdefault(event, [])
                ours = [i for i, g in enumerate(groups) if any(
                    str(h.get("command", "")).endswith(f" hook codex {name}")
                    for h in g.get("hooks", []))]
                index[event] = ours[0] if ours else len(groups)
                if [groups[i] for i in ours] == [group]:
                    continue
                for i in reversed(ours):  # an older install path: replace, never add a second
                    del groups[i]
                groups.insert(ours[0] if ours else len(groups), group)
                changed = True
            return changed

        hooks_json = conf / "hooks.json"
        hooks_changed = merge_json(hooks_json, add_hooks)
        if hooks_changed == "broken":
            self.log(f"left alone, not valid JSON: {hooks_json}")
        elif hooks_changed == "changed":
            lines.append(f"Codex: kaptyorka hooks added to {hooks_json}")

        toml = conf / "config.toml"
        try:
            text = toml.read_text()
        except FileNotFoundError:
            text = ""
        before, old, after = text, "", ""
        if START in text and END in text.split(START, 1)[1]:
            before, rest = text.split(START, 1)
            old, after = rest.split(END, 1)
            old, after = START + old + END + "\n", after[1:] if after.startswith("\n") else after
        if "[mcp_servers.kaptyorka]" in before + after:  # a second table would break the file
            self.log(f"left alone, kaptyorka already set outside the block: {toml}")
            return self._alias(lines)
        inner = old[len(START) + 1:-len(END) - 1]
        i = inner.find("[hooks.state.")
        old_mcp, old_trust = (inner[:i], inner[i:]) if i >= 0 else (inner, "")
        trust = self._trust(kaptyorka, before + after)
        if trust is None:
            trust = old_trust  # the daemon cannot tell now: keep what was there
            keys = [f"{hooks_json}:{snake}:{index[event]}:0" for event, snake in
                    (("SessionStart", "session_start"), ("UserPromptSubmit", "user_prompt_submit"),
                     ("Stop", "stop"))
                    if event in index]
            if keys and any(f"[hooks.state.{json.dumps(k)}]" not in text for k in keys):
                lines.append(APPROVE)
        mcp = f'[mcp_servers.kaptyorka]\ncommand = {json.dumps(kaptyorka)}\nargs = ["mcp"]\n'
        block = f"{START}\n{mcp}{trust}{END}\n"
        if block != old:
            if old:
                new = before + block + after
            else:
                new = text + ("" if not text or text.endswith("\n\n") else
                              "\n" if text.endswith("\n") else "\n\n") + block
            write_atomic(toml, new)
            if mcp != old_mcp:
                lines.append(f"Codex: kaptyorka MCP server set in {toml}")
            if trust != old_trust:
                lines.append(f"Codex: kaptyorka hooks trusted in {toml}")

        return self._alias(lines)

    def _alias(self, lines: List[str]) -> List[str]:
        line = add_alias(self.home, ALIAS, "Codex", self.log)
        if line:
            lines.append(line)
        return lines

    def unconfigure(self) -> List[str]:
        lines = []
        conf = codex_home(self.home)
        folder = conf / "skills" / "hub"
        try:
            if SKILL_MARK in (folder / "SKILL.md").read_text():
                # only the files kaptyorka wrote; anything else someone put there stays
                (folder / "SKILL.md").unlink()
                policy = folder / "agents" / "openai.yaml"
                if policy.exists() and policy.read_text().startswith(SKILL_POLICY.split("\n")[0]):
                    policy.unlink()
                for d in (folder / "agents", folder):
                    try:
                        d.rmdir()  # only when empty
                    except OSError:
                        pass
                lines.append(f"Codex: $hub skill removed ({folder})")
        except OSError:
            pass

        def drop(data: dict) -> bool:
            hooks = data.get("hooks")
            if not isinstance(hooks, dict):
                return False
            changed = drop_hooks(hooks, lambda h: is_our_hook(h.get("command", ""), "codex",
                                                              ("start", "prompt", "stop")))
            if changed and not hooks:
                del data["hooks"]
            return changed

        hooks_json = conf / "hooks.json"
        result = merge_json(hooks_json, drop)
        if result == "broken":
            self.log(f"left alone, not valid JSON: {hooks_json}")
        elif result == "changed":
            lines.append(f"Codex: kaptyorka hooks removed from {hooks_json}")
        toml = conf / "config.toml"
        try:
            text = toml.read_text()
        except OSError:
            text = ""
        if START in text and END in text.split(START, 1)[1]:
            before, rest = text.split(START, 1)
            after = rest.split(END, 1)[1]
            write_atomic(toml, before + after.removeprefix("\n"))
            lines.append(f"Codex: kaptyorka MCP server and hook trust removed from {toml}")
        return lines + remove_alias(self.home, ALIAS, "Codex")
