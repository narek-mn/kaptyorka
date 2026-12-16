"""The box as SSH host `box` (docs/superpowers/specs/2026-12-14-box-ssh-host.md), the parts that
need no root: the server's files and units as text, the person's key line, the rate limit, the
box-side per-app gate, the person's ~/.ssh/config writer, and the box helper's claude door with
a stand-in for box-exec. The real sshd, ssh client and walls run in tests/secure/slice-ssh.sh."""
import base64
import json
import os
import socket
import stat
import subprocess
import sys
import threading

import pytest

from kaptyorka.secure import kapcommon as kc
from kaptyorka.secure import kap_helper as hp
from kaptyorka.secure import kap_sshconf as sc
from kaptyorka.secure import kap_sshgate as gate
from kaptyorka.secure import kap_sshhost as sh
from kaptyorka.secure import kap_setup as setup

@pytest.fixture(autouse=True)
def no_real_person_or_root(tmp_path, monkeypatch):
    """Never the real home or the real root program: main() of kap_sshconf sees a stand-in person
    in a temp home, and its sudo names a program that does not exist."""
    monkeypatch.setattr(sc.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(tmp_path), "pw_name": "alice"})())
    monkeypatch.setattr(sc, "LIBEXEC", "/nonexistent/kaptyorka-test")
    monkeypatch.setattr(sc, "BOXES", str(tmp_path / "no-boxes"))


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux box")
PUB_B64 = base64.b64encode(sh.ED25519_BLOB + bytes(range(32))).decode()
PUB = f"ssh-ed25519 {PUB_B64} kaptyorka box"


# ---------------------------------------------------------------------------- server files

@pytest.mark.skipif(sys.platform != "linux", reason="the box SSH host is Linux only (macOS paths differ)")
def test_sshd_config_denies_everything_but_local_forwarding_to_the_box_loopback():
    text = sh.sshd_config("alice")
    lines = {ln.split(" ", 1)[0]: ln.split(" ", 1)[1] for ln in text.splitlines() if ln and not ln.startswith("#")}
    want = {"AllowTcpForwarding": "local", "PermitOpen": "127.0.0.1:* [::1]:*", "PermitListen": "none",
            "AllowStreamLocalForwarding": "no", "AllowAgentForwarding": "no", "X11Forwarding": "no",
            "PermitTunnel": "no", "PermitUserRC": "no", "PermitUserEnvironment": "no", "GatewayPorts": "no",
            "PermitTTY": "no", "UsePAM": "no", "AuthenticationMethods": "publickey", "PasswordAuthentication": "no",
            "KbdInteractiveAuthentication": "no", "AllowUsers": "kap-alice", "PermitRootLogin": "no",
            "ForceCommand": "/usr/local/libexec/kaptyorka/ssh-gate", "Subsystem": "sftp internal-sftp",
            "AuthorizedKeysFile": "/etc/kaptyorka/boxes/alice/authorized_keys",
            "HostKey": "/etc/kaptyorka/boxes/alice/ssh_host_ed25519_key", "AcceptEnv": "LANG LC_ALL"}
    for k, v in want.items():
        assert lines.get(k) == v, k
    assert "localhost" not in lines["PermitOpen"]


def test_socket_listens_on_loopback_only_in_the_hosts_namespace():
    text = sh.socket_text("alice", 22417, v6=True)
    listens = [ln for ln in text.splitlines() if ln.startswith("Listen")]
    assert listens == ["ListenStream=127.0.0.1:22417", "ListenStream=[::1]:22417"]
    assert "Accept=yes" in text and f"MaxConnections={sh.MAX_CONNECTIONS}" in text
    assert "\nTriggerLimitIntervalSec=0\n" in text   # a burst must not fail the socket for good
    assert "NetworkNamespacePath" not in text
    assert "[::1]" not in sh.socket_text("alice", 22417, v6=False)
    with pytest.raises(kc.Refuse):
        sh.socket_text("alice", 22, v6=False)


@pytest.mark.skipif(sys.platform != "linux", reason="the box SSH host is Linux only (macOS paths differ)")
def test_service_runs_sshd_as_the_box_with_the_chat_walls(monkeypatch):
    monkeypatch.setattr(sh.os.path, "exists", lambda p: True)
    text = sh.service_text("alice", "alice", "7d")
    assert "Requires=kapbox-alice-sshpre@%i.service " in text and "After=kapbox-alice-sshpre@%i.service " in text
    assert "ExecStartPre" not in text
    assert "ExecStart=/usr/sbin/sshd -i -e -f /etc/kaptyorka/boxes/alice/sshd_config" in text
    assert "StandardInput=socket\nStandardOutput=socket\nSuccessExitStatus=255\n" in text   # sshd -i at a normal end
    body = text.split("StandardError=journal\n", 1)[1].splitlines()
    assert body == kc.box_props("alice", "alice", "7d")
    assert "User=kap-alice" in body and "NetworkNamespacePath=/run/netns/kapbox-alice" in body
    assert "MemoryMax=75%" in body                       # a percent there, not a specifier (measured)
    assert "kaptyorka-relay-box@alice.socket" in text
    assert "ReadWritePaths=-/var/lib/kap-team/kap-alice/home/.orca-remote" in body
    with pytest.raises(kc.Refuse):
        sh.unit_value("BindPaths=/x%i")


def test_pre_unit_is_roots_and_gets_nothing_of_the_connection():
    text = sh.pre_text("alice")
    assert "ExecStart=/usr/bin/python3 -I /usr/local/libexec/kaptyorka/ssh-pre alice" in text
    assert "StandardInput=null" in text and "Type=oneshot" in text
    assert "User=" not in text and "socket" not in text.split("[Service]")[1]


def test_key_line_parsing_is_strict():
    assert sh.parse_pub(PUB) == PUB_B64
    assert sh.parse_pub(f"ssh-ed25519 {PUB_B64}\n") == PUB_B64
    bad = [f"ssh-rsa {PUB_B64}", f'command="x" ssh-ed25519 {PUB_B64}', f"ssh-ed25519 {PUB_B64}\nssh-ed25519 {PUB_B64}",
           "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x07ssh-rsa" + bytes(40)).decode(),
           f"ssh-ed25519 {PUB_B64} a\"b", "", "ssh-ed25519"]
    for line in bad:
        with pytest.raises(kc.Refuse):
            sh.parse_pub(line)


def test_authorized_keys_line():
    assert sh.authorized_line(PUB_B64, "alice") == (
        'restrict,port-forwarding,permitopen="127.0.0.1:*",permitopen="[::1]:*",from="127.0.0.1,::1" '
        f"ssh-ed25519 {PUB_B64} kaptyorka box alice\n")
    with pytest.raises(kc.Refuse):
        sh.authorized_line(PUB_B64, "../root")


def test_rate_limit_and_check_interval():
    now = 1000.0
    kept = sh.rate_ok([now - 120, now - 30, "x"], now)
    assert kept == [now - 30, now]
    with pytest.raises(kc.Refuse, match="SSH connections"):
        sh.rate_ok([now - i for i in range(sh.RATE_MAX)], now)
    assert sh.check_due({}, now) and sh.check_due({"checked": now, "ok": False}, now)
    assert not sh.check_due({"checked": now - 10, "ok": True}, now)
    assert sh.check_due({"checked": now - sh.CHECK_EVERY, "ok": True}, now)
    assert sh.check_due({"checked": now + 100, "ok": True}, now)   # a clock set back


def test_status_line_off_without_a_port(monkeypatch):
    monkeypatch.setattr(sh, "read_port", lambda box: 0)
    assert sh.status_line("alice") == "SSH host box: off (kaptyorka ssh turns it on)"


def test_installer_ships_the_ssh_programs_and_the_box_shims():
    names = {n for _, n, _ in setup.PROGRAMS}
    assert {"kap_sshhost.py", "ssh-pre", "ssh-gate", "kap_sshconf.py"} <= names
    assert "helper.py claude" in setup.box_bin_text("claude")
    assert setup.box_bin_text("codex").endswith('exec /usr/local/libexec/kaptyorka/box-exec codex "$@"\n')


# ---------------------------------------------------------------------------- the gate (in the box)

@pytest.mark.parametrize("cmd", [
    'sh -c "~/.claude/remote/ccd-cli/2.1.0 --serve"', "mkdir -p $HOME/.claude/remote && cd .claude/remote",
])
def test_gate_refuses_claude_desktop(cmd):
    assert gate.verdict(cmd) == (False, "Claude desktop over SSH is not allowed in the box yet "
                                        "(it would pass your Claude sign-in into the box)")


@pytest.mark.parametrize("cmd", [
    "~/.vscode-server/bin/abc/bin/code-server --start-server", "bash ~/.cursor-server/bin/x/server.sh",
    "ls $HOME/.vscode-server-insiders", "cat ~/.vscode-remote/x",
])
def test_gate_refuses_vscode_and_cursor(cmd):
    assert gate.verdict(cmd) == (False, "VS Code and Cursor can run code on your laptop from a hacked remote; "
                                        "not allowed for the box")


@pytest.mark.parametrize("cmd", [None, "true", "codex app-server", "~/.orca-remote/bin/orca-server --stdio",
                                 "internal-sftp", "ls ~/.claude-notes", "cd /srv/team/alice/proj-a && claude"])
def test_gate_allows_shells_sftp_orca_and_codex(cmd):
    assert gate.verdict(cmd) == (True, "")


def test_gate_plans_and_cleans_the_environment():
    env = {"HOME": "/h", "USER": "kap-alice", "TERM": "xterm-256color", "OPENAI_API_KEY": "sk-x",
           "PATH": "/evil", "LANG": "en_US.UTF-8", "LC_ALL": "$(x)", "SSH_AUTH_SOCK": "/tmp/a"}
    prog, argv, new = gate.plan("codex app-server", env)
    assert (prog, argv) == ("/bin/bash", ["bash", "-c", "codex app-server"])
    assert new["PATH"].startswith("/usr/local/libexec/kaptyorka/box-bin:")
    assert new["HTTPS_PROXY"] == "http://127.0.0.1:3128" and new["TERM"] == "xterm-256color"
    assert new["LANG"] == "en_US.UTF-8" and "LC_ALL" not in new
    assert not {"OPENAI_API_KEY", "SSH_AUTH_SOCK"} & set(new)
    assert gate.plan("internal-sftp", env)[:2] == ("/usr/lib/openssh/sftp-server", ["/usr/lib/openssh/sftp-server"])
    assert gate.plan(None, env)[:2] == ("/bin/bash", ["-bash"])


# ---------------------------------------------------------------------------- the person's ~/.ssh/config

INFO = {"port": "22417", "user": "kap-alice", "alias": "kaptyorka-box-alice",
        "known": "/etc/kaptyorka/boxes/alice/ssh_known_hosts"}


def test_block_has_the_settings():
    blk = sc.block(22417, "kap-alice", "kaptyorka-box-alice", INFO["known"]).splitlines()
    for want in ("Host box", "  HostName 127.0.0.1", "  Port 22417", "  User kap-alice",
                 "  IdentityFile ~/.ssh/kaptyorka_box", "  IdentitiesOnly yes", "  ForwardAgent no", "  ForwardX11 no"):
        assert want in blk
    assert "ClearAllForwardings yes" not in "\n".join(blk)   # Orca forwards with -L
    assert blk[0].startswith("# kaptyorka box begin") and blk[-2:] == ["Host *", sc.END]


def test_put_block_new_file_then_idempotent_then_remove(tmp_path):
    home = str(tmp_path)
    assert sc.put_block(home, INFO) == "written"
    cfg = tmp_path / ".ssh" / "config"
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / ".ssh").stat().st_mode) == 0o700
    assert sc.put_block(home, INFO) == "unchanged"
    assert cfg.read_text().count("Host box") == 1
    assert sc.drop_block(home) == "removed" and cfg.read_text() == ""
    assert sc.drop_block(home) == "none"


def test_put_block_goes_first_and_keeps_the_rest(tmp_path):
    d = tmp_path / ".ssh"
    d.mkdir(mode=0o700)
    old = "ForwardAgent yes\n\nHost work\n  User me\n"
    (d / "config").write_text(old)
    os.chmod(d / "config", 0o644)
    sc.put_block(str(tmp_path), INFO)
    text = (d / "config").read_text()
    assert text.startswith("# kaptyorka box begin") and text.endswith("Host *\n# kaptyorka box end\n" + old)
    assert stat.S_IMODE((d / "config").stat().st_mode) == 0o644
    assert (d / "config.kaptyorka-bak").read_text() == old
    sc.put_block(str(tmp_path), dict(INFO, port="22418"))   # a rerun replaces only its own block
    text = (d / "config").read_text()
    assert "Port 22418" in text and "Port 22417" not in text and text.endswith(old)
    (d / "config").write_text("changed\n")
    sc.put_block(str(tmp_path), INFO)
    assert (d / "config.kaptyorka-bak").read_text() == old   # the first backup is kept
    sc.drop_block(str(tmp_path))
    assert (d / "config").read_text() == "changed\n"


def test_put_block_refuses_a_symlinked_config_or_ssh_folder(tmp_path):
    d = tmp_path / ".ssh"
    d.mkdir()
    real = tmp_path / "dotfiles-config"
    real.write_text("Host x\n")
    (d / "config").symlink_to(real)
    with pytest.raises(sc.Refuse, match="(?s)symlink.*Host box"):
        sc.put_block(str(tmp_path), INFO)
    assert real.read_text() == "Host x\n"
    with pytest.raises(sc.Refuse, match="symlink"):
        sc.drop_block(str(tmp_path))
    other = tmp_path / "o"
    other.mkdir()
    (d / "config").unlink()
    d.rmdir()
    (tmp_path / ".ssh").symlink_to(other)
    with pytest.raises(sc.Refuse, match="not a plain folder"):
        sc.put_block(str(tmp_path), INFO)
    assert list(other.iterdir()) == []


def test_parse_root_answer():
    out = "Installing ...\nKAPTYORKA-SSH port=22417 user=kap-alice alias=kaptyorka-box-alice " \
          "known=/etc/kaptyorka/boxes/alice/ssh_known_hosts\n"
    assert sc.parse_info(out) == INFO
    with pytest.raises(sc.Refuse):
        sc.parse_info("KAPTYORKA-SSH port=22 user=alice alias=x known=/tmp/x")


def test_make_key_once(tmp_path):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        path = cmd[cmd.index("-f") + 1]
        open(path, "w").write("PRIVATE")
        open(path + ".pub", "w").write(PUB + "\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert sc.make_key(str(tmp_path), run=run) == PUB
    assert sc.make_key(str(tmp_path), run=run) == PUB
    assert len(calls) == 1 and calls[0][:7] == ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C"]


def test_macos_runs_the_same_steps(tmp_path, monkeypatch, capsys):
    """macOS with CI's test marker: the same key, root answer and block (root's files are under
    /private/etc there); the done line names the Mac's team area."""
    (tmp_path / "mac-ssh-test").write_text("")
    monkeypatch.setattr(sc, "MAC_TEST", str(tmp_path / "mac-ssh-test"))
    monkeypatch.setattr(sc, "TEAM_VIEW", "/Users/Shared/kaptyorka")
    monkeypatch.setattr(sc, "make_key", lambda home, run=None: PUB)
    monkeypatch.setattr(sc, "root", lambda cmd, stdin="", **k: ANSWER.replace("known=/etc", "known=/private/etc"))
    assert sc.main([]) == 0
    assert "open /Users/Shared/kaptyorka/alice/<folder>" in capsys.readouterr().out
    assert "UserKnownHostsFile /private/etc/kaptyorka/boxes/alice/ssh_known_hosts" in (tmp_path / ".ssh" / "config").read_text()


# ---------------------------------------------------------------------------- the helper's claude door

@linux_only
def test_door_check(tmp_path, monkeypatch):
    team = tmp_path / "srv" / "team" / "alice" / "proj-a"
    team.mkdir(parents=True)
    monkeypatch.setattr(hp, "VIEW", str(tmp_path / "srv" / "team"))
    fd = os.open(team, os.O_PATH)
    try:
        assert hp.door_check({"args": ["-p", "hi"]}, fd) == (["-p", "hi"], str(team))
        with pytest.raises(kc.Refuse, match="not offered"):
            hp.door_check({"args": ["--dangerously-skip-permissions"]}, fd)
        with pytest.raises(kc.Refuse, match="not offered"):
            hp.door_check({"args": ["mcp", "add"]}, fd)
    finally:
        os.close(fd)
    fd = os.open(tmp_path, os.O_PATH)
    try:
        with pytest.raises(kc.Refuse, match="is not a team folder"):
            hp.door_check({"args": []}, fd)
    finally:
        os.close(fd)


@linux_only
def test_door_end_to_end_with_a_stand_in_box_exec(tmp_path, monkeypatch):
    """The client side (box-bin/claude) and the helper side through a real socket: the stand-in
    for box-exec gets the token on fd 3 (LISTEN_FDS), the arguments, the client's folder and
    stdout, and its exit code comes back; a refused flag never starts it."""
    team = tmp_path / "srv" / "team" / "alice" / "proj-a"
    team.mkdir(parents=True)
    monkeypatch.setattr(hp, "VIEW", str(tmp_path / "srv" / "team"))
    exe = tmp_path / "box-exec"
    exe.write_text('#!/bin/sh\nread -r t <&3\necho "TOOL=$1 TOKEN=$t FDS=$LISTEN_FDS:$LISTEN_FDNAMES PWD=$(pwd) '
                   'ARGS=$2 $3 TERM=$TERM"\nexit 3\n')
    exe.chmod(0o755)
    door = str(tmp_path / "claude.sock")

    class H:
        token = "sk-ant-oat01-TEST"
        door_kids: set = set()
    monkeypatch.setattr(hp, "token_readable_problem", lambda exe: "")
    spawn = lambda tok, args, fds, env, cwd: hp.door_spawn(tok, args, fds, env, cwd, exe=str(exe))   # noqa: E731
    ls = socket.socket(socket.AF_UNIX)
    ls.bind(door)
    ls.listen(4)

    def serve(n):
        for _ in range(n):
            c, _ = ls.accept()
            c.settimeout(10)
            hp.door_serve_one(c, H(), spawn=spawn)
    t = threading.Thread(target=serve, args=(2,), daemon=True)
    t.start()
    code = ("import os, sys; sys.path.insert(0, %r); os.chdir(%r); os.environ['TERM'] = 'xterm';"
            "from kaptyorka.secure import kap_helper as hp; sys.exit(hp.claude_client(sys.argv[1:], door=%r))"
            % (os.path.join(os.getcwd(), "src"), str(team), door))
    r = subprocess.run([sys.executable, "-c", code, "-p", "hello"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 3, r.stderr
    assert r.stdout.strip() == f"TOOL=claude TOKEN=sk-ant-oat01-TEST FDS=1:claude-token PWD={team} ARGS=-p hello TERM=xterm"
    r = subprocess.run([sys.executable, "-c", code, "--mcp-config", "/tmp/x.json"], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 2 and "is not offered in team folders" in r.stderr and "TOOL=" not in r.stdout
    t.join(10)
    ls.close()


def test_ssh_sessions_counts_own_sshd(tmp_path):
    me = os.getuid()
    for pid, comm, uid in ((10, "sshd\n", me), (11, "sshd-session\n", me), (12, "sshd\n", me + 1), (13, "bash\n", me)):
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "comm").write_text(comm)
        (d / "status").write_text(f"Name:\t{comm}Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (tmp_path / "self").mkdir()
    assert hp.ssh_sessions(str(tmp_path)) == 2


@linux_only
def test_door_spawn_refuses_when_the_path_no_longer_names_the_checked_folder(tmp_path):
    """Between door_check and the child's chdir the folder can be renamed and another put at its
    path: the child compares the folder it landed in with the checked descriptor and runs nothing."""
    checked, other = tmp_path / "checked", tmp_path / "other"
    checked.mkdir()
    other.mkdir()
    exe = tmp_path / "box-exec"
    exe.write_text("#!/bin/sh\necho RAN\n")
    exe.chmod(0o755)
    fd = os.open(checked, os.O_PATH)
    out = tmp_path / "out"
    with open(out, "w+b") as o:
        try:
            for cwd, want_rc in ((str(other), 126), (str(checked), 0)):
                o.seek(0)
                o.truncate()
                pid = hp.door_spawn("", [], [fd, os.open(os.devnull, os.O_RDONLY), o.fileno(), o.fileno()], {}, cwd,
                                    exe=str(exe))
                _, status = os.waitpid(pid, 0)
                o.seek(0)
                text = o.read().decode()
                assert os.waitstatus_to_exitcode(status) == want_rc, text
                assert ("RAN" in text) == (want_rc == 0)
                if want_rc:
                    assert "the folder changed" in text
        finally:
            os.close(fd)


@linux_only
def test_drop_config_takes_only_the_block_out_and_leave_runs_it_first(tmp_path, monkeypatch, capsys):
    """`kaptyorka leave` runs `kap_sshconf.py --drop-config` as the person before the uninstall:
    the block goes (no root call), the rest of ~/.ssh/config stays."""
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh" / "config").write_text("Host work\n  User me\n")
    sc.put_block(str(tmp_path), INFO)
    monkeypatch.setattr(sc.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(tmp_path), "pw_name": "alice"})())
    monkeypatch.setattr(sc, "root", lambda *a, **k: pytest.fail("no root call"))
    assert sc.main(["--drop-config"]) == 0
    assert (tmp_path / ".ssh" / "config").read_text() == "Host work\n  User me\n"
    assert "out of ~/.ssh/config" in capsys.readouterr().out
    shim = open(os.path.join(os.path.dirname(__file__), "..", "src", "kaptyorka", "secure", "files", "kaptyorka")).read()
    leave = shim[shim.index("\nleave)"):shim.index("\nupdate)")]
    assert leave.index("kap_sshconf.py\" --drop-config") < leave.index("installer\" remove")


# ---------------------------------------------------------------------------- automatic setup (installer, join)

ANSWER = ("KAPTYORKA-SSH port=22417 user=kap-alice alias=kaptyorka-box-alice "
          "known=/etc/kaptyorka/boxes/alice/ssh_known_hosts\n")


def fake_run(calls, answer=ANSWER, rc=0, keygen=True):
    """A stand-in for subprocess.run: ssh-keygen makes the key; sudo answers `answer`."""
    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == "ssh-keygen":
            if not keygen:
                raise FileNotFoundError(2, "No such file or directory", "ssh-keygen")
            path = cmd[cmd.index("-f") + 1]
            open(path, "w").write("PRIVATE")
            open(path + ".pub", "w").write(PUB + "\n")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert cmd[:2] == ["sudo", "-n"] and kw.get("input") == PUB + "\n"
        return subprocess.CompletedProcess(cmd, rc, answer if rc == 0 else "",
                                           "" if rc == 0 else "sudo: a password is required")
    return run


def test_auto_sets_up_once_then_says_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "BOXES", str(tmp_path / "boxes"))
    calls = []
    assert sc.auto(str(tmp_path), "alice", run=fake_run(calls)) == sc.AUTO_LINE == "Apps (Orca, Codex): add SSH host  box"
    assert calls[-1][-2:] == ["ssh-key", "--auto"]
    assert sc.auto(str(tmp_path), "alice", run=fake_run(calls)) == ""   # a rerun: same port, one block, no line
    assert (tmp_path / ".ssh" / "config").read_text().count("Host box") == 1


def test_auto_stays_off_after_remove(tmp_path, monkeypatch):
    """Root's answer `off` (its mark, after `kaptyorka ssh --remove`): no block. The mark readable
    here too: not even a key is made."""
    monkeypatch.setattr(sc, "BOXES", str(tmp_path / "boxes"))
    calls = []
    assert sc.auto(str(tmp_path), "alice", run=fake_run(calls, answer="KAPTYORKA-SSH off\n")) == ""
    assert not (tmp_path / ".ssh" / "config").exists()
    (tmp_path / "boxes" / "alice").mkdir(parents=True)
    (tmp_path / "boxes" / "alice" / "ssh.off").write_text("off\n")
    calls.clear()
    assert sc.auto(str(tmp_path / "h2"), "alice", run=fake_run(calls)) == "" and calls == []


def test_auto_refuses_a_symlinked_config_before_root_turns_anything_on(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "BOXES", str(tmp_path / "boxes"))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / "dot").write_text("Host x\n")
    (tmp_path / ".ssh" / "config").symlink_to(tmp_path / "dot")
    calls = []
    with pytest.raises(sc.Refuse, match="symlink"):
        sc.auto(str(tmp_path), "alice", run=fake_run(calls))
    assert calls == []


@pytest.mark.parametrize("case", ["sudo-refused", "no-ssh-keygen", "symlink", "root-refused"])
def test_auto_main_any_failure_is_one_warning_line_and_exit_0(tmp_path, monkeypatch, capsys, case):
    monkeypatch.setattr(sc, "BOXES", str(tmp_path / "boxes"))
    monkeypatch.setattr(sc.sys, "platform", "linux")
    monkeypatch.setattr(sc.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sc.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(tmp_path), "pw_name": "alice"})())
    calls = []
    run = fake_run(calls, rc=1 if case == "sudo-refused" else 0, keygen=case != "no-ssh-keygen")
    if case == "root-refused":   # apt offline: root's refusal, several lines
        run = lambda cmd, **kw: (subprocess.CompletedProcess(cmd, 2, "", "kaptyorka: installing openssh-server "
                                                             "failed: E: offline\nmore\n") if cmd[0] == "sudo"
                                 else fake_run(calls)(cmd, **kw))
    if case == "symlink":
        (tmp_path / ".ssh").mkdir()
        (tmp_path / ".ssh" / "config").symlink_to(tmp_path / "nowhere")
    monkeypatch.setattr(sc.subprocess, "run", run)
    assert sc.main(["--auto"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and len(out.err.splitlines()) == 1
    assert out.err.startswith("warning: the SSH host box was not set up (") and "kaptyorka ssh" in out.err
    assert {"sudo-refused": "password is required", "no-ssh-keygen": "ssh-keygen is missing",
            "symlink": "symlink", "root-refused": "openssh-server failed"}[case] in out.err


def test_hubchat_ssh_key_auto_keeps_the_persons_off(tmp_path, monkeypatch, capsys):
    from kaptyorka.secure import kap_hubchat as hc
    monkeypatch.setattr(hc.kc, "BOXES", str(tmp_path))
    monkeypatch.setattr(hc.kc, "MAC", False)
    (tmp_path / "alice").mkdir()
    on = []
    monkeypatch.setattr(hc.kap_sshhost, "enable", lambda p, line: on.append(p) or
                        {"port": "22417", "user": "kap-alice", "alias": "a", "known": "k"})
    monkeypatch.setattr(hc.kap_sshhost, "disable", lambda box: True)
    monkeypatch.setattr(hc.sys, "stdin", type("I", (), {"readline": lambda self, n: PUB + "\n"})())
    mark = tmp_path / "alice" / "ssh.off"
    hc.ssh_off("alice")
    assert mark.exists()
    hc.ssh_key("alice", auto=True)   # the installer, join: stays off
    assert on == [] and capsys.readouterr().out.strip() == "KAPTYORKA-SSH off"
    hc.ssh_key("alice")              # kaptyorka ssh: on again, the mark gone
    assert on == ["alice"] and not mark.exists()
    hc.ssh_key("alice", auto=True)
    assert on == ["alice", "alice"]


def test_installer_runs_the_ssh_step_as_the_person(monkeypatch):
    got = {}

    def run(cmd, **kw):
        got.update(kw, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, "Apps (Orca, Codex): add SSH host  box\n", "")
    pw = type("P", (), {"pw_uid": 1234, "pw_gid": 1235, "pw_dir": "/home/alice"})()
    monkeypatch.setattr(setup.pwd, "getpwnam", lambda n: pw)
    monkeypatch.setattr(setup.os, "getgrouplist", lambda n, g: [1235, 27])
    assert setup.ssh_step("alice", run=run) == ["Apps (Orca, Codex): add SSH host  box"]
    assert got["cmd"][-2:] == [f"{kc.LIBEXEC}/kap_sshconf.py", "--auto"]
    assert (got["user"], got["group"], got["extra_groups"]) == (1234, 1235, [1235, 27])
    assert got["env"]["HOME"] == "/home/alice" and got["env"]["USER"] == "alice" and "SUDO_USER" not in got["env"]

    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    out = setup.ssh_step("alice", run=boom)
    assert len(out) == 1 and out[0].startswith("warning: the SSH host box was not set up")


def test_join_sets_the_host_up_as_the_person_after_the_installer():
    shim = open(os.path.join(os.path.dirname(__file__), "..", "src", "kaptyorka", "secure", "files", "kaptyorka")).read()
    join = shim[shim.index("\njoin)"):shim.index("\nleave)")]
    assert join.index("installer\" rejoin") < join.index("kap_sshconf.py\" --auto")
    assert "|| exit $?" in join and join.rstrip().endswith("exit 0 ;;")
