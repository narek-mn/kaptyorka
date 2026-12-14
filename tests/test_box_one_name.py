"""The box's tool is one name, `kaptyorka`: its script (join, leave, page, repair run as the
person through sudo; the rest goes to the root program), the compact `list`, the old alias and
install.sh's key. Nothing here runs real sudo or touches /etc/kaptyorka."""
import os
import re
import shutil
import stat
import subprocess
import sys

import pytest

from kaptyorka.secure import kap_hubchat as hc
from kaptyorka.secure import kap_release as rel
from kaptyorka.secure import kapcommon as kc

ROOT = os.path.join(os.path.dirname(__file__), "..")
SCRIPT = os.path.join(ROOT, "src", "kaptyorka", "secure", "files", "kaptyorka")
bash_only = pytest.mark.skipif(not shutil.which("sh"), reason="needs sh")


def make_tool(tmp_path, relay_conf=None):
    """The script with its two folders moved into tmp_path, a fake sudo that records its argv
    and a fake browser opener first on PATH."""
    etc, lib, bin_ = tmp_path / "etc", tmp_path / "lib", tmp_path / "bin"
    for d in (etc, lib, bin_):
        d.mkdir()
    if relay_conf is not None:
        (etc / "relay.conf").write_text(relay_conf)
    text = open(SCRIPT).read().replace("L=/usr/local/libexec/kaptyorka", f"L={lib}") \
        .replace("E=/etc/kaptyorka;", f"E={etc};").replace("E=/private/etc/kaptyorka;", f"E={etc};")
    tool = tmp_path / "kaptyorka"
    tool.write_text(text)
    log = tmp_path / "calls"
    for name in ("sudo", "xdg-open", "open"):
        p = bin_ / name
        p.write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n')
        p.chmod(0o755)
    return tool, bin_, log, lib


def run(tool, bin_, *args, stdin=""):
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(bin_)}
    return subprocess.run(["sh", str(tool), *args], input=stdin, capture_output=True, text=True, env=env, timeout=20)


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


@bash_only
def test_join_runs_the_installer_rejoin_with_sudo(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    r = run(tool, bin_, "join", "https://192.0.2.10:8444/i/abc#sha256=ff")
    assert r.returncode == 0 and calls(log) == [f"sudo {lib}/installer rejoin https://192.0.2.10:8444/i/abc#sha256=ff"]
    assert run(tool, bin_, "join").returncode == 2 and len(calls(log)) == 1


@bash_only
def test_leave_asks_once_and_removes_only_on_yes(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    for answer in ("\n", "n\n", ""):
        assert run(tool, bin_, "leave", stdin=answer).returncode == 0
    assert calls(log) == []
    run(tool, bin_, "leave", stdin="y\n")
    assert calls(log) == [f"sudo {lib}/installer remove"]


@bash_only
def test_repair_runs_the_installer_repair(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    run(tool, bin_, "repair")
    assert calls(log) == [f"sudo {lib}/installer repair"]


@bash_only
def test_page_opens_the_hub_address_and_prints_it_without_a_token(tmp_path):
    tool, bin_, log, _ = make_tool(tmp_path, "hub_ip=192.0.2.10\nhub_port=8444\nhub_sha256=ab12\nname=box-1\n")
    r = run(tool, bin_, "page")
    assert r.returncode == 0 and r.stdout.strip() == "https://192.0.2.10:8444/"
    assert "ab12" not in r.stdout and calls(log) in (["xdg-open https://192.0.2.10:8444/"], ["open https://192.0.2.10:8444/"])


@bash_only
def test_page_without_a_hub_address_says_so_and_opens_nothing(tmp_path):
    tool, bin_, log, _ = make_tool(tmp_path)
    r = run(tool, bin_, "page")
    assert r.returncode == 2 and "kaptyorka join" in r.stderr and calls(log) == []


@bash_only
def test_other_commands_go_to_the_root_program_with_sudo_n(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    run(tool, bin_, "list", "-v")
    assert calls(log) == [f"sudo -n {lib}/hubchat-root list -v"]


def test_script_is_executable_and_the_installer_puts_it_under_both_names():
    assert os.stat(SCRIPT).st_mode & stat.S_IXUSR
    assert kc.BOX_BINS == ("/usr/local/bin/kaptyorka", "/usr/local/bin/hubchat")
    for f in ("kap_setup.py", "kap_mac_setup.py"):
        src = open(os.path.join(ROOT, "src", "kaptyorka", "secure", f)).read()
        assert "kc.BOX_BINS" in src and '"/usr/local/bin/hubchat"' not in src


def test_help_names_the_one_tool_and_every_command():
    for cmd in ("add", "remove", "list", "page", "join", "leave", "repair", "update-tools", "token-rotate"):
        assert f"kaptyorka {cmd}" in hc.USAGE
    assert "hubchat" not in hc.USAGE


def test_user_facing_text_does_not_say_hubchat():
    secure = os.path.join(ROOT, "src", "kaptyorka", "secure")
    for f in sorted(os.listdir(secure)):
        if f.endswith(".py"):
            for n, ln in enumerate(open(os.path.join(secure, f)), 1):
                for m in ([] if "BOX_BINS" in ln else re.finditer(r"(?<![\w/-])hubchat(?![\w-])", ln)):
                    pytest.fail(f"{f}:{n}: {ln.strip()}")


def fake_list(monkeypatch, problems, folders=2):
    out = []
    monkeypatch.setattr(hc.kr, "say", lambda *lines: out.extend(lines))
    monkeypatch.setattr(hc.kr, "load_folders", lambda p: {f"proj-{c}": {"box": "alice", "shortcut": "/h/x", "source": ""}
                                                         for c in "ab"[:folders]})
    monkeypatch.setattr(hc.kr, "boxes_of", lambda p: ["alice"])
    monkeypatch.setattr(hc.kr, "chats", lambda b: [])
    monkeypatch.setattr(hc.kr, "tree_size", lambda p: 2048)
    monkeypatch.setattr(hc.kr, "open_dir", lambda p: (_ for _ in ()).throw(hc.Refuse("skip")))
    monkeypatch.setattr(hc.kr, "outside_check", lambda p, b: problems)
    monkeypatch.setattr(hc.kr, "agent_forward_warning", lambda p: [])
    monkeypatch.setattr(hc.kr, "git_safe_lines", lambda p: [])
    monkeypatch.setattr(hc.kap_update, "status_lines", lambda: ["kaptyorka 1.0.0; last update check: never"])
    monkeypatch.setattr(hc.kap_tools, "installed", lambda: {"claude": "2.1.0"})
    monkeypatch.setattr(hc, "warn_all", lambda p: None)
    monkeypatch.setattr(hc.kap_sshhost, "read_port", lambda box: 0)   # never this computer's own box
    return out


@pytest.mark.skipif(sys.platform != "linux", reason="the box SSH host is Linux only (macOS paths differ)")
def test_list_is_one_line_per_folder_the_ssh_line_and_one_summary_line(monkeypatch):
    out = fake_list(monkeypatch, [])
    hc.list_all("alice")
    assert len(out) == 5 and out[1].startswith("  proj-a  2 KB") and out[2].startswith("  proj-b")
    assert out[3] == "SSH host box: off (kaptyorka ssh turns it on)"   # the SSH host `box`, one line
    assert out[4].startswith("Self-check: all walls in place")


def test_list_shows_each_problem_and_v_shows_the_details(monkeypatch):
    out = fake_list(monkeypatch, ["wall W3 is missing"])
    hc.list_all("alice")
    assert any("wall W3 is missing" in ln for ln in out) and any("PROBLEMS" in ln for ln in out)
    out.clear()
    fake_list_out = fake_list(monkeypatch, [])
    hc.list_all("alice", True)
    text = "\n".join(fake_list_out)
    assert "shortcut:" in text and "AI tools in the box: claude 2.1.0" in text and "Box " in text


def test_list_takes_dash_v_and_nothing_else(monkeypatch):
    seen = []
    monkeypatch.setattr(hc.kr, "caller_person", lambda: "alice")
    monkeypatch.setattr(hc.kr, "old_login_hint", lambda p: [])
    monkeypatch.setattr(hc.kc, "unfinished_install", lambda: "")
    monkeypatch.setattr(hc.kap_update, "lock_shared", lambda: None)
    monkeypatch.setattr(hc, "list_all", lambda person, v=False: seen.append(v))
    assert hc.main(["list"]) == 0 and hc.main(["list", "-v"]) == 0 and hc.main(["list", "--force"]) == 2
    assert seen == [False, True]
    assert hc.main(["join", "x"]) == 2   # the root program never runs it


def test_install_sh_key_is_the_readme_key_and_the_release_key():
    sh = open(os.path.join(ROOT, "install.sh")).read()
    readme = open(os.path.join(ROOT, "README.md")).read()
    keys = lambda t: re.findall(r"^KEY='([^'\n]*)'", t, flags=re.M)
    assert keys(sh) == keys(readme) == [rel.RELEASE_KEY]
    assert subprocess.run(["bash", "-n", os.path.join(ROOT, "install.sh")]).returncode == 0


@bash_only
def test_version_reads_the_installed_version_without_sudo(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    assert run(tool, bin_, "--version").returncode == 2
    (tmp_path / "etc" / "version").write_text("1.2.3\n")
    for arg in ("--version", "version"):
        r = run(tool, bin_, arg)
        assert r.returncode == 0 and r.stdout == "kaptyorka 1.2.3\n"
    assert calls(log) == []


def test_the_old_login_note_looks_past_both_sudo_processes(monkeypatch):
    """sudo with use_pty runs the command under a second sudo: the shell is above both."""
    from kaptyorka.secure import kaproot as kr
    import grp, pwd
    procs = {30: {"Name": "sudo", "PPid": "20", "Uid": "0 0 0 0", "Groups": "0"},
             20: {"Name": "sudo", "PPid": "10", "Uid": "1000 0 0 0", "Groups": "0"},
             10: {"Name": "bash", "PPid": "1", "Uid": "1000 1000 1000 1000", "Groups": "1000 983"}}
    monkeypatch.setattr(kr.os, "getppid", lambda: 30)
    monkeypatch.setattr(kr, "_proc_status", lambda pid: procs.get(pid, {}))
    monkeypatch.setattr(grp, "getgrnam", lambda g: type("G", (), {"gr_gid": 983})())
    monkeypatch.setattr(pwd, "getpwnam", lambda p: type("P", (), {"pw_uid": 1000})())
    assert kr.old_login_hint("alice") == []
    procs[10]["Groups"] = "1000"  # a terminal from before the install
    assert kr.old_login_hint("alice")[0].startswith("Note: this terminal was opened before")


@bash_only
def test_update_runs_the_updater_now_with_sudo_and_status_is_list(tmp_path):
    tool, bin_, log, lib = make_tool(tmp_path)
    assert run(tool, bin_, "update").returncode == 0
    assert calls(log) == [f"sudo /usr/bin/python3 -I {lib}/kap_update.py run --now"]
    assert run(tool, bin_, "update", "x").returncode == 2 and len(calls(log)) == 1
    assert run(tool, bin_, "status", "-v").returncode == 0
    assert calls(log)[1] == f"sudo -n {lib}/hubchat-root list -v"


def test_help_names_update_and_status():
    assert "kaptyorka update " in hc.USAGE and "kaptyorka status " in hc.USAGE
