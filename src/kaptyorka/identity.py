"""Which agent session started this process, found from its parent processes.

Session keys, one per tool, identical in shim, hook and bridge:
  claude:<session id>      Claude's sessionId from ~/.claude/sessions/<pid>.json (kept on resume);
                           project = basename of the session file's cwd
  opencode:<session id>
  codex:<thread id>
  kimi:<session id>        the session kaptyorka's Kimi hooks saw in this kimi process
  cursor:<machine>:<path>  path = the --workspace argument, else the shim's cwd; the machine
                           keeps two people on the same path on different machines apart
"""
import getpass
import json
import os
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote


@dataclass
class Identity:
    key: str
    machine: str
    tool: str
    project: str
    cwd: str = field(default="", compare=False)  # the session's folder; never sent
    pid: int = field(default=0, compare=False)  # the tool's process; never sent

    def headers(self) -> dict:
        """Percent-encoded, since header values must be ASCII; the hub unquotes them."""
        return {f"X-Kaptyorka-{k.capitalize()}": quote(v, safe="")
                for k, v in asdict(self).items() if k not in ("cwd", "pid")}


def _ps(pid: int) -> Optional[Tuple[int, str]]:
    r = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                       capture_output=True, text=True)
    parts = r.stdout.strip().split(None, 1)
    if r.returncode or len(parts) != 2:
        return None
    return int(parts[0]), parts[1]


def ancestors(pid: int) -> List[Tuple[int, str]]:
    """Parent processes as (pid, command name), nearest first."""
    out = []
    me = _ps(pid)
    parent = me[0] if me else 0
    while parent > 0:
        row = _ps(parent)
        if not row:
            break
        out.append((parent, row[1]))
        parent = row[0]
    return out


def proc_cwd(pid: int) -> str:
    if sys.platform.startswith("linux"):
        return os.readlink(f"/proc/{pid}/cwd")
    r = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                       capture_output=True, text=True)
    return next(line[1:] for line in r.stdout.splitlines() if line.startswith("n"))


def _session_file(pid: int) -> Path:
    return Path.home() / ".claude" / "sessions" / f"{pid}.json"


def _opencode_key(pid: int, cwd: str) -> Optional[str]:
    from kaptyorka.adapters.opencode import session_key

    return session_key(pid, cwd)


def _codex_key(pid: int, cwd: str) -> Optional[str]:
    from kaptyorka.adapters.codex import session_key

    return session_key(pid, cwd)


def _kimi_key(pid: int, cwd: str) -> Optional[str]:
    from kaptyorka.adapters.kimi import session_key

    return session_key(pid, cwd)


RESOLVERS: Dict[str, Callable[[int, str], Optional[str]]] = {
    "claude-code": lambda pid, cwd: "claude:" + json.loads(_session_file(pid).read_text())["sessionId"],
    "opencode": _opencode_key,
    "codex": _codex_key,
    "kimi": _kimi_key,
}


def project_of(cwd: str) -> str:
    """A session's project from its folder: the folder's name, or the registered project its git
    remote names when the name is no team project (repos.resolve, from the bridge's list)."""
    from kaptyorka import offhub, repos

    name = os.path.basename(cwd.rstrip("/"))
    if not name:
        return ""
    team, _ = offhub.load_team()
    return repos.resolve(name, cwd, team, offhub.load_repos())


def _orca_chat(pid: int) -> bool:
    from kaptyorka.adapters import orca

    return orca.chat(pid) is not None


def is_cursor_agent(argv: List[str], env: Dict[str, str]) -> bool:
    """The Cursor CLI: its `cursor-agent` (or `agent`) script runs `exec -a "$0" node index.js`
    with CURSOR_INVOKED_AS set to the name it was run as (Cursor CLI 2026.12.15), so its process
    is `node` and its argv[0] that name."""
    name = env.get("CURSOR_INVOKED_AS", "")
    return name in ("cursor-agent", "agent") and bool(argv) and os.path.basename(argv[0]) == name


def _tool(pid: int, comm: str) -> Optional[str]:
    if _session_file(pid).exists():
        return "claude-code"
    name = os.path.basename(comm)
    if name in ("opencode", "codex"):
        return name
    if name == "kimi-code":  # Kimi Code's process title
        return "kimi"
    if "cursor" in name.lower():
        return "cursor"
    if name == "node":
        from kaptyorka.adapters import orca

        got = orca.process(pid)
        if got and is_cursor_agent(*got):
            return "cursor"
    return None


def identify(machine: str, pid: Optional[int] = None,
             workspace: Optional[str] = None) -> Optional[Identity]:
    """The session this process belongs to, or None (not in a tool, or not detectable yet).
    A session that joined the team (/hub team) carries the project it chose."""
    from kaptyorka import optin

    test = os.environ.get("KAPTYORKA_TEST_IDENTITY")
    if test:
        return optin.apply(Identity(**json.loads(test)))
    try:
        return optin.apply(_identify(machine, os.getpid() if pid is None else pid, workspace))
    except (OSError, ValueError, KeyError, StopIteration):
        return None  # e.g. a half-written session file or a process that just exited


def _identify(machine: str, pid: int, workspace: Optional[str]) -> Optional[Identity]:
    # set by the OpenCode plugin; OPENCODE_SESSION_ID by some OpenCode V2 builds
    sid = os.environ.get("KAPTYORKA_OPENCODE_SESSION") or os.environ.get("OPENCODE_SESSION_ID")
    if sid:
        from kaptyorka.adapters.opencode import valid_id

        if not valid_id(sid):
            return None  # made up (a manual run): no OpenCode server could ever deliver to it
        project = project_of(os.getcwd())
        tool_pid = int(os.environ.get("OPENCODE_PID") or os.getppid())
        return Identity(f"opencode:{sid}", machine, "opencode", project,
                        os.getcwd(), tool_pid) if project else None
    for tool_pid, comm in ancestors(pid):
        tool = _tool(tool_pid, comm)
        if tool:
            break
        if os.path.basename(comm) == "claude":
            return None  # Claude Code before it wrote its session file; the caller retries
    else:
        if not os.environ.get("OPENCODE_PID"):
            return None
        tool_pid, tool = int(os.environ["OPENCODE_PID"]), "opencode"  # set for OpenCode's MCP servers
    if tool == "claude-code":
        cwd = json.loads(_session_file(tool_pid).read_text())["cwd"]
    elif tool in ("codex", "cursor") and _orca_chat(tool_pid):
        # Orca's chat view: the chat's own process, in its folder (codex app-server, cursor-agent)
        cwd = (workspace if tool == "cursor" else None) or proc_cwd(tool_pid)
    elif tool == "cursor":
        cwd = workspace or os.getcwd()
    elif tool in ("codex", "kimi"):
        cwd = os.getcwd()  # under the daemon the parent is the daemon, not the TUI in the project
    else:
        cwd = proc_cwd(tool_pid)
    if tool == "cursor":
        key = f"cursor:{machine}:{cwd}"
    else:
        resolve = RESOLVERS.get(tool)
        key = resolve(tool_pid, cwd) if resolve else None
    if tool == "kimi" and key:
        from kaptyorka.adapters.kimi import session_cwd

        cwd = session_cwd(key) or cwd  # the folder its hooks named
    project = project_of(cwd)
    if not key or not project:
        return None
    return Identity(key, machine, tool, project, cwd, tool_pid)


def facts() -> dict:
    """What a heartbeat says about this computer."""
    try:
        from kaptyorka import __version__
        return {"host": socket.gethostname().split(".")[0], "os_user": getpass.getuser(),
                "version": __version__}
    except Exception:
        return {"host": "", "os_user": "", "version": ""}
