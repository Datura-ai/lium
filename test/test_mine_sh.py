"""mine.sh on a stock Ubuntu desktop: no git (``lium mine`` step 1 clones with it) and no curl (uv's installer)."""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

MINE_SH = Path(__file__).resolve().parent.parent / "mine.sh"
# what mine.sh itself calls, and nothing else: git and curl stay absent until apt-get "installs" them
HOST_TOOLS = ("bash", "cat", "chmod", "date", "env", "grep", "mktemp", "rm", "sleep", "tail")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def stock_ubuntu(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in HOST_TOOLS:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    log = tmp_path / "calls.log"
    _stub(bin_dir / "python3", "exit 0\n")
    _stub(bin_dir / "sudo", f'echo "sudo $*" >> {log}\nexec "$@"\n')
    # apt-get install puts each named tool on PATH, as the real one would
    _stub(
        bin_dir / "apt-get",
        f'echo "apt-get $*" >> {log}\n'
        # a test sets update_fails to the outputs of its first failing runs, one per line
        f'if [ "$1" = update ] && [ -s {tmp_path}/update_fails ]; then\n'
        f'  {shutil.which("head")} -n 1 {tmp_path}/update_fails; {shutil.which("sed")} -i 1d {tmp_path}/update_fails\n'
        "  exit 100\n"
        "fi\n"
        'if [ "$1" = install ]; then\n'
        '  for a in "$@"; do case "$a" in -*|install|*=*) ;; *) printf "#!/bin/bash\\nexit 0\\n" > '
        f'{bin_dir}/"$a"; chmod 755 {bin_dir}/"$a";; esac; done\n'
        "fi\n",
    )
    # lium mine step 1 needs git, as the real clone does
    _stub(
        bin_dir / "lium",
        f'echo "lium $*" >> {log}\n[ "$2" = --help ] && echo "  --register TOKEN" && exit 0\n'
        "command -v git >/dev/null || exit 127\n",
    )
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "LIUM_INSTALLER_REEXEC": "1"}
    return env, log


@pytest.mark.skipif(os.geteuid() == 0, reason="the non-root path goes through sudo")
def test_mine_sh_installs_git_and_curl_with_sudo_before_lium_runs(stock_ubuntu):
    env, log = stock_ubuntu

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text().splitlines()
    install = next(i for i, c in enumerate(calls) if " install " in c)
    assert calls[install].startswith("sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq")
    assert calls[install].endswith(" git curl")
    assert calls[-1] == "lium mine --register tok" and install < len(calls) - 1


def test_mine_sh_installs_python3_where_it_is_missing(stock_ubuntu):
    env, log = stock_ubuntu
    (Path(env["PATH"]) / "python3").unlink()

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert any(c.endswith(" git curl python3") for c in log.read_text().splitlines())


@pytest.mark.skipif(os.geteuid() == 0, reason="root needs no sudo")
def test_mine_sh_without_sudo_says_to_log_in_as_root(stock_ubuntu):
    env, log = stock_ubuntu
    (Path(env["PATH"]) / "sudo").unlink()

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 1 and not log.exists()
    assert "Log in as root (su -) and run the same command there." in result.stdout


@pytest.mark.skipif(os.access("/usr/local/bin/lium", os.X_OK), reason="mine.sh would find lium outside PATH")
def test_mine_sh_does_not_call_uv_installed_when_its_download_failed(stock_ubuntu):
    env, _ = stock_ubuntu
    _no_wait(env)
    bin_dir = Path(env["PATH"])
    (bin_dir / "lium").unlink()
    (bin_dir / "sh").symlink_to(shutil.which("sh"))
    _stub(bin_dir / "git", "exit 0\n")
    _stub(bin_dir / "curl", "echo 'curl: (28) Failed to connect to astral.sh port 443' >&2\nexit 28\n")

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 28, result.stdout + result.stderr
    assert "Failed to connect to astral.sh" in result.stdout
    assert "✓\x1b[0m Installing uv" not in result.stdout and "Installing lium-cli" not in result.stdout


LISTS_LOCK_HELD = "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 4242 (apt-get)"


def _no_wait(env) -> None:
    sleep = Path(env["PATH"]) / "sleep"
    sleep.unlink()  # a symlink to the host's sleep: replace the link, never write through it
    _stub(sleep, "exit 0\n")


def test_mine_sh_waits_for_another_apt_holding_the_lists_lock(stock_ubuntu):
    env, log = stock_ubuntu
    _no_wait(env)
    (Path(env["HOME"]) / "update_fails").write_text(f"{LISTS_LOCK_HELD}\n{LISTS_LOCK_HELD}\n")

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text().splitlines()
    assert sum(c == "apt-get update -qq" for c in calls) == 3
    install = next(c for c in calls if " install " in c)
    assert "-o DPkg::Lock::Timeout=600" in install
    assert calls[-1] == "lium mine --register tok"


def test_mine_sh_stops_on_an_apt_update_failure_that_is_not_the_lock(stock_ubuntu):
    env, log = stock_ubuntu
    _no_wait(env)
    (Path(env["HOME"]) / "update_fails").write_text("E: The repository 'http://x' does not have a Release file.\n")

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 1
    assert "does not have a Release file" in result.stderr
    calls = log.read_text().splitlines()
    assert sum(c == "apt-get update -qq" for c in calls) == 1
    assert not any(" install " in c or c.startswith("lium") for c in calls)


def test_mine_sh_without_apt_names_the_missing_tools_and_stops(stock_ubuntu):
    env, log = stock_ubuntu
    os.remove(Path(env["PATH"]) / "apt-get")

    result = subprocess.run(["bash", str(MINE_SH)], env=env, capture_output=True, text=True)

    assert result.returncode == 1
    assert "Missing: git curl" in result.stdout
    assert not log.exists()


STUCK = "Open a ticket at discord.gg/lium → #tickets → Provider / node problem (no Discord: support@lium.io)"


def test_mine_sh_says_where_to_write_and_hands_over_to_lium_mine(stock_ubuntu):
    env, _ = stock_ubuntu
    # exit 7 and the installer's own PID: lium replaced it, so signals and the exit code are lium's
    _stub(Path(env["PATH"]) / "lium", '[ "$2" = --help ] && echo "  --register TOKEN" && exit 0\necho "lium $$"\nexit 7\n')
    for tool in ("git", "curl"):
        _stub(Path(env["PATH"]) / tool, "exit 0\n")

    installer = subprocess.Popen(
        ["bash", str(MINE_SH), "--register", "tok"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    lines = installer.communicate(timeout=30)[0].splitlines()

    assert installer.returncode == 7, lines
    assert lines[-2].startswith("Stuck? " + STUCK)
    assert "without your command and any token, API key, private key, seed phrase or password" in lines[-2]
    assert lines[-1] == f"lium {installer.pid}"


@pytest.mark.parametrize("bootstrap, expected", [(False, 7), (True, 1)])
def test_mine_sh_keeps_exit_code_when_stdout_closes_before_the_hint(stock_ubuntu, bootstrap, expected):
    env, _ = stock_ubuntu
    bin_dir = Path(env["PATH"])
    if bootstrap:
        del env["LIUM_INSTALLER_REEXEC"]
        (bin_dir / "mktemp").unlink()
        ready = "Failed to create temp file"
        setup = 'echo() { unset -f echo; builtin echo "$@"; read -r -t 10 || exit 99; }'
    else:
        ready = "checking --help"
        setup = "exec 3>&1"
        _stub(
            bin_dir / "lium",
            'if [ "$2" = --help ]; then\n'
            '  echo "checking --help" >&3\n  read -r -t 10 || exit 99\n  echo "  --register TOKEN"\n  exit 0\nfi\nexit 7\n',
        )

    with subprocess.Popen(
        ["bash", "-c", setup + '\nsource "$@"', "bash", str(MINE_SH), "--register", "tok"],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    ) as installer:
        assert any(line.strip() == ready for line in installer.stdout)
        installer.stdout.close()
        installer.stdin.write("\n")
        installer.stdin.close()
        assert installer.wait(timeout=30) == expected


def test_mine_sh_says_where_to_write_when_it_stops_before_lium(stock_ubuntu):
    env, log = stock_ubuntu
    (Path(env["PATH"]) / "apt-get").unlink()

    result = subprocess.run(["bash", str(MINE_SH), "--register", "tok"], env=env, capture_output=True, text=True)

    assert result.returncode == 1 and not log.exists()
    assert result.stdout.rstrip().splitlines()[-1].startswith("Stuck? " + STUCK)


@pytest.mark.skipif(os.access("/usr/local/bin/lium", os.X_OK), reason="mine.sh would find lium outside PATH")
@pytest.mark.parametrize("error", ["Cannot reach the package index", "Failed to initialize cache"])
def test_mine_sh_says_where_to_write_when_uv_install_exits_2(stock_ubuntu, error):
    env, _ = stock_ubuntu
    del env["LIUM_INSTALLER_REEXEC"]
    _no_wait(env)
    bin_dir = Path(env["PATH"])
    (bin_dir / "lium").unlink()
    _stub(bin_dir / "uv", f'[ "$*" = "tool install lium.io" ] || exit 1\necho "{error}" >&2\nexit 2\n')

    result = subprocess.run(
        ["bash", "-s", "--", "--register", "tok"], input=MINE_SH.read_text(), env=env, capture_output=True, text=True
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert f"{error}\nStuck? {STUCK}" in result.stdout
    assert result.stdout.count(STUCK) == 1


@pytest.mark.parametrize("tool", ["mktemp", "cat", "chmod"])
def test_mine_sh_says_where_to_write_when_pipe_setup_fails(stock_ubuntu, tool):
    env, _ = stock_ubuntu
    del env["LIUM_INSTALLER_REEXEC"]
    (Path(env["PATH"]) / tool).unlink()

    result = subprocess.run(["bash", "-s"], input=MINE_SH.read_text(), env=env, capture_output=True, text=True)

    assert result.returncode == 1
    assert result.stdout.rstrip().splitlines()[-1].startswith("Stuck? " + STUCK)


@pytest.mark.skipif(os.access("/usr/local/bin/lium", os.X_OK), reason="mine.sh would find lium outside PATH")
@pytest.mark.parametrize("piped", [False, True])
@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("step", ["apt-get", "uv"])
def test_mine_sh_says_where_to_write_once_when_it_is_interrupted(stock_ubuntu, step, sent, piped):
    env, log = stock_ubuntu
    bin_dir, hangs = Path(env["PATH"]), Path(env["HOME"]) / "hangs"
    if step == "uv":   # behind the timer; apt-get runs in the foreground
        (bin_dir / "lium").unlink()
        for tool in ("git", "curl"):
            _stub(bin_dir / tool, "exit 0\n")
    _stub(bin_dir / step, f'[ "$1" = update ] && exit 0\n: > {hangs}\nexec sleep 60\n')
    if piped:
        del env["LIUM_INSTALLER_REEXEC"]

    with MINE_SH.open() as script:
        installer = subprocess.Popen(
            ["bash", "-s", "--", "--register", "tok"] if piped else ["bash", str(MINE_SH), "--register", "tok"],
            env=env, stdin=script if piped else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 20
        while not hangs.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert hangs.exists()
        os.killpg(installer.pid, sent)   # the whole group, as a terminal does
        out = installer.communicate(timeout=20)[0]
    finally:
        try:
            os.killpg(installer.pid, signal.SIGKILL)   # a background job of bash ignores Ctrl-C
        except ProcessLookupError:
            pass

    assert installer.returncode != 0
    assert out.count(STUCK) == 1, out
    assert not log.exists() or "lium mine" not in log.read_text()
