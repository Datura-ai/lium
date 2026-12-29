"""Step 2 hung for hours on a first install: the install script's sudo password prompt sat under the step spinner,
drawn over and never seen. The password is now asked before any spinner, and the script gets no terminal input."""
import contextlib
import subprocess
import sys
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.commands import mine

_HK = "5" + "F" * 47


def _sudo_host(monkeypatch, *, cached: bool, password_ok: bool = True, tty: bool = True):
    calls = []
    monkeypatch.setattr(mine, "_keep_sudo_fresh", lambda: calls.append(("keepalive", {})))

    def fake_run(args, **kw):
        calls.append((args, kw))
        if args == ["sudo", "-n", "true"]:
            return SimpleNamespace(returncode=0 if cached else 1)
        return SimpleNamespace(returncode=0 if password_ok else 1)

    monkeypatch.setattr(mine.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: tty))
    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_a_password_sudo_is_asked_at_the_terminal_with_nothing_captured(monkeypatch):
    calls = _sudo_host(monkeypatch, cached=False)
    mine._settle_sudo()
    assert [a for a, _ in calls] == [["sudo", "-n", "true"], ["sudo", "-v"], "keepalive"]
    assert calls[1][1] == {}  # sudo -v reads and writes the terminal itself


@pytest.mark.parametrize("cached, tty", [(True, True), (False, False)])
def test_no_prompt_when_sudo_is_cached_or_there_is_no_terminal(monkeypatch, cached, tty):
    calls = _sudo_host(monkeypatch, cached=cached, tty=tty)
    mine._settle_sudo()
    assert ["sudo", "-v"] not in [a for a, _ in calls]


def test_the_cached_password_is_kept_fresh_for_the_whole_run(monkeypatch):
    # review on #502: a 15 s sudo timestamp lapsed during an 18 s step 1 and step 2's sudo -n was refused
    calls = _sudo_host(monkeypatch, cached=True)
    mine._settle_sudo()
    assert [a for a, _ in calls] == [["sudo", "-n", "true"], "keepalive"]


def test_keepalive_renews_without_prompting_until_sudo_refuses(monkeypatch):
    import threading

    runs = []

    def fake_run(args, **kw):
        runs.append(args)
        return SimpleNamespace(returncode=0 if len(runs) < 3 else 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    started = []
    real_thread = threading.Thread
    monkeypatch.setattr(threading, "Thread", lambda **kw: started.append(real_thread(**kw)) or started[-1])
    mine._keep_sudo_fresh()
    started[0].join(5)
    assert started[0].daemon and not started[0].is_alive()
    assert runs == [["sudo", "-n", "-v"]] * 3


def test_a_refused_password_stops_before_the_steps(monkeypatch):
    _sudo_host(monkeypatch, cached=False, password_ok=False)
    with pytest.raises(Exception, match="log in as root"):
        mine._settle_sudo()


def test_the_install_script_gets_no_terminal_input(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "install_executor_on_ubuntu.sh").touch()
    monkeypatch.setattr(mine, "_wait_for_dpkg", lambda sudo, waiter: None)
    cmds = []
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: cmds.append(cmd) or ("", ""))
    mine._install_executor_tools(tmp_path)
    assert isinstance(cmds[0], str) and cmds[0].endswith("< /dev/null")


def test_sudo_is_settled_before_the_first_step_spinner(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(mine, "_settle_sudo", lambda: order.append("sudo"))

    @contextlib.contextmanager
    def step(n, total, message):
        order.append(f"step {n}")
        yield lambda text: None

    monkeypatch.setattr(mine, "timed_step_status", step)
    monkeypatch.setattr(mine, "_clone_or_update_repo", lambda *a: (_ for _ in ()).throw(SystemExit(99)))
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path / "node")])
    assert result.exit_code == 99, result.output
    assert order == ["sudo", "step 1"]
