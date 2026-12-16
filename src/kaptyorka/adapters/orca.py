"""Orca's chat view: which agent processes it started, and handing them a message at once.

Orca's chat view does not run a tool's terminal UI. It starts the tool's own app protocol, one
process per chat: `claude --input-format stream-json`, `codex app-server`, `opencode acp`,
`kimi acp`, `cursor-agent --disable-auto-update acp`. Read in Orca 1.4.309's own code
(app.asar, out/main/chunks/packed-backend-startup-*.js):
- Every chat process gets ORCA_STRUCTURED_SESSION=1 and ORCA_AGENT_SESSION_ID=<the chat's id>
  (f9r); a process several chats share (a spec with `sharedToolProcess`, today only Hermes and
  Antigravity) has the chat id removed (m9r/h9r; agent-session-caller-env.js: "a process other
  chats share must never carry one chat's"). So a process that carries a chat id serves that one
  chat. Claude, Codex, OpenCode, Kimi and Cursor have no shared process (their specs A7r, i8r,
  D8r name no sharedServer or sharedToolProcess).
- ORCA_CLI_COMMAND is the path of Orca's own `orca` CLI (p9r).
- `orca agent send --id=<id> --text=<text> --json` (out/cli/specs/agent-conversations.js) hands
  the text to that chat, which shows it and answers it like a typed message; `--name=value`
  keeps a text that starts with `--` from being read as a flag (out/cli/arguments/args.js). The
  CLI takes the text only as an argument (no stdin, no file).

The environment is read only from this user's own processes: /proc/<pid>/environ on Linux,
sysctl KERN_PROCARGS2 on macOS (the kernel answers it only for the caller's own processes, and
never as root here). Nothing read here is logged or sent: only the chat id goes into the
`orca` command line.
"""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

SEND_TIMEOUT_S = 30
CHAT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")  # never starts with "-"


@dataclass(frozen=True)
class Chat:
    id: str  # Orca's chat id (ORCA_AGENT_SESSION_ID)
    cli: str  # Orca's CLI (ORCA_CLI_COMMAND), "" when missing or not an executable file


def _linux(pid: int) -> Optional[Tuple[List[str], Dict[str, str]]]:
    try:
        if os.stat(f"/proc/{pid}").st_uid != os.getuid():
            return None
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None
    return [a.decode("utf-8", "replace") for a in argv], _pairs(raw)


def _pairs(items: List[bytes]) -> Dict[str, str]:
    out = {}
    for item in items:
        name, eq, value = item.decode("utf-8", "replace").partition("=")
        if eq and name:
            out[name] = value
    return out


def _mac(pid: int) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """sysctl {CTL_KERN, KERN_PROCARGS2, pid} (xnu bsd/kern/kern_sysctl.c), parse_procargs."""
    import ctypes
    import ctypes.util

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size),
                       None, 0) != 0 or argmax.value <= 0:  # KERN_ARGMAX
            return None
        buf = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    return parse_procargs(buf.raw[:size.value])


def parse_procargs(raw: bytes) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """KERN_PROCARGS2's answer: argc (int, native byte order), the executable's path, NUL
    padding, argc arguments, then the environment, each NUL-terminated."""
    if len(raw) < 4:
        return None
    argc = int.from_bytes(raw[:4], sys.byteorder)
    rest = raw[4:]
    end = rest.find(b"\0")
    if end < 0:
        return None
    parts = rest[end:].lstrip(b"\0").split(b"\0")
    argv = [a.decode("utf-8", "replace") for a in parts[:argc]]
    env = []
    for item in parts[argc:]:
        if not item:
            break
        env.append(item)
    return argv, _pairs(env)


def process(pid: int) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """(argv, environment) of one of this user's own processes; None when it is not readable."""
    if os.getuid() == 0 or not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        return _linux(pid)
    if sys.platform == "darwin":
        return _mac(pid)
    return None


def chat_of(env: Dict[str, str]) -> Optional[Chat]:
    if not env.get("ORCA_STRUCTURED_SESSION"):
        return None
    chat = env.get("ORCA_AGENT_SESSION_ID", "")
    if not CHAT_ID.fullmatch(chat):
        return None
    cli = env.get("ORCA_CLI_COMMAND", "")
    ok = os.path.isabs(cli) and os.path.isfile(cli) and os.access(cli, os.X_OK)
    return Chat(chat, cli if ok else "")


def chat(pid: int) -> Optional[Chat]:
    """The Orca chat this process serves alone, or None (not started by Orca's chat view)."""
    got = process(pid)
    return chat_of(got[1]) if got else None


def _own_pids() -> List[int]:
    if sys.platform.startswith("linux"):
        return [int(d) for d in os.listdir("/proc") if d.isdigit()]
    try:
        r = subprocess.run(["ps", "-U", str(os.getuid()), "-o", "pid="], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in r.stdout.split() if p.isdigit()]


def chats(match: Callable[[List[str], Dict[str, str]], bool]) -> Dict[int, Chat]:
    """pid -> Chat of this user's Orca chat processes that match(argv, env) says yes to."""
    out = {}
    for pid in _own_pids():
        got = process(pid)
        if got and got[0] and match(*got):
            c = chat_of(got[1])
            if c:
                out[pid] = c
    return out


def send(c: Optional[Chat], text: str, run: Callable = subprocess.run) -> bool:
    """Hand text to the chat with Orca's own CLI. True only when Orca answers that the chat
    accepted it; anything else (no CLI, an error, a refusal, a hang) is False."""
    if c is None or not c.cli:
        return False
    try:
        r = run([c.cli, "agent", "send", f"--id={c.id}", f"--text={text}", "--json"],
                capture_output=True, text=True, timeout=SEND_TIMEOUT_S)
        answer = json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return (r.returncode == 0 and isinstance(answer, dict) and answer.get("ok") is True
            and isinstance(answer.get("result"), dict)
            and answer["result"].get("status") == "accepted")


PULL = "an app's chat view (pull only); it reads the hub on its next turn"
