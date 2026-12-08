"""mine.sh on a stock Ubuntu desktop: no git (``lium mine`` step 1 clones with it) and no curl (uv's installer)."""

import os
import shutil
import subprocess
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
        'if [ "$1" = install ]; then\n'
        '  for a in "$@"; do case "$a" in -*|install) ;; *) printf "#!/bin/bash\\nexit 0\\n" > '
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


def test_mine_sh_without_apt_names_the_missing_tools_and_stops(stock_ubuntu):
    env, log = stock_ubuntu
    os.remove(Path(env["PATH"]) / "apt-get")

    result = subprocess.run(["bash", str(MINE_SH)], env=env, capture_output=True, text=True)

    assert result.returncode == 1
    assert "Missing: git curl" in result.stdout
    assert not log.exists()
