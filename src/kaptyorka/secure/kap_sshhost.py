#!/usr/bin/python3 -I
"""The box as an SSH host `box` for GUI apps (docs/superpowers/specs/2026-12-14-box-ssh-host.md),
Linux. Root's half:

- the files: a private sshd_config, the host key, the known-hosts file the person's ssh reads,
  the authorized_keys line (one key, fixed options), and two units per box: a socket on
  127.0.0.1/::1 only (Accept=yes) and the service that runs `sshd -i` as the box user inside the
  box's walls (the same kc.box_props() list as a chat);
- `ssh-pre <box>` (this file run as a program): its own root unit per connection
  (kapbox-<box>-sshpre@<connection>.service), which the connection's unit requires; outside the
  walls, with nothing of the connection. Cheap on purpose: a rate limit, a look that the box's
  units run (started when not), and the full self-check (outside check and one wallcheck) at most
  every CHECK_EVERY seconds, never per connection;
- openssh-server, when the computer has none: installed with every service start blocked
  (policy-rc.d exit 101), then its own ssh.socket and ssh.service masked, so nothing listens on
  port 22. A computer that already had an SSH server is never touched.

What the session may do is the box side's job: ssh-gate (kap_sshgate.py) runs every session's
command. Installed as /usr/local/libexec/kaptyorka/kap_sshhost.py and .../ssh-pre.
"""
import base64
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional

if __package__:
    from . import kapcommon as kc, kaproot as kr
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import kapcommon as kc
    import kaproot as kr

Refuse = kc.Refuse
PORT_LO, PORT_HI = 22100, 22999
SSHD = "/usr/sbin/sshd"
SFTP_SERVER = "/usr/lib/openssh/sftp-server"
GATE = kc.LIBEXEC + "/ssh-gate"
PRE = kc.LIBEXEC + "/ssh-pre"
STATE = kc.RUN + "/ssh"                          # <box>.state (rate, last check), <box>.last (last refusal)
SERVER_MARK = kc.ETC + "/ssh-server-by-kaptyorka"   # kaptyorka installed openssh-server here
POLICY_RC = "/usr/sbin/policy-rc.d"
HOST = "box"                                     # the name in the person's ~/.ssh/config
MAX_CONNECTIONS = 16
RATE_WINDOW, RATE_MAX = 60, 60                   # connections per minute per box, then refused
CHECK_EVERY = 600                                # the full self-check at most this often per box
B64_RX = re.compile(r"[A-Za-z0-9+/]{60,100}={0,2}")
COMMENT_RX = re.compile(r"[A-Za-z0-9 ._@+-]{0,100}")
ED25519_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"


# ---------------------------------------------------------------------------- names

def socket_unit(box: str) -> str:
    return f"kapbox-{kc.check_box(box)}-ssh.socket"


def service_unit(box: str) -> str:
    return f"kapbox-{kc.check_box(box)}-ssh@.service"


def pre_unit(box: str) -> str:
    return f"kapbox-{kc.check_box(box)}-sshpre@.service"


def files(box: str) -> Dict[str, str]:
    d = f"{kc.BOXES}/{kc.check_box(box)}"
    return {"port": f"{d}/ssh.port", "config": f"{d}/sshd_config", "keys": f"{d}/authorized_keys",
            "hostkey": f"{d}/ssh_host_ed25519_key", "known": f"{d}/ssh_known_hosts"}


def off_mark(box: str) -> str:
    """The person turned the host off (`kaptyorka ssh --remove`): the installer and `kaptyorka
    join` (hubchat-root ssh-key --auto) leave it off; `kaptyorka ssh` takes the mark away."""
    return f"{kc.BOXES}/{kc.check_box(box)}/ssh.off"


def alias(box: str) -> str:
    return f"kaptyorka-box-{kc.check_box(box)}"


# ---------------------------------------------------------------------------- the person's key

def parse_pub(line: str) -> str:
    """The base64 of one `ssh-ed25519 AAAA... [comment]` line, checked down to its bytes; Refuse
    for anything else (another key type, options, two lines)."""
    line = (line or "").strip()
    if "\n" in line or "\r" in line:
        raise Refuse("give exactly one public key line")
    parts = line.split(" ", 2)
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise Refuse("the key must be one ssh-ed25519 public key line (~/.ssh/kaptyorka_box.pub)")
    if not B64_RX.fullmatch(parts[1]) or (len(parts) == 3 and not COMMENT_RX.fullmatch(parts[2])):
        raise Refuse("that public key line is not well formed")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        raise Refuse("that public key line is not well formed")
    if len(blob) != len(ED25519_BLOB) + 32 or not blob.startswith(ED25519_BLOB):
        raise Refuse("that public key line is not an ed25519 key")
    return parts[1]


def authorized_line(b64: str, person: str) -> str:
    """The one line of authorized_keys: `restrict` (no pty, agent, X11, forwarding, user rc),
    then only local forwarding back on, to the box's own loopback, and only from loopback."""
    kc.check_person(person)
    if not B64_RX.fullmatch(b64):
        raise Refuse("bad key")
    return (f'restrict,port-forwarding,permitopen="127.0.0.1:*",permitopen="[::1]:*",'
            f'from="127.0.0.1,::1" ssh-ed25519 {b64} kaptyorka box {person}\n')


# ---------------------------------------------------------------------------- the files

def sshd_config(box: str, force: str = GATE) -> str:
    """The private sshd's settings. It runs as the box user (sshd -i, the connection from
    systemd), so it can only ever log in that user; every forwarding it does is in the box's own
    network namespace. ForceCommand: every session goes through the box-side gate (on macOS
    with its arguments, kap_mac_ssh.force_command)."""
    f = files(box)
    return f"""# kaptyorka (root-owned, read-only in the box): the SSH host `box`. sshd -i runs as {kc.box_user(box)}.
HostKey {f['hostkey']}
AllowUsers {kc.box_user(box)}
AuthorizedKeysFile {f['keys']}
AuthorizedPrincipalsFile none
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
HostbasedAuthentication no
GSSAPIAuthentication no
UsePAM no
PermitRootLogin no
PermitEmptyPasswords no
StrictModes yes
MaxAuthTries 3
LoginGraceTime 20
MaxSessions 10
ClientAliveInterval 30
ClientAliveCountMax 4
AllowTcpForwarding local
PermitOpen 127.0.0.1:* [::1]:*
AllowStreamLocalForwarding no
PermitListen none
GatewayPorts no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
AcceptEnv LANG LC_ALL
PermitTTY no
PrintMotd no
PrintLastLog no
Banner none
Compression no
UseDNS no
Subsystem sftp internal-sftp
ForceCommand {force}
LogLevel VERBOSE
"""


NO_SPECIFIERS = ("MemoryMax=", "MemoryHigh=", "CPUQuota=")   # systemd reads a `%` there as a percent sign


def unit_value(s: str) -> str:
    """One box_props() line for a unit file, where systemd-run's -p took it as it is: a `%` is
    a specifier sign in most settings (and `%%` an error in a percent value, measured), so one
    is allowed only where it is a percent."""
    if "\n" in s or ("%" in s and not s.startswith(NO_SPECIFIERS)):
        raise Refuse("bad unit value")
    return s


def has_ipv6_lo() -> bool:
    try:
        return any(ln.split()[0] == "0" * 31 + "1" for ln in open("/proc/net/if_inet6"))
    except (OSError, IndexError):
        return False


def socket_text(box: str, port: int, v6: bool) -> str:
    if not PORT_LO <= port <= PORT_HI:
        raise Refuse("bad port")
    listen = f"ListenStream=127.0.0.1:{port}\n" + (f"ListenStream=[::1]:{port}\n" if v6 else "")
    return f"""# kaptyorka: the SSH host `box` of the box {box}, on loopback only. Written by hubchat-root ssh-key.
[Unit]
Description=kaptyorka SSH host for the box {box}
Requires=kapbox-base@{box}.service
After=kapbox-base@{box}.service

[Socket]
{listen}BindIPv6Only=ipv6-only
Accept=yes
MaxConnections={MAX_CONNECTIONS}
# systemd's trigger limit (200 in 2 s by default) puts the socket in a failed state until it is
# restarted: any local user could shut the owner out for good. Off; MaxConnections and ssh-pre's
# rate limit (a minute) are the limits.
TriggerLimitIntervalSec=0
FreeBind=no

[Install]
WantedBy=sockets.target
"""


def pre_text(box: str) -> str:
    """ssh-pre for one connection: root, outside the walls, its own unit (an ExecStartPre=+ of
    the connection's unit still runs in that unit's empty root, measured on systemd 255), with no
    part of the connection: its standard input is /dev/null."""
    return f"""# kaptyorka: the checks before one SSH connection into the box {box}. Written by hubchat-root ssh-key.
[Unit]
Description=kaptyorka checks before an SSH connection into the box {box}
CollectMode=inactive-or-failed

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {PRE} {box}
StandardInput=null
StandardOutput=journal
TimeoutStartSec=120
"""


def service_text(person: str, box: str, runtime_max: str) -> str:
    """One SSH connection: sshd -i as the box user with the box's walls (the same list as a
    chat), after ssh-pre's unit for the same connection succeeded (Requires= and After=: a
    refusal there and sshd never starts)."""
    props = "\n".join(unit_value(p) for p in kc.box_props(person, box, runtime_max))
    relay = f" kaptyorka-relay-box@{box}.socket" if os.path.exists(f"{kr.SYSTEMD}/kaptyorka-relay-box@.socket") else ""
    pre = f"kapbox-{box}-sshpre@%i.service"
    return f"""# kaptyorka: one SSH connection into the box {box}. Written by hubchat-root ssh-key.
[Unit]
Description=kaptyorka SSH connection into the box {box}
Requires={pre} kapbox-base@{box}.service kaptyorka-egress@{box}.socket{relay}
After={pre} kapbox-base@{box}.service kaptyorka-egress@{box}.socket{relay}
CollectMode=inactive-or-failed

[Service]
ExecStart={SSHD} -i -e -f {files(box)['config']}
StandardInput=socket
StandardOutput=socket
SuccessExitStatus=255
StandardError=journal
{props}
"""


def known_line(box: str, pub: str) -> str:
    kt, b64 = pub.split()[:2]
    return f"{alias(box)} {kt} {b64}\n"


def pick_port(taken) -> int:
    """A free port of PORT_LO..PORT_HI: not in `taken` (other boxes' ports) and free to bind on
    127.0.0.1 now; systemd holds it from then on."""
    for port in range(PORT_LO, PORT_HI + 1):
        if port in taken:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    raise Refuse(f"no free port between {PORT_LO} and {PORT_HI} on 127.0.0.1")


def read_port(box: str) -> int:
    v = kr.read_text(files(box)["port"]).strip()
    return int(v) if v.isdigit() and PORT_LO <= int(v) <= PORT_HI else 0


# ---------------------------------------------------------------------------- openssh-server

def listening_22() -> List[str]:
    r = kr.run(["ss", "-Hltn", "sport = :22"], check=False)
    return sorted(ln.split()[3] for ln in r.stdout.splitlines() if len(ln.split()) > 3)


def ensure_server(say) -> None:
    """/usr/sbin/sshd for the box. When missing: apt installs openssh-server with every
    service start refused (policy-rc.d exit 101), then its ssh.socket and ssh.service are
    stopped and masked (only then: kaptyorka installed them). Afterwards nothing new may listen on
    port 22, or the package's units are stopped again and this refuses."""
    if os.path.exists(SSHD) and os.path.exists(SFTP_SERVER):
        if os.path.exists(SERVER_MARK):
            mask_system_ssh()
        return
    if not shutil.which("apt-get", path=kr.CLEAN_ENV["PATH"]):
        raise Refuse("this computer has no OpenSSH server program and no apt-get to install it: "
                     "install the package openssh-server with its service off, then run kaptyorka ssh again")
    before = listening_22()
    say("Installing the OpenSSH server program (its own service on port 22 stays off) ...")
    saved = POLICY_RC + ".kaptyorka-saved"   # a policy-rc.d already there (docker images have one): aside, then back
    if os.path.lexists(saved):
        raise Refuse(f"{saved} is left from an earlier run: put it back as {POLICY_RC} (or delete it), then "
                     "run kaptyorka ssh again")
    if os.path.lexists(POLICY_RC):
        os.rename(POLICY_RC, saved)
    try:
        kr.write_file(POLICY_RC, "#!/bin/sh\n# kaptyorka: no service starts while openssh-server installs\nexit 101\n",
                      0o755)
        kr.write_file(SERVER_MARK, "openssh-server was installed by kaptyorka ssh; its ssh.socket and ssh.service "
                                   "are masked\n", 0o644)
        env = dict(kr.CLEAN_ENV, DEBIAN_FRONTEND="noninteractive")
        r = kr.run(["apt-get", "install", "-y", "-q", "--no-install-recommends", "openssh-server"],
                   check=False, timeout=900, env=env)
        if r.returncode != 0:
            r = kr.run(["apt-get", "update", "-q"], check=False, timeout=600, env=env)
            r = kr.run(["apt-get", "install", "-y", "-q", "--no-install-recommends", "openssh-server"],
                       check=False, timeout=900, env=env)
        mask_system_ssh()
    finally:
        os.unlink(POLICY_RC)
        if os.path.lexists(saved):
            os.rename(saved, POLICY_RC)
    if r.returncode != 0 or not os.path.exists(SSHD):
        try:
            os.unlink(SERVER_MARK)
        except OSError:
            pass
        raise Refuse("installing openssh-server failed: " + kc.shown((r.stderr or r.stdout).strip()[-300:], 300))
    new = [a for a in listening_22() if a not in before]
    if new:
        mask_system_ssh()
        raise Refuse(f"after installing openssh-server something listens on port 22 ({', '.join(new)}); "
                     "it was stopped. Run kaptyorka ssh again; if this stays, tell your team admin")


def mask_system_ssh() -> None:
    """The package's own SSH server: stopped and masked. Only ever called when kaptyorka
    installed the package (SERVER_MARK)."""
    units = ["ssh.socket", "ssh.service"]
    kr.systemctl("disable", "--now", *units, check=False)
    kr.systemctl("mask", *units, check=False)


# ---------------------------------------------------------------------------- on and off

def enable(person: str, pub_line: str, say=kr.say) -> Dict[str, str]:
    """`kaptyorka ssh` (root half): the server program, the person's key, the files, the units,
    the socket on. The person's own ~/.ssh is never written here. Safe to rerun."""
    box = person
    kc.check_person(person)
    if not os.path.isdir(f"{kc.BOXES}/{box}"):
        raise Refuse("this account has no box yet: run the installer first")
    b64 = parse_pub(pub_line)
    home = kc.box_home(box)
    try:
        mine = open(f"{home}/.ssh/id_ed25519.pub").read().split()[1]
    except (OSError, IndexError):
        mine = ""
    if b64 == mine:
        raise Refuse("that is the box's own git key; kaptyorka ssh makes its own key ~/.ssh/kaptyorka_box")
    ensure_server(say)
    f = files(box)
    buid, bgid = kr.uid_of(kc.box_user(box)), kr.gid_of(kc.box_user(box))
    for d in kc.APP_DIRS:   # the app servers' folders (Orca), writable in the box
        kr.mkdir(f"{home}/{d}", 0o700, buid, bgid)
    if not os.path.exists(f["hostkey"]):
        tmp = f["hostkey"] + ".new"
        for p in (tmp, tmp + ".pub"):
            if os.path.lexists(p):
                os.unlink(p)
        kr.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", alias(box), "-f", tmp])
        os.replace(tmp + ".pub", f["hostkey"] + ".pub")
        os.replace(tmp, f["hostkey"])
    kr.write_file(f["known"], known_line(box, kr.read_text(f["hostkey"] + ".pub")), 0o644)
    kr.write_file(f["keys"], authorized_line(b64, person), 0o644)
    kr.write_file(f["config"], sshd_config(box), 0o644)
    port = read_port(box)
    if not port:
        taken = {read_port(b) for b in os.listdir(kc.BOXES) if kc.BOX_RX.fullmatch(b) and b != box}
        port = pick_port(taken)
        kr.write_file(f["port"], f"{port}\n", 0o644)
    write_units(person, box, port)
    kr.mkdir(STATE, 0o700)
    kr.systemctl("enable", "--now", socket_unit(box))
    return {"port": str(port), "user": kc.box_user(box), "alias": alias(box), "known": f["known"]}


def write_units(person: str, box: str, port: int) -> None:
    """The two units (at `kaptyorka ssh` and at every install and repair, with that release's
    walls), and the host key's owner: sshd -i runs as the box user and reads it through the group;
    root-owned and not writable by others, as the self-check wants every file in the box's folder
    (sshd itself objects only to an open key its own user owns)."""
    key = files(box)["hostkey"]
    if os.path.exists(key):
        os.chown(key, 0, kr.gid_of(kc.box_user(box)))
        os.chmod(key, 0o640)
    kr.write_file(f"{kr.SYSTEMD}/{socket_unit(box)}", socket_text(box, port, has_ipv6_lo()), 0o644)
    kr.write_file(f"{kr.SYSTEMD}/{pre_unit(box)}", pre_text(box), 0o644)
    kr.write_file(f"{kr.SYSTEMD}/{service_unit(box)}", service_text(person, box, kr.runtime_max()), 0o644)
    kr.systemctl("daemon-reload")


def disable(box: str) -> bool:
    """`kaptyorka ssh --remove` (root half), also on leave: the socket off, every connection
    ended, the units and the box's SSH files gone. The package stays (masked if ours). Whether
    anything was on."""
    kc.check_box(box)
    was = os.path.exists(f"{kr.SYSTEMD}/{socket_unit(box)}")
    kr.systemctl("disable", "--now", socket_unit(box), check=False)
    kr.systemctl("stop", f"kapbox-{box}-ssh@*.service", check=False)
    for p in (f"{kr.SYSTEMD}/{socket_unit(box)}", f"{kr.SYSTEMD}/{service_unit(box)}", f"{kr.SYSTEMD}/{pre_unit(box)}",
              *files(box).values(), files(box)["hostkey"] + ".pub", f"{STATE}/{box}.state", f"{STATE}/{box}.last"):
        if os.path.lexists(p):
            os.unlink(p)
    if was:
        kr.systemctl("daemon-reload", check=False)
        kr.systemctl("reset-failed", f"kapbox-{box}-ssh@*.service", f"kapbox-{box}-sshpre@*.service", check=False)
    return was


def status_line(box: str) -> str:
    port = read_port(box)
    if not port or not kr.is_active(socket_unit(box)):
        return f"SSH host {HOST}: off (kaptyorka ssh turns it on)"
    last = kr.read_text(f"{STATE}/{box}.last", 4096).strip()
    return f"SSH host {HOST}: on (127.0.0.1:{port})" + (f"; last refused: {kc.shown(last, 160)}" if last else "")


# ---------------------------------------------------------------------------- ssh-pre (each connection)

def rate_ok(times: List[float], now: float, window: float = RATE_WINDOW, most: int = RATE_MAX) -> List[float]:
    """The connection times kept for the rate limit, now included; Refuse when there were
    already `most` in the window."""
    kept = [t for t in times if isinstance(t, (int, float)) and now - window < t <= now]
    if len(kept) >= most:
        raise Refuse(f"more than {most} SSH connections in {window} seconds; wait a minute")
    return kept + [now]


def check_due(state: dict, now: float, every: float = CHECK_EVERY) -> bool:
    t = state.get("checked", 0)
    return not isinstance(t, (int, float)) or not state.get("ok") or now - t >= every or t > now


def units_running(box: str) -> bool:
    """The quick look: the box's namespace and its forwarder's door exist (no program started for
    those), and the helper unit is active."""
    return (os.path.exists(f"/run/netns/kapbox-{box}") and os.path.exists(f"{kc.RUNBOX}/{box}/pub/egress.sock")
            and kr.is_active(f"kapbox-{box}-helper.service"))


def full_check(person: str, box: str) -> str:
    """The self-check as at a chat's start, minus the per-folder repair: the outside half, then
    one wallcheck in a unit with the box's walls. '' when all is well."""
    problems = kr.outside_check(person, sorted({box, person}))
    if problems:
        return "self-check: " + "; ".join(problems)
    r = kr.run(["systemd-run", "--quiet", "--collect", "--pipe", "--wait", "--expand-environment=no",
                f"--working-directory={kc.view_root(person)}", *kr.props_args(person, box), "--",
                kc.WALLCHECK, "--box", box, "--person", person, "--addrs", ",".join(kr.host_addrs()),
                "--canaries", ",".join(kr.shared_canaries()), "--", "/bin/true"],
               check=False, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        return "wallcheck: " + " ".join((r.stderr or r.stdout).split())[:300]
    return ""


def pre(box: str, now: Optional[float] = None) -> None:
    """ssh-pre: Refuse closes the connection before sshd starts; the reason goes to
    STATE/<box>.last for `kaptyorka list`."""
    kc.check_box(box)
    if kc.unfinished_install():
        raise Refuse(kc.unfinished_install())
    person = kr.box_owner(box).split("\n")[0]
    kc.check_person(person)
    if not read_port(box):
        raise Refuse("the SSH host is off (kaptyorka ssh)")
    kr.mkdir(STATE, 0o700)
    now = time.time() if now is None else now
    fd = os.open(f"{STATE}/{box}.state", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            state = json.loads(f.read(65536) or "{}")
            state = state if isinstance(state, dict) else {}
        except ValueError:
            state = {}
        try:
            state["times"] = rate_ok(state.get("times") or [], now)
            if not units_running(box):
                kr.ensure_box_running(box)
                kr.start_helper(person, box)
            if check_due(state, now):
                why = full_check(person, box)
                state.update(checked=now, ok=not why)
                if why:
                    raise Refuse(why)
        finally:
            f.seek(0)
            f.truncate()
            f.write(json.dumps(state))


def pre_main(argv) -> int:
    box = argv[0] if len(argv) == 1 else ""
    try:
        if not kc.BOX_RX.fullmatch(box):
            raise Refuse("usage: ssh-pre <box>")
        pre(box)
        return 0
    except (Refuse, OSError, subprocess.SubprocessError) as e:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
        print(kc.term(f"ssh-pre: {line}"), file=sys.stderr)
        try:
            if kc.BOX_RX.fullmatch(box):
                kr.write_file(f"{STATE}/{box}.last", line + "\n", 0o644)
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(pre_main(sys.argv[1:]))
