#!/usr/bin/python3 -I
"""`kaptyorka ssh` (the person's half; docs/superpowers/specs/2026-12-14-box-ssh-host.md, 2):
runs as the person, never as root, so root never writes in the person's home.

  kaptyorka ssh            the key ~/.ssh/kaptyorka_box (ed25519, no passphrase: apps reconnect
                           without a prompt) if missing; root registers its public half and turns
                           the SSH host on (sudo -n hubchat-root ssh-key, the key on standard
                           input); then a marked `Host box` block at the top of ~/.ssh/config
  kaptyorka ssh --remove   root turns it off (hubchat-root ssh-off); the block goes; the key stays
  kaptyorka ssh --drop-config   only the block goes (`kaptyorka leave` runs it before the uninstall)
  kap_sshconf.py --auto    what `kaptyorka ssh` does, run as the person by the installer and by
                           `kaptyorka join`: one line when it set the host up, nothing on a rerun
                           or after `kaptyorka ssh --remove` (root keeps that choice), one warning
                           line and exit 0 on any failure (the install goes on)

~/.ssh/config: the block goes first, as ssh takes the first value it finds (a later `Host *` with
ForwardAgent yes cannot win), and ends with `Host *`, so lines that were at the top of the file
stay global. Only the block is replaced on a rerun; a backup config.kaptyorka-bak is made once.
A config that is a symlink (a dotfiles manager) is never written: the block is printed instead.
Installed as /usr/local/libexec/kaptyorka/kap_sshconf.py. Standard library only.
"""
import os
import pwd
import re
import stat
import subprocess
import sys
from typing import Dict, Optional

LIBEXEC = "/usr/local/libexec/kaptyorka"
BOXES = "/etc/kaptyorka/boxes"
KEY = "kaptyorka_box"
HOST = "box"
BEGIN = "# kaptyorka box begin (written by `kaptyorka ssh`; `kaptyorka ssh --remove` takes it out)"
END = "# kaptyorka box end"
INFO_RX = re.compile(r"KAPTYORKA-SSH port=(\d{5}) user=(kap-[a-z0-9_-]{1,28}) alias=([a-z0-9_-]{1,60}) "
                     r"known=((?:/private)?/etc/kaptyorka/boxes/[a-z0-9_-]{1,28}/ssh_known_hosts)")
MAC_TEST = "/private/etc/kaptyorka/mac-ssh-test"   # root's file, made only by the Mac CI: the host is off on a Mac without it
TEAM_VIEW = "/Users/Shared/kaptyorka" if sys.platform == "darwin" else "/srv/team"


class Refuse(Exception):
    pass


def block(port: int, user: str, alias: str, known: str) -> str:
    return "\n".join([
        BEGIN,
        f"Host {HOST}",
        "  HostName 127.0.0.1",
        f"  Port {port}",
        f"  User {user}",
        f"  IdentityFile ~/.ssh/{KEY}",
        "  IdentitiesOnly yes",
        "  IdentityAgent none",
        f"  HostKeyAlias {alias}",
        f"  UserKnownHostsFile {known}",
        "  StrictHostKeyChecking yes",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  ForwardX11Trusted no",
        "  PermitRemoteOpen none",
        "  PermitLocalCommand no",
        "Host *",
        END,
    ]) + "\n"


def strip_block(text: str) -> str:
    """text without kaptyorka's block (every one, if there were several)."""
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        s = line.rstrip("\r\n")
        if s.startswith("# kaptyorka box begin"):
            skip = True
            continue
        if skip and s == END:
            skip = False
            continue
        if not skip:
            out.append(line)
    return "".join(out)


def ssh_dir(home: str, make: bool) -> Optional[int]:
    """~/.ssh opened without following a link (made 0700 when asked); None when it is missing."""
    path = os.path.join(home, ".ssh")
    if make:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refuse(f"{path} is not a plain folder (a symlink?); kaptyorka does not write through a link")


def read_config(dfd: int):
    """(text, mode) of ~/.ssh/config, ("", None) when there is none; Refuse for a symlink or
    anything but a plain file."""
    try:
        st = os.stat("config", dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return "", None
    if stat.S_ISLNK(st.st_mode):
        raise Refuse("~/.ssh/config is a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise Refuse("~/.ssh/config is not a plain file")
    fd = os.open("config", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    with os.fdopen(fd, "rb") as f:
        raw = f.read(4 << 20)
    try:
        return raw.decode("utf-8"), stat.S_IMODE(st.st_mode)
    except UnicodeDecodeError:
        raise Refuse("~/.ssh/config is not UTF-8 text; add the lines yourself")


def write_config(dfd: int, text: str, mode: Optional[int], old: str) -> None:
    if mode is not None and old and not _exists(dfd, "config.kaptyorka-bak"):
        _write(dfd, "config.kaptyorka-bak", old, 0o600)
    _write(dfd, "config", text, 0o600 if mode is None else mode)


def _exists(dfd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _write(dfd: int, name: str, text: str, mode: int) -> None:
    tmp = f".{name}.kaptyorka-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise


def put_block(home: str, info: Dict[str, str]) -> str:
    """The block at the top of ~/.ssh/config; 'written', 'unchanged'. Refuse (with the block in
    the message) when the file cannot be written safely."""
    blk = block(int(info["port"]), info["user"], info["alias"], info["known"])
    dfd = ssh_dir(home, make=True)
    try:
        try:
            old, mode = read_config(dfd)
        except Refuse as e:
            raise Refuse(f"{e}: kaptyorka does not write it. Put these lines at the top of the real file "
                         f"yourself:\n{blk}")
        new = blk + strip_block(old)
        if new == old:
            return "unchanged"
        write_config(dfd, new, mode, old)
        return "written"
    finally:
        os.close(dfd)


def drop_block(home: str) -> str:
    dfd = ssh_dir(home, make=False)
    if dfd is None:
        return "none"
    try:
        old, mode = read_config(dfd)
        new = strip_block(old)
        if new == old:
            return "none"
        write_config(dfd, new, mode, old)
        return "removed"
    finally:
        os.close(dfd)


def make_key(home: str, run=subprocess.run) -> str:
    """~/.ssh/kaptyorka_box (made when missing); its public line."""
    dfd = ssh_dir(home, make=True)
    try:
        if not _exists(dfd, KEY):
            if _exists(dfd, KEY + ".pub"):
                os.unlink(KEY + ".pub", dir_fd=dfd)
            try:
                r = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "kaptyorka box",
                         "-f", os.path.join(home, ".ssh", KEY)], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            except OSError:
                raise Refuse("ssh-keygen is missing (the package openssh-client)")
            if r.returncode != 0:
                raise Refuse("ssh-keygen failed: " + (r.stderr or r.stdout).strip()[:200])
        try:
            st = os.stat(KEY + ".pub", dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            raise Refuse(f"~/.ssh/{KEY}.pub is missing: delete ~/.ssh/{KEY} and run kaptyorka ssh again (a new key)")
        if not stat.S_ISREG(st.st_mode):
            raise Refuse(f"~/.ssh/{KEY}.pub is not a plain file")
        fd = os.open(KEY + ".pub", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        with os.fdopen(fd) as f:
            return f.read(4096).strip()
    finally:
        os.close(dfd)


def parse_info(out: str) -> Dict[str, str]:
    """The root half's answer; {} when it kept the host off (auto, after `kaptyorka ssh --remove`)."""
    for line in out.splitlines():
        if line.strip() == OFF_ANSWER:
            return {}
        m = INFO_RX.fullmatch(line.strip())
        if m:
            return dict(zip(("port", "user", "alias", "known"), m.groups()))
    raise Refuse("the root half gave no answer")


def root(cmd: str, stdin: str = "", run=subprocess.run, quiet: bool = False):
    args = cmd.split()
    try:
        r = run(["sudo", "-n", f"{LIBEXEC}/hubchat-root", *args], input=stdin, capture_output=True, text=True)
    except OSError:
        raise Refuse("sudo is missing")
    if r.returncode != 0:
        raise Refuse((r.stderr.strip() or r.stdout.strip() or f"hubchat-root {cmd} failed").replace("kaptyorka: ", "", 1))
    for line in r.stdout.splitlines():
        if line and not line.startswith("KAPTYORKA-SSH") and not quiet:
            print(line)
    return r.stdout


AUTO_LINE = "Apps (Orca, Codex): add SSH host  box"
OFF_ANSWER = "KAPTYORKA-SSH off"


def auto(home: str, person: str, run=None) -> str:
    """The installer's and `kaptyorka join`'s step: AUTO_LINE when the host was set up or its
    block changed, '' when all was already so or the person turned it off; Refuse on a failure.
    A ~/.ssh/config that cannot be written is found before root turns anything on. The off mark
    is looked at here only to make no key for nothing; root decides (hubchat-root ssh-key --auto)."""
    if os.path.exists(f"{BOXES}/{person}/ssh.off"):
        return ""
    run = run or subprocess.run
    dfd = ssh_dir(home, make=False)
    if dfd is not None:
        try:
            read_config(dfd)
        finally:
            os.close(dfd)
    pub = make_key(home, run=run)
    info = parse_info(root("ssh-key --auto", pub + "\n", run=run, quiet=True))
    if not info:
        return ""
    return AUTO_LINE if put_block(home, info) == "written" else ""


DONE = ("SSH host `box` is on: in Orca and in the Codex app, add the SSH host  box  and open {view}/{person}/<folder>.",
        "In Orca's settings for host box turn OFF: terminal OSC 52 clipboard (terminalAllowOsc52Clipboard)",
        "and \"Allow this host to control Orca browser tabs\" (allowRemoteCliControl).",
        "Not allowed: Claude desktop, VS Code and Cursor. Undo: kaptyorka ssh --remove")


def main(argv) -> int:
    try:
        if sys.platform == "darwin" and not os.path.exists(MAC_TEST):
            raise Refuse("kaptyorka ssh: not on macOS yet")
        if os.geteuid() == 0:
            raise Refuse("run kaptyorka ssh as yourself, not as root")
        me = pwd.getpwuid(os.getuid())
        home = me.pw_dir
        if argv == ["--auto"]:
            try:
                line = auto(home, me.pw_name)
            except (Refuse, OSError, subprocess.SubprocessError) as e:
                why = " ".join(str(e).split("\n")[0].split())[:200]
                print(f"warning: the SSH host box was not set up ({why}); later:  kaptyorka ssh", file=sys.stderr)
                return 0
            if line:
                print(line)
            return 0
        if argv == ["--remove"]:
            root("ssh-off")
            got = drop_block(home)
            print("SSH host `box` is off" + (" and its lines are out of ~/.ssh/config." if got == "removed" else ".")
                  + f" Your key ~/.ssh/{KEY} was kept.")
            return 0
        if argv == ["--drop-config"]:
            if drop_block(home) == "removed":
                print("The SSH host `box` lines are out of ~/.ssh/config.")
            return 0
        if argv:
            raise Refuse("usage: kaptyorka ssh [--remove]")
        pub = make_key(home)
        info = parse_info(root("ssh-key", pub + "\n"))
        put_block(home, info)
        for line in DONE:
            print(line.format(person=me.pw_name, view=TEAM_VIEW))
        return 0
    except Refuse as e:
        msg = str(e)
        print(msg if msg.startswith("kaptyorka") else f"kaptyorka: {msg}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
