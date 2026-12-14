"""hubchat list warns when ~/.ssh/config turns SSH agent forwarding on (a fake `ssh -G`)."""
import os
import subprocess
from types import SimpleNamespace

import pytest

from kaptyorka.secure import kaproot as kr


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    (tmp_path / ".ssh").mkdir()
    pw = SimpleNamespace(pw_dir=str(tmp_path), pw_uid=os.getuid(), pw_gid=os.getgid())
    monkeypatch.setattr(kr.pwd, "getpwnam", lambda p: pw)

    def write(text, on=()):
        (tmp_path / ".ssh" / "config").write_text(text)

        def fake(cmd, **kw):
            assert cmd[:2] == ["ssh", "-G"] and kw["timeout"] == 5 and kw["user"] == pw.pw_uid
            assert kw["group"] == pw.pw_gid and kw["extra_groups"] == []  # no root groups kept
            fwd = "yes" if cmd[2] in on else "no"
            return subprocess.CompletedProcess(cmd, 0, f"host {cmd[2]}\nforwardagent {fwd}\n", "")
        monkeypatch.setattr(kr.subprocess, "run", fake)
    return write


def test_yes_on_one_host_names_it(cfg):
    cfg("Host box-1\n  HostName x\nHost wild-*\nHost box-2\n", on=("box-1",))
    out = kr.agent_forward_warning("alice")
    assert len(out) == 1 and "box-1" in out[0] and "box-2" not in out[0] and "ForwardAgent no" in out[0]


def test_all_no_prints_nothing(cfg):
    cfg("Host box-1\nHost *\n")
    assert kr.agent_forward_warning("alice") == []


def test_host_star_yes_says_every_host(cfg):
    cfg("Host box-1\nHost *\n  ForwardAgent yes\n", on=("*", "box-1"))
    out = kr.agent_forward_warning("alice")
    assert len(out) == 1 and "every host" in out[0]


def test_no_config_or_no_ssh_prints_nothing(tmp_path, monkeypatch, cfg):
    assert kr.agent_forward_warning("alice") == []  # no config file yet
    cfg("Host box-1\n")

    def missing(*a, **k):
        raise FileNotFoundError("ssh")
    monkeypatch.setattr(kr.subprocess, "run", missing)
    assert kr.agent_forward_warning("alice") == []


def test_a_fifo_or_a_symlink_is_not_read(tmp_path, cfg, monkeypatch):
    """Root reads the file: a FIFO must not hang it, a symlink must not point it elsewhere."""
    cfg("Host box-1\n", on=("box-1",))
    conf = tmp_path / ".ssh" / "config"
    elsewhere = tmp_path / "other"
    elsewhere.write_text("Host box-1\n")
    conf.unlink()
    conf.symlink_to(elsewhere)
    assert kr.agent_forward_warning("alice") == []
    conf.unlink()
    os.mkfifo(conf)
    assert kr.agent_forward_warning("alice") == []  # returns at once, no writer needed


def test_a_file_someone_else_owns_is_not_read(cfg, monkeypatch):
    cfg("Host box-1\n", on=("box-1",))
    assert kr.agent_forward_warning("alice") != []
    real = kr.os.fstat
    monkeypatch.setattr(kr.os, "fstat", lambda fd: os.stat_result(
        (real(fd).st_mode, 0, 0, 1, os.getuid() + 1, 0, 0, 0, 0, 0)))
    assert kr.agent_forward_warning("alice") == []
