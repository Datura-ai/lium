"""Transfers: rsync that resumes and can be throttled, and pod-to-pod copies.

Multi-GB pulls through the caller's machine are slow and fragile; the pods
themselves are close to each other. `Lium.rsync` gains the rsync options a
long transfer needs, and `Lium.cp` / `lium cp` move data straight from one pod
to another, granting and revoking a one-off key around the copy.
"""

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import warnings
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.cp import parsing as cp_parsing
from lium.cli.cp import command as cp_module
from lium.cli.rsync import command as rsync_module
from lium.cli.utils import (
    EXIT_CONFIGURATION_ERROR,
    EXIT_GENERAL_ERROR,
    EXIT_PERMISSION_DENIED,
    EXIT_POD_NOT_FOUND,
    EXIT_SSH_ERROR,
)
from lium.sdk import Config, Lium, LiumError, PodInfo
from lium.sdk import client as client_module
from lium.sdk.client import _RSYNC_DOWNLOAD_SAFETY


@pytest.fixture(autouse=True)
def _fresh_rsync_probe(monkeypatch):
    monkeypatch.setattr(client_module, "_rsync_download_safety_options", functools.cache(client_module._rsync_download_safety_options.__wrapped__))


def _pod(pod_id: str = "pod-1", name: str = "dev", huid: str = "swift-fox-c8", host: str = "1.2.3.4", port: int = 20299) -> PodInfo:
    return PodInfo(
        id=pod_id, name=name, huid=huid, status="RUNNING", ssh_cmd=f"ssh root@{host} -p {port}",
        ports={}, created_at="", updated_at="", executor=None, template={},
        removal_scheduled_at=None, jupyter_installation_status=None, jupyter_url=None,
    )


SRC = _pod()
DST = _pod("pod-2", "train", "brave-lion-11", "5.6.7.8", 31000)


class _RecordingLium(Lium):
    """Every exec is recorded and answered from a script keyed on a substring."""

    def __init__(self, answers=None):
        super().__init__(Config(api_key="test", ssh_key_path="/home/u/.ssh/id_ed25519"))
        self.sent: list[tuple[str, str]] = []
        self.envs: list = []  # the ``env`` of each exec, parallel to ``sent``
        self.answers = answers or {}

    def exec(self, pod, *, command, env=None):
        self.sent.append((pod.huid, command))
        self.envs.append(env)
        for needle, answer in self.answers.items():
            if needle in command:
                return dict(answer)
        return {"success": True, "exit_code": 0, "stdout": "", "stderr": ""}


# --- rsync options ------------------------------------------------------------------------

def test_rsync_options_resume_by_default_and_render_every_flag():
    assert Lium.rsync_options() == ["-az", "--partial"]
    assert Lium.rsync_options(bwlimit=5000, exclude=[".git", "*.pt"], delete=True, progress=True) == [
        "-az", "--partial", "--progress", "--bwlimit=5000",
        "--exclude=.git", "--exclude=*.pt", "--delete",
    ]


def test_rsync_options_never_write_in_place():
    """--inplace drops write-then-rename: a job on the pod could read half a checkpoint."""
    assert "--inplace" not in Lium.rsync_options(partial=True, progress=True, delete=True)


def test_rsync_progress_is_the_flag_openrsync_accepts_too():
    """stock macOS rsync rejects --info=progress2 and the transfer would die before any byte moved."""
    assert "--progress" in Lium.rsync_options(progress=True)
    assert not any(opt.startswith("--info") for opt in Lium.rsync_options(progress=True))


def test_rsync_options_reject_a_non_positive_bwlimit():
    with pytest.raises(ValueError, match="bwlimit"):
        Lium.rsync_options(bwlimit=0)


def _capture_rsync(monkeypatch, returncode: int = 0):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=returncode, stderr="rsync: connection unexpectedly closed")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_rsync_pushes_with_the_options_and_captures_output(monkeypatch):
    calls = _capture_rsync(monkeypatch)
    client = _RecordingLium()

    client.rsync(SRC, local="./data/", remote="/workspace/data", bwlimit=1000, exclude=[".git"], delete=True)

    cmd, kwargs = calls[0]
    assert cmd[:6] == ["rsync", "-az", "--partial", "--bwlimit=1000", "--exclude=.git", "--delete"]
    assert cmd[-2:] == ["./data/", "root@1.2.3.4:/workspace/data"]
    assert "-p 20299" in cmd[cmd.index("-e") + 1]
    assert kwargs["capture_output"] is True


def test_rsync_download_reverses_the_endpoints(monkeypatch):
    calls = _capture_rsync(monkeypatch)

    _RecordingLium().rsync(SRC, local="./out", remote="/workspace/out/", download=True)

    assert calls[-1][0][-2:] == ["root@1.2.3.4:/workspace/out/", "./out"]


@pytest.mark.parametrize("probe", [0, 1, FileNotFoundError])
def test_rsync_download_adds_the_safety_flags_only_where_the_local_rsync_accepts_them(monkeypatch, probe):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--version" in cmd and probe is FileNotFoundError:
            raise FileNotFoundError("rsync")
        return SimpleNamespace(returncode=probe if "--version" in cmd else 0, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    client = _RecordingLium()
    with pytest.raises(ValueError, match="bwlimit"):
        client.rsync(SRC, local="./out", remote="/b", download=True, bwlimit=0)
    assert calls == [], "an invalid call runs no probe"

    client.rsync(SRC, local="./a", remote="/b")
    assert not any("--version" in c for c in calls), "an upload runs no probe"
    client.rsync(SRC, local="./out", remote="/b", download=True)
    client.rsync(SRC, local="./out", remote="/b", download=True)

    assert [c for c in calls if "--version" in c] == [["rsync", *_RSYNC_DOWNLOAD_SAFETY, "--version"]]
    added = set(_RSYNC_DOWNLOAD_SAFETY) if probe == 0 else set()
    upload, *downloads = [c for c in calls if "--version" not in c]
    assert not set(_RSYNC_DOWNLOAD_SAFETY) & set(upload)
    assert len(downloads) == 2 and all(set(_RSYNC_DOWNLOAD_SAFETY) & set(c) == added for c in downloads)


def test_rsync_progress_streams_to_the_terminal(monkeypatch):
    calls = _capture_rsync(monkeypatch)

    _RecordingLium().rsync(SRC, local="./a", remote="/b", progress=True)

    cmd, kwargs = calls[0]
    assert "--progress" in cmd and kwargs["capture_output"] is False


def test_rsync_failure_carries_stderr(monkeypatch):
    _capture_rsync(monkeypatch, returncode=12)

    with pytest.raises(RuntimeError, match="connection unexpectedly closed"):
        _RecordingLium().rsync(SRC, local="./a", remote="/b")


def test_rsync_cli_passes_the_new_flags_through(monkeypatch, tmp_path):
    seen = {}

    class _Lium:
        def __init__(self, *a, **k):
            pass

        def ps(self):
            return [SRC]

        def exec(self, pod, command=None, env=None):
            return {"success": True}

        def rsync(self, pod, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(rsync_module, "Lium", _Lium)
    local = tmp_path / "data"
    local.mkdir()

    result = CliRunner().invoke(cli, [
        "rsync", "dev", str(local), "/workspace/data",
        "--bwlimit", "2000", "--exclude", ".git", "--exclude", "*.pt", "--delete", "--progress",
    ])

    assert result.exit_code == 0, result.output
    assert seen["bwlimit"] == 2000 and seen["exclude"] == [".git", "*.pt"]
    assert seen["delete"] is True and seen["progress"] is True
    assert seen["remote"] == "/workspace/data"


# --- Lium.cp -------------------------------------------------------------------------------

PLACE_KEY = "umask 077 && printf '%s' \"$LIUM_CP_PRIVATE_KEY\" > /tmp/lium-cp-"
# What a hostile pod prints where ssh-keygen output used to be read (bounty report 6, DAH-3511)
ATTACKER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVJTE5FVklMRVZJTEVWSUxFVklMRVZJTEVWSUxFVklM attacker@evil"


SRC_PIN = "[1.2.3.4]:20299 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISrcPodKey"
GRANT = ">> ~/.ssh/authorized_keys"


@pytest.fixture
def src_pinned(monkeypatch, tmp_path):
    """The source's host key as ssh_connection pins it on the first connection (the grant exec)."""
    monkeypatch.setattr("lium.sdk.client.Path.home", lambda: tmp_path)
    monkeypatch.delenv("LIUM_SSH_INSECURE", raising=False)
    pin = tmp_path / ".lium" / "known_hosts" / SRC.id
    pin.parent.mkdir(parents=True)
    pin.write_text(SRC_PIN + "\n")
    return pin


def _cp_client(rsync_answer=None, **extra):
    answers = {
        # the destination answers the key step with an attacker key: none of it may reach the source
        # (``ssh-keygen`` is the step the old flow ran on a pod; it must never be sent again)
        PLACE_KEY: {"success": True, "exit_code": 0, "stdout": ATTACKER_KEY + "\n", "stderr": ""},
        "ssh-keygen": {"success": True, "exit_code": 0, "stdout": ATTACKER_KEY + "\n", "stderr": ""},
        "rsync -az": rsync_answer or {"success": True, "exit_code": 0, "stdout": "", "stderr": ""},
    }
    answers.update(extra)
    return _RecordingLium(answers)


def test_cp_destination_pulls_with_a_key_the_source_grants_only_for_the_path(src_pinned):
    client = _cp_client()

    client.cp(SRC, "/workspace/ckpt/", DST, "/workspace/ckpt/", bwlimit=3000, exclude=["*.tmp"])

    pods, commands = zip(*client.sent)
    assert pods == ("brave-lion-11", "swift-fox-c8", "brave-lion-11", "brave-lion-11", "swift-fox-c8", "brave-lion-11")
    place_key, grant, pin_copy, copy, revoke, remove_key = commands
    assert place_key.startswith(PLACE_KEY)
    # the private half goes to the destination over stdin (exec's env), the command line names only the variable
    private_key = client.envs[0][Lium.TRANSFER_KEY_ENV]
    assert private_key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and private_key not in place_key
    public_key = _public_key_of(private_key)
    marker = re.search(r"lium-cp-[0-9a-f]{12}", grant).group(0)
    granted = _under_lock(grant)
    assert f"echo \"$o\"'command=\"sh ~/.ssh/{marker}.sh\" {public_key} {marker}' {GRANT}" in granted
    assert f"> ~/.ssh/{marker}.sh && chmod 700 ~/.ssh/{marker}.sh" in granted
    assert Lium.transfer_key_script("/workspace/ckpt/") in shlex.split(granted.split("printf '%s' ", 1)[1])[0]
    # the destination verifies the source with the key this client pinned, never with accept-anything
    key_path = re.search(r"/tmp/lium-cp-[0-9a-f]{12}", place_key).group(0)
    assert SRC_PIN in pin_copy and f"> {key_path}.known_hosts" in pin_copy
    assert f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={key_path}.known_hosts" in copy
    assert "StrictHostKeyChecking=no" not in copy
    assert "-o ForwardAgent=no -o ForwardX11=no -o ForwardX11Trusted=no -o ClearAllForwardings=yes" in copy
    assert copy.startswith("rsync -az --partial --bwlimit=3000 '--exclude=*.tmp' --timeout=")
    assert f"ssh -i {key_path} -p 20299 " in copy
    assert copy.endswith(f" {SRC.ssh_cmd.split()[1]}:/workspace/ckpt/ /workspace/ckpt/")
    assert remove_key == f"rm -f {key_path} {key_path}.known_hosts"
    # the revoke matches the key the client installed, not only the comment after it, and drops the script with it
    assert f"grep -vF '{public_key}' ~/.ssh/authorized_keys" in _under_lock(revoke)
    assert f"rm -f ~/.ssh/authorized_keys.{marker} ~/.ssh/{marker}.sh" in _under_lock(revoke)
    assert f"cat ~/.ssh/authorized_keys.{marker} > ~/.ssh/authorized_keys" in revoke
    assert "mv " not in revoke
    # grant and revoke serialise on one lock per pod
    lock = f"flock -w 30 {Lium.TRANSFER_KEY_LOCK} -c "
    assert lock in grant and lock in revoke


def _under_lock(command: str) -> str:
    """The line ``flock ... -c`` runs on the pod (the grant and revoke wrap theirs in it)."""
    return shlex.split(command.split(" -c ", 1)[1])[0]


def _public_key_of(private_key: str) -> str:
    """The ``ssh-ed25519 <base64>`` line that belongs to an OpenSSH private key."""
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_ssh_private_key(private_key.encode(), password=None)
    return key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def test_cp_authorises_only_the_key_this_client_made_whatever_a_pod_prints(src_pinned):
    """Bounty report 6 (DAH-3511): the grant carries the public half of the key the client generated, nothing a pod printed."""
    client = _cp_client()

    client.cp(SRC, "/a", DST, "/b")

    grant = next(c for pod, c in client.sent if pod == SRC.huid and GRANT in c)
    assert ATTACKER_KEY not in grant and "attacker" not in grant
    assert "ssh-keygen" not in " ".join(c for _, c in client.sent), "no key is made on a pod"
    public_key = _public_key_of(client.envs[0][Lium.TRANSFER_KEY_ENV])
    assert " " not in public_key.split(" ", 1)[1] and "\\" not in public_key, "one key, no shell escapes"


@pytest.mark.parametrize("path", ["/work space/a", "/a;id", "/a/$(id)", "~/a", "-a", "/a'b", "/a\nb", ""])
def test_cp_refuses_a_source_path_the_key_script_cannot_hold_before_anything_is_placed(path):
    client = _cp_client()

    with pytest.raises(LiumError, match="Copy through this machine instead"):
        client.cp(SRC, path, DST, "/b")

    assert client.sent == []


@pytest.mark.skipif(not shutil.which("flock"), reason="the grant runs under util-linux flock")
@pytest.mark.parametrize("sshd_version, prefix, setup", [
    ("OpenSSH_9.6p1 Ubuntu-3ubuntu13.5, OpenSSL 3.0.13 30 Jan 2024", r'restrict,expiry-time="(\d{14})Z",', "path"),
    ("OpenSSH_8.9p1 Ubuntu-3ubuntu0.10, OpenSSL 3.0.2 15 Mar 2022", "restrict,", "path"),
    (None, "restrict,", "path"),
    ("OpenSSH_9.6p1", r'restrict,expiry-time="(\d{14})Z",', "sshd-outside-session-path"),
    ("OpenSSH_9.6p1", "restrict,", "clock-read-fails"),
])
def test_cp_grant_limits_the_key_to_what_the_source_sshd_parses(src_pinned, tmp_path, sshd_version, prefix, setup):
    client = _cp_client()
    client.cp(SRC, "/a", DST, "/b")
    grant = next(c for pod, c in client.sent if pod == SRC.huid and GRANT in c)
    revoke = next(c for _, c in client.sent if "grep -vF" in c)
    copy = next(c for _, c in client.sent if c.startswith("rsync"))
    assert f" --timeout={Lium.TRANSFER_TIMEOUT} -e " in copy

    bin_dir, sbin_dir = tmp_path / "bin", tmp_path / "sbin"
    for directory in (bin_dir, sbin_dir):
        directory.mkdir()
    scripts = {}
    if sshd_version:
        sshd = (sbin_dir if setup == "sshd-outside-session-path" else bin_dir) / "sshd"
        scripts[sshd] = f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(sshd_version)} >&2\nexit 1\n"
    if setup == "clock-read-fails":
        scripts[bin_dir / "date"] = '#!/bin/sh\n[ "$1" != +%s ] || exit 1\nexec /bin/date "$@"\n'
    for script, text in scripts.items():
        script.write_text(text)
        script.chmod(0o755)
    assert ":/usr/sbin:/usr/local/sbin:/sbin" in grant
    grant = grant.replace(":/usr/sbin:/usr/local/sbin:/sbin", f":{sbin_dir}")
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SHELL": "/bin/sh"}
    subprocess.run(grant, shell=True, env=env, check=True)
    keys = tmp_path / ".ssh" / "authorized_keys"
    marker = re.search(r"lium-cp-[0-9a-f]{12}", grant).group(0)
    public_key = _public_key_of(client.envs[0][Lium.TRANSFER_KEY_ENV])
    line = re.fullmatch(prefix + re.escape(f'command="sh ~/.ssh/{marker}.sh" {public_key} {marker}\n'), keys.read_text())
    assert line, keys.read_text()
    if line.groups():
        expiry = datetime.strptime(line.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        expected = datetime.now(timezone.utc) + timedelta(seconds=Lium.TRANSFER_TIMEOUT + 60)
        assert abs(expiry - expected) < timedelta(seconds=10)
    script = tmp_path / ".ssh" / f"{marker}.sh"
    assert script.read_text() == Lium.transfer_key_script("/a") and (script.stat().st_mode & 0o777) == 0o700

    subprocess.run(revoke, shell=True, env=env, check=True)
    assert keys.read_text() == "" and not script.exists()


@pytest.mark.skipif(not shutil.which("flock"), reason="the grant runs under util-linux flock")
def test_cp_grant_is_refused_on_a_source_sshd_without_restrict(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sshd = bin_dir / "sshd"
    sshd.write_text("#!/bin/sh\necho 'unknown option -- V' >&2\necho 'OpenSSH_7.1p2, OpenSSL 1.0.2g' >&2\nexit 1\n")
    sshd.chmod(0o755)
    grant = Lium.grant_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123", "/a", 60)

    done = subprocess.run(grant, shell=True, env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"},
                          capture_output=True, text=True)

    assert done.returncode != 0 and "older than OpenSSH 7.2" in done.stderr
    assert not (tmp_path / ".ssh" / "authorized_keys").exists()
    assert not (tmp_path / ".ssh" / "lium-cp-abc123.sh").exists()


@pytest.mark.parametrize("dst_path, sent", [
    ("~/data", "./data"), ("~", "./"), ("/root/~x", "/root/~x"), ("run:1/", "./run:1/"), ("data", "./data"),
])
def test_cp_destination_home_path_is_relative_to_the_exec_home(src_pinned, dst_path, sent):
    client = _cp_client()

    client.cp(SRC, "/a", DST, dst_path)

    copy = next(c for _, c in client.sent if c.startswith("rsync"))
    assert copy.endswith(f":/a {shlex.quote(sent)}")


@pytest.mark.skipif(not shutil.which("flock"), reason="the grant runs under util-linux flock")
def test_cp_grant_and_revoke_keep_a_last_key_written_without_a_newline(tmp_path):
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text("ssh-ed25519 RENTER renter")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

    subprocess.run(Lium.grant_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123", "/a", 60), shell=True, env=env, check=True)
    granted = keys.read_text().splitlines()
    subprocess.run(Lium.revoke_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123"), shell=True, env=env, check=True)

    assert granted[0] == "ssh-ed25519 RENTER renter" and granted[1].endswith("ssh-ed25519 BBB lium-cp-abc123")
    assert keys.read_text() == "ssh-ed25519 RENTER renter\n"


@pytest.mark.skipif(not shutil.which("flock"), reason="the grant runs under util-linux flock")
def test_cp_grant_that_cannot_add_the_key_leaves_no_script(tmp_path):
    (tmp_path / ".ssh" / "authorized_keys").mkdir(parents=True)  # a directory: the append fails
    grant = Lium.grant_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123", "/a", 60)

    done = subprocess.run(grant, shell=True, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True)

    assert done.returncode != 0
    assert not (tmp_path / ".ssh" / "lium-cp-abc123.sh").exists()


# The server command rsync 3.2 sends the source for `rsync -az --partial --bwlimit=3000 --timeout=300 src:/workspace/ckpt/ dst`
SENDER = "rsync --server --sender -logDtprze.iLsfxCIvu"


@pytest.mark.parametrize("command, runs", [
    (f"{SENDER} . /workspace/ckpt/", True),
    (f"{SENDER} --timeout=300 --bwlimit=3000 . /workspace/ckpt/", True),
    (f"{SENDER} --bwlimit=3000 . /workspace/ckpt/", True),
    (f"{SENDER} . /workspace/other/", False),             # another path
    (f"{SENDER} . /workspace/ckpt/x", False),
    (f"{SENDER} . /workspace/ckpt/ /etc", False),         # a second path
    (f"{SENDER} . /workspace/ckpt/;id", False),           # a char outside the set
    (f"{SENDER} . /workspace/ckpt/ ; id", False),
    (f"{SENDER} . /workspace/ckpt/\nid", False),          # a second command
    (f"{SENDER} . /workspace/ckpt/ && id", False),
    (f"{SENDER} --remove-source-files . /workspace/ckpt/", False),
    (f"{SENDER} --bwlimit=1x . /workspace/ckpt/", False),
    ("rsync --server --sender --remove-source-files . /workspace/ckpt/", False),
    ("rsync --server -logDtprze.iLsfxCIvu . /workspace/ckpt/", False),   # receiving, not sending
    ("rsync --server --sender logDtprz . /workspace/ckpt/", False),
    ("rsync --server --sender -s . /workspace/ckpt/", False),            # flags other than cp's own
    ("rsync --server --sender -L . /workspace/ckpt/", False),
    ("rsync --server --sender -logDtprzLe.iLsfxCIvu . /workspace/ckpt/", False),
    ("rsync --server --sender -logDtprze.iLs.fx . /workspace/ckpt/", False),
    ("sh -c id", False),
    ("", False),
])
def test_transfer_key_script_runs_only_rsync_sending_the_path(tmp_path, command, runs):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "rsync"
    fake.write_text('#!/bin/sh\necho "ran rsync $*"\n')
    fake.chmod(0o755)
    script = tmp_path / "lium-cp-abc123.sh"
    script.write_text(Lium.transfer_key_script("/workspace/ckpt/"))

    done = subprocess.run(
        ["sh", str(script)], env={"PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command},
        capture_output=True, text=True,
    )

    if runs:
        assert done.returncode == 0 and done.stdout == f"ran {command}\n", done.stderr
    else:
        assert done.returncode == 1 and done.stdout == ""


def test_transfer_key_script_accepts_what_this_machine_rsync_sends(tmp_path):
    """The script is checked against a real rsync's server command, not only a copied string."""
    if not shutil.which("rsync"):
        pytest.skip("no rsync here")
    fake_ssh = tmp_path / "ssh"  # rsync runs it as `ssh -l root h <server command>`
    fake_ssh.write_text('#!/bin/sh\nshift 3\nprintf %s "$*" > "$0.cmd"\nexit 1\n')
    fake_ssh.chmod(0o755)
    options = Lium.rsync_options(bwlimit=3000, exclude=["*.tmp"], delete=True)
    subprocess.run(["rsync", *options, "--timeout=300", "-e", str(fake_ssh), "root@h:/workspace/ckpt/", str(tmp_path / "d")],
                   capture_output=True)
    sent = (tmp_path / "ssh.cmd").read_text()
    script = tmp_path / "lium-cp-abc123.sh"
    script.write_text(Lium.transfer_key_script("/workspace/ckpt/").replace("exec $c", "echo ok"))

    done = subprocess.run(["sh", str(script)], env={"PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": sent},
                          capture_output=True, text=True)

    assert done.stdout == "ok\n", sent


def test_transfer_keypair_is_fresh_and_matches():
    private_a, public_a = Lium.transfer_keypair()
    private_b, public_b = Lium.transfer_keypair()

    assert public_a != public_b and private_a != private_b
    assert _public_key_of(private_a) == public_a
    assert re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+=*", public_a), public_a
    assert private_a.endswith("-----END OPENSSH PRIVATE KEY-----\n")


def test_cp_refuses_to_copy_when_the_source_has_no_pinned_key(monkeypatch, tmp_path):
    """Fail closed: no pin → no transfer; the key is revoked and removed all the same."""
    from lium.sdk import LiumHostKeyError

    monkeypatch.setattr("lium.sdk.client.Path.home", lambda: tmp_path)
    monkeypatch.delenv("LIUM_SSH_INSECURE", raising=False)
    client = _cp_client()

    with pytest.raises(LiumHostKeyError, match="No pinned host key for pod dev"):
        client.cp(SRC, "/a", DST, "/b")

    commands = [c for _, c in client.sent]
    assert not any(c.startswith("rsync") for c in commands)
    assert any("grep -vF" in c for c in commands) and any(c.startswith("rm -f /tmp/lium-cp-") for c in commands)


def test_cp_accepts_any_source_key_only_under_lium_ssh_insecure(monkeypatch, tmp_path):
    monkeypatch.setattr("lium.sdk.client.Path.home", lambda: tmp_path)
    monkeypatch.setenv("LIUM_SSH_INSECURE", "1")
    client = _cp_client()

    client.cp(SRC, "/a", DST, "/b")

    copy = next(c for _, c in client.sent if c.startswith("rsync"))
    assert "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null" in copy


def test_cp_revokes_the_key_even_when_the_copy_fails(src_pinned):
    client = _cp_client(rsync_answer={
        "success": False, "exit_code": 127, "stdout": "", "stderr": "bash: rsync: command not found",
    })

    with pytest.raises(LiumError, match="rsync: command not found"):
        client.cp(SRC, "/a", DST, "/b")

    assert (SRC.huid, next(c for _, c in client.sent if "grep -vF" in c)) in client.sent
    assert any(pod == DST.huid and c.startswith("rm -f /tmp/lium-cp-") for pod, c in client.sent)


def test_cp_stops_before_touching_the_source_when_the_key_cannot_be_placed():
    client = _RecordingLium({PLACE_KEY: {"success": False, "exit_code": 1, "stdout": "", "stderr": "read-only file system"}})

    with pytest.raises(LiumError, match="place the transfer key"):
        client.cp(SRC, "/a", DST, "/b")

    assert all(pod == DST.huid for pod, _ in client.sent)


def test_cp_does_not_revoke_what_it_never_granted():
    client = _cp_client(**{GRANT: {"success": False, "exit_code": 1, "stdout": "", "stderr": "read-only file system"}})

    with pytest.raises(LiumError, match="authorize"):
        client.cp(SRC, "/a", DST, "/b")

    commands = [c for _, c in client.sent]
    assert not any("grep -vF" in c for c in commands)
    assert any(c.startswith("rm -f /tmp/lium-cp-") for c in commands)


def test_cp_refuses_a_source_record_ssh_target_refuses_before_any_exec():
    # DAH-3446: the hop the destination pod runs is told only a user, host and port ssh_target() accepted
    client = _cp_client()
    bad_src = _pod()
    bad_src.ssh_cmd = SRC.ssh_cmd + " -o ProxyCommand=id"

    with pytest.raises(ValueError, match="Unexpected ssh command from the API"):
        client.cp(bad_src, "/workspace/a/", DST, "/workspace/b/")

    assert client.sent == []


def test_cp_within_one_pod_is_a_local_rsync():
    client = _RecordingLium()

    client.cp(SRC, "/workspace/a/", SRC, "/workspace/b/")

    assert client.sent == [("swift-fox-c8", "rsync -az --partial /workspace/a/ /workspace/b/")]


def test_cp_cleanup_failure_is_a_warning_not_the_error(src_pinned):
    client = _cp_client(**{"grep -vF": {"success": False, "exit_code": 1, "stdout": "", "stderr": "denied"}})

    with pytest.warns(UserWarning, match="cleanup") as caught:
        client.cp(SRC, "/a", DST, "/b")

    message = str(caught[0].message)
    assert "still authorized on pod dev" in message
    assert "revoke it with: lium exec swift-fox-c8 " in message and "grep -vF" in message


needs_flock = pytest.mark.skipif(shutil.which("flock") is None, reason="the revoke line runs on the pod (Linux, util-linux); no flock here")


@needs_flock
def test_revoke_command_keeps_the_other_keys_and_the_mode(tmp_path):
    """Run the revoke line for real against a scratch home."""
    import os
    import stat
    import subprocess as sp

    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    keys = ssh_dir / "authorized_keys"
    # the second entry lost its marker on the way in; the key material is what the revoke matches
    keys.write_text("ssh-ed25519 AAA renter@laptop\nssh-ed25519 BBB lium-cp-abc123\nssh-ed25519 BBB\n")
    keys.chmod(0o600)
    (ssh_dir / "lium-cp-abc123.sh").write_text("exit 1\n")

    done = sp.run(["/bin/sh", "-c", Lium.revoke_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123")],
                  env={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}, capture_output=True, text=True)

    assert done.returncode == 0, done.stderr
    assert keys.read_text() == "ssh-ed25519 AAA renter@laptop\n"
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert sorted(p.name for p in ssh_dir.iterdir()) == [".lium-cp.lock", "authorized_keys"], "scratch file and script gone"


@needs_flock
def test_revoke_command_fails_loudly_when_it_cannot_read_the_file(tmp_path):
    import os
    import subprocess as sp

    (tmp_path / ".ssh").mkdir()
    done = sp.run(["/bin/sh", "-c", Lium.revoke_transfer_key_command("ssh-ed25519 BBB", "lium-cp-abc123")],
                  env={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}, capture_output=True, text=True)

    assert done.returncode != 0


# --- lium cp -------------------------------------------------------------------------------

@pytest.mark.parametrize("spec, expected", [
    ("dev:/workspace/x", ("dev", "/workspace/x")),
    ("1:/a", ("1", "/a")),
    ("dev:", ("dev", ".")),
    ("/local/path", (None, "/local/path")),
    (":/x", (None, ":/x")),
])
def test_split_spec(spec, expected):
    assert cp_parsing.split_spec(spec) == expected


def _run_cp(monkeypatch, args, pods=(SRC, DST), cp_result=None):
    calls = []

    class _Lium:
        def __init__(self, *a, **k):
            pass

        def ps(self):
            return list(pods)

        def cp(self, src_pod, src_path, dst_pod, dst_path, **kwargs):
            calls.append((src_pod.huid, src_path, dst_pod.huid, dst_path, kwargs))
            if isinstance(cp_result, Exception):
                raise cp_result
            return cp_result or {"success": True, "exit_code": 0}

    monkeypatch.setattr(cp_module, "Lium", _Lium)
    return CliRunner().invoke(cli, ["cp", *args]), calls


def test_cp_command_shows_a_failed_revoke_as_a_warning_with_the_command(monkeypatch):
    """A key left on the source must be visible, with the line that removes it."""
    pods = [SRC, DST]

    class _Lium:
        def __init__(self, *a, **k):
            pass

        def ps(self):
            return list(pods)

        def cp(self, *a, **k):
            warnings.warn("lium: cleanup on pod train failed (denied): the transfer key 'lium-cp-abc' is still "
                          "authorised on pod train; revoke it with: lium exec brave-lion-11 'grep -vF ...'")
            return {"success": True, "exit_code": 0}

    monkeypatch.setattr(cp_module, "Lium", _Lium)

    result = CliRunner().invoke(cli, ["cp", "dev:/a", "brave-lion-11:/b"])

    assert result.exit_code == 0, result.output
    assert "revoke it with: lium exec brave-lion-11" in result.output
    assert "UserWarning" not in result.output


def test_cp_json_keeps_stdout_one_document_with_the_warning_on_stderr(monkeypatch):
    """The first copy into a fresh pod always warns (pinning its host key); `--json` callers still parse stdout."""
    pods = [SRC, DST]

    class _Lium:
        def __init__(self, *a, **k):
            pass

        def ps(self):
            return list(pods)

        def cp(self, *a, **k):
            warnings.warn("lium: pinned the host key of pod train on first connection")
            return {"success": True, "exit_code": 0}

    monkeypatch.setattr(cp_module, "Lium", _Lium)

    result = CliRunner().invoke(cli, ["cp", "dev:/a", "brave-lion-11:/b", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
    assert "pinned the host key" in result.stderr


def test_cp_command_resolves_both_pods_and_passes_options(monkeypatch):
    result, calls = _run_cp(monkeypatch, [
        "dev:/workspace/src", "brave-lion-11:/workspace/", "--exclude", ".git", "--bwlimit", "10", "--delete",
    ])

    assert result.exit_code == 0, result.output
    assert calls == [("swift-fox-c8", "/workspace/src", "brave-lion-11", "/workspace/",
                      {"bwlimit": 10, "exclude": [".git"], "delete": True})]
    assert "swift-fox-c8:/workspace/src" in result.output


def test_cp_command_json_reports_both_endpoints(monkeypatch, tmp_path):
    from lium.cli import utils
    from lium.cli.utils import store_pod_selection

    # a row number stands for the last `lium ps` in this shell (DAH-2559): record that listing first
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    store_pod_selection([SRC, DST])
    result, _ = _run_cp(monkeypatch, ["1:/a", "2:/b", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["source"] == {"pod": "swift-fox-c8", "path": "/a"}
    assert payload["destination"] == {"pod": "brave-lion-11", "path": "/b"}


def test_cp_command_refuses_a_local_path(monkeypatch):
    result, calls = _run_cp(monkeypatch, ["./local", "dev:/x"])

    assert result.exit_code == EXIT_CONFIGURATION_ERROR
    assert "lium scp" in result.output and calls == []


def test_cp_command_refuses_a_pod_that_is_not_running_before_touching_either(monkeypatch):
    pending = _pod("pod-3", "new", "calm-owl-42", "9.9.9.9", 1)
    pending.status, pending.ssh_cmd = "PENDING", None

    result, calls = _run_cp(monkeypatch, ["dev:/x", "new:/y", "--json"], pods=(SRC, pending))

    assert result.exit_code == EXIT_SSH_ERROR and calls == []
    assert json.loads(result.output)["error"]["code"] == "ssh_unavailable"


@pytest.mark.parametrize("args", [["cp", "dev:/x", "train:/y"], ["rsync", "dev", ".", "/w"]])
def test_bwlimit_below_one_is_a_usage_error_before_any_pod_is_touched(monkeypatch, args):
    touched = []

    class _Lium:
        def __init__(self, *a, **k):
            pass

        def ps(self):
            touched.append("ps")
            return [SRC, DST]

    monkeypatch.setattr(cp_module, "Lium", _Lium)
    monkeypatch.setattr(rsync_module, "Lium", _Lium)

    result = CliRunner().invoke(cli, [*args, "--bwlimit", "0"])

    assert result.exit_code == 2 and "bwlimit" in result.output and touched == []


def test_cp_command_fails_on_an_unknown_pod(monkeypatch):
    result, calls = _run_cp(monkeypatch, ["dev:/x", "nope:/y"])

    assert result.exit_code == EXIT_POD_NOT_FOUND and calls == []


def test_cp_command_surfaces_a_failed_copy(monkeypatch):
    result, _ = _run_cp(monkeypatch, ["dev:/x", "train:/y"], cp_result=LiumError("Copy failed: rsync: command not found"))

    assert result.exit_code != 0
    assert "command not found" in result.output


def test_cp_command_reports_a_failed_copy_as_copy_failed_not_an_api_error(monkeypatch):
    result, _ = _run_cp(
        monkeypatch, ["dev:/x", "train:/y", "--json"],
        cp_result=LiumError("Copy on pod dev failed: rsync: command not found"),
    )

    assert result.exit_code == EXIT_GENERAL_ERROR
    envelope = json.loads(result.output)
    assert envelope["error"]["code"] == "copy_failed"
    assert "rsync: command not found" in envelope["error"]["message"]
    assert "apt-get install -y rsync" in envelope["error"]["hint"]


def test_cp_command_keeps_the_api_own_refusal_class_and_exit(monkeypatch):
    from lium.sdk import LiumPermissionError

    result, _ = _run_cp(
        monkeypatch, ["dev:/x", "train:/y", "--json"], cp_result=LiumPermissionError("Permission denied: x"),
    )

    assert result.exit_code == EXIT_PERMISSION_DENIED
    assert json.loads(result.output)["error"]["code"] == "permission_denied"


def test_cp_command_names_the_pin_step_when_the_source_key_is_unknown(monkeypatch):
    from lium.sdk import LiumHostKeyError

    result, _ = _run_cp(
        monkeypatch, ["dev:/x", "train:/y", "--json"],
        cp_result=LiumHostKeyError("No pinned host key for pod dev under /h/.lium/known_hosts/pod-1"),
    )

    assert result.exit_code == EXIT_SSH_ERROR
    envelope = json.loads(result.output)
    assert envelope["error"]["code"] == "ssh_host_key_unknown"
    assert "lium ssh swift-fox-c8" in envelope["error"]["hint"]


def test_cp_from_a_gateway_pod_refuses_before_any_key_is_placed():
    # DAH-3799: the one-off transfer key cannot pass the gateway yet; nothing runs on either pod
    from dataclasses import replace

    from lium.sdk import LiumError

    client = _cp_client()
    gateway_src = replace(SRC, ssh_cmd="ssh -J jump@gw.example.net root@pod-9.pods.example.net")

    with pytest.raises(LiumError, match="Lium gateway"):
        client.cp(gateway_src, "/a", DST, "/b")
    assert client.sent == []
