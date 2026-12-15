#!/usr/bin/python3 -I
"""The box as SSH host `box` on macOS (docs/superpowers/specs/2026-12-14-box-ssh-host.md, 12;
TEST VERSION). Root's half; the person's half is kap_sshconf.py, the box's is ssh-gate, as on Linux.

- A LaunchDaemon com.kaptyorka.ssh.<box> with inetdCompatibility: launchd holds the port on
  127.0.0.1 and ::1 only (picked once from 22100-22999, kept in boxes/<box>/ssh.port) and starts
  `kap_mac_daemon.py ssh <box>` as root for each connection, the connection on its standard input
  and output. Remote Login (Apple's own sshd on port 22) is left as the person set it.
- That root step (`step`) never reads or writes the connection: a rate limit, a quick look that
  the box's daemons and helper run (started when not), the full self-check at most every
  CHECK_EVERY seconds; then it becomes the box user (its groups, its ids) and execs Apple's
  `sshd -i` under the box's own Seatbelt profile (kap_mac.box_profile), with the same sshd_config,
  gate and tool shims as on Linux.
- The wall for forwarding: the box has no loopback of its own here, so sshd's `-L` connects run
  as the box user inside the box profile, which reaches on loopback only the box's forwarder and
  its OpenCode port, and pf drops every other TCP/UDP packet of the box user. Nothing on loopback
  is opened for SSH.

Installed as /usr/local/libexec/kaptyorka/kap_mac_ssh.py. Standard library only.
"""
import fcntl
import json
import os
import plistlib
import pwd
import stat as st
import subprocess
import sys
import time
from typing import Dict, Optional

if __package__:
    from . import kap_mac as km, kap_sshhost as sh, kapcommon as kc, kaproot as kr
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import kap_mac as km
    import kap_sshhost as sh
    import kapcommon as kc
    import kaproot as kr

Refuse = kc.Refuse
SSHD = "/usr/sbin/sshd"
SFTP_SERVER = "/usr/libexec/sftp-server"
KEYGEN = "/usr/bin/ssh-keygen"
STATE = km.RUN + "/ssh"                  # <box>.state (rate, last check), <box>.last (last refusal)
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def name(box: str) -> str:
    return f"ssh.{kc.check_box(box)}"


def log_path(box: str) -> str:
    return f"{km.LOGS}/{name(box)}.log"


# ---------------------------------------------------------------------------- pure parts

def plist(py: str, box: str, port: int) -> bytes:
    """The LaunchDaemon: launchd listens on 127.0.0.1:<port> and [::1]:<port> only and starts the
    root step per connection (inetdCompatibility, Wait false: the connection is its stdin and
    stdout). Its stderr goes to the log, never to the connection. No RunAtLoad: nothing runs
    until someone connects."""
    if not km.PY_RX.fullmatch(py):
        raise Refuse("bad python path")
    if not sh.PORT_LO <= int(port) <= sh.PORT_HI:
        raise Refuse("bad port")
    listen = [{"SockNodeName": addr, "SockServiceName": str(int(port)), "SockType": "stream", "SockFamily": fam}
              for addr, fam in (("127.0.0.1", "IPv4"), ("::1", "IPv6"))]
    d = {"Label": km.label(name(box)), "ProgramArguments": [py, "-I", km.DAEMON, "ssh", box],
         "inetdCompatibility": {"Wait": False}, "Sockets": {"Listeners": listen},
         "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8"},
         "StandardErrorPath": log_path(box), "ProcessType": "Background", "Umask": 0o077}
    return plistlib.dumps(d, sort_keys=True)


def force_command(py: str, box: str, proxy_port: int) -> str:
    """sshd's ForceCommand: the gate under kaptyorka's Python, told the box's forwarder port and
    temp folder (sshd gives a session no environment of its own)."""
    if not km.PY_RX.fullmatch(py) or not 1024 < int(proxy_port) < 65536:
        raise Refuse("bad gate arguments")
    return f"{py} -I {sh.GATE} --mac {int(proxy_port)} {km.box_tmp(box)}"


def sshd_config(py: str, box: str, proxy_port: int) -> str:
    """Linux's sshd_config (kap_sshhost.sshd_config) with the gate's macOS command line."""
    return sh.sshd_config(box, force_command(py, box, proxy_port))


def handover_env(box: str) -> Dict[str, str]:
    u = kc.box_user(box)
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": kc.box_home(box), "USER": u, "LOGNAME": u,
            "SHELL": "/bin/zsh", "LANG": "en_US.UTF-8", "TMPDIR": km.box_tmp(box) + "/"}


def sshd_argv(box: str, profile: str) -> list:
    return [SANDBOX_EXEC, "-f", profile, SSHD, "-i", "-e", "-f", sh.files(box)["config"]]


# ---------------------------------------------------------------------------- on and off (root)

def write_files(person: str, box: str, py: str, port: int) -> None:
    """The config (it names this Mac's Python) and the LaunchDaemon, at `kaptyorka ssh` and at
    every install and repair while the host is on; the host key's owner (sshd reads it through the
    box's group; root-owned, as the self-check wants every file in the box's folder)."""
    f = sh.files(box)
    kr.write_file(f["config"], sshd_config(py, box, km.proxy_port(box)), 0o644)
    if os.path.exists(f["hostkey"]):
        os.chown(f["hostkey"], 0, kr.gid_of(kc.box_user(box)))
        os.chmod(f["hostkey"], 0o640)
    km.load_daemon(name(box), plist(py, box, port))


def enable(person: str, pub_line: str) -> Dict[str, str]:
    box = person
    kc.check_person(person)
    if not os.path.isdir(f"{kc.BOXES}/{box}"):
        raise Refuse("this account has no box yet: run the installer first")
    b64 = sh.parse_pub(pub_line)
    home = kc.box_home(box)
    try:
        mine = open(f"{home}/.ssh/id_ed25519.pub").read().split()[1]
    except (OSError, IndexError):
        mine = ""
    if b64 == mine:
        raise Refuse("that is the box's own git key; kaptyorka ssh makes its own key ~/.ssh/kaptyorka_box")
    for p in (SSHD, SFTP_SERVER, KEYGEN):
        if not os.path.exists(p):
            raise Refuse(f"this Mac has no {p}")
    py = km.python()
    if not py:
        raise Refuse(f"{km.PYTHON_FILE} names no Python (run the installer's repair)")
    f = sh.files(box)
    buid, bgid = kr.uid_of(kc.box_user(box)), kr.gid_of(kc.box_user(box))
    for d in kc.APP_DIRS:   # the app servers' folders (Orca), writable in the box (kap_mac.box_profile)
        kr.mkdir(f"{home}/{d}", 0o700, buid, bgid)
    if not os.path.exists(f["hostkey"]):
        tmp = f["hostkey"] + ".new"
        for p in (tmp, tmp + ".pub"):
            if os.path.lexists(p):
                os.unlink(p)
        km.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", sh.alias(box), "-f", tmp])
        os.replace(tmp + ".pub", f["hostkey"] + ".pub")
        os.replace(tmp, f["hostkey"])
    kr.write_file(f["known"], sh.known_line(box, kr.read_text(f["hostkey"] + ".pub")), 0o644)
    kr.write_file(f["keys"], sh.authorized_line(b64, person), 0o644)
    port = sh.read_port(box)
    if not port:
        taken = {sh.read_port(b) for b in km.boxes() if b != box}
        port = sh.pick_port(taken)
        kr.write_file(f["port"], f"{port}\n", 0o644)
    kr.mkdir(STATE, 0o700)
    write_files(person, box, py, port)
    return {"port": str(port), "user": kc.box_user(box), "alias": sh.alias(box), "known": f["known"]}


def refresh(person: str, box: str, py: str) -> None:
    """At install and repair: the config and the daemon written again while the host is on."""
    port = sh.read_port(box)
    if port and os.path.exists(sh.files(box)["keys"]):
        write_files(person, box, py, port)


def disable(box: str) -> bool:
    """The daemon out (no new connection), the box's sshd processes ended, the box's SSH files gone."""
    kc.check_box(box)
    was = os.path.exists(km.plist_path(name(box)))
    km.unload_daemon(name(box))
    try:
        uid = pwd.getpwnam(kc.box_user(box)).pw_uid
        km.run(["/usr/bin/pkill", "-KILL", "-U", str(uid), "sshd"], check=False)
    except KeyError:
        pass
    for p in (*sh.files(box).values(), sh.files(box)["hostkey"] + ".pub", f"{STATE}/{box}.state",
              f"{STATE}/{box}.last"):
        if os.path.lexists(p):
            os.unlink(p)
    return was


def is_on(box: str) -> bool:
    return bool(sh.read_port(box)) and os.path.exists(km.plist_path(name(box))) and \
        km.launchctl("print", f"system/{km.label(name(box))}").returncode == 0


def status_line(box: str) -> str:
    if not is_on(box):
        return f"SSH host {sh.HOST}: off (kaptyorka ssh turns it on)"
    last = kr.read_text(f"{STATE}/{box}.last", 4096).strip()
    return f"SSH host {sh.HOST}: on (127.0.0.1:{sh.read_port(box)})" + \
        (f"; last refused: {kc.shown(last, 160)}" if last else "")


# ---------------------------------------------------------------------------- the root step (each connection)

def quick_ok(box: str) -> bool:
    return all(km.daemon_state(n)["state"] == "running" for n in ("relay", f"egress.{box}"))


def full_check(person: str, box: str) -> str:
    """The outside check, then one wallcheck in the box profile (as the installer's self-check).
    '' when all is well. Nothing of the connection reaches it."""
    problems = km.outside_check(person, box)
    if problems:
        return "self-check: " + "; ".join(problems)
    p = km.popen_box(person, box, ["/usr/bin/true"], km.team_path(person, kc.MEMORY), stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
    km.end_session(p.pid)
    if p.returncode != 0:
        return "wallcheck: " + " ".join((err or out).split())[:300]
    return ""


def pre(box: str, now: Optional[float] = None) -> str:
    """Refuse when the connection must not go on; else the person."""
    kc.check_box(box)
    if kc.unfinished_install():
        raise Refuse(kc.unfinished_install())
    person = kr.box_owner(box).split("\n")[0]
    kc.check_person(person)
    if not sh.read_port(box):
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
            state["times"] = sh.rate_ok(state.get("times") or [], now)
            if not quick_ok(box):
                km.repair_before_start(person, box)
            km.start_helper(person, box)   # the token holder the claude door sits on; nothing when it runs
            if sh.check_due(state, now):
                why = full_check(person, box)
                state.update(checked=now, ok=not why)
                if why:
                    raise Refuse(why)
        finally:
            f.seek(0)
            f.truncate()
            f.write(json.dumps(state))
    return person


def keep_off_connection(box: str) -> None:
    """The connection is descriptors 0 and 1 (launchd's inetd way). Descriptor 2 must be the log:
    if launchd put the connection there too, the log takes its place, unread and unwritten."""
    try:
        if st.S_ISSOCK(os.fstat(2).st_mode):
            where = log_path(box) if kc.BOX_RX.fullmatch(box) else os.devnull
            fd = os.open(where, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            os.dup2(fd, 2)
            os.close(fd)
    except (OSError, Refuse):
        os.dup2(os.open(os.devnull, os.O_WRONLY), 2)


def handover(person: str, box: str) -> None:
    """Become the box user (its own group first, then the share group: macOS keeps the effective
    group in the list's first place, kap_mac.popen_box) and exec sshd -i in the box profile."""
    profile = km.write_profile(person, box)
    uid, gid, sgid = km.ids(box)
    os.setgroups([gid, sgid])
    os.setgid(gid)
    os.setuid(uid)
    if os.getuid() == 0 or os.geteuid() == 0:
        raise SystemExit("kap_mac_ssh: could not drop root")
    os.umask(0o007)
    try:
        os.chdir(kc.box_home(box))
    except OSError:
        os.chdir("/")
    os.execve(SANDBOX_EXEC, sshd_argv(box, profile), handover_env(box))


def step(box: str) -> int:
    """kap_mac_daemon.py ssh <box>, one per connection."""
    keep_off_connection(box)
    try:
        if not kc.BOX_RX.fullmatch(box):
            raise Refuse("usage: kap_mac_daemon.py ssh <box>")
        person = pre(box)
    except (Refuse, OSError, subprocess.SubprocessError, KeyError) as e:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
        print(kc.term(f"ssh: {line}"), file=sys.stderr, flush=True)
        try:
            if kc.BOX_RX.fullmatch(box):
                kr.write_file(f"{STATE}/{box}.last", line + "\n", 0o644)
        except OSError:
            pass
        return 1
    handover(person, box)
    return 1
