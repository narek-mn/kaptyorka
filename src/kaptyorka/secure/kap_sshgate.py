#!/usr/bin/python3 -I
"""ssh-gate: every SSH session into the box runs through this (the box's sshd_config has
`ForceCommand /usr/local/libexec/kaptyorka/ssh-gate`). It runs as the box user, inside the
box's walls, after sshd; root-owned and read-only in the box, so a box process cannot change it.

Per app (docs/superpowers/specs/2026-12-14-box-ssh-host.md, 5):
- allowed: plain shells and commands, SFTP, Orca (its server under ~/.orca-remote) and the Codex
  app (`codex app-server`: the box's own codex with the box's own sign-in, never the laptop's);
- refused with one plain line: Claude desktop's remote engine (~/.claude/remote/...), which
  would pass the person's Claude sign-in into the box, and VS Code's and Cursor's servers
  (~/.vscode-server, ~/.cursor-server), whose remote half can run code on the laptop.
It looks only at the command the app sends; an app that sends its script on standard input
is not seen here (stated limit), but finds no writable folder of its own in the box home.

The session's environment is set here, not taken from the client: the box's PATH with the
tool shims first (box-bin: claude asks the box helper, the others run box-exec), the proxy.
Installed as /usr/local/libexec/kaptyorka/ssh-gate. Standard library only.
"""
import os
import re
import sys
from typing import Optional, Tuple

LIBEXEC = "/usr/local/libexec/kaptyorka"
BOX_BIN = LIBEXEC + "/box-bin"
SFTP_SERVER = "/usr/lib/openssh/sftp-server"
SHELL = "/bin/bash"
CLAUDE_LINE = ("Claude desktop over SSH is not allowed in the box yet "
               "(it would pass your Claude sign-in into the box)")
VSCODE_LINE = "VS Code and Cursor can run code on your laptop from a hacked remote; not allowed for the box"
BLOCKS = (
    (re.compile(r"\.claude/remote(/|\b)"), CLAUDE_LINE),
    (re.compile(r"\.(vscode|vscode-insiders|vscodium|cursor)-server\b|\.vscode-remote\b"), VSCODE_LINE),
)
KEEP = ("HOME", "USER", "LOGNAME", "SHELL", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "MAIL")
TERM_RX = re.compile(r"[A-Za-z0-9._+-]{1,64}")
LANG_RX = re.compile(r"[A-Za-z0-9_.@-]{1,64}")
PROXY = "http://127.0.0.1:3128"


def verdict(cmd: Optional[str]) -> Tuple[bool, str]:
    """(allowed, the refusal line) for the command an SSH client sent (None: a login shell)."""
    if cmd is None:
        return True, ""
    for rx, line in BLOCKS:
        if rx.search(cmd):
            return False, line
    return True, ""


def session_env(env) -> dict:
    out = {k: env[k] for k in KEEP if k in env}
    out.update(PATH=f"{BOX_BIN}:/opt/kap-tools/bin:/usr/bin:/bin", LANG="C.UTF-8",
               HTTPS_PROXY=PROXY, HTTP_PROXY=PROXY, ALL_PROXY=PROXY, https_proxy=PROXY, http_proxy=PROXY,
               # loopback is the box's own network namespace: an app server's local calls skip the proxy
               NO_PROXY="127.0.0.1,localhost,::1", no_proxy="127.0.0.1,localhost,::1")
    for k in ("LANG", "LC_ALL"):
        if LANG_RX.fullmatch(env.get(k, "")):
            out[k] = env[k]
    if TERM_RX.fullmatch(env.get("TERM", "")):
        out["TERM"] = env["TERM"]
    return out


def plan(cmd: Optional[str], env) -> Tuple[str, list, dict]:
    """(program, argv, env) for an allowed session."""
    new = session_env(env)
    if cmd is None:
        return SHELL, ["-bash"], new
    if cmd.strip() in ("internal-sftp", SFTP_SERVER):
        return SFTP_SERVER, [SFTP_SERVER], new
    return SHELL, ["bash", "-c", cmd], new


def main() -> int:
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND")
    ok, line = verdict(cmd)
    if not ok:
        print(f"kaptyorka: {line}", file=sys.stderr, flush=True)
        return 1
    prog, argv, env = plan(cmd, os.environ)
    home = env.get("HOME", "")
    try:
        os.chdir(home or "/")
    except OSError:
        pass
    os.execve(prog, argv, env)
    return 127


if __name__ == "__main__":
    sys.exit(main())
