"""The SSH host `box` on macOS (kap_mac_ssh; spec 12): the pure parts (the LaunchDaemon, sshd's
config and command line, the gate's macOS session, the helper's count of SSH connections, the
profile and pf rules it relies on), checked here on any system with the modules imported as on a
Mac. The real rows (ssh and sftp against the box) are in tests/mac-box/run.sh."""
import os
import plistlib
import re

from helpers import load_secure_as

MAC = load_secure_as("darwin", ("kapcommon", "kaproot", "kap_mac", "kap_sshhost", "kap_mac_ssh", "kap_sshgate",
                                "kap_hubchat", "kap_mac_setup", "kap_mac_daemon"))
km, sh, kms, gate, kc = (MAC[n] for n in ("kap_mac", "kap_sshhost", "kap_mac_ssh", "kap_sshgate", "kapcommon"))
PY = "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
SECURE = os.path.join(os.path.dirname(__file__), "..", "src", "kaptyorka", "secure")


def test_daemon_listens_on_loopback_only_and_runs_the_root_step_per_connection():
    d = plistlib.loads(kms.plist(PY, "alice", 22417))
    assert d["Label"] == "com.kaptyorka.ssh.alice"
    assert d["ProgramArguments"] == [PY, "-I", "/usr/local/libexec/kaptyorka/kap_mac_daemon.py", "ssh", "alice"]
    assert d["inetdCompatibility"] == {"Wait": False}
    assert d["Sockets"] == {"Listeners": [
        {"SockNodeName": "127.0.0.1", "SockServiceName": "22417", "SockType": "stream", "SockFamily": "IPv4"},
        {"SockNodeName": "::1", "SockServiceName": "22417", "SockType": "stream", "SockFamily": "IPv6"}]}
    assert "UserName" not in d and "RunAtLoad" not in d and "KeepAlive" not in d   # root step; nothing until a connection
    assert d["StandardErrorPath"] == "/private/var/log/kaptyorka/ssh.alice.log"   # never the connection
    for bad in ((PY, "alice", 22), (PY, "alice", 23000), ("python3", "alice", 22417)):
        try:
            kms.plist(*bad)
        except kc.Refuse:
            continue
        raise AssertionError(bad)


def test_sshd_config_is_linux_s_with_the_gate_s_mac_line():
    text = kms.sshd_config(PY, "alice", 47110)
    lines = text.splitlines()
    assert f"ForceCommand {PY} -I /usr/local/libexec/kaptyorka/ssh-gate --mac 47110 " \
           "/private/var/lib/kap-team/kap-alice/tmp" in lines
    for want in ("AllowUsers kap-alice", "AllowTcpForwarding local", "PermitOpen 127.0.0.1:* [::1]:*", "PermitListen none",
                 "AllowAgentForwarding no", "X11Forwarding no", "PermitTunnel no", "PermitTTY no", "UsePAM no",
                 "AuthenticationMethods publickey", "Subsystem sftp internal-sftp",
                 "HostKey /private/etc/kaptyorka/boxes/alice/ssh_host_ed25519_key",
                 "AuthorizedKeysFile /private/etc/kaptyorka/boxes/alice/authorized_keys"):
        assert want in lines, want
    linux = sh.sshd_config("alice").splitlines()
    assert [ln for ln in lines if not ln.startswith("ForceCommand")] == \
           [ln for ln in linux if not ln.startswith("ForceCommand")]


def test_root_hands_over_to_sshd_in_the_box_profile_with_a_box_environment():
    argv = kms.sshd_argv("alice", "/private/etc/kaptyorka/boxes/alice/box.sb")
    assert argv == ["/usr/bin/sandbox-exec", "-f", "/private/etc/kaptyorka/boxes/alice/box.sb", "/usr/sbin/sshd", "-i",
                    "-e", "-f", "/private/etc/kaptyorka/boxes/alice/sshd_config"]
    env = kms.handover_env("alice")
    assert env["USER"] == "kap-alice" and env["HOME"] == "/private/var/lib/kap-team/kap-alice/home"
    assert set(env) == {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR"}


def test_root_step_never_touches_the_connection():
    """The root step's source: no read or write of descriptors 0 and 1 (launchd's connection), no
    sys.stdin/stdout use; its own subprocesses get /dev/null or pipes, never the connection."""
    src = open(os.path.join(SECURE, "kap_mac_ssh.py")).read()
    step = src[src.index("def quick_ok("):]
    for bad in ("sys.stdin", "sys.stdout", "os.read(0", "os.read(1", "os.write(0", "os.write(1", "input(",
                "print(", "stdin=0", "stdout=1"):
        assert bad not in step.replace('print(kc.term(f"ssh: {line}"), file=sys.stderr', ""), bad
    assert "stdin=subprocess.DEVNULL" in step


def test_gate_on_a_mac_uses_the_box_forwarder_and_apples_sftp_server():
    env = {"HOME": "/h", "USER": "kap-alice", "PATH": "/evil", "OPENAI_API_KEY": "x"}
    mac = gate.mac_args(["--mac", "47110", "/private/var/lib/kap-team/kap-alice/tmp"])
    assert mac == (47110, "/private/var/lib/kap-team/kap-alice/tmp")
    prog, argv, new = gate.plan("internal-sftp", env, mac)
    assert (prog, argv) == ("/usr/libexec/sftp-server", ["/usr/libexec/sftp-server"])
    assert new["HTTPS_PROXY"] == "http://127.0.0.1:47110" and new["NO_PROXY"] == ""   # no own loopback: nothing skips it
    assert new["TMPDIR"] == "/private/var/lib/kap-team/kap-alice/tmp/" and "OPENAI_API_KEY" not in new
    assert new["PATH"].startswith("/usr/local/libexec/kaptyorka/box-bin:/opt/kap-tools/bin:")
    for bad in (["--mac", "80", "/private/var/lib/kap-team/kap-alice/tmp"], ["--mac", "47110", "/tmp"],
                ["--mac", "47110"], ["--other"]):
        assert gate.mac_args(bad) is None
    assert gate.main(["--other"]) == 2


def test_gate_refusals_are_the_same_on_a_mac():
    assert gate.verdict("~/.vscode-server/bin/x/code-server")[0] is False
    assert gate.verdict("~/.claude/remote/ccd-cli --serve")[0] is False
    assert gate.verdict("codex app-server") == (True, "")


def test_profile_gives_orca_its_folder_and_no_loopback_but_the_box_ports():
    p = km.box_profile("alice", "alice", 47110, opencode_port=47310)
    rw = next(ln for ln in p.splitlines() if ln.startswith("(allow file-read* file-write*"))
    assert '(subpath "/private/var/lib/kap-team/kap-alice/home/.orca-remote")' in rw
    net = [ln for ln in p.splitlines() if "network" in ln and "ip " in ln]
    # -L from sshd (the box user, this profile) reaches on loopback only the forwarder and OpenCode
    assert net == ['(allow network-outbound (remote ip "localhost:47110"))',
                   '(allow network-bind network-inbound (local ip "localhost:47310"))',
                   '(allow network-outbound (remote ip "localhost:47310"))']


def test_pf_drops_every_other_packet_of_the_box_user():
    """The second wall under the profile: the box user (sshd's -L connects run as it) passes out on
    lo0 only to its forwarder and OpenCode ports; everything else of its is dropped."""
    text = km.pf_rules({501: 47110}, 502, 503, 504, "10.0.0.1", 8443, {501: 47310})
    rules = text.splitlines()
    assert "pass out quick on lo0 proto tcp from any to 127.0.0.1 port 47110 user 501" in rules
    assert "pass out quick on lo0 proto tcp from any to 127.0.0.1 port 47310 user 501" in rules
    assert "block drop out quick proto { tcp udp } all user 501" in rules
    passes = [r for r in rules if r.startswith("pass out") and r.endswith("user 501")]
    assert len(passes) == 2


def test_helper_counts_ssh_connections_by_their_port():
    from kaptyorka.secure import kap_helper as hp
    out = """Active Internet connections (including servers)
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)
tcp4       0      0  127.0.0.1.22417        127.0.0.1.50122        ESTABLISHED
tcp4       0      0  127.0.0.1.50122        127.0.0.1.22417        ESTABLISHED
tcp6       0      0  ::1.22417              ::1.50200              ESTABLISHED
tcp4       0      0  127.0.0.1.22417        *.*                    LISTEN
tcp4       0      0  127.0.0.1.22418        127.0.0.1.50300        ESTABLISHED
"""
    assert hp.mac_ssh_sessions(out, 22417) == 2
    assert hp.mac_ssh_sessions(out, 0) == 0


def test_mac_installer_ships_the_ssh_programs_and_box_shims():
    ms = MAC["kap_mac_setup"]
    names = {n for _, n, _ in ms.PROGRAMS}
    assert {"ssh-gate", "kap_sshconf.py", "kap_sshhost.py", "kap_mac_ssh.py"} <= names
    assert ms.box_bin_text("claude", PY) == ("#!/bin/sh\n# kaptyorka: claude in an SSH session asks the box helper, "
                                             "which holds the token\n"
                                             f"exec {PY} -I /opt/kaptyorka/box/current/helper.py claude \"$@\"\n")
    assert ms.box_bin_text("codex", PY).endswith(f"exec {PY} -I /usr/local/libexec/kaptyorka/box-exec codex \"$@\"\n")


def test_kaptyorka_script_keeps_the_ssh_host_off_on_a_mac():
    text = open(os.path.join(SECURE, "files", "kaptyorka")).read()
    ssh = text[text.index("\nssh)"):text.index("\nrepair)")]
    assert 'echo "kaptyorka ssh: not on macOS yet" >&2; exit 2' in ssh and "Darwin" in ssh
    join = text[text.index("\njoin)"):text.index("\nleave)")]
    assert '[ "$(uname)" = Darwin ] || "$py" -I "$L/kap_sshconf.py" --auto' in join
    assert re.search(r'p=\$\(cat "\$E/python"', text)


def test_the_mac_install_and_list_leave_the_ssh_host_off():
    assert "ssh_step" not in open(os.path.join(SECURE, "kap_mac_setup.py")).read()
    mh_src = open(os.path.join(SECURE, "kap_mac_hubchat.py")).read()
    assert "SSH host box: not on macOS yet" in mh_src and "os.path.exists(SSH_TEST)" in mh_src
    assert 'cmd in ("ssh-key", "ssh-off") and not os.path.exists(SSH_TEST)' in mh_src
    conf = open(os.path.join(SECURE, "kap_sshconf.py")).read()
    assert 'sys.platform == "darwin" and not os.path.exists(MAC_TEST)' in conf
    hc = MAC["kap_hubchat"]
    assert hc.ssh_host().__name__.endswith("kap_mac_ssh")
