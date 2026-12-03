#!/usr/bin/python3 -I
"""box-exec (secure design v2, 4.7 and 5.2): the last step inside the box before the tool. It
reads the Claude token from the file systemd opened for it (OpenFile=, fd name claude-token),
closes that file, hands the token to claude on a descriptor (never in an environment), sets each
tool's own folders, and replaces itself with the tool from
/opt/kap-tools, keeping its pid (KAP_CHAT_PID names it to the helper's hooks). For a Codex
window it first starts that chat's own app-server as a child; for an OpenCode 1 window it picks
the port of the window's own server; for an OpenCode 2 window it makes the session in the box's
service first (slice 5). Runs as the box user, after wallcheck. Installed as
/usr/local/libexec/kaptyorka/box-exec. Standard library only.

Usage: box-exec <claude|opencode|codex|cursor-agent|kimi|git> args...
"""
import base64
import json
import os
import pwd
import re
import secrets
import socket
import stat
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Optional

TOOLS_BIN = "/opt/kap-tools/bin"
TOKEN_FD = 3
BOXES = "/etc/kaptyorka/boxes"
BOXCONF = "/etc/kaptyorka/box"
VIEW = "/srv/team"
CHATS = "/run/kapbox/chats"          # the helper's chat records (kap_helper.STATE)
CODEX_RUN = "/run/kapbox/codex"      # one private app-server socket per Codex chat
# macOS (TEST VERSION), as a box user: the real places, the box's own runtime folder (kap_mac.box_run)
MAC = sys.platform == "darwin" and pwd.getpwuid(os.getuid()).pw_name.startswith("kap-")
if MAC:
    VIEW = "/Users/Shared/kaptyorka"
    _RUN = f"/private/var/run/kapbox/{pwd.getpwuid(os.getuid()).pw_name[4:]}"
    CHATS, CODEX_RUN = _RUN + "/chats", _RUN + "/codex"
# Codex subcommands that are not its terminal UI; anything else starts the TUI
CODEX_SUBS = {"exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server", "completion",
              "sandbox", "debug", "apply", "a", "resume", "fork", "cloud", "features", "help", "update",
              "remote-control", "proto", "responses-api-proxy"}
HELP_FLAGS = {"-h", "--help", "-v", "-V", "--version"}


def take_token(env) -> str:
    """The token from the passed-in file, if there is one. Every passed descriptor is closed."""
    n = int(env.get("LISTEN_FDS", "0") or 0) if env.get("LISTEN_PID") == str(os.getpid()) else 0
    names = env.get("LISTEN_FDNAMES", "").split(":")
    token = ""
    for i in range(n):
        fd = 3 + i
        try:
            if i < len(names) and names[i] == "claude-token":
                token = os.read(fd, 4096).decode("ascii", "replace").strip()
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    for k in ("LISTEN_FDS", "LISTEN_PID", "LISTEN_FDNAMES"):
        env.pop(k, None)
    return token


def tui(tool: str, args) -> bool:
    """Whether these arguments start the tool's terminal UI (where a chat lives), not a
    subcommand or --help/--version."""
    if any(a in HELP_FLAGS for a in args):
        return False
    first = next((a for a in args if not a.startswith("-")), None)
    if tool == "codex":
        return first is None or first not in CODEX_SUBS
    if tool == "opencode":
        return first is None or os.path.isdir(first)
    return False


def plan(tool: str, args, env, home: str, box: str, token: str, pid: int = 0, oc: Optional[dict] = None):
    """(program, argv, env) for one tool. Pure, for the tests. pid is box-exec's own process,
    which the tool keeps through exec: KAP_CHAT_PID tells the helper's hooks which process is the
    chat (to close it from the page). oc: for OpenCode, {"major", "port", "session"} as main found."""
    env = dict(env)
    if tool != "git" and pid > 1:
        env["KAP_CHAT_PID"] = str(pid)
    if tool == "claude":
        # No CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1: Claude Code 2.1.332 then refuses to start without
        # bubblewrap ("bubblewrap is required for subprocess env scrubbing and isolation", measured
        # in slice 2), and bubblewrap does not nest in the box (D9). The token is in no environment
        # anyway (hand_token), and the box's environment holds no other secret.
        env.update(CLAUDE_CONFIG_DIR=f"{home}/state/claude", DISABLE_AUTOUPDATER="1")
        if token:
            # not in the environment: on a descriptor (see hand_token)
            env["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"] = str(TOKEN_FD)
        prog = f"{TOOLS_BIN}/claude"
        argv = [prog, "--settings", f"{BOXES}/{box}/claude-settings.json",
                "--mcp-config", f"{BOXCONF}/claude/mcp.json", "--strict-mcp-config", *args]
    elif tool == "codex":
        # Codex's limits are in /etc/codex/requirements.toml (the box's own, read-only): managed
        # hooks only, allowed sandbox modes and approval policies. A terminal UI talks to its
        # own app-server (codex_server), so the helper can reach this one chat.
        env["CODEX_HOME"] = f"{home}/state/codex"
        prog = f"{TOOLS_BIN}/codex"
        argv = [prog, *args]
        if pid > 1 and tui("codex", args):
            sock = codex_socket(pid)
            env["KAP_CODEX_SOCKET"] = sock
            argv = [prog, "--remote", f"unix://{sock}", *args]
    elif tool == "opencode":
        env.update(oc_env(home))
        # An OpenCode window talks HTTP to its own server (V1 --port) or the box's service (V2) on
        # 127.0.0.1, and it honours HTTP_PROXY: without this the box's proxy gets those calls and
        # the forwarder refuses them (403, measured in slice 5). Loopback is the box's own
        # network namespace, so nothing outside the box becomes reachable.
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
        prog = f"{TOOLS_BIN}/opencode"
        argv = [prog, *args]
        oc = oc or {}
        if oc.get("major") == 1 and oc.get("port"):
            # an OpenCode 1 window runs its own server only with --port; on the box's own lo
            env["KAP_OPENCODE_URL"] = f"http://127.0.0.1:{oc['port']}"
            argv = [prog, "--port", str(oc["port"]), "--hostname", "127.0.0.1", *args]
        elif oc.get("major") == 2 and oc.get("session"):
            argv = [prog, "-s", oc["session"], *args]   # made in the box's service first (main)
    elif tool == "cursor-agent":
        env.update(AGENT_CLI_CREDENTIAL_STORE="file", XDG_CACHE_HOME=f"{home}/.cache")
        prog = f"{TOOLS_BIN}/cursor-agent"
        argv = [prog, *args]
    elif tool == "kimi":
        # Kimi Code: its own folder in the box's home, no self-update (it could not write
        # /opt/kap-tools anyway), no telemetry, no region marker written beside the program.
        # Never KIMI_CODE_TRUST_WORKSPACE: the person sees Kimi's own "Trust this project?" screen
        # (2.8.1: "Trust this folder?"; Trust and continue, or Exit), and what a trusted folder
        # loads (2.8: .kimi-code/mcp.json and local.toml allow rules; 2.9: neither, the managed
        # policy refuses them) runs inside the box. Loopback
        # skips the proxy for the same reason as OpenCode's (a local model server in the box's own
        # network namespace; on macOS the profile still allows only the box's own ports).
        env.pop("KIMI_CODE_TRUST_WORKSPACE", None)
        env.update(KIMI_CODE_HOME=f"{home}/state/kimi", KIMI_CODE_NO_AUTO_UPDATE="1", KIMI_DISABLE_TELEMETRY="1",
                   KIMI_CODE_REGION_MARKER="off")
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
        if MAC:
            # No file watching on macOS (Kimi's own switch, above its config.toml [watch] enabled).
            # Node watches a folder there through FSEvents only (libuv kqueue.c: no kqueue fallback
            # for a folder), and the box profile denies the com.apple.FSEvents service, so the
            # stream never starts and libuv reports it as EMFILE (fsevents.c), which Kimi 2.8.1
            # does not catch: `kimi -p` died at once in the Mac box CI. The service stays denied:
            # fseventsd is a system-wide feed of file changes, and the box may already read every
            # path's metadata, so no check of the box's rights would keep the person's own file
            # activity out of it. Kimi only loses live reload of config and workspace files.
            env["KIMI_CODE_WATCH"] = "0"
        prog = f"{TOOLS_BIN}/kimi"
        argv = [prog, *args]
    elif tool == "git":
        env["GIT_TERMINAL_PROMPT"] = "0"
        prog = "/usr/bin/git"
        argv = [prog, *args]
    else:
        raise SystemExit("box-exec: unknown tool")
    return prog, argv, env


def oc_env(home: str) -> dict:
    s = f"{home}/state/opencode"   # the same folders as the helper's (kap_toolwire.oc_env)
    return {"XDG_CONFIG_HOME": f"{s}/cfg", "XDG_DATA_HOME": f"{s}/data", "XDG_STATE_HOME": f"{s}/state",
            "XDG_CACHE_HOME": f"{s}/cache", "OPENCODE_DISABLE_AUTOUPDATE": "1"}


def codex_socket(pid: int) -> str:
    return f"{CODEX_RUN}/{pid}/app.sock"


def codex_server(prog: str, env: dict, sock: str, wait: float = 20) -> int:
    """Start this chat's own Codex app-server (`codex app-server --listen unix://PATH`,
    learn.chatgpt.com/docs/app-server) as a child: it stays in the chat's unit, so its cgroup
    ends it with the chat (KillMode=control-group), and the parent's end signals it too. Its
    folder is the box user's, mode 0700 (Codex refuses a socket folder others could change).
    Returns its pid once the socket answers."""
    d = os.path.dirname(sock)
    os.makedirs(CODEX_RUN, mode=0o700, exist_ok=True)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    logdir = f"{env.get('CODEX_HOME', '/tmp')}/log"
    os.makedirs(logdir, mode=0o700, exist_ok=True)
    out = os.open(f"{logdir}/kaptyorka-app-server.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    child = os.fork()
    if child == 0:
        try:
            import ctypes
            if sys.platform != "darwin":   # macOS has no PDEATHSIG: the chat's process group ends it
                ctypes.CDLL(None).prctl(1, 15, 0, 0, 0)   # PR_SET_PDEATHSIG: SIGTERM when the chat ends
            os.setpgid(0, 0)   # not in the terminal's group: a ctrl-c is the chat's, not its
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.dup2(out, 1)
            os.dup2(out, 2)
            os.execve(prog, [prog, "app-server", "--listen", f"unix://{sock}"], env)
        finally:
            os._exit(127)
    os.close(out)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                s.connect(sock)
                return child
        except OSError:
            pass
        if os.waitpid(child, os.WNOHANG)[0]:
            break
        time.sleep(0.2)
    raise SystemExit("box-exec: Codex's app-server for this chat did not start (see state/codex/log)")


KIMI_BEGIN, KIMI_END = "# kaptyorka start", "# kaptyorka end"
# Kimi Code 2.8.1 config.toml keys that run a program (read in its bundle, research round 7;
# 2.9.0 adds none): [[hooks]] (any event), [environments.*] (a "command" or docker/ssh environment
# a chat runs in) and [hosts.*] (ssh with an identity file and a remote program); and
# default_permission_mode, which a chat could set to "auto" or "yolo" for every later chat
# (2.8.1 has no managed policy to refuse it). Dropped wherever they are.
KIMI_CODE_KEYS = ("hooks", "environments", "hosts", "default_permission_mode")
# tui.toml: a status line command runs at every redraw, an editor command at its key
KIMI_TUI_KEYS = (("status_line", "command"), ("editor", "command"))
TOML_MAX = 1 << 20
_TOML_BARE = re.compile(r"[A-Za-z0-9_-]+")
_TOML_ESC = re.compile(r'\\(?:([btnfr"\\e])|x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))')
_TOML_SCALAR = re.compile(r"[A-Za-z0-9_+.:-]+(?: [0-9][0-9:.+Z-]*)?")


def _escaped(s: str, j: int, start: int) -> bool:
    """Whether s[j] follows an odd run of backslashes (that began at start or later)."""
    return (j - start - len(s[start:j].rstrip("\\"))) % 2 == 1


def _toml_string(s: str, i: int):
    """The one-line string at s[i] ("basic" or 'literal'): (its text, decoded, the index after
    it). ValueError when it is not one."""
    q = s[i]
    j = i + 1
    while True:
        j = s.find(q, j)
        if j < 0:
            raise ValueError
        if q == "'" or not _escaped(s, j, i + 1):
            break
        j += 1
    raw = s[i + 1:j]
    if "\n" in raw:
        raise ValueError
    if q == '"':
        if "\\" in _TOML_ESC.sub("", raw):
            raise ValueError   # an escape TOML does not know
        raw = _TOML_ESC.sub(lambda m: (dict(b="\b", t="\t", n="\n", f="\f", r="\r", e="\x1b").get(m.group(1), m.group(1))
                                       if m.group(1) else chr(int(m.group(2) or m.group(3) or m.group(4), 16))), raw)
    return raw, j + 1


def _toml_key(s: str, i: int):
    """A dotted key at s[i]: (its parts, decoded, the index after it). ValueError if none."""
    parts = []
    while True:
        i = _toml_gap_line(s, i)
        if i < len(s) and s[i] in "\"'":
            part, i = _toml_string(s, i)
        else:
            m = _TOML_BARE.match(s, i)
            if not m:
                raise ValueError
            part, i = m.group(), m.end()
        parts.append(part)
        i = _toml_gap_line(s, i)
        if not s.startswith(".", i):
            return tuple(parts), i
        i += 1


def _toml_value(s: str, i: int) -> int:
    """The index after the TOML value at s[i] (strings, arrays and inline tables over several
    lines included). ValueError when it is not one."""
    for q in ('"""', "'''"):
        if s.startswith(q, i):
            j = i + 3
            while True:
                k = s.find(q, j)
                if k < 0:
                    raise ValueError
                if q == '"""' and _escaped(s, k, i + 3):
                    j = k + 1
                    continue
                k += 3
                for _ in range(2):   # up to two quotes of the text itself right before the end
                    k += s.startswith(q[0], k)
                return k
    if s.startswith(("\"", "'"), i):
        return _toml_string(s, i)[1]
    if s.startswith(("[", "{"), i):
        close, inline = ("]", False) if s[i] == "[" else ("}", True)
        i += 1
        while True:
            i = _toml_gap(s, i)
            if s.startswith(close, i):
                return i + 1
            if inline:
                _, i = _toml_key(s, i)
                if not s.startswith("=", i):
                    raise ValueError
                i = _toml_gap(s, i + 1)
            i = _toml_gap(s, _toml_value(s, i))
            if s.startswith(",", i):
                i += 1
            elif not s.startswith(close, i):
                raise ValueError
    m = _TOML_SCALAR.match(s, i)
    if not m:
        raise ValueError
    return m.end()


def _toml_gap(s: str, i: int) -> int:
    """Past spaces, line breaks and comments (inside an array or an inline table)."""
    while i < len(s):
        if s[i] in " \t\r\n":
            i += 1
        elif s[i] == "#":
            k = s.find("\n", i)
            i = len(s) if k < 0 else k
        else:
            break
    return i


def _toml_gap_line(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t":
        i += 1
    return i


def toml_drop(text: str, drop) -> Optional[str]:
    """text without every table and key whose full key path drop(path) is true for (a dropped
    table goes with all its lines up to the next table header), and without the kaptyorka
    marker comments; every other line kept as it was. None when text is not TOML this reader can
    follow (then nothing in it can be trusted to be what it looks like)."""
    out, table, skip, i, n = [], (), False, 0, len(text)
    try:
        while i < n:
            start = i
            i = _toml_gap_line(text, i)
            if text.startswith("[", i):
                arr = text.startswith("[[", i)
                table, i = _toml_key(text, i + (2 if arr else 1))
                if not text.startswith("]]" if arr else "]", i):
                    raise ValueError
                i += 2 if arr else 1
                skip = bool(drop(table))
                mine = skip
            elif i < n and text[i] not in "#\r\n":
                key, i = _toml_key(text, i)
                if not text.startswith("=", i):
                    raise ValueError
                i = _toml_value(text, _toml_gap_line(text, i + 1))
                mine = skip or bool(drop(table + key))
            else:
                mine = skip
            i = _toml_gap_line(text, i)
            if text.startswith("#", i):
                comment = text[i:text.find("\n", i) if "\n" in text[i:] else n].rstrip("\r")
                mine = mine or comment.startswith(KIMI_BEGIN) or comment == KIMI_END
                i += len(comment)
            if text.startswith("\r\n", i):
                i += 2
            elif text.startswith("\n", i):
                i += 1
            elif i < n:
                raise ValueError
            if not mine:
                out.append(text[start:i])
    except (ValueError, IndexError):
        return None
    return "".join(out)


def _read_box_file(path: str) -> Optional[str]:
    """A box-owned file as text; "" when there is none; None when it is not a plain UTF-8 file
    of at most TOML_MAX bytes (a link, a fifo, a folder, binary). Never follows a link or waits."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, TOML_MAX + 1)
        return raw.decode("utf-8") if len(raw) <= TOML_MAX else None
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def _write_box_file(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.replace(tmp, path)
    except OSError:   # a folder in its place: moved aside (a chat may not keep its settings that way)
        os.rename(path, f"{path}.{os.getpid()}.moved")
        os.replace(tmp, path)


def _remove_box_file(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        os.rename(path, f"{path}.{os.getpid()}.moved")


def kimi_hooks(home: str, block: str) -> bool:
    """The team hub's [[hooks]] block (BOXCONF/kimi/hooks.toml) in the box's own Kimi config.toml,
    once, at its end, and no other hook. Kimi Code 2.8.1 reads hooks only from there (2.9 and
    later run the managed ones of /etc/kimi/code and skip these: policy.toml allow_managed_only;
    measured on 2.9.0 by slice5's K-P rows).
    The file stays the box's (Kimi rewrites it at /login and /model), so a chat can write a hook
    of its own there that every later Kimi chat of the box would run (red team round 7,
    finding 6): at each start every [[hooks]] table, ours too, with or without the markers, and
    every other key that runs a program (KIMI_CODE_KEYS) is taken out, and the block put back;
    every other setting stays. A file this reader cannot follow is replaced by the block alone
    (one line says so). Also: tui.toml loses its command settings (KIMI_TUI_KEYS), and the
    box's Kimi plugins (whose hooks and MCP servers would run too) are uninstalled. Whether
    config.toml changed."""
    if not block.startswith(KIMI_BEGIN) or KIMI_END not in block:
        return False
    kimi = f"{home}/state/kimi"
    path = f"{kimi}/config.toml"
    text = _read_box_file(path)
    kept = None if text is None else toml_drop(text, lambda p: p[0] in KIMI_CODE_KEYS)
    if kept is None:
        print("box-exec: the box's Kimi config.toml could not be read safely; it now holds only "
              "kaptyorka's hooks (sign in again with /login if Kimi asks)", file=sys.stderr)
        kept = ""
    kept = kept.strip("\r\n")
    new = kept + ("\n\n" if kept else "") + block.rstrip("\n") + "\n"
    changed = new != text
    if changed:
        _write_box_file(path, new)
    tui = _read_box_file(f"{kimi}/tui.toml")
    if tui:
        tui_new = toml_drop(tui, lambda p: p[:2] in KIMI_TUI_KEYS)
        if tui_new is None:
            _remove_box_file(f"{kimi}/tui.toml")   # Kimi writes its default one when there is none
        elif tui_new != tui:
            _write_box_file(f"{kimi}/tui.toml", tui_new)
    elif tui is None:
        _remove_box_file(f"{kimi}/tui.toml")
    installed = f"{kimi}/plugins/installed.json"
    if os.path.lexists(installed):
        try:
            none = json.loads(_read_box_file(installed) or "").get("plugins") == []
        except (ValueError, AttributeError):
            none = False
        if not none:
            _write_box_file(installed, '{"version": 1, "plugins": []}\n')
    return changed


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def oc_port(env, mac: bool = False) -> int:
    """The port of an OpenCode 1 window's own server. Linux: any free one (the box's loopback is
    its own). macOS: the box's one OpenCode port (kap_mac.OPENCODE_PORT_BASE; the profile lets
    the box listen nowhere else), so one OpenCode 1 window per box at a time."""
    if not mac:
        return free_port()
    p = env.get("KAP_OPENCODE_PORT", "")
    if not p.isdigit() or not 1024 < int(p) < 65536:
        raise SystemExit("box-exec: this box has no OpenCode port; run the installer's repair")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", int(p)))
        except OSError:
            raise SystemExit("box-exec: another OpenCode window of this box is open (on macOS one OpenCode 1 window "
                             "at a time per box): close it first, or use OpenCode 2")
    return int(p)


def oc_major(prog: str, env: dict) -> int:
    try:
        r = subprocess.run([prog, "--version"], capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.SubprocessError):
        return 0
    m = re.search(r"(\d+)\.\d+", r.stdout + r.stderr)
    return int(m.group(1)) if m else 0


def oc_new_session(env: dict, cwd: str, wait: float = 20) -> str:
    """OpenCode 2: make this window's session in the box's own service first (POST /api/session
    with an id: "If a session with this ID already exists, it is returned unchanged",
    opencode.ai/docs/api), so the window opens it (-s) and its chat record names its process.
    "" when the service does not answer (the window then makes its own; no close from the page)."""
    path = f"{env['XDG_STATE_HOME']}/opencode/service.json"
    sid = "ses_" + secrets.token_hex(6) + "".join(secrets.choice(string.ascii_letters + string.digits)
                                                    for _ in range(14))
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            with open(path) as f:
                info = json.load(f)
            url = str(info["url"]).rstrip("/")
            if not url.startswith("http://127.0.0.1:"):
                return ""
            auth = base64.b64encode(f"opencode:{info.get('password') or ''}".encode()).decode()
            req = urllib.request.Request(url + "/api/session", method="POST",
                                         data=json.dumps({"id": sid, "location": {"directory": cwd}}).encode(),
                                         headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as r:
                if r.status == 200:
                    return sid
        except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
            pass
        time.sleep(0.5)
    return ""


def write_chat(chat: str, tool: str, pid: int, cwd: str, extra=None) -> None:
    """A chat record for the helper (kap_helper.write_record's shape), for a chat whose hooks
    run where its own process is not known (an OpenCode 2 window: its plugin runs in the
    service)."""
    parts = cwd[len(VIEW) + 1:].split("/") if cwd.startswith(VIEW + "/") else []
    if len(parts) < 2:
        return
    try:
        with open(f"/proc/{pid}/stat") as f:
            pstart = f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        pstart = None
    now = time.time()
    rec = {"chat": chat, "tool": tool, "pid": pid, "pstart": pstart, "cwd": cwd, "person": parts[0],
           "project": parts[1], "started": now, "last": now, "state": "idle", **(extra or {})}
    os.makedirs(CHATS, mode=0o700, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", chat)[:150]
    tmp = f"{CHATS}/{name}.json.{pid}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, f"{CHATS}/{name}.json")


def token_readable_problem(prog: str) -> str:
    """Why the Claude token would be readable by the box's own commands, or "". The token is in
    claude's environment. The kernel makes a process non-dumpable when it runs a program its
    user may not read, and then /proc/<pid>/environ and /proc/<pid>/mem belong to root, so a
    command claude starts (the same box user) cannot read them (measured, red team round 1
    finding 1). The installer makes the claude program execute-only (0711) for that."""
    try:
        if os.access(os.path.realpath(prog), os.R_OK):
            return "the claude program can be read by the box"
    except OSError as e:
        return os.strerror(e.errno or 0)
    return ""


def hand_token(token: str, fd: int = TOKEN_FD) -> None:
    """Put the token on descriptor fd for claude: one end of a socket pair, the token and a newline
    already written into it, the other end closed. Claude Code reads a socket named by
    CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR up to the newline, closes it and drops the variable
    from its own environment (read in Claude Code 2.1.332; not in its documentation), so the token
    is in no environment: not claude's /proc/<pid>/environ, not the commands it starts. A command
    that got the descriptor anyway would find nothing left to read."""
    mine, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        mine.sendall(token.encode("ascii") + b"\n")
        mine.shutdown(socket.SHUT_WR)
    finally:
        mine.close()
    os.dup2(theirs.fileno(), fd, inheritable=True)
    theirs.close()


def main(argv) -> None:
    if not argv:
        raise SystemExit("box-exec: usage: box-exec <tool> args...")
    env = dict(os.environ)
    token = take_token(env)
    me = pwd.getpwuid(os.getuid()).pw_name
    if not me.startswith("kap-"):
        raise SystemExit("box-exec: runs only as a box user")
    tool, home, pid = argv[0], env.get("HOME", ""), os.getpid()
    oc = None
    if tool == "opencode" and tui("opencode", argv[1:]):
        oenv = dict(env, **oc_env(home))
        major = oc_major(f"{TOOLS_BIN}/opencode", oenv)
        oc = {"major": major}
        if major == 1:
            oc["port"] = oc_port(env, MAC)
        elif major == 2 and not any(a in ("-s", "--session", "-c", "--continue") or a.startswith("--session=")
                                    for a in argv[1:]):
            oc["session"] = oc_new_session(oenv, os.getcwd())
    prog, args, env = plan(tool, argv[1:], env, home, me[4:], token, pid, oc)
    if not os.path.exists(prog):
        raise SystemExit(f"box-exec: {argv[0]} is not installed in the box ({prog})")
    if env.get("KAP_CODEX_SOCKET"):
        codex_server(prog, env, env["KAP_CODEX_SOCKET"])
    if tool == "kimi":
        try:   # before Kimi runs, or a hook a chat planted would run (red team round 7, finding 6)
            with open(f"{BOXCONF}/kimi/hooks.toml", encoding="utf-8") as f:
                kimi_hooks(home, f.read())
        except OSError as e:
            raise SystemExit(f"box-exec: could not set Kimi's settings in the box ({e}); not started. "
                             "Run the installer's repair.")
    if oc and oc.get("session"):
        write_chat(f"opencode:{oc['session']}", "opencode", pid, os.getcwd())
    if token and argv[0] == "claude":
        why = token_readable_problem(prog)
        if why:
            raise SystemExit(f"box-exec: {why}, so team chats could read its Claude token; not started. "
                             "Run the installer again (it makes the program execute-only).")
        hand_token(token)
    os.execve(prog, args, env)


if __name__ == "__main__":
    main(sys.argv[1:])
