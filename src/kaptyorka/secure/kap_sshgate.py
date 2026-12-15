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
macOS (`--mac PORT TMPDIR`, written by root into the box's sshd_config): the box has no loopback of
its own, so the proxy is the box's forwarder on 127.0.0.1:PORT (kap_mac.proxy_port) and nothing
skips it; TMPDIR is the box's own temp folder; SFTP is Apple's /usr/libexec/sftp-server.
Installed as /usr/local/libexec/kaptyorka/ssh-gate. Standard library only.
"""
import os
import re
import sys
from typing import Optional, Tuple

LIBEXEC = "/usr/local/libexec/kaptyorka"
BOX_BIN = LIBEXEC + "/box-bin"
SFTP_SERVER = "/usr/lib/openssh/sftp-server"
MAC_SFTP_SERVER = "/usr/libexec/sftp-server"
MAC_TMP_RX = re.compile(r"/private/var/lib/kap-team/kap-[a-z0-9_-]{1,28}/tmp")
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


def mac_args(argv) -> Optional[Tuple[int, str]]:
    """(forwarder port, temp folder) from `--mac PORT TMPDIR`; None for anything else."""
    if len(argv) == 3 and argv[0] == "--mac" and argv[1].isdigit() and 1024 < int(argv[1]) < 65536 \
            and MAC_TMP_RX.fullmatch(argv[2]):
        return int(argv[1]), argv[2]
    return None


def session_env(env, mac: Optional[Tuple[int, str]] = None) -> dict:
    out = {k: env[k] for k in KEEP if k in env}
    if mac:   # no loopback of its own: everything goes through the box's forwarder
        proxy = f"http://127.0.0.1:{mac[0]}"
        out.update(PATH=f"{BOX_BIN}:/opt/kap-tools/bin:/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8",
                   HTTPS_PROXY=proxy, HTTP_PROXY=proxy, ALL_PROXY=proxy, https_proxy=proxy, http_proxy=proxy,
                   NO_PROXY="", TMPDIR=mac[1] + "/")
    else:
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


def plan(cmd: Optional[str], env, mac: Optional[Tuple[int, str]] = None) -> Tuple[str, list, dict]:
    """(program, argv, env) for an allowed session."""
    new = session_env(env, mac)
    if cmd is None:
        return SHELL, ["-bash"], new
    sftp = MAC_SFTP_SERVER if mac else SFTP_SERVER
    if cmd.strip() in ("internal-sftp", SFTP_SERVER, MAC_SFTP_SERVER):
        return sftp, [sftp], new
    return SHELL, ["bash", "-c", cmd], new


def main(argv=()) -> int:
    mac = mac_args(list(argv))
    if argv and not mac:
        print("kaptyorka: ssh-gate: bad arguments", file=sys.stderr, flush=True)
        return 2
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND")
    ok, line = verdict(cmd)
    if not ok:
        print(f"kaptyorka: {line}", file=sys.stderr, flush=True)
        return 1
    prog, args, env = plan(cmd, os.environ, mac)
    home = env.get("HOME", "")
    try:
        os.chdir(home or "/")
    except OSError:
        pass
    os.execve(prog, args, env)
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
