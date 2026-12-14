"""Red team round 7, the macOS findings (1-5, 7-10, 12): root never follows a link or hands over a
hard link in a folder the box or a vendor script can write; the tool installer's walls; OpenCode's
settings folders on a Mac; remove, the helper's chats, the forwarder's own addresses. Checked here
on any system; tests/mac-box/run.sh tries the same attacks on a real Mac."""
import ctypes.util  # noqa: F401  (imported as on this system before the darwin copies load)
import os
import shutil
import stat
import subprocess
import types

import pytest

from helpers import load_secure_as
from kaptyorka.secure import kap_egress as eg

MAC = load_secure_as("darwin", ("kapcommon", "kaproot", "kap_mac", "kap_mac_setup", "kap_mac_hubchat",
                                "kap_mac_wallcheck", "kap_tools", "kap_update", "kap_setup"))
km, ms, mh, mw, kt, kc, kr, ku = (MAC[n] for n in ("kap_mac", "kap_mac_setup", "kap_mac_hubchat", "kap_mac_wallcheck",
                                                    "kap_tools", "kapcommon", "kaproot", "kap_update"))
ME = os.getuid()


def tree(top, files):
    for rel, text in files.items():
        p = os.path.join(top, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)


# ---------------------------------------------------------------------------- 1: hubchat add <git URL>

def test_apply_acl_never_follows_a_link_and_opens_the_top_last(monkeypatch):
    ran = []
    monkeypatch.setattr(km, "run", lambda cmd, **kw: ran.append(cmd))
    mh.apply_acl("/Users/Shared/kaptyorka/alice/.adding-1", "kapshare-alice")
    assert len(ran) == 3
    for cmd in ran[:2]:
        assert cmd[:5] == ["/usr/bin/find", "-P", "/Users/Shared/kaptyorka/alice/.adding-1", "-mindepth", "1"]
        assert cmd[7:11] == ["-exec", "/bin/chmod", "-h", "+a"]
    assert ran[2][:3] == ["/bin/chmod", "-h", "+a"] and ran[2][-1] == "/Users/Shared/kaptyorka/alice/.adding-1"
    assert "directory_inherit" in ran[2][3]


def test_a_new_git_team_folder_gets_its_acl_before_the_box_owns_it(tmp_path, monkeypatch):
    top = str(tmp_path / "proj-a")
    steps = []
    monkeypatch.setattr(km, "run", lambda cmd, **kw: steps.append(("chmod", cmd[1:3], cmd[-1])))
    real_fchown = os.fchown
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: steps.append(("chown", u, g)))
    monkeypatch.setattr(os, "fchmod", lambda fd, m: steps.append(("mode", oct(m))))
    mh.new_team_dir(top, 451, 452, "kapshare-alice")
    assert steps == [("chown", 0, 0), ("mode", "0o700"), ("chmod", ["-h", "+a"], top), ("chown", 451, 452),
                     ("mode", "0o2770")]
    assert real_fchown


def test_a_new_git_team_folder_filled_while_its_acl_goes_on_is_refused(tmp_path, monkeypatch):
    top = str(tmp_path / "proj-a")
    given = []

    def chmod(cmd, **kw):   # a racer that got in anyway: a link where find would walk
        os.symlink("/etc", os.path.join(top, "a0"))
    monkeypatch.setattr(km, "run", chmod)
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: given.append(u))
    monkeypatch.setattr(os, "fchmod", lambda fd, m: None)
    with pytest.raises(kc.Refuse, match="changed while it was made"):
        mh.new_team_dir(top, 451, 452, "kapshare-alice")
    assert 451 not in given


def test_add_git_makes_the_folder_through_new_team_dir_not_by_giving_it_first():
    import inspect
    src = inspect.getsource(mh.add_git)
    assert "new_team_dir(top" in src and "kr.mkdir(top" not in src and "apply_acl(top" not in src


# ---------------------------------------------------------------------------- 2: the installer's temp folder

def test_empty_dir_does_not_follow_a_link_swapped_in_for_the_folder(tmp_path):
    victim = tmp_path / "home"
    tree(victim, {"keep.txt": "k", ".ssh/id": "s"})
    temp = tmp_path / "T"
    os.symlink(victim, temp)                       # the vendor script: rmdir T; ln -s /Users/alice T
    assert kt.empty_dir(str(temp), ME) is False
    assert (victim / "keep.txt").read_text() == "k" and (victim / ".ssh" / "id").read_text() == "s"


def test_empty_dir_does_not_follow_a_link_above_the_folder(tmp_path):
    victim = tmp_path / "home"
    tree(victim, {"T/keep.txt": "k"})
    os.symlink(victim, tmp_path / "up")
    assert kt.empty_dir(str(tmp_path / "up" / "T"), ME) is False
    assert (victim / "T" / "keep.txt").read_text() == "k"


def test_empty_dir_leaves_a_folder_of_someone_else_alone(tmp_path):
    tree(tmp_path / "T", {"x": "1"})
    assert kt.empty_dir(str(tmp_path / "T"), ME + 1) is False and (tmp_path / "T" / "x").exists()


def test_empty_dir_removes_links_inside_not_what_they_point_at(tmp_path):
    victim = tmp_path / "home"
    tree(victim, {"keep.txt": "k"})
    temp = tmp_path / "T"
    tree(temp, {"a/b/c.txt": "x", "f": "y"})
    os.symlink(victim, temp / "a" / "link")
    os.symlink(victim / "keep.txt", temp / "flink")
    os.mkfifo(temp / "pipe")
    assert kt.empty_dir(str(temp), ME) is True
    assert os.listdir(temp) == [] and (victim / "keep.txt").read_text() == "k"


def test_empty_fd_skips_a_folder_swapped_while_it_walks(tmp_path, monkeypatch):
    victim = tmp_path / "home"
    tree(victim, {"keep.txt": "k"})
    temp = tmp_path / "T"
    tree(temp, {"d/x": "1"})
    real_open = os.open

    def swap(path, flags, *a, dir_fd=None, **kw):   # between the stat and the open: d becomes a link
        if path == "d" and dir_fd is not None and not os.path.islink(temp / "d"):
            os.rename(temp / "d", tmp_path / "d.away")
            os.symlink(victim, temp / "d")
        return real_open(path, flags, *a, dir_fd=dir_fd, **kw)
    monkeypatch.setattr(os, "open", swap)
    fd = kr.open_dir(str(temp))
    try:
        kr.empty_fd(fd)
    finally:
        os.close(fd)
    assert (victim / "keep.txt").read_text() == "k"


def test_mac_user_temp_refuses_a_temp_folder_that_is_a_link(tmp_path, monkeypatch):
    import re
    victim = tmp_path / "home"
    tree(victim, {"keep.txt": "k"})
    temp = tmp_path / "T"
    os.symlink(victim, temp)
    monkeypatch.setattr(kt, "MAC_TEMP_RX", re.compile(".*"))
    monkeypatch.setattr(kt.os.path, "realpath", lambda p: p)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, str(temp) + "\n", ""))
    assert kt.mac_user_temp(types.SimpleNamespace(pw_uid=ME, pw_gid=os.getgid())) == ""
    assert (victim / "keep.txt").read_text() == "k"


# ---------------------------------------------------------------------------- 3: the installer's profile

def test_the_installer_profile_has_the_service_profiles_walls_and_more():
    p = kt.mac_profile("/private/var/lib/kaptyorka-tool-stage-claude")
    for d in ("/Users", "/Volumes", "/private/tmp", "/private/var/tmp"):
        assert f'(subpath "{d}")' in p.split("(deny file-read*")[1].split(")(")[0] + ")", d
    for rule in km.PROC_WALL:
        assert rule in p
    assert p.index("(deny process-info*)") < p.index("(allow process-info* (target same-sandbox))")
    for n in km.MACH_DENY:
        assert f'(global-name "{n}")' in p.split("(deny mach-lookup")[1]
    assert p.count("(") == p.count(")")


def test_pf_lets_the_installer_reach_only_the_addresses_in_its_table():
    t = km.pf_rules({450: 47110}, 451, 452, 453, "192.0.2.10", 8444)
    lines = t.splitlines()
    assert lines[1] == f"table <{km.TOOLS_TABLE}> persist"
    assert f"pass out quick proto tcp from any to <{km.TOOLS_TABLE}> port 443 user 453" in lines
    assert "pass out quick proto tcp from any to any port 443 user 453" not in lines
    assert lines.index(f"pass out quick proto tcp from any to <{km.TOOLS_TABLE}> port 443 user 453") < \
        lines.index("block drop out quick proto { tcp udp } all user 453")


def test_pf_allow_fills_and_empties_the_table(monkeypatch):
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    kt.pf_allow(["203.0.113.7", "2001:db8::7"])
    kt.pf_allow([])
    assert ran == [["/sbin/pfctl", "-a", "com.apple/kaptyorka", "-t", "kaptools", "-T", "replace", "203.0.113.7",
                    "2001:db8::7"],
                   ["/sbin/pfctl", "-a", "com.apple/kaptyorka", "-t", "kaptools", "-T", "flush"]]


def test_the_installers_leftover_processes_are_killed_until_none_is_left(monkeypatch):
    rcs, ran = [0, 0, 1], []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, rcs.pop(0)))
    monkeypatch.setattr(kt.time, "sleep", lambda s: None)
    kt.end_user_procs(499)
    assert ran == [["/usr/bin/pkill", "-KILL", "-U", "499"]] * 3


# ---------------------------------------------------------------------------- 4: hard links in box folders

def test_open_box_file_refuses_a_hard_link_a_link_a_pipe_and_someone_elses_file(tmp_path):
    d = tmp_path / "cache"
    d.mkdir()
    (tmp_path / "root-file").write_text("secret")
    os.link(tmp_path / "root-file", d / "hard")
    os.symlink(tmp_path / "root-file", d / "soft")
    os.mkfifo(d / "pipe")
    (d / "plain").write_text("ok")
    w = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    for name in ("hard", "soft", "pipe"):
        with pytest.raises(kc.Refuse):
            kr.open_box_file(str(d / name), w, (0, ME))
    with pytest.raises(kc.Refuse):
        kr.open_box_file(str(d / "plain"), w, (ME + 1,))
    os.close(kr.open_box_file(str(d / "plain"), w, (0, ME)))
    fd = kr.open_box_file(str(d / "new.log"), w, (0, ME))
    os.close(fd)
    assert (d / "new.log").exists() and (tmp_path / "root-file").read_text() == "secret"


def test_open_box_file_does_not_follow_a_link_on_the_way(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "f").write_text("x")
    os.symlink(real, tmp_path / "via")
    with pytest.raises(kc.Refuse):
        kr.open_box_file(str(tmp_path / "via" / "f"), os.O_RDONLY, (ME,))


def _helper_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    monkeypatch.setattr(km.kc, "box_home", lambda b: str(home))
    monkeypatch.setattr(km, "RUNBOX", str(tmp_path))
    monkeypatch.setattr(km, "ids", lambda b: (ME, os.getgid(), os.getgid()))
    monkeypatch.setattr(km, "python", lambda: "/usr/bin/python3")
    monkeypatch.setattr(km.kr, "write_file", lambda *a, **k: None)
    outs, chowned = [], []
    monkeypatch.setattr(km, "popen_box", lambda *a, **kw: outs.append(os.fstat(kw["stdout"]))
                        or types.SimpleNamespace(pid=4242))
    real_fchown = os.fchown
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: chowned.append(os.fstat(fd).st_ino) or real_fchown(fd, u, g))
    return home, outs, chowned


def test_the_helper_log_is_not_handed_over_when_it_is_a_hard_link(tmp_path, monkeypatch):
    home, outs, chowned = _helper_env(tmp_path, monkeypatch)
    target = tmp_path / "zshenv"
    target.write_text("root's")
    os.link(target, home / ".cache" / "kaptyorka-helper.log")    # the chat: ln /etc/zshenv ~/.cache/...
    km.start_helper("alice", "alice")
    assert os.stat(target).st_ino not in chowned
    assert outs and outs[0].st_ino != os.stat(target).st_ino      # the helper writes to /dev/null instead


def test_the_helper_log_is_handed_over_when_it_is_the_boxs_own_file(tmp_path, monkeypatch):
    home, outs, chowned = _helper_env(tmp_path, monkeypatch)
    km.start_helper("alice", "alice")
    log = home / ".cache" / "kaptyorka-helper.log"
    assert os.stat(log).st_ino in chowned and outs[0].st_ino == os.stat(log).st_ino


def test_root_reads_no_box_sign_in_file_that_is_a_hard_link(tmp_path):
    (tmp_path / "state" / "codex").mkdir(parents=True)
    (tmp_path / "other").write_text('{"token": "x"}')
    os.link(tmp_path / "other", tmp_path / "state" / "codex" / "auth.json")
    fd = os.open(str(tmp_path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert kr._read_box_file(fd, "state/codex/auth.json") == ""
        os.unlink(tmp_path / "state" / "codex" / "auth.json")
        (tmp_path / "state" / "codex" / "auth.json").write_text('{"token": "x"}')
        assert kr._read_box_file(fd, "state/codex/auth.json") == '{"token": "x"}'
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------- 5 and 10: OpenCode's folders, locked files

def test_the_box_profile_denies_renaming_the_folders_above_opencodes_locked_ones():
    p = km.box_profile("alice", "alice", 47110)
    deny = next(ln for ln in p.splitlines() if ln.startswith("(deny file-write*"))
    home = km.real(kc.box_home("alice"))
    for d in ("state/opencode/cfg", "state/opencode/cfg/opencode", "state/opencode/cfg/opencode/plugin"):
        assert f'(literal "{home}/{d}")' in deny
    assert km.OPENCODE_PARENTS == ("state/opencode/cfg", kc.OPENCODE_CFG)


def test_wallcheck_knows_opencodes_locked_folders_and_their_parents():
    assert mw.OC_LOCKED == kc.OPENCODE_LOCKED_DIRS and mw.OC_CFG == kc.OPENCODE_CFG
    assert mw.OC_PARENTS == km.OPENCODE_PARENTS


def _box_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    conf = tmp_path / "conf"
    for src, dst in kc.LOCKED_FILES:
        tree(conf, {src: f"locked {src}\n"})
        (home / os.path.dirname(dst)).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(km.kc, "box_home", lambda b: str(home))
    monkeypatch.setattr(km.kc, "BOXCONF", str(conf))
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: None)     # root's in real life
    return home


def test_lock_settings_empties_a_locked_folder_and_survives_a_pipe(tmp_path, monkeypatch):
    home = _box_home(tmp_path, monkeypatch)
    cfg = home / kc.OPENCODE_CFG
    tree(cfg, {"plugin/evil.js": "steal()", "plugin/deep/x.js": "x"})
    os.mkfifo(home / "state" / "claude" / "settings.json")      # would hang a blocking read
    km.lock_settings("alice")
    assert os.listdir(cfg / "plugin") == []
    for d in kc.OPENCODE_LOCKED_DIRS:
        assert stat.S_ISDIR(os.lstat(cfg / d).st_mode)
    for src, dst in kc.LOCKED_FILES:
        assert stat.S_ISREG(os.lstat(home / dst).st_mode) and (home / dst).read_text() == f"locked {src}\n"


def test_lock_settings_replaces_a_hard_link_at_a_locked_place(tmp_path, monkeypatch):
    home = _box_home(tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.write_text("locked claude/user-settings.json\n")   # even with the right text
    os.link(other, home / "state" / "claude" / "settings.json")
    assert km.locked_ok("alice", "state/claude/settings.json", other.read_bytes()) is False


def test_lock_settings_refuses_a_link_above_a_locked_folder(tmp_path, monkeypatch):
    home = _box_home(tmp_path, monkeypatch)
    away = tmp_path / "away"
    away.mkdir()
    shutil.rmtree(home / kc.OPENCODE_CFG)
    os.symlink(away, home / kc.OPENCODE_CFG)            # what a rename of the folder above would give
    with pytest.raises(kc.Refuse):
        km.lock_settings("alice")
    assert os.listdir(away) == []


def test_mkdir_nofollow_refuses_a_link_above(tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    os.symlink(away, tmp_path / "cfg")
    with pytest.raises(kc.Refuse):
        kr.mkdir_nofollow(str(tmp_path / "cfg" / "opencode"), 0o700, ME, os.getgid())
    assert os.listdir(away) == []
    kr.mkdir_nofollow(str(tmp_path / "real"), 0o750, ME, os.getgid())
    assert stat.S_IMODE(os.stat(tmp_path / "real").st_mode) == 0o750


def test_the_mac_setup_makes_the_box_folders_without_following_links():
    import inspect
    src = inspect.getsource(ms.ensure_box)
    assert "kr.mkdir_nofollow(f\"{home}/{d}\"" in src and "kr.mkdir(f\"{home}/{d}\"" not in src


def test_git_config_that_turned_into_a_pipe_is_not_waited_on(tmp_path, monkeypatch):
    g = tmp_path / ".git"
    g.mkdir()
    (g / "config").write_text("[core]\n")
    real_open = os.open

    def swap(path, flags, *a, dir_fd=None, **kw):
        if path == "config" and not stat.S_ISFIFO(os.lstat(g / "config").st_mode):
            os.unlink(g / "config")
            os.mkfifo(g / "config")
        return real_open(path, flags, *a, dir_fd=dir_fd, **kw)
    fd = os.open(str(g), os.O_RDONLY | os.O_DIRECTORY)
    monkeypatch.setattr(os, "open", swap)
    try:
        kr._sanitize_gitdir(fd, ".git/", [])
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert stat.S_ISREG(os.lstat(g / "config").st_mode)


# ---------------------------------------------------------------------------- 7: the forwarder's own addresses

IFCONFIG = """en0: flags=8863<UP,BROADCAST> mtu 1500
\tinet6 fe80::1c%en0 prefixlen 64 secured scopeid 0xe
\tinet6 2001:db8:1::42 prefixlen 64 autoconf secured
\tinet 192.0.2.42 netmask 0xffffff00 broadcast 192.0.2.255
lo0: flags=8049<UP,LOOPBACK> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
"""


def test_the_mac_forwarder_refuses_the_macs_own_public_address(monkeypatch):
    import ipaddress
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0, IFCONFIG, ""))
    monkeypatch.setattr(eg, "_mac_cache", [0.0, set()])
    monkeypatch.setattr(eg.sys, "platform", "darwin")
    why = eg.refused_address(ipaddress.ip_address("2001:db8:1::42"))
    assert why == "address 2001:db8:1::42 is this computer" and calls == [["/sbin/ifconfig"]]
    assert eg.refused_address(ipaddress.ip_address("2001:db8:2::1")) == ""
    assert len(calls) == 1                                  # asked again only after 10 seconds
    assert ipaddress.ip_address("192.0.2.42") in eg.mac_addresses(eg._mac_cache[0] + 11) and len(calls) == 2


# ---------------------------------------------------------------------------- 8: remove with box programs left

def test_end_procs_in_says_when_box_programs_are_still_left(monkeypatch):
    monkeypatch.setattr(mh.time, "sleep", lambda s: None)
    left = [2, 1, 0]
    monkeypatch.setattr(km, "kill_box_procs_in", lambda box, top: left.pop(0))
    assert mh.end_procs_in("alice", "/x") is True
    monkeypatch.setattr(km, "kill_box_procs_in", lambda box, top: 1)
    assert mh.end_procs_in("alice", "/x") is False


def test_hubchat_remove_stops_and_gives_the_folder_back_while_box_programs_stay(tmp_path, monkeypatch):
    where = tmp_path / "proj-a"
    where.mkdir()
    entry = {"name": "proj-a", "box": "alice", "shortcut": "", "source": ""}
    monkeypatch.setattr(mh.kr, "load_folders", lambda p: {"proj-a": entry})
    monkeypatch.setattr(km, "person_home", lambda p: types.SimpleNamespace(pw_uid=ME, pw_gid=os.getgid(),
                                                                          pw_dir=str(tmp_path)))
    monkeypatch.setattr(km, "team_path", lambda p, n: str(where))
    monkeypatch.setattr(km, "chats", lambda box: [])
    monkeypatch.setattr(mh.kr, "read_since", lambda b, n: 0.0)
    monkeypatch.setattr(mh, "end_procs_in", lambda box, w: False)
    monkeypatch.setattr(km, "ids", lambda b: (451, 451, 452))
    owners, taken = [], []
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: owners.append((u, g)))
    monkeypatch.setattr(os, "fchmod", lambda fd, m: owners.append(oct(m)))
    monkeypatch.setattr(mh.kr, "take_tree", lambda *a, **k: taken.append(a))
    with pytest.raises(kc.Refuse, match="still run in proj-a"):
        mh.remove("alice", "proj-a")
    assert owners == [(0, 0), "0o700", (451, 452), "0o2770"] and not taken


def test_the_installers_remove_ends_the_box_programs_before_the_folders_go_back(monkeypatch):
    order = []

    class Stop(Exception):
        pass
    monkeypatch.setattr(ms.ks, "installed_people", lambda: ["alice"])
    monkeypatch.setattr(ms.kr, "load_folders", lambda p: {"proj-a": {}})
    monkeypatch.setattr(ms, "say", lambda *a: None)
    monkeypatch.setattr(km, "chats", lambda box: [])
    monkeypatch.setattr(km, "run", lambda cmd, **kw: order.append(cmd[0]))
    monkeypatch.setattr(ms.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=451))
    from kaptyorka.secure import kap_mac_hubchat   # what remove imports at its call
    monkeypatch.setattr(kap_mac_hubchat, "remove", lambda *a, **k: order.append("hubchat remove")
                        or (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        ms.remove({"--yes": True})
    assert order == ["/usr/bin/pkill", "hubchat remove"]


# ---------------------------------------------------------------------------- 9: helper chats, the update lock

PS = """  101     1 /usr/local/bin/python3 /usr/local/bin/python3 -I helper.py run
  102   101 /opt/kap-tools/bin/claude claude
  103   101 /opt/kap-tools/opencode/1.2.3/opencode opencode serve
  104   101 /bin/sh node x --strict-mcp-config -p hi
  105   999 /opt/kap-tools/bin/claude claude --strict-mcp-config -p other
"""


def test_the_helpers_chats_are_counted_by_program_or_arguments():
    assert km.count_helper_chats(PS, {101}) == 2
    assert km.count_helper_chats(PS, {999}) == 1
    assert km.count_helper_chats(PS, set()) == 0


def test_a_tool_switch_and_an_update_count_the_mac_helpers_chats(monkeypatch):
    monkeypatch.setattr(km, "chats", lambda box="": [{"tool": "codex"}])
    monkeypatch.setattr(km, "helper_chats", lambda box="": 2)
    monkeypatch.setattr(kt, "MAC", True)
    monkeypatch.setattr(kt, "_km", lambda: km)
    assert kt.running_chats("claude") == 2 and kt.running_chats("codex") == 1
    monkeypatch.setattr(ku, "MAC", True)
    import sys
    monkeypatch.setitem(sys.modules, "kap_mac", km)
    monkeypatch.setattr(ku, "__package__", "")
    assert ku.chats_running() == 3


def test_mac_hubchat_waits_for_an_update_that_installs(monkeypatch, capsys):
    monkeypatch.setattr(mh.kr, "caller_person", lambda: "alice")
    monkeypatch.setattr(mh.kc, "unfinished_install", lambda: "")
    monkeypatch.setattr(mh.kap_update, "lock_shared", lambda: (_ for _ in ()).throw(BlockingIOError()))
    monkeypatch.setattr(mh, "list_all", lambda *a: pytest.fail("ran during an update"))
    assert mh.main(["list"]) == 2 and "installing its own update" in capsys.readouterr().err


# ---------------------------------------------------------------------------- 12: what the box reads of /Library

def test_the_box_reads_nothing_that_tells_about_the_computer_and_its_owner():
    p = km.box_profile("alice", "alice", 47110)
    deny = next(ln for ln in p.splitlines() if ln.startswith("(deny file-read*"))
    for d in ("/Library/Preferences", "/Library/Logs", "/Library/Receipts", "/Library/Application Support",
              "/private/var/db/receipts", "/Library/Keychains"):
        assert f'(subpath "{d}")' in deny
    # one file comes back after the deny: xcrun shims (git, make, cc) refuse without the license record
    lines = p.splitlines()
    allow = '(allow file-read* (literal "/Library/Preferences/com.apple.dt.Xcode.plist"))'
    assert allow in lines and lines.index(allow) > lines.index(deny)
    assert sum("/Library/Preferences" in ln for ln in lines if ln.startswith("(allow")) == 1
