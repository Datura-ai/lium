"""Mine command for setting up a compute subnet executor/miner."""

import errno
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional, Tuple

import click
from dotenv import dotenv_values
from rich import box
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from ..utils import console, handle_errors, timed_step_status

_SS58_HOTKEY = r"[1-9A-HJ-NP-Za-km-z]{40,60}"  # the shape `lium mine -k` validates and `mine status` refuses

if TYPE_CHECKING:
    from . import mine_register
    from ..mine.models import PreflightResult


# --------------------------
# Helpers
# --------------------------
def _get_gpu_info() -> dict:
    """Get GPU information using nvidia-smi."""
    # Query only the GPU name field to get clean output
    out, _ = _run("nvidia-smi --query-gpu=name --format=csv,noheader")
    lines = out.strip().split('\n')

    if lines and lines[0]:
        # Get the first GPU's name (all GPUs in a system are typically the same model)
        gpu_name = lines[0].strip()
        # Count the number of GPUs
        gpu_count = len(lines)
        return {"gpu_count": gpu_count, "gpu_type": gpu_name}
    
    return {"gpu_count": 0, "gpu_type": None}


def _get_public_ip() -> str:
    """Get the public IP address (IPv4 only)."""
    # Try multiple services for redundancy, requesting IPv4 explicitly
    services = [
        "https://api.ipify.org?format=text",
        "https://ipv4.icanhazip.com",
        "https://ifconfig.me/ip"
    ]

    for service in services:
        # check=False: a service that is down (curl exit 6/7/28) is skipped, the next one is asked
        out, _ = _run(f"curl -4 -s --max-time 5 {service}", check=False)
        ip = out.strip()
        # Validate IPv4 format (strict check for valid octets)
        if re.match(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$", ip):
            # Additional check: each octet must be 0-255
            octets = ip.split('.')
            if all(0 <= int(octet) <= 255 for octet in octets):
                return ip
    return "Unable to determine"

def _subprocess_env() -> dict:
    """The environment for the tools `lium mine` shells out to.

    The Linux binary is a PyInstaller bundle: it puts its own ``_internal/`` (an older libstdc++) on
    ``LD_LIBRARY_PATH`` and keeps the caller's value in ``LD_LIBRARY_PATH_ORIG``. Children such as
    ``apt-get`` then load that libstdc++ and die with ``GLIBCXX_3.4.32 not found`` — the install
    script's ``apt update failed after 5 attempts`` on Ubuntu 22.04/24.04. Give them the host's.
    """
    import os
    import sys

    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if orig:
            env["LD_LIBRARY_PATH"] = orig
    return env


def _run(cmd: list | str, check=True, capture=True, cwd: Optional[str] = None,
         timeout: Optional[int] = None) -> Tuple[str, str]:
    import subprocess
    if isinstance(cmd, list):
        cmd_str = shlex.join(cmd)
    else:
        cmd_str = cmd
    # coreutils timeout kills the whole process group: a Python-side timeout would kill only the shell
    # and then wait forever on the pipe a stuck grandchild (apt, nvidia-smi) still holds
    if timeout:
        pipe = subprocess.PIPE if capture else None
        proc = subprocess.Popen(["timeout", "-k", "10", str(timeout), "sh", "-c", cmd_str], cwd=cwd, text=True,
                                stdout=pipe, stderr=pipe, env=_subprocess_env())
        try:
            out, err = proc.communicate(timeout=timeout + 20)
        except subprocess.TimeoutExpired:
            # timeout itself never exits when the command sits in D state (nvidia-smi on a hung GPU)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:  # timeout had not made its own group yet
                proc.kill()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = "", ""
            proc.returncode = 124
        except KeyboardInterrupt:
            # timeout runs the command in its own process group: Ctrl+C reaches only timeout, which
            # relays SIGINT to the group; subprocess.run would SIGKILL timeout and orphan the command
            proc.send_signal(signal.SIGINT)
            proc.wait()
            raise
        result = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    else:
        result = subprocess.run(
            cmd_str,
            shell=True,
            cwd=cwd,
            text=True,
            capture_output=capture,
            env=_subprocess_env(),
        )
    if timeout and result.returncode in (124, 137):
        raise RuntimeError(
            f"`{cmd_str}` did not finish in {timeout}s and was stopped.\n"
            "Run it yourself to see what it waits for, fix that, then run `lium mine` again."
        )
    if check and result.returncode != 0:
        # the cause of a failed step is the LAST thing a tool prints; the first 4000 chars of a
        # `docker compose up` are image-pull progress and the error is cut off
        raise RuntimeError(
            f"Command failed ({result.returncode}): {cmd_str}\n"
            # DAH-3075/3076: the tail — compose puts the error after screens of pull progress
            f"--- stdout ---\n{(result.stdout or '')[-4000:]}\n"
            f"--- stderr ---\n{(result.stderr or '')[-4000:]}"
        )
    return (result.stdout or ""), (result.stderr or "")


def _exists(cmd: str) -> bool:
    return shutil.which(cmd) is not None


_DOWNLOAD_HOSTS = ("github.com", "release-assets.githubusercontent.com", "download.docker.com", "nvidia.github.io",
                   "registry-1.docker.io", "auth.docker.io")
_DOWNLOAD_ANSWER_SECS = 10


def _blocked_downloads() -> str:
    """Names the hosts a failed install could not download from; empty when all of them answer."""
    import threading

    import requests

    answered = set()

    def ask(host: str) -> None:
        try:
            requests.head(f"https://{host}", timeout=_DOWNLOAD_ANSWER_SECS, auth=lambda request: request)
        except requests.RequestException:
            return
        answered.add(host)

    # daemon threads: requests' timeout leaves out the name lookup, and a stuck one must not hold up the exit
    threads = [threading.Thread(target=ask, args=(host,), daemon=True) for host in _DOWNLOAD_HOSTS]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + _DOWNLOAD_ANSWER_SECS
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    hosts = [host for host in _DOWNLOAD_HOSTS if host not in answered]
    return (f"This machine cannot reach {', '.join(hosts)}. The install downloads from there: open outgoing port "
            "443 to these addresses, or use a network that lets them through, then run the same command again.") if hosts else ""


def _show_setup_summary(register: bool = False):
    table = Table(title="Node Setup Plan", show_header=False, box=box.SIMPLE_HEAVY)
    table.add_column("Step", style="cyan", no_wrap=True)
    table.add_column("What happens")
    table.add_row("1", "Clone or update compute-subnet repo")
    table.add_row("2", "Install node dependencies")
    table.add_row("3", "Prerequisite check (Docker, NVIDIA GPU)")
    table.add_row("4", "Configure node .env (ports, hotkey)")
    table.add_row("5", "Start node with docker compose")
    table.add_row("6", "Validate node configuration")
    if register:
        table.add_row("7", "Register the node in the portal (--register)")
        table.add_row("8", "Wait until the portal lists it")
    console.print(table)
    console.print()


# --------------------------
# Actions
# --------------------------
def _clone_or_update_repo(target_dir: Path, branch: str):
    repo = "https://github.com/Datura-ai/lium-io.git"
    # only a branch the repository has; checked before anything on disk changes
    heads = _run(["git", "ls-remote", "--heads", repo, f"refs/heads/{branch}"])[0].splitlines()
    if not any(line.split("\t", 1)[-1] == f"refs/heads/{branch}" for line in heads):
        raise click.BadParameter(f"not a branch of {repo}: {branch!r}", param_hint="--branch")
    # only the branch's latest commit: the node needs its files, never its history (the full clone is ~550 MB)
    if target_dir.exists():
        if (target_dir / ".git").exists():
            cwd = str(target_dir)
            _run(["git", "fetch", "--depth", "1", "origin", branch], cwd=cwd)
            # switch, not checkout: checkout would read a name that is also a path as files to discard.
            # -C onto the fetched commit: a shallow clone shares no history to merge with, so `pull` cannot update it
            _run(["git", "switch", "-C", branch, "FETCH_HEAD"], cwd=cwd)

    else:
        _run(["git", "clone", "--depth", "1", "--single-branch", "--branch", branch, repo, str(target_dir)])


_PCI_DEVICES = Path("/sys/bus/pci/devices")
_LOADED_DRIVER = Path("/proc/driver/nvidia/version")


def _nvidia_gpu(card: Path) -> bool:
    return ((card / "vendor").read_text().strip() == "0x10de"
            and (card / "class").read_text().strip().startswith(("0x0300", "0x0302")))


def _vfio_bound(card: Path) -> bool:
    return (card / "driver").resolve().name == "vfio-pci"


def _driver_selector() -> str:
    """Detect Blackwell by PCI id even with old pciutils, and omit guest GPUs from the script's lspci fallback."""
    cards = list(_PCI_DEVICES.glob("*"))
    host_slots = []
    guest_blackwell = False
    for card in filter(_nvidia_gpu, cards):
        blackwell = int((card / "device").read_text(), 16) >= 0x2900
        if _vfio_bound(card):
            guest_blackwell |= blackwell
        elif blackwell:
            return "nvidia_driver_package() { echo nvidia-driver-580-server-open; }; "
        else:
            host_slots.append(re.escape(card.name))
    if guest_blackwell and host_slots:   # the setup script also reads sysfs directly, bypassing the lspci filter
        # like the setup script: a host already on the open module stays on it
        try:
            loaded_open = "Open Kernel Module" in _LOADED_DRIVER.read_text()
        except OSError:
            loaded_open = False
        return f"nvidia_driver_package() {{ echo nvidia-driver-580-server{'-open' if loaded_open else ''}; }}; "
    if cards and _exists("lspci"):
        if not host_slots:
            return "lspci() { :; }; "
        slots = shlex.quote("^(" + "|".join(host_slots) + ")[[:space:]]")
        return f'lspci() {{ command lspci -D "$@" | grep -E {slots}; }}; '
    return ""


def _check_gpu_driver(compute_dir: Path) -> None:
    """Right after the clone, before Docker is installed: without a working NVIDIA driver no later step can pass.
    Stops with the setup script's own fix, which picks the driver package for this GPU and this Ubuntu."""
    # the install script's own signs of WSL: a custom kernel doesn't name microsoft
    if "microsoft" in platform.release().lower() or any(map(os.path.exists, (
            "/run/WSL", "/proc/sys/fs/binfmt_misc/WSLInterop", "/proc/sys/fs/binfmt_misc/WSLInterop-late"))):
        return   # WSL gets its driver from Windows and a native one can break dpkg: step 2's install script answers there
    has_smi = _exists("nvidia-smi")
    try:
        if has_smi:
            problem, _ = _run("nvidia-smi --query-gpu=name --format=csv,noheader", timeout=_QUICK_CHECK_SECS)
            if problem.strip() != "No devices were found":
                return
        else:
            problem = "NVIDIA GPU driver not found (nvidia-smi missing)"
    except RuntimeError as exc:
        if "driver/library version mismatch" in str(exc).lower():
            raise Exception(
                "The NVIDIA driver was updated, but the old version is still loaded, so the GPUs can't be read.\n"
                "If a rental is running, wait until it ends. "
                "Restart this machine (`sudo reboot`), then run the same command again."
            ) from exc
        problem = str(exc)
    check_pci = not has_smi or "couldn't communicate with the nvidia driver" in problem.lower()
    no_devices = "no devices were found" in problem.lower()
    message = ""
    gpus = filter(_nvidia_gpu, _PCI_DEVICES.glob("*"))
    if no_devices or (check_pci and all(map(_vfio_bound, gpus))):
        message = "nvidia-smi: No devices were found." if no_devices else (
            "No NVIDIA GPU is available to this system (missing, or bound to vfio-pci for a VM).")
        message += " Check that the machine has an NVIDIA GPU. On a VM, check GPU passthrough first."
        if not has_smi:
            raise Exception(message)
    # its last line sends the owner to the script's own --check; here the same command goes on
    fix = re.sub(r"\n +After the reboot:.*", "", _setup_advice(compute_dir, "check_nvidia_driver"))
    if "(apt's " in fix:   # apt has no new enough package, or only an old list of them
        fix += "\n         Or try `sudo apt-get update` first and run the same command again."
    if fix:
        fix = f"If a rental is running, wait until it ends.\n{fix}"
    if message:
        if not fix:
            raise Exception(message)
        fix = f"{message}\nOnly try this driver repair if the operating system can see the GPU:\n{fix}"
    if not fix:   # no advice, so no reboot to talk about: a rental may be running
        raise Exception(problem)
    raise Exception(f"{fix}\nAfter the reboot run the same command again.")


def _check_prereqs(compute_dir: Path | None = None, show=lambda text: None):
    """`show` names the sub-check on the step's spinner, so a slow one is visible instead of a silent step."""
    # Validators reject a node whose Docker has no sysbox-runc runtime; without this check the
    # provider learns it from the preflight or a validator cycle later. The installer also installs the
    # NVIDIA Container Toolkit, so it runs before the toolkit check.
    # the installer adds the user to the docker group, but this session keeps the groups it started with; without
    # this check a socket permission error reads as "no sysbox runtime" and starts the sysbox installer
    # only the socket error: a root-owned ~/.docker/config.json also says "permission denied", and Docker still works
    show("docker info")
    if _exists("docker") and "permission denied while trying to connect" in _run(
            "docker info", check=False, timeout=_QUICK_CHECK_SECS)[1].lower():
        _rerun_in_docker_group()
        raise Exception(
            "Docker is installed, but this session may not use it yet (permission denied on the Docker socket).\n"
            "Run `newgrp docker` (or log out and back in), then run `lium mine` again."
        )
    failure = ""
    if compute_dir and not _has_sysbox():
        show("installing Sysbox, can take several minutes")
        failure = _install_sysbox(compute_dir)

    if not _exists("docker"):
        raise Exception("Docker not found")

    show("docker info")
    _run("docker info", timeout=_QUICK_CHECK_SECS)

    if not _has_sysbox():
        raise Exception(
            "Sysbox runtime not found in Docker (required by validators).\n"
            + (f"Its setup stopped, fix this first:\n{failure}\n" if failure else "")
            + f"Install it with: {_SYSBOX_SETUP_COMMAND}\n"
            "then run `lium mine` again."
        )
    # after Sysbox: its setup installs the toolkit too, so a setup that stopped is the reason to show
    if not _exists("nvidia-container-cli"):
        raise Exception("NVIDIA Container Toolkit not found (required for Docker GPU access)")
    if failure:
        # the installer registers the runtime before its GPU checks, so a late failure still leaves sysbox-runc
        console.warning(f"The Sysbox installer reported a failure after installing the runtime:\n{failure}")


def _rerun_in_docker_group() -> None:
    """Re-run this same command with the docker group (`sg docker`) when the user is in it but this session started
    before the installer added them: the provider no longer runs `newgrp docker` and the command again by hand.
    The re-run skips the early probe, so its marker carries the closed service endpoint when there was one.
    Returns only when that cannot help (not in the group, no `sg`, or already re-run once)."""
    import getpass
    import grp
    import sys

    if os.environ.get("LIUM_MINE_DOCKER_GROUP_RERUN") or not _exists("sg"):
        return
    try:
        if getpass.getuser() not in grp.getgrnam("docker").gr_mem:
            return
    except (KeyError, OSError):
        return
    console.warning("Docker was just set up for this user; continuing with the docker group (no re-login needed).")
    ctx = click.get_current_context(silent=True)
    closed_service = ctx.meta.get("mine_closed_service") if ctx else None
    # setuid sg drops LD_LIBRARY_PATH but keeps _PYI_*: the binary must redo its library setup in the re-run
    os.execvpe("sg", ["sg", "docker", "-c", shlex.join(sys.argv)],
               {**_subprocess_env(), "LIUM_MINE_DOCKER_GROUP_RERUN": closed_service or "1",
                "PYINSTALLER_RESET_ENVIRONMENT": "1"})


_QUICK_CHECK_SECS = 60        # nvidia-smi and docker info answer in seconds; a hung GPU or daemon never does
_SYSBOX_INSTALL_SECS = 1200   # downloads and installs packages
_DPKG_WAIT_SECS = 900       # unattended-upgrades after a boot usually ends within minutes
_DPKG_LOCKS = "/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock"


def _dpkg_lock_holder(sudo: str) -> str:
    """`ps` lines of the processes holding an apt/dpkg lock; empty when none, or when fuser is not installed."""
    if not _exists("fuser"):
        return ""
    pids = ",".join(_run(f"{sudo}fuser {_DPKG_LOCKS}", check=False, timeout=15)[0].split())
    return _run(f"ps -o pid=,etime=,args= -p {pids}", check=False, timeout=15)[0].strip() if pids else ""


def _install_sysbox(compute_dir: Path) -> str:
    """Run the checkout's Sysbox installer once (DAH-4778: one manual step fewer). Same privilege rule as step 2's
    install script: root, or passwordless sudo. No terminal input, so its one confirmation is skipped.
    Returns the failure's tail, empty on success."""
    import os

    script = compute_dir / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    if not script.exists():
        return ""
    sudo = "" if os.geteuid() == 0 else "sudo -n "
    _wait_for_dpkg(sudo, "the Sysbox installer")
    try:
        _run(f"{sudo}bash {shlex.quote(str(script))} < /dev/null", timeout=_SYSBOX_INSTALL_SECS)
    except RuntimeError as exc:
        return str(exc)[-2000:]
    return ""


def _setup_advice(compute_dir: Path, *names: str) -> str:
    """The FIX lines of the setup script's checks `names`. Empty when there are none."""
    script = compute_dir / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    if not script.exists():
        return ""
    # Blackwell runs only the open module, and without a driver the script can't always tell the card: name the package
    # before the script asks apt for its version
    checks = f". {shlex.quote(str(script))}; {_driver_selector()}" + "; ".join(f"{name} || true" for name in names)
    cmd = ["env", "SYSBOX_SETUP_LIB=1", "bash", "-c", checks]
    try:
        out, _ = _run(cmd, check=False, timeout=_QUICK_CHECK_SECS)
    except RuntimeError:
        console.warning(f"{'Driver and disk checks' if len(names) > 1 else 'Driver check'} timed out after {_QUICK_CHECK_SECS}s.")
        return ""
    results = re.split(r"\n(?=  (?:PASS|FIX|SKIP) )", "\n" + re.sub(r"\x1b\[[0-9;]*m", "", out))
    return "\n".join(r for r in results if r.startswith("  FIX ")).rstrip()


def _wait_for_dpkg(sudo: str, waiter: str) -> None:
    """Right after a boot unattended-upgrades often holds apt for a few minutes: wait for it instead of stopping."""
    holder = _dpkg_lock_holder(sudo)
    deadline = time.monotonic() + _DPKG_WAIT_SECS
    if holder:
        console.warning(f"apt/dpkg is busy; waiting up to {_DPKG_WAIT_SECS // 60} minutes for it:\n{holder}")
    while holder and time.monotonic() < deadline:
        time.sleep(10)
        holder = _dpkg_lock_holder(sudo)
    if holder:
        raise Exception(
            f"apt/dpkg is still busy after {_DPKG_WAIT_SECS // 60} minutes, so {waiter} would wait for it. "
            "Holding the lock:\n"
            f"{holder}\n"
            "Let it finish (right after a boot this is often unattended-upgrades) or stop it, "
            "then run `lium mine` again."
        )


# Validators are to score 0 a node whose Docker cannot cap a container's disk (STORAGE_LIMIT_REQUIRED): one renter
# filling an uncapped disk fills /var/lib/docker and takes the host and every pod on it down (18 Oct 2026).
_STORAGE_GUIDE = "https://docs.lium.io/providers/nodes/docker-storage"


def _docker_storage_limited() -> bool:
    """True when Docker is overlay2 on xfs mounted with pquota, so `--storage-opt size=` caps a container."""
    from ..mine.docker_config import build_verification_result, inspect_docker_state
    from ..mine.gpu_splitting import run_command

    return build_verification_result(run_command, inspect_docker_state(run_command).docker_root_dir).passed


_STORAGE_QUESTION_SECS = 5 * 60
_STORAGE_STEP_FAILED = 70   # the root process's own failure: sudo exits 1 when it refuses
_STORAGE_STEP_STOPPED = 130   # Ctrl+C there: under sudo's use_pty only the root process gets it


def _says_yes_in_time(question: str) -> bool:
    """False too when nobody answers: a person who pasted the portal's command may have walked away."""
    import select
    import sys
    import termios

    if sys.stdin.isatty():
        termios.tcflush(sys.stdin, termios.TCIFLUSH)   # an Enter typed during the install steps is not an answer
    console.info(f"{question} \\[y/N] (without an answer the install goes on in {_STORAGE_QUESTION_SECS // 60} min)")
    if not select.select([sys.stdin], [], [], _STORAGE_QUESTION_SECS)[0]:
        return False
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


def _setup_docker_storage(auto: bool = False, mine_dir: Optional[Path] = None, choice: Optional[str] = None,
                          registering: bool = False):
    """Offer to move Docker storage to an xfs pquota mount with `lium gpu-splitting setup`'s own plan and checks.

    One question is both the menu and the consent: every disk is listed and the person types the one to format, or
    presses Enter to skip. `--auto` never asks (it prints the manual command); `registering` first asks whether to open
    that menu, and goes on when nobody answers. Whatever stops the setup, the manual command is
    printed and the install carries on (validators do not require it yet).
    """
    import os
    import subprocess
    import sys

    from rich.prompt import Prompt

    from ..mine.gpu_splitting import (
        ContainerHostError,
        _build_setup_plan,
        _execute_setup,
        _no_kernel_update_allows_image_file,
        _preflight,
        _refuse_container_host,
        run_command,
    )
    from ..mine.storage import evaluate_candidates, get_device_by_path, joinable_disks

    reason = "Docker cannot limit a container's disk on this host (needs xfs with pquota)."
    spare_disk_only = _no_kernel_update_allows_image_file(platform.release())
    # the full path: sudo has its own PATH, without ~/.local/bin and ~/.lium/bin
    cli = shlex.quote(os.path.abspath(shutil.which(sys.argv[0]) or sys.argv[0]))
    manual = (
        f"Set it up with:\n  sudo {cli} gpu-splitting setup --device <spare disk>"
        "\nTo join blank disks of one size (RAID0), omit --device and type `raid0` when asked."
        + ("" if spare_disk_only else "\nOn a single-disk host, run without --device for an XFS image file.")
        + f"\nGuide: {_STORAGE_GUIDE}"
    )
    try:
        _refuse_container_host()
    except ContainerHostError as exc:
        console.warning(str(exc))
        return
    # --storage file|<disk> is the consent given up front, so it also works without a terminal
    if not choice and (auto or not sys.stdin.isatty()):
        console.warning(f"{reason}\n{manual}")
        return
    if registering and not choice and not _says_yes_in_time(
        f"{reason}\nWithout the limit one renter can fill this machine's disk and take every pod down.\n"
        f"Set it up now, on a spare disk{'' if spare_disk_only else ' or in an image file'}? Nothing changes before you choose one."
    ):
        console.warning(f"Skipped. {manual}")
        return
    if os.geteuid() != 0:
        # only this step needs root: the same menu, or the same --storage choice, in a root process
        lium = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(sys.argv[0])]
        argv = ["sudo", *lium, "mine", "--storage-step"]
        argv += (["--dir", str(mine_dir)] if mine_dir else []) + (["--storage", choice] if choice else [])
        code = subprocess.run(argv, env=_subprocess_env()).returncode if _exists("sudo") else 1
        if code in (_STORAGE_STEP_STOPPED, -signal.SIGINT):
            raise KeyboardInterrupt
        if code == 1:
            console.warning(f"Docker storage was not set up: that needs root, and sudo did not start it.\n{manual}")
        elif code:
            console.warning(f"Docker storage setup did not finish, see the message above.\n{manual}")
        return
    try:
        preflight = _preflight()
        candidates = evaluate_candidates(
            run_command, preflight.block_devices, preflight.root_mount, preflight.docker_mount
        )
    except RuntimeError as exc:
        console.warning(f"{reason}\n{manual}\nCould not list the disks: {exc}")
        return

    def row(candidate, note):
        device = get_device_by_path(preflight.block_devices, candidate.path)
        model = (device.model or "").strip() if device else ""
        serial = (device.serial or "").strip() if device else ""
        size = f"{device.size_bytes // 1024**3} GiB" if device else ""
        return f"  {candidate.path:<16} {model:<20} {serial:<16} {size:>10}   {note}"

    offered = [c for c in candidates if c.allowed]
    lines = [reason, f"Validators will soon score such nodes 0. Guide: {_STORAGE_GUIDE}", ""]
    lines += ["Disks that can be formatted for Docker storage:"]
    lines += [row(c, c.details) for c in offered] or ["  (none)"]
    targets = {c.path: c.path for c in offered}
    blank = [get_device_by_path(preflight.block_devices, c.path) for c in offered if c.classification == "blank_whole_disk"]
    joined = joinable_disks(blank)
    if joined:
        targets["raid0"] = None   # the plan without a named disk joins them
        size = get_device_by_path(preflight.block_devices, joined[0]).size_bytes * len(joined) // 1024**3
        lines += [
            f"  raid0: join {', '.join(joined)} as one volume, {size} GiB and as fast as all of them together. "
            "If one of these disks fails, all of Docker's data is lost."
        ]
    rejected = [c for c in candidates if not c.allowed]
    if rejected:
        lines += ["", "Not offered:"] + [row(c, c.details) for c in rejected]
    if choice == "file" or (not offered and not choice):
        _offer_and_run_image_file_setup(preflight, lines, manual, mine_dir, consent=choice == "file")
        return

    def disk_plan(typed):
        plan = _build_setup_plan(
            preflight, targets[typed], mine_dir=mine_dir, progress=console.dim
        )
        if typed == "raid0" and plan.target.raid_disks != joined:
            raise RuntimeError("The RAID0 plan does not match the listed disks")
        return plan

    if choice:
        typed = choice
        if typed not in targets:
            console.warning("\n".join(lines) + f"\n\n--storage {typed} is not one of the disks listed; nothing was changed.\n{manual}")
            return
        try:
            _execute_setup(disk_plan(typed))
        except RuntimeError as exc:
            console.warning(f"Docker storage was not set up: {exc}\n{manual}")
        return
    lines += [
        "",
        f"Setup will stop Docker, format the chosen disk, copy {preflight.docker_state.docker_root_dir} to it "
        "and start Docker again.",
    ]
    console.info("\n".join(lines))
    join = f"Type `raid0` to erase and join the {len(joined)} disks, or one disk path to format only that one"
    typed = Prompt.ask(
        f"{join if joined else 'Type the disk path to format it'}, or press Enter to skip", default=""
    ).strip()
    if not typed:
        console.warning(f"Skipped. {manual}")
        return
    if typed not in targets:
        console.warning(f"{typed} is not one of the disks listed above; nothing was changed.\n{manual}")
        return
    try:
        _execute_setup(disk_plan(typed))
    except RuntimeError as exc:
        # a refusal (containers running, Docker down, no backup space, target checks) stops only the storage setup
        console.warning(f"Docker storage was not set up: {exc}\n{manual}")


def _offer_and_run_image_file_setup(preflight: "PreflightResult", lines: list[str], manual: str, mine_dir: Optional[Path],
                                    consent: bool = False):
    """Single-disk host: offer Docker storage in an XFS image file (what `lium gpu-splitting setup` plans with no device).

    Typing `file` is the consent; anything else leaves the host as it is.
    """
    from rich.prompt import Prompt

    from ..mine.gpu_splitting import _build_setup_plan, _execute_setup

    try:
        # --storage file means the image file even when a spare disk would be auto-selected
        plan = _build_setup_plan(
            preflight, None, mine_dir=mine_dir, force_image_file=consent, progress=console.dim
        )
    except RuntimeError as exc:
        console.warning("\n".join(lines) + f"\n\n{exc}\n{manual}")
        return
    target = plan.target
    gib = 1024**3
    lines += [
        "",
        f"No spare disk. Docker storage can live in an XFS image file instead: {target.resolved_target}, "
        f"{target.loop_file_size_bytes // gib} GiB on {target.loop_file_mountpoint} "
        f"({target.loop_file_reserve_bytes // gib} GiB stay free for the system).",
        "Setup will:",
        *(f"  - {action}" for action in plan.destructive_actions),
    ]
    console.info("\n".join(lines))
    typed = "file" if consent else Prompt.ask("Type `file` to create it, or press Enter to skip", default="").strip()
    if typed != "file":
        console.warning(f"Skipped. {manual}")
        return
    try:
        _execute_setup(plan)
    except RuntimeError as exc:
        console.warning(f"Docker storage was not set up: {exc}\n{manual}")


# docs.lium.io providers/troubleshooting "Hold driver updates": the packages the system must not update on its own
_HELD_PACKAGES = ("docker-ce", "docker-ce-cli", "docker-buildx-plugin", "docker-compose-plugin", "containerd.io")


def _host_tuning() -> None:
    """--host-tuning: NTP on, and the documented `apt-mark hold` of the installed NVIDIA, Docker and containerd
    packages. A failure is printed and the install carries on."""
    sudo = "" if os.geteuid() == 0 else "sudo -n "
    try:
        _run(f"{sudo}timedatectl set-ntp true", timeout=_QUICK_CHECK_SECS)
        installed = _run("dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package}\\n' 'nvidia-*' 'libnvidia-*' "
                         + " ".join(_HELD_PACKAGES), check=False, timeout=_QUICK_CHECK_SECS)[0]
        held = [line.split()[1] for line in installed.splitlines() if len(line.split()) == 2 and line.split()[0] == "ii"]
        if held:
            _run(f"{sudo}apt-mark hold " + " ".join(shlex.quote(p) for p in held), timeout=_QUICK_CHECK_SECS)
        console.warning(f"--host-tuning: NTP on; held {len(held)} package(s): {' '.join(held) or 'none installed'}.")
    except RuntimeError as exc:
        console.warning(f"--host-tuning did not finish: {exc}")


# The printed command fetches the official installer, never the checkout's copy (what `lium mine` runs itself).
_SYSBOX_SETUP_COMMAND = (
    "curl -fsSL https://raw.githubusercontent.com/Datura-ai/lium-io/main/neurons/executor/"
    "nvidia_docker_sysbox_setup.sh | sudo bash"
)


def _has_sysbox() -> bool:
    # validators run --runtime=sysbox-runc, so the runtime key must match exactly, not as a substring
    runtimes, _ = _run("docker info --format '{{json .Runtimes}}'", check=False, timeout=_QUICK_CHECK_SECS)
    try:
        parsed = json.loads(runtimes)
    except ValueError:
        return False
    return isinstance(parsed, dict) and "sysbox-runc" in parsed


GIB = 1024**3


def _node_images_present(executor_dir: Path) -> bool:
    """Every image this run would pull is already local (each probe is time-bounded: a stuck daemon reads as no). The runner image carries the compose file with the executor
    digest the runner injects at build, so that file, not the unrendered docker-compose.app.yml, names the images."""
    try:
        images = set(
            _run(f"docker compose {_RUNNER_FILE_OPT}config --images", cwd=str(executor_dir), timeout=_QUICK_CHECK_SECS)[0].split()
        )
        runner = next(i for i in images if "executor-runner" in i)
        # inspect first: docker run pulls a missing image, which is the download this check exists to precede
        # (not --pull=never, which Docker before 20.10 rejects)
        _run(f"docker image inspect {shlex.quote(runner)}", timeout=_QUICK_CHECK_SECS)
        baked = _run(f"docker run --rm --entrypoint cat {shlex.quote(runner)} /root/executor/docker-compose.yml",
                     timeout=_QUICK_CHECK_SECS)[0]
        images.update(re.findall(r"^\s*image:\s*(\S+)", baked, re.MULTILINE))
        images.add(PREFLIGHT_IMAGE)
        for image in images:
            _run(f"docker image inspect {shlex.quote(image)}", timeout=_QUICK_CHECK_SECS)
    except (RuntimeError, StopIteration):
        return False
    return True


def _containerd_address() -> str:
    """The socket of Docker's containerd, or an empty string if unknown."""
    address = _run("docker info --format '{{.Containerd.Address}}'", check=False, timeout=_QUICK_CHECK_SECS)[0].strip()
    if not address:   # Docker before 27 doesn't say: its service's command line does
        dockerd = _run('ps -o args= -p "$(cat /var/run/docker.pid)"', check=False, timeout=_QUICK_CHECK_SECS)[0]
        flag = re.search(r"\s--containerd[= ](\S+)", dockerd)
        if flag:
            address = flag[1]
        else:
            config_path = "/etc/docker/daemon.json"
            try:
                daemon_args = shlex.split(dockerd)
            except ValueError:
                daemon_args = []
            for index, argument in enumerate(daemon_args):
                if argument == "--config-file" and index + 1 < len(daemon_args):
                    config_path = daemon_args[index + 1]
                elif argument.startswith("--config-file="):
                    config_path = argument.partition("=")[2]
            try:
                try:
                    config = Path(config_path).read_text()
                except PermissionError:
                    config = _run(f"sudo -n cat -- {shlex.quote(config_path)}", timeout=5)[0]
                configured = json.loads(config)
            except (OSError, RuntimeError, ValueError):
                return ""
            address = configured.get("containerd") if isinstance(configured, dict) else None
            if not isinstance(address, str) or not address.strip() or "\0" in address:
                return ""
    return address


def _plugin_export(address: str, selector: str) -> str:
    """The path a plugin of Docker's containerd works in; "" when containerd doesn't say."""
    sudo = "" if os.geteuid() == 0 else "sudo -n "
    plugin = _run(f"{sudo}ctr --address {shlex.quote(address)} plugins ls -d {shlex.quote(selector)}",
                  check=False, timeout=_QUICK_CHECK_SECS)[0]
    path = re.search(r"^\s*(?:root|path)\s+(/.*\S)", plugin, re.MULTILINE)
    return path[1] if path else ""


def _image_store_root(address: str) -> tuple[str, str]:
    """The image store's own directory and where it unpacks the images; empty when containerd doesn't say."""
    if not address:
        return "", ""
    driver = _run("docker info --format '{{.Driver}}'", check=False, timeout=_QUICK_CHECK_SECS)[0].strip()
    root = _plugin_export(address, f"type==io.containerd.snapshotter.v1,id=={driver}")
    if not root:
        return "", ""
    # these two unpack one folder below their root, and that folder can be a disk of its own
    return root, root + ("/snapshots" if driver in ("overlayfs", "native") else "")


_GROW_UBUNTU_VOLUME = "sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv"


def _unused_ubuntu_volume(path: str) -> int:
    """Bytes that `_GROW_UBUNTU_VOLUME` would add below `path`: Ubuntu Server's installer makes the system volume
    100 GiB on any disk over 200 GiB and leaves the rest free."""
    sudo = "" if os.geteuid() == 0 else "sudo -n "
    df, _ = _run(f"{sudo}df --output=source {shlex.quote(path)}", check=False, timeout=_QUICK_CHECK_SECS)
    if df.partition("\n")[2].strip() != "/dev/mapper/ubuntu--vg-ubuntu--lv":
        return 0
    free = _run(f"{sudo}vgs --noheadings --nosuffix --units b -o vg_free ubuntu-vg", check=False,
                timeout=_QUICK_CHECK_SECS)[0].strip()
    return int(free) if free.isdigit() else 0


def _volume_plugin_dirs(docker_root: str) -> dict[str, Path]:
    """Where each of our volume plugins keeps its files on this host, as liumd's machine_specs.rs finds it."""
    plugins = _run("docker plugin inspect $(docker plugin ls -q)", check=False, timeout=_QUICK_CHECK_SECS)[0]
    dirs = {}
    for plugin in json.loads(plugins or "[]"):
        data_dir = next((Path(e[9:]) for e in plugin["Settings"]["Env"] or [] if e.startswith("DATA_DIR=/")), None)
        if not data_dir or not plugin["Name"].startswith("vloopback"):
            continue
        # a path inside the plugin: below one of its mounts it is on the host, else in the plugin's own files
        mounts = [(m["Destination"], m["Source"]) for m in plugin["Settings"]["Mounts"] or []
                  if m["Source"] and data_dir.is_relative_to(m["Destination"])]
        inside, outside = max(mounts, key=lambda m: len(m[0]), default=("/", f"{docker_root}/plugins/{plugin['Id']}/rootfs"))
        dirs[plugin["Name"]] = Path(outside) / data_dir.relative_to(inside)
    return dirs


def _job_volume_bytes(docker_root: str) -> int:
    """The idle jobs' volumes on Docker's own filesystem: a rental removes them, so the listing counts them as free."""
    sudo = "" if os.geteuid() == 0 else "sudo -n "
    try:
        containers = _run("docker ps -a --no-trunc --format '{{.Names}} {{.Mounts}}'", timeout=_QUICK_CHECK_SECS)[0]
        # liumd's own query and time limit; `docker system df` also sizes the containers, slow with many files in one
        sizes = json.loads(_run("curl -sf --unix-socket /var/run/docker.sock "
                                "'http://localhost/system/df?type=image&type=volume&type=build-cache'", timeout=20)[0])
    except Exception:   # not known what is in use or how large it is: nothing is free
        return 0
    # as liumd's machine_specs.rs counts it: not what another container mounts, a job's cache up to the size in its name
    in_use = set()
    for names, _, mounts in (line.partition(" ") for line in containers.splitlines()):
        if not all(name.startswith("filler_") for name in names.split(",")):
            in_use.update(mounts.split(","))
    total = 0
    try:   # a job's working volume is a sparse file of the plugin that made it: the blocks it takes, 512 bytes each
        labelled = _run("docker volume ls --filter label=io.lium.workload=filler --format '{{.Driver}} {{.Name}}'",
                        timeout=_QUICK_CHECK_SECS)[0]
        dirs = _volume_plugin_dirs(docker_root)
        paths = [str(dirs[driver] / name) for driver, name in map(str.split, labelled.splitlines())
                 if driver in dirs and name.startswith("volume_") and name not in in_use]
        root, *files = _run(f"{sudo}stat -Lc '%d %b' -- {shlex.join([docker_root, *paths])}", check=False,
                            timeout=_QUICK_CHECK_SECS)[0].splitlines()
        total = sum(int(line.split()[1]) * 512 for line in files if line.split()[0] == root.split()[0])
    except Exception:   # not known: only the caches count
        pass
    for volume in sizes.get("Volumes") or []:
        cache = re.fullmatch(r"(?:engy|dphn)_cache_\S*|job_cache_(\d+)gb_[0-9a-f]{12}", volume["Name"])
        if cache and volume["Name"] not in in_use:
            size = max((volume.get("UsageData") or {}).get("Size", 0), 0)   # -1: not known
            total += min(size, int(cache[1]) * 1000 ** 3) if cache[1] else size
    return total


def _check_free_disk(executor_dir: Path, pulled: bool = False, listing_gib: int = 50):
    """`pulled`: this run has just downloaded the images, so nothing more is to come, and the runner has removed the old
    ones: only then does a disk over 90 % stop an idle node. `listing_gib`: the free space without which the portal does not list a node; 1, the room Docker needs to write, where that isn't known."""
    from ..mine.storage import NODE_FREE_DISK_GIB, NODE_IMAGES_GIB

    advised_gib = 50 if listing_gib == 1 else listing_gib   # production's limit is the advice where the portal's isn't known

    def usage_on(path: str) -> SimpleNamespace:
        try:
            return shutil.disk_usage(path)
        except FileNotFoundError:
            return shutil.disk_usage("/")
        except PermissionError:  # only root may look below /var/lib/docker, where Docker's own containerd keeps its data
            available, size, blocks, unused = map(int, _run(
                f"sudo -n stat -f -c '%a %S %b %f' {shlex.quote(path)}", timeout=_QUICK_CHECK_SECS)[0].split())
            return SimpleNamespace(total=blocks * size, used=(blocks - unused) * size, free=available * size)

    def free_on(path: str) -> int:
        return usage_on(path).free

    docker_root = _run("docker info --format '{{.DockerRootDir}}'", check=False)[0].strip() or "/var/lib/docker"
    # Docker 29's image store keeps the images and the containers' files there, whatever Docker's own directory is
    containerd_store = "io.containerd.snapshotter" in _run("docker info --format '{{json .DriverStatus}}'", check=False)[0]
    address = _containerd_address() if containerd_store else ""
    plugin_root, store_root = _image_store_root(address) if containerd_store else ("", docker_root)
    root = store_root or docker_root
    cached = pulled or _node_images_present(executor_dir)
    needed_gib = NODE_FREE_DISK_GIB + (0 if cached else NODE_IMAGES_GIB)
    if not store_root:
        console.warning(f"Could not find out which disk Docker keeps its images on, so only {docker_root} was checked. "
                        f"The disk with the images needs {needed_gib} GiB free, or the node does not pass validation.")
    if free_on(root) < needed_gib * GIB and _rental_pods():
        console.warning(f"{free_on(root) / GIB:.1f} GiB free on {root}. The node check needs {needed_gib} GiB there "
                        "once no rental runs.")
    elif free_on(root) < needed_gib * GIB:
        fix = f"Free space on {root} until it has at least {needed_gib} GiB available, then run the same command again."
        # moved there, the images have to be pulled again
        if free_on(docker_root) >= (NODE_FREE_DISK_GIB + NODE_IMAGES_GIB) * GIB:
            fix += f"\nDocker keeps its images there, not on {docker_root} ({free_on(docker_root) / GIB:.0f} GiB free)."
        spare = _unused_ubuntu_volume(root)
        if spare and free_on(root) + spare >= needed_gib * GIB:
            fix = (f"Ubuntu Server's installer left {spare / GIB:.0f} GiB of this disk unused. Give it to the system, "
                   f"nothing is deleted, then run the same command again:\n{_GROW_UBUNTU_VOLUME}")
        raise Exception(
            f"Not enough free disk: {free_on(root) / GIB:.1f} GiB free on {root}, {needed_gib} GiB needed "
            f"(validation requires {NODE_FREE_DISK_GIB} GiB free after about {NODE_IMAGES_GIB} GiB of node images). {fix}"
        )
    # the listing counts the tightest of these
    directories = {docker_root: "Docker's own directory", plugin_root: "the directory of Docker's image store"}
    directories.setdefault(store_root, "where Docker unpacks the images")
    downloads, devices = [], {}
    if address:   # every pull also writes the packed layers and the store's index, and each folder can be a disk of its own
        content = _plugin_export(address, "type==io.containerd.content.v1,id==content")
        downloads = [content, f"{content}/ingest", f"{content}/blobs/sha256"] if content else []
        for path in (*downloads, _plugin_export(address, "type==io.containerd.metadata.v1,id==bolt")):
            directories.setdefault(path, "where Docker's image store keeps the downloads")
        sudo = "" if os.geteuid() == 0 else "sudo -n "
        for line in _run(f"{sudo}stat -Lc '%d %n' -- {shlex.join(filter(None, directories))}", check=False,
                         timeout=_QUICK_CHECK_SECS)[0].splitlines():
            device, _, path = line.partition(" ")
            devices[path] = device
    checked = set()
    for directory, name in directories.items():
        device = devices.get(directory, directory)
        # a folder of the store that is not there yet lands on the disk of the folder above it
        if not directory or device in checked or (directory not in (docker_root, plugin_root, root) and directory not in devices):
            continue
        checked.add(device)
        usage = usage_on(directory)
        free, full = usage.free, usage.used > 0.9 * usage.total
        takes_images = device in (devices.get(root, root), *map(devices.get, downloads))
        if not cached and free < (advised_gib + NODE_IMAGES_GIB) * GIB and takes_images:
            console.warning(f"The node's images are downloaded to {directory} too, and it needs {advised_gib} GiB free after that. "
                            f"With less than {advised_gib + NODE_IMAGES_GIB} GiB free now, it can get too full.")
        if free >= advised_gib * GIB and not full:
            continue
        # with enough free space, a rental makes the 90 % below a warning: the idle jobs' volumes decide nothing
        unsized = directory == docker_root and free >= listing_gib * GIB and bool(_rental_pods())
        # the idle jobs' volumes are Docker's, so removing them makes room on Docker's own filesystem only
        # a sparse cache can be reported larger than what is used; liumd credits no more than that
        cache = min(_job_volume_bytes(docker_root), usage.used) if directory == docker_root and not unsized else 0
        if free < advised_gib * GIB:
            minimum_gib = 1 if free + cache >= listing_gib * GIB else listing_gib
            if free < minimum_gib * GIB:
                raise Exception(f"Not enough free disk: {free / GIB:.1f} GiB free on {directory}, {name}, "
                                f"{minimum_gib} GiB needed.")
            console.warning(f"Less than {advised_gib} GiB free on {directory}, {name}. The node may not be listed.")
        used = usage.used - cache
        if used > 0.9 * usage.total:   # the listing hides an idle node above 90 %, however much is free
            text = (f"{directory}, {name}, is {100 * used / usage.total:.1f}% full. An idle node is listed only up to 90%: "
                    f"free at least {(used - 0.9 * usage.total) / GIB:.1f} GiB there.")
            if unsized:
                text = (f"Docker disk usage on {directory} is {100 * used / usage.total:.1f}% before any credit for reclaimable "
                        "idle-job volumes. An idle node needs reported utilization of 90% or less.")
            elif not _rental_pods():
                if pulled:
                    raise Exception(f"Not enough free disk: {text} `docker image ls daturaai/compute-subnet-executor` lists the "
                                    "node images, old ones too, and `docker image rm <IMAGE ID>` removes one that is not in use.")
                text += " This is checked again after the setup."
            console.warning(text)   # a renter's files may fill it, and a rented node keeps running


def _runner_cleaned_up(executor_dir: Path, timeout: int) -> bool:
    """The runner has removed old node images since it started: `docker image prune` ends that part of its script
    (lium-io neurons/executor/entrypoint.sh) and prints this line. A runner that was already running has it in its log."""
    try:
        return bool(_run(f"id=$(docker compose {_RUNNER_FILE_OPT}ps -q executor-runner) && docker logs --since "
                         "\"$(docker inspect --format '{{.State.StartedAt}}' $id)\" $id 2>&1 | grep -m1 '^Total reclaimed space'",
                         check=False, cwd=str(executor_dir), timeout=timeout)[0])
    except RuntimeError:
        return False


def _check_disk_after_setup(executor_dir: Path, listing_gib: int, token: "mine_register.RegisterToken | None" = None) -> None:
    """The last disk check. A full disk is measured again once the runner has removed the old images; a disk that passes
    waits for nothing."""
    started = time.monotonic()
    try:
        return _check_free_disk(executor_dir, pulled=True, listing_gib=listing_gib)
    except Exception:
        now, left = time.monotonic(), token.seconds_left() if token else None
        # the token has to last for the second measurement, as long as this one, and 15 s for step 7
        wait_s = 300 if left is None else min(300, left - 15 - (now - started))
        if wait_s < 1:
            raise
    deadline, told = now + wait_s, False
    while (rest := deadline - time.monotonic()) >= 1 and not _runner_cleaned_up(executor_dir, min(_QUICK_CHECK_SECS, int(rest))):
        if not told:
            console.dim("The disk is too full. Waiting up to 5 minutes for the node to remove its old images.")
            told = True
        time.sleep(max(0, min(5, deadline - time.monotonic())))
    # also when the log had the line at once: the cleanup can have ended after the first measurement
    _check_free_disk(executor_dir, pulled=True, listing_gib=listing_gib)


def _settle_sudo():
    """Ask for the sudo password in the open, before any step spinner can draw over sudo's prompt."""
    import subprocess
    import sys

    if os.geteuid() == 0 or not _exists("sudo") or not sys.stdin.isatty():
        return
    if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
        console.info("sudo needs your password once for this install.")
        if subprocess.run(["sudo", "-v"]).returncode != 0:
            raise Exception("sudo did not let you in, and this install needs root. Run the same command again with the "
                            "right password, or log in as root (`su -`) and run it there.")
    _keep_sudo_fresh()


_SUDO_REFRESH_SECS = 5


def _keep_sudo_fresh():
    """Renew sudo's cached password for the rest of the run: it lapses after sudo's timestamp_timeout (15 min by
    default, seconds on some hosts), and any step can outlast it with no terminal left to ask on."""
    import subprocess
    import threading

    def renew():
        # sudo -n -v renews without prompting; it stops once sudo refuses (password lapsed or validate not allowed)
        while subprocess.run(["sudo", "-n", "-v"], capture_output=True).returncode == 0:
            time.sleep(_SUDO_REFRESH_SECS)

    threading.Thread(target=renew, daemon=True, name="sudo-keepalive").start()


def _install_executor_tools(compute_dir: Path):
    script = compute_dir / "scripts" / "install_executor_on_ubuntu.sh"
    if not script.exists():
        raise Exception(f"Install script not found at {script}")

    _wait_for_dpkg("" if os.geteuid() == 0 else "sudo -n ", "the install script")
    try:
        # no terminal input: under the step spinner a sudo prompt would be drawn over and wait unseen;
        # _settle_sudo asked for the password before the spinner, and without it the script stops with its own message
        _run(f"bash {shlex.quote(str(script))} < /dev/null")
    except RuntimeError as exc:
        # the script just added the user to the docker group and exits 1 because this session lacks it: re-run
        # under the group instead of asking for `newgrp docker` and a re-run
        if "Added to the docker group" in str(exc):
            _rerun_in_docker_group()
        raise


def _setup_executor_env(
    executor_dir: str | Path,
    *,
    hotkey: str,
    internal_port: int = 8080,
    external_port: int = 8080,
    ssh_port: int = 2200,
    ssh_public_port: str = "",
    port_range: str = "",
):
    """
    Render neurons/executor/.env from .env.template with provided values.

    - Never prompts.
    - Preserves unknown lines/keys from the template.
    - Ensures required keys exist even if missing in template.
    """
    executor_dir = Path(executor_dir)
    env_t = executor_dir / ".env.template"
    env_f = executor_dir / ".env"

    if not env_t.exists():
        raise Exception(f"Template file not found at {env_t}")

    # light sanity checks (don't be strict)
    def _valid_port(p: int) -> bool:
        return isinstance(p, int) and 1 <= p <= 65535

    if not re.fullmatch(_SS58_HOTKEY, hotkey or ""):
        raise Exception("Invalid hotkey format: enter the miner hotkey's SS58 address, not a key or seed phrase")

    for p, name in [(internal_port, "INTERNAL_PORT"),
                    (external_port, "EXTERNAL_PORT"),
                    (ssh_port, "SSH_PORT")]:
        if not _valid_port(p):
            raise Exception(f"Invalid port {name}={p} (must be 1-65535)")

    # a re-run without --register rebuilds .env from the template; keep the claim the earlier --register wrote
    old_claim = _env_value(env_f, "MINER_ACCOUNT_CLAIM")
    # DAH-6051: and a dev stack's choice and central miner, which only a --register run writes
    old_stack = {k: v for k in (_DEV_STACK_KEY, "DEFAULT_MINER_HOTKEY") if (v := _env_value(env_f, k))}

    # read, rewrite, preserve
    src_lines = env_t.read_text().splitlines()
    out_lines = []
    seen = set()

    def put(k: str, v: str | int):
        nonlocal out_lines, seen
        out_lines.append(f"{k}={v}")
        seen.add(k)

    for line in src_lines:
        if not line or line.lstrip().startswith("#") or "=" not in line:
            out_lines.append(line)
            continue

        k, _ = line.split("=", 1)
        if k == "MINER_HOTKEY_SS58_ADDRESS":
            put(k, hotkey)
        elif k == "INTERNAL_PORT":
            put(k, internal_port)
        elif k == "EXTERNAL_PORT":
            put(k, external_port)
        elif k == "SSH_PORT":
            put(k, ssh_port)
        elif k == "SSH_PUBLIC_PORT":
            # DAH-3075: blank means "same as SSH_PORT" (the documented meaning); keeping the template's
            # hard-coded 2200 while SSH_PORT changed sent the validator to a port nothing listens on
            put(k, ssh_public_port or ssh_port)
        elif k == "MINER_ACCOUNT_CLAIM" and old_claim:
            put(k, old_claim)
        elif k == "RENTING_PORT_RANGE":
            if port_range:
                put(k, port_range)
            else:
                out_lines.append(line)
        else:
            out_lines.append(line)  # unknown key: preserve

    # ensure required keys exist even if template lacked them
    required = {
        "MINER_HOTKEY_SS58_ADDRESS": hotkey,
        "INTERNAL_PORT": internal_port,
        "EXTERNAL_PORT": external_port,
        "SSH_PORT": ssh_port,
    }
    if old_claim:
        required["MINER_ACCOUNT_CLAIM"] = old_claim
    required.update(old_stack)
    for k, v in required.items():
        if k not in seen and not any(l.startswith(f"{k}=") for l in out_lines):
            out_lines.append(f"{k}={v}")

    env_f.write_text("\n".join(map(str, out_lines)) + "\n")


def _listening_process(port: int) -> str:
    """Best-effort 'who owns this port' hint from ``ss -ltnp`` (Linux only)."""
    if not _exists("ss"):
        return ""
    out, _ = _run("ss -ltnp", check=False)
    # Without root, ss hides the owner of other users' sockets (e.g. docker-proxy).
    if "users:" not in out and _exists("sudo"):
        sudo_out, _ = _run("sudo -n ss -ltnp", check=False)
        out = sudo_out or out
    for line in out.splitlines():
        if re.search(rf"[:\]]{port}\s", line):
            m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
            if m:
                return f"{m.group(1)} pid {m.group(2)}"
            return "unknown process"
    return ""


def _port_in_use(port: int, host: str = "0.0.0.0") -> bool:
    """True when ``docker compose up`` could not bind ``<host>:<port>`` on this host.

    This is a probe, not a listener: the socket is bound for an instant,
    never ``listen()``-ed, and closed on return. ``host`` defaults to the
    wildcard address because the executor's ``docker-compose.app.yml``
    publishes ``EXTERNAL_PORT`` and ``SSH_PORT`` on every interface, so the
    probe must fail exactly where ``docker compose up`` would: a wildcard
    bind fails when a listener holds the port on any single interface, which
    a ``127.0.0.1`` probe would miss.

    On Linux the probe binds with ``SO_REUSEADDR``, as docker-proxy's own bind
    does (Go sets it on every listener): a port whose only sockets are in
    ``TIME_WAIT`` left by a socket that had the option itself — the executor's
    own connections for up to 60 s after ``docker compose down``, the case a
    re-run hits — is free again, while a ``LISTEN`` socket on any address still
    refuses the bind (Linux ignores ``TIME_WAIT`` only when both sockets set the
    option, and never a listener). Without the option the plain bind refused
    ``TIME_WAIT`` too and reported a port nobody held. BSD/macOS reads the option
    differently (a wildcard bind may sit next to a specific-address listener),
    so there the plain bind stays; ``lium mine`` brings up a Linux host. IPv4
    only: the executor's compose publishes ``0.0.0.0``; an IPv6-only listener on
    the port is not seen here (compose would then fail at ``:::<port>``). Only
    ``EADDRINUSE`` means taken; ``EACCES`` on a privileged port from an
    unprivileged ``lium mine`` falls back to ``ss`` listing a listener there.
    """
    import errno
    import socket
    import sys

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if sys.platform.startswith("linux"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError as e:
            if e.errno == errno.EACCES:
                # a port below 1024 this uid may not bind (compose, as root, can): ask ss for a listener instead,
                # so sshd on 22 or nginx on 443 still stops an unprivileged rerun before the executor is recreated
                return bool(_listening_process(port))
            return e.errno == errno.EADDRINUSE
    return False


def _host_ports_from_answers(answers: dict) -> dict[str, int]:
    """Host ports docker compose will publish, from the gathered answers.

    The public SSH port is only a NAT forward on the provider's router, so
    it is not bound on this host and is not checked.
    """
    ports: dict[str, int] = {}
    for label, key in (("service port", "external_port"), ("SSH port", "ssh_port")):
        v = str(answers.get(key) or "").strip()
        if v.isdigit():
            ports[label] = int(v)
    return ports


_EARLY_PORT_CHECK_SECS = 30   # all ports together, name lookup included
_FIREWALL_CHECK_SECS = 5


def _warn_closed_ports(http, ip_override: str | None, service_port: int, ssh_port: int, public_ssh: int) -> str | None:
    """Have the portal dial the node's ports before any download. Return the service endpoint if confirmed closed."""
    from . import mine_register as reg

    sudo = "" if os.geteuid() == 0 else "sudo -n "
    # firewall rules on this host stop this listener, but not the ports Docker publishes: a "closed" would say nothing
    try:
        firewall, warnings = _run(f"{sudo}iptables-save", timeout=_FIREWALL_CHECK_SECS)
        if "iptables-legacy" in warnings:
            firewall += _run(f"{sudo}iptables-legacy-save", timeout=_FIREWALL_CHECK_SECS)[0]
        nft = _run(f"if command -v nft >/dev/null || [ -e /usr/sbin/nft ]; then {sudo}nft list ruleset; "
                   f"else {sudo}sh -c 'if command -v nft >/dev/null; then nft list ruleset; fi'; fi",
                   timeout=_FIREWALL_CHECK_SECS)[0]
    except RuntimeError:
        return
    if not nft and re.search(r"^# Table .* is incompatible", firewall, re.MULTILINE):
        return
    if re.search(r"^(?:-A INPUT |:INPUT (?!ACCEPT ))", firewall, re.MULTILINE):
        return
    # an input chain that only says "policy accept" stops nothing, whichever table it is in
    for table in re.findall(r"^table (?:ip|inet) [^\n]+ \{(.*?)^\}", nft, re.MULTILINE | re.DOTALL):
        for chain in re.findall(r"^\tchain [^\n]+ \{(.*?)^\t\}", table, re.MULTILINE | re.DOTALL):
            chain = re.sub(r'^[ \t]*comment "(?:[^"\\\n]|\\.)*";?[ \t]*$', "", chain, flags=re.MULTILINE)
            if "hook input" in chain and not re.fullmatch(r"\s*type \w+ hook input priority [^;]+; policy accept;\s*", chain):
                return
    ip = ip_override or _get_public_ip()
    if ip == "Unable to determine":   # step 7 asks again
        return
    closed = []
    deadline = time.monotonic() + _EARLY_PORT_CHECK_SECS
    for inside, outside in ((service_port, service_port), (ssh_port, public_ssh)):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(("", inside))
                listener.listen()
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:   # in use: the node of an earlier run answers there
                    continue
            try:
                if _answer_by(deadline, lambda: reg.port_reachable(http, ip, outside)) is False:
                    closed.append(outside)
            except reg.ProviderError:
                break
    if not closed:
        return
    names = " and ".join(map(str, closed))
    text = (f"The internet can't reach TCP port {names} of this machine at {ip}. That can keep the node from being "
            f"validated and listed.\nWhile the install runs, open {names} and the renting ports in your router or cloud firewall and "
            "forward them to this machine.")
    if not ip_override:
        try:
            ping, _ = _run(f"ping -c 1 -W 2 -t 1 {ip}", check=False, timeout=_QUICK_CHECK_SECS)
        except RuntimeError:
            ping = ""
        if "exceeded" in ping.lower():
            text += (f"\nOn a home line: your router does not hold the address {ip} (CGNAT or a second router), so a rule "
                     "there can't open a port. Ask your internet provider for a public IPv4 address.")
    console.warning(text)
    if service_port in closed:
        return f"{ip}:{service_port}"


def _compose_project_running(executor_dir: Path) -> bool:
    """Whether this executor's own ``executor`` service is in the ``running`` state.

    On a re-run (`lium mine` on a host whose executor is up: the update path) the ports are
    held by the project's own ``docker-proxy``; ``docker compose up -d`` is then a no-op, so
    the pre-check must not fail on our own listener. The question is asked of the ``executor``
    service alone (``docker-compose.app.yml``, the file the health wait reads too): the project's
    ``watchtower`` sidecar is always running, and an executor whose port bind failed ("address
    already in use" — the case this check exists for) is left ``created``, not ``running`` (its
    start never succeeded, so no restart policy applies; the runner is what restarts), so the
    ports are then checked as on a first run.
    """
    try:
        out, _ = _run("docker compose -f docker-compose.app.yml ps -q --status running executor",
                      check=False, cwd=str(executor_dir))
    except OSError:   # no such directory yet (first run): nothing of ours is running
        return False
    return bool(out.strip())


def _check_ports_free(ports: dict[str, int], executor_dir: Optional[Path] = None) -> None:
    """Fail before ``docker compose up`` when a configured host port is taken.

    ``ports`` maps a human label to the port number, e.g.
    ``{"service port": 8080, "SSH port": 2200}``. Without this check the
    executor container enters a restart loop and the caller only sees the
    health check time out three minutes later. When the executor's own
    ``executor`` service is already running (``executor_dir`` given), only the
    host ports it publishes now are exempt: those listeners are ours, while a
    changed port must be free before a recreate removes the working executor.
    """
    own: set[int] = set()
    if executor_dir is not None and _compose_project_running(executor_dir):
        # docker-compose.app.yml publishes ${EXTERNAL_PORT} and ${SSH_PORT} on the host
        own = {int(v) for k in ("EXTERNAL_PORT", "SSH_PORT") if (v := _executor_env_value(executor_dir, k) or "").isdigit()}
    for label, port in ports.items():
        if not port or port in own or not _port_in_use(port):
            continue
        owner = _listening_process(port)
        who = f" ({owner})" if owner else ""
        raise Exception(
            f"Port {port} ({label}) is already in use on this host{who}. "
            "Free it or pick another port (run `lium mine` without --auto to choose ports)."
        )


# the executor project is two compose files: the default one declares `executor-runner` (and `watchtower`),
# `docker-compose.app.yml` declares `executor`, which the runner starts. Compose checks a named service against
# the file it loaded (`no such service` otherwise), so each file is asked for its own service.
_COMPOSE_SERVICES = (("", "executor-runner"), ("-f docker-compose.app.yml ", "executor"))

# DAH-6051: "-f docker-compose.dev.yml " when the register token is a staging/dev portal's (its runner pins the dev
# executor build). Both files name the same project and services, so only the runner's own commands take it.
# The token's choice is kept in .env (_DEV_STACK_KEY), so a rerun without --register keeps the dev runner.
_RUNNER_FILE_OPT = ""
_DEV_STACK_KEY = "LIUM_DEV_STACK"


def _compose_diagnostics(executor_dir: Path, tail: int = 30) -> str:
    """``docker compose ps -a`` of both files + the last log lines of ``executor-runner`` and ``executor``.

    ``-a`` because an executor whose port bind failed is left ``created`` (its start never
    succeeded, so no restart policy applies) and plain ``ps`` would not list it. Used when the
    health check times out so the actual failure (port conflict, image pull error, bad .env) is
    on screen instead of only 'timed out'.
    """
    parts = []
    for file_opt, _service in _COMPOSE_SERVICES:
        file_opt = file_opt or _RUNNER_FILE_OPT
        ps, _ = _run(f"docker compose {file_opt}ps -a", check=False, cwd=str(executor_dir))
        if ps.strip():
            parts.append(f"--- docker compose {file_opt}ps -a ---\n" + ps.strip())
    for file_opt, service in _COMPOSE_SERVICES:
        file_opt = file_opt or _RUNNER_FILE_OPT
        logs, err = _run(
            f"docker compose {file_opt}logs --no-color --tail {tail} {service}",
            check=False,
            cwd=str(executor_dir),
        )
        text = (logs or "") + (err or "")
        if text.strip():
            parts.append(f"--- last {tail} log lines ({service}) ---\n" + text.strip()[-4000:])
    return "\n".join(parts)


def _env_value(env_f: Path, key: str) -> str:
    try:
        lines = env_f.read_text().splitlines()
    except FileNotFoundError:
        return ""
    return next((line.split("=", 1)[1].strip() for line in lines if line.startswith(f"{key}=")), "")


def _executor_env_value(executor_dir: Path, key: str) -> Optional[str]:
    """``key`` in the environment the executor container was created with; None when there is no executor container."""
    cid = _run("docker compose -f docker-compose.app.yml ps -aq executor", check=False, cwd=str(executor_dir))[0].strip()
    if not cid:
        return None
    env = _run(f"docker inspect --format '{{{{range .Config.Env}}}}{{{{println .}}}}{{{{end}}}}' {cid}", check=False)[0]
    return next((line.split("=", 1)[1].strip() for line in env.splitlines() if line.startswith(f"{key}=")), "")


# .env keys the executor reads only at container start (env_file); a rerun that changes one must recreate it.
# MINER_HOTKEY_SS58_ADDRESS: a node moved to another account re-runs with the new -k; a kept executor serves the old one
_RESTART_KEYS = ("MINER_HOTKEY_SS58_ADDRESS", "MINER_ACCOUNT_CLAIM", "INTERNAL_PORT", "EXTERNAL_PORT", "SSH_PORT",
                 "SSH_PUBLIC_PORT", "RENTING_PORT_RANGE", "RENTING_PORT_MAPPINGS", "DEFAULT_MINER_HOTKEY")


def _restart_value(key: str, value: str):
    """``value`` as compared for a restart: NAT forwards as parsed JSON, so reformatting alone does not restart."""
    if key == "RENTING_PORT_MAPPINGS" and value:
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _executor_env_stale(executor_dir: Path) -> bool:
    """True when a running executor was created with a value of a ``_RESTART_KEYS`` key other than .env now holds."""
    env_f = executor_dir / ".env"
    for key in _RESTART_KEYS:
        running = _executor_env_value(executor_dir, key)
        if running is None:  # no executor container yet: a plain `up -d` creates it from .env
            return False
        if _restart_value(key, running) != _restart_value(key, _env_value(env_f, key)):
            return True
    return False


def _rental_pods() -> list[str]:
    # the validator names rental pods pod_* (lium-io const.py)
    names = _run("docker ps --filter status=created --filter status=running --filter status=restarting "
                 "--format '{{.Names}}'", check=False)[0].split()
    return [n for n in names if n.startswith("pod_")]


# a root sshd session in the executor: the validator creating a pod (or checking the node) before any pod_* container
# exists; the executor's runner holds its own recreate on the same test (lium-io neurons/executor/entrypoint.sh).
# docker top lists only the executor's processes, so a login on the host or in a pod does not count
_VALIDATOR_SESSION = re.compile(r"^\s*\d+\s+sshd[^:]*: root@", re.MULTILINE)


def _validator_session_open(executor_id: str) -> bool:
    if not executor_id:
        return False
    return bool(_VALIDATOR_SESSION.search(_run(f"docker top {executor_id} -eo pid,args", check=False)[0]))


def _executor_api_answers(executor_dir: Path) -> bool:
    """The node API on its published port answers at all (an error status is still an answer)."""
    port = _env_value(executor_dir / ".env", "EXTERNAL_PORT")
    if not port.isdigit():
        return False
    import urllib.error
    import urllib.request

    # never through an environment proxy (http_proxy): its answer is not the executor's
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/version", timeout=5):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False


def _start_executor(executor_dir: Path, wait_secs: int = 180, recreate: bool = False):
    # Start using the default docker-compose.yml
    # recreate: an executor already running keeps its old .env, so a new MINER_ACCOUNT_CLAIM never reaches it;
    # a plain re-run leaves a running executor alone
    ps_cmd = "docker compose -f docker-compose.app.yml ps -q executor"
    executor_id = _run(ps_cmd, check=False, cwd=str(executor_dir))[0].strip()
    # a restart interrupts running rentals, and cuts the validator's session of a rental still being created
    rentals = _rental_pods()
    busy = bool(rentals) or _validator_session_open(executor_id)
    if busy and recreate:
        console.warning(
            (f"{len(rentals)} rental(s) running on this node" if rentals
             else "The validator is creating a rental on this node or checking it")
            + ", so the executor was not restarted. The new settings are in .env and apply on its next restart; "
            + ("rerun this command once the rentals end." if rentals else "rerun this command once it is done.")
        )
        recreate = False
    # after --force-recreate the old container can still report healthy; wait for one with a new ID
    old_id = executor_id if recreate else ""
    command = f"docker compose {_RUNNER_FILE_OPT}up -d" + (" --force-recreate" if recreate else "")
    if busy:
        # even a plain `up -d` recreates a runner whose config changed, and the runner force-recreates the executor;
        # under rentals or an open validator session compose only starts what is missing
        command = f"docker compose {_RUNNER_FILE_OPT}up -d --no-recreate"
    _run(command, capture=True, cwd=str(executor_dir))

    # Wait for the executor service to be fully healthy
    start = time.time()
    
    while time.time() - start < wait_secs:
        # Get the container name/ID for the executor service
        out, _ = _run(ps_cmd, cwd=str(executor_dir))
        if not out.strip() or out.strip() == old_id:
            time.sleep(2)
            continue
            
        container_id = out.strip()
        
        # An executor without a Docker healthcheck (lium-io DAH-7125) has no health status: its API answering is the
        # signal. check=False: inspecting a missing healthcheck fails.
        out, _ = _run(f"docker inspect --format='{{{{.State.Health.Status}}}}' {container_id}", check=False)
        if out.strip() == "healthy" or _executor_api_answers(executor_dir):
            return
        time.sleep(3)
    diag = _compose_diagnostics(executor_dir)
    raise Exception(
        f"Node health check timed out after {wait_secs}s."
        + (f"\n{diag}" if diag else "")
    )

def _apply_env_overrides(
    executor_dir: Path,
    internal: str, external: str, ssh: str, ssh_pub: str, rng: str, account_claim: str | None = None,
    mappings: str = "", central_miner_hotkey: str | None = None, dev_stack: bool | None = None,
):
    env_f = executor_dir / ".env"
    content = env_f.read_text().splitlines()
    def set_or_append(key, val):
        nonlocal content
        pat = f"{key}="
        for i, line in enumerate(content):
            if line.startswith(pat):
                content[i] = f"{pat}{val}"
                break
        else:
            content.append(f"{pat}{val}")
    set_or_append("INTERNAL_PORT", internal)
    set_or_append("EXTERNAL_PORT", external)
    set_or_append("SSH_PORT", ssh)
    # the executor advertises SSH_PUBLIC_PORT or SSH_PORT (miner_service.py); the template ships
    # SSH_PUBLIC_PORT=2200, so a blank answer must not leave 2200 next to a different SSH_PORT
    set_or_append("SSH_PUBLIC_PORT", ssh_pub or ssh)
    if rng:
        set_or_append("RENTING_PORT_RANGE", rng)
    if account_claim:
        set_or_append("MINER_ACCOUNT_CLAIM", account_claim)
    if mappings:   # the template rebuild dropped them
        set_or_append("RENTING_PORT_MAPPINGS", mappings)
    if dev_stack is not None:   # DAH-6051: a token decides; no token (None) keeps what .env holds
        content = [l for l in content if not l.startswith((f"{_DEV_STACK_KEY}=", "DEFAULT_MINER_HOTKEY="))]
        if dev_stack:
            set_or_append(_DEV_STACK_KEY, "1")
    if central_miner_hotkey:   # a dev stack's central miner; the executor's default is mainnet's
        set_or_append("DEFAULT_MINER_HOTKEY", central_miner_hotkey)
    env_f.write_text("\n".join(content) + "\n")

def _check_renting_ports_apart(answers: dict, mappings: str = "") -> None:
    """A renting port that is also the service or SSH port would be handed to a pod while the executor holds it."""
    taken = {int(answers[k]) for k in ("internal_port", "external_port", "ssh_port", "ssh_public_port")
             if str(answers.get(k) or "").isdigit()}
    if mappings:  # validators drop a forward whose local or public port is the SSH port, leaving too few to list
        clash = sorted({p for pair in json.loads(mappings) for p in pair} & taken)
        if clash:
            raise click.UsageError(
                f"RENTING_PORT_MAPPINGS uses {', '.join(map(str, clash))}, which the node's service "
                "or SSH port would use; pick another service or SSH port."
            )
    elif answers["port_range"]:
        clash = sorted(_renting_ports(answers["port_range"]) & taken)
        if clash:
            raise click.UsageError(
                f"--renting-port-range includes {', '.join(map(str, clash))}, which the node's service or SSH port uses; "
                "pick a range without it."
            )


def _gather_inputs(
    hotkey: Optional[str],
    auto: bool,
    internal_port: int | None = None,
    external_port: int | None = None,
    ssh_port: int | None = None,
    port_range: str | None = None,
    ssh_public_port: str = "",
) -> dict:
    """Ask everything up-front; return a dict of resolved inputs."""
    answers = {}
    if auto:
        # Auto mode - use all defaults
        answers["hotkey"] = hotkey or ""
        internal = str(internal_port or 8080)
        answers.update(dict(
            internal_port=internal,
            external_port=str(external_port) if external_port else internal,
            ssh_port=str(ssh_port or 2200),
            ssh_public_port=ssh_public_port,
            port_range=port_range or "",
        ))
    else:
        # Show informative header about port configuration
        console.print("\n[bold]We're setting up how your node can be reached.[/bold]\n")
        console.print("• [cyan]Service port[/cyan] → where the node's HTTP API listens (default 8080).")
        console.print("• [cyan]Node SSH port[/cyan] → used by validators to SSH into the container (default 2200).")
        console.print("• [cyan]Public SSH port[/cyan] → only if your server is behind NAT and you forward a different public port.")
        console.print("• [cyan]Renting port range[/cyan] → optional, used only if your firewall limits outbound ports.\n")
        
        if not hotkey:
            hotkey = Prompt.ask("Miner hotkey SS58 address")
        else:
            console.print(f"Miner hotkey SS58 address: [yellow]{hotkey}[/yellow]\n")
        answers["hotkey"] = hotkey or ""

        def ask_port(label, default):
            while True:
                v = Prompt.ask(label, default=str(default))
                if not v:  # Allow empty for optional ports
                    return ""
                if v.isdigit() and 1 <= int(v) <= 65535:
                    return v
                console.warning("Port must be an integer between 1 and 65535.")
        
        # Service ports
        service_port = ask_port("Service port (where the node API will be reachable)", internal_port or 8080)
        answers["internal_port"] = service_port
        answers["external_port"] = str(external_port) if external_port else service_port
        answers["ssh_port"] = ask_port("Node SSH port (used by validator to SSH into the container)", ssh_port or 2200)
        
        # Optional ports
        ssh_public = Prompt.ask("Public SSH port (optional, only if behind NAT and forwarding a different port)", default=ssh_public_port)
        answers["ssh_public_port"] = ssh_public if ssh_public and ssh_public.isdigit() else ""
        
        answers["port_range"] = Prompt.ask("Renting port range (optional, e.g. 2000-2005 or 2000,2001,2002). Leave empty if all ports open", default=port_range or "")

    return answers


PREFLIGHT_IMAGE = "daturaai/compute-subnet-validator:preflight"


class _StepMessage:
    """Step label the spinner re-reads on every redraw, so a detail can change while it runs."""

    def __init__(self, text: str):
        self.text = text
        self.detail = ""

    def __str__(self) -> str:
        return f"{self.text} ({self.detail})" if self.detail else self.text


def _start_preflight_pull():
    """Pull the preflight image in the background.

    The image is ~900 MB (30–60 s on a typical provider link). Started right after the
    prerequisites pass, the pull overlaps steps 4–5 (env, compose up, health wait) instead
    of being paid inside "Validating node".
    """
    import subprocess

    return subprocess.Popen(
        f"docker pull {PREFLIGHT_IMAGE}",
        shell=True,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,  # only errors land here, small enough not to fill the pipe
        env=_subprocess_env(),
    )


def _finish_preflight_pull(pull) -> None:
    """Wait for the pull and raise on a failure.

    A failed pull must not fall through to a cached older image: it would refuse
    GPUs supported since it was built (RTX PRO 6000 Max-Q, 23 Oct 2026).
    """
    if pull.wait() != 0:
        err = (pull.stderr.read() if pull.stderr else "").strip()
        raise Exception(
            f"Could not pull the preflight image {PREFLIGHT_IMAGE}: {err[-500:] or 'docker pull failed'}. "
            f"Check that this host can reach Docker Hub (try `docker pull {PREFLIGHT_IMAGE}`), then rerun."
        )


def _validate_executor(extra_args=None, on_check=None):
    """Run the validator's preflight image and raise on a failed verdict.

    ``on_check(name)`` is called as each check starts (GPU configuration, matrix
    work-proof, VerifyX), read from the image's ``--debug`` log on stderr; the JSON
    verdict stays on stdout.
    """
    import subprocess

    docker_cmd = f"docker run --rm --gpus all {PREFLIGHT_IMAGE} --debug"
    if extra_args:
        docker_cmd += " " + " ".join(extra_args)

    # errors="replace": in --debug mode the matrix check echoes its raw cipher bytes
    # on stdout ahead of the JSON verdict.
    proc = subprocess.Popen(
        docker_cmd,
        shell=True,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
    )
    # Both pipes are drained at once: stdout on a thread, stderr here. Reading stderr to EOF
    # first would deadlock once the --debug stdout (cipher bytes ahead of the verdict) filled
    # the 64 KiB pipe — the child blocks on write, stderr never closes.
    import threading

    captured: dict[str, str] = {}

    def _drain_stdout() -> None:
        captured["out"] = proc.stdout.read()

    reader = threading.Thread(target=_drain_stdout, daemon=True)
    reader.start()
    err_lines: list[str] = []
    for line in proc.stderr:
        err_lines.append(line.rstrip())
        m = re.search(r"Running check: (.+)$", line)
        if m and on_check:
            on_check(m.group(1).strip())
    reader.join()
    out = captured.get("out", "")
    proc.wait()

    result = _preflight_verdict(out)
    if result is None:
        raise Exception(
            "Preflight image produced no verdict (exit %s):\n%s"
            % (proc.returncode, "\n".join(err_lines[-20:])[-2000:])
        )
    if not result.get("passed", False):
        message = result.get("message", "")
        # stdout ahead of the verdict, then stderr: where the GPU library prints its own errors
        library_output = "\n".join([out.rpartition("\n{")[0], *err_lines])
        raise Exception(message + _preflight_cause(message, library_output))


# CUDA's own error text -> what the provider does about it
_CUDA_FIXES = (
    ("system not yet initialized", "Start NVIDIA Fabric Manager, in the same version as the driver: "
     "`sudo systemctl enable --now nvidia-fabricmanager`, then rerun."),
    ("out of memory", "Something else holds GPU memory: stop what `nvidia-smi` lists that is not a Lium pod (`pod_*`) or "
     "`filler_*` container, then rerun."),
    ("driver version is insufficient", "The NVIDIA driver is too old: while no rental runs, install a newer one and reboot, then rerun."),
    ("unsupported display driver", "The NVIDIA driver parts do not match: while no rental runs, reinstall the driver and reboot, "
     "then rerun."),
)


def _preflight_cause(message: str, output: str) -> str:
    """The error lines behind a failed verdict, and what to do about a known CUDA one."""
    reason = message.partition(": ")[2] or message  # the log repeats the verdict without the check's name
    lines: list[str] = []
    # runs of printable characters only: the matrix check echoes raw cipher bytes
    for line in re.findall(r"[ -~]{8,}", output):
        if re.search(r"error|fail", line, re.I) and reason not in line and line not in lines:
            lines.append(line[:300])
    if not lines:
        return f"\nFull output: docker run --rm --gpus all {PREFLIGHT_IMAGE} --debug"
    fixes = [fix for text, fix in _CUDA_FIXES if any(text in line for line in lines)]
    return "\n" + "\n".join(lines[-10:] + fixes)


def _preflight_verdict(stdout: str) -> Optional[dict]:
    """The image's JSON verdict: the last object that starts at a line beginning on stdout."""
    for m in reversed(list(re.finditer(r"^\{", stdout, re.M))):
        try:
            return json.loads(stdout[m.start():])
        except ValueError:
            continue
    return None


_MINE_STATUS_PROG = "lium mine status"


def _mine_status(args: list[str], hotkey: Optional[str] = None) -> int:
    """Run `lium provider node status <args>`; `--json` may come after the node id here.

    ``hotkey`` is what `--hotkey`/`-k` was set to on the `lium mine` line: click gives it to `mine` wherever
    it is typed, so for `status` it is passed on as the provider group's `--hotkey` (the wallet hotkey name
    the portal is signed in with) — the flag the ARG_INVALID message asks for then means what it says.

    Help and usage errors are rendered under the name the user typed: click would otherwise compose
    ``lium mine status node status`` from the provider group's path.
    """
    from lium.cli.provider.command import provider_command
    from lium.cli.provider.node import status_node

    own_ctx = click.Context(status_node, info_name=_MINE_STATUS_PROG)
    if "--help" in args:
        # the leaf's help, plus the one option `mine` takes on its behalf (the changelog and the ARG_INVALID
        # message both name it, so `--help` has to as well)
        click.echo(status_node.get_help(own_ctx))
        click.echo(f"  {'--hotkey, -k NAME':<24}  Provider wallet hotkey the portal is signed in with (else")
        click.echo(f"  {'':<24}  LIUM_PROVIDER_HOTKEY / ~/.lium/config.ini).")
        return 0
    group_args = ["--json"] if "--json" in args else []
    if hotkey and re.fullmatch(_SS58_HOTKEY, hotkey):
        # `lium mine -k` takes the miner's ss58; here the same flag is the wallet hotkey NAME the portal is
        # signed in with. An ss58 would find no local wallet and end in PORTAL_AUTH_INVALID with no word
        # about the flag — say so before any request goes out.
        from lium.cli.provider._render import emit_error
        from lium.provider.errors import ARG_INVALID, ProviderError

        own_ctx.obj = {"provider_opts": {"json": bool(group_args)}}
        return emit_error(own_ctx, ProviderError(
            "--hotkey for 'lium mine status' is the wallet hotkey name the portal is signed in with "
            "(as for 'lium provider -k'), not the SS58 address 'lium mine' takes",
            code=ARG_INVALID,
            hint="Re-run with the wallet hotkey name, or set LIUM_PROVIDER_HOTKEY.",
        ))
    if hotkey:
        group_args += ["--hotkey", hotkey]
    sub_args = [a for a in args if a != "--json"]
    try:
        code = provider_command.main(
            args=[*group_args, "node", "status", *sub_args],
            prog_name=_MINE_STATUS_PROG,
            standalone_mode=False,
        )
    except click.UsageError as e:   # a missing node id, an unknown option: usage under our own name
        click.echo(f"{own_ctx.get_usage()}\nTry '{_MINE_STATUS_PROG} --help' for help.\n\nError: {e.format_message()}", err=True)
        return e.exit_code
    except click.ClickException as e:
        e.show()
        return e.exit_code
    return int(code or 0)


# --------------------------
# CLI
# --------------------------
def _ipv4(ctx, param, value: str | None) -> str | None:
    if value is None:
        return None
    import ipaddress

    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        raise click.BadParameter(f"{value!r} is not an IPv4 address.")


def _renting_ports(value: str) -> set[int]:
    """Ports in a RENTING_PORT_RANGE value, read as the executor reads it: ``FIRST-LAST`` or a comma list."""
    m = re.fullmatch(r"(\d+)-(\d+)", value)
    parts = m.groups() if m else value.split(",")
    if not all(p.isdigit() and 1 <= int(p) <= 65535 for p in parts):
        raise click.BadParameter(
            f"{value!r}: use FIRST-LAST (e.g. 41000-41100) or a comma list (e.g. 41000,41001,41002), ports 1-65535.",
            param_hint="'--renting-port-range'",
        )
    ports = set(range(int(parts[0]), int(parts[1]) + 1)) if m else {int(p) for p in parts}
    if not ports:
        raise click.BadParameter(f"{value!r}: the first port is above the last.", param_hint="'--renting-port-range'")
    if len(ports) < 3:  # validators list no node with fewer than 3 renting ports
        raise click.BadParameter(
            f"{value!r}: give at least 3 ports; validators list no node with fewer.", param_hint="'--renting-port-range'"
        )
    return ports


def _renting_port_mappings(ctx, param, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        pairs = json.loads(value)
        ok = len(pairs) >= 3 and all(len(p) == 2 and all(type(n) is int and 1 <= n <= 65535 for n in p) for p in pairs)
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise click.BadParameter(
            f"{value!r}: give at least 3 [host port, outside port] pairs, e.g. '[[40001,50001],[40002,50002],[40003,50003]]'.")
    return value


def _renting_port_range(ctx, param, value: str | None) -> str | None:
    if value is None:
        return None
    value = value.replace(" ", "")
    _renting_ports(value)
    return value


@click.command("mine", context_settings=dict(ignore_unknown_options=True, allow_extra_args=True), add_help_option=False)
@click.option("--hotkey", "-k", help="Miner hotkey SS58 address (for `mine status`: the wallet hotkey name)")
@click.option("--dir", "-d", "dir_", default="compute-subnet", help="Target directory")
@click.option("--branch", "-b", default="main")
@click.option("--auto", "-a", is_flag=True)
@click.option("--verbose", "-v", is_flag=True, help="Show the plan banner")
# not click's eager --help: `lium mine status --help` must reach the status command below, not this one's help
@click.option("--help", "help_", is_flag=True, help="Show this message and exit.")
@click.option(
    "--register",
    "register_token",
    metavar="TOKEN",
    help="Register token from the portal's Add Node page: after the node is up, add it to your account and "
    "wait until it is listed. Implies --auto, except that it asks whether to set up Docker storage (add --auto to "
    "skip that); the account comes from the token, so -k is not needed.",
)
@click.option(
    "--portal-url",
    envvar="LIUM_PORTAL_URL",
    default=None,
    help="Provider portal API (default: the production portal). Only with --register.",
)
@click.option(
    "--price",
    type=float,
    default=None,
    help="USD per GPU per hour for the registered node (default: the price of your last node with the same GPU and "
    "tier, else the model's base price from lium.io's public shared-config; LIUM_SHARED_CONFIG_URL overrides the source). Only with --register.",
)
@click.option(
    "--gpu-type",
    default=None,
    help="Register under this portal GPU name instead of the one nvidia-smi reports (for when the portal "
    "does not know the reported name). Only with --register.",
)
@click.option(
    "--wait",
    "wait_minutes",
    type=click.IntRange(0, 24 * 60),
    default=45,
    show_default=True,
    help="With --register, allow this many minutes for the service port to open before adding the node and again "
    "for the node to be listed. The port wait reserves the token's last 4 seconds for the add. 0 skips both waits.",
)
@click.option(
    "--ip",
    callback=_ipv4,
    help="Public IPv4 the node is registered at, instead of the auto-detected one (a node behind CGNAT or a "
    "port-forwarding VPS: the VPS address).",
)
@click.option(
    "--internal-port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Port the node's service listens on (default 8080).",
)
@click.option(
    "--external-port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Port the node is registered at and validators connect to (default: --internal-port).",
)
@click.option(
    "--ssh-port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Port validators SSH into the node on (SSH_PORT, default 2200). A second node behind the same "
    "public IP needs its own, e.g. 2201.",
)
@click.option(
    "--ssh-public-port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Outside port the router or firewall forwards to --ssh-port, when the two differ (SSH_PUBLIC_PORT).",
)
@click.option(
    "--renting-port-range",
    callback=_renting_port_range,
    default=None,
    help="Ports rented pods are published on (RENTING_PORT_RANGE), e.g. 41000-41100 or 41000,41001,41002 "
    "(default: all ports). A second node behind the same public IP needs a range of its own.",
)
@click.option(
    "--renting-port-mappings",
    callback=_renting_port_mappings,
    default=None,
    metavar="JSON",
    help="[host port, outside port] pairs for a router or firewall that forwards to other port numbers "
    "(RENTING_PORT_MAPPINGS), e.g. '[[40001,50001],[40002,50002],[40003,50003]]'. Used instead of a range.",
)
@click.option(
    "--storage",
    default=None,
    metavar="file|raid0|DISK",
    help="Set up Docker storage on xfs with pquota without asking (also under --register): `file` for an XFS image "
    "file on this host's disk, the path of a spare disk to FORMAT (erases it), or `raid0` to ERASE and join the blank "
    "disks of one size. Only used when Docker cannot cap a container's disk yet; off by default.",
)
@click.option("--storage-step", is_flag=True, hidden=True, help="Only the Docker storage step; `lium mine` runs it through sudo.")
@click.option(
    "--host-tuning",
    is_flag=True,
    default=False,
    help="Turn on NTP time sync (timedatectl set-ntp true) and hold the NVIDIA driver, Docker and containerd packages "
    "(apt-mark hold) so unattended upgrades do not change them under rentals. Off by default.",
)
@click.pass_context
@handle_errors
def mine_command(ctx, hotkey, dir_, branch, auto, verbose, help_, register_token, portal_url, price, gpu_type,
                 wait_minutes, ip, internal_port, external_port, ssh_port, ssh_public_port, renting_port_range,
                 renting_port_mappings, storage, storage_step, host_tuning):
    """Set up this host as a Lium provider node: clone, configure, start and validate the executor.

    Before `docker compose up`, the service and SSH ports are checked on this host: a port
    another process holds fails fast, naming that process, instead of a three-minute health
    timeout. On a host whose executor service is already running the check is skipped (the
    ports are ours). The preflight image is pulled while the node starts; its checks are shown
    as they run. Exit 1 on any failed step, with the step and the reason.

    With --register TOKEN (the command the portal's Add Node page shows) the account and the value the
    node reports under come from the token (an account created with e-mail or Google has no key of its own;
    the portal's is written to the executor's .env) and two steps follow: the node
    is added to your account with the GPU model and count nvidia-smi reports, this host's public
    IPv4 (or --ip) and the executor's port, at --price, else the price of your last node with the same GPU and tier, else the
    model's base price. Unless --wait is 0, the node's status is then polled every 15 s until it is listed (exit 0),
    the portal names something to fix (OFFLINE or VALIDATION_FAILED, exit 1), or --wait minutes pass (exit 2). The node page URL is
    printed in every case.
    """
    if ctx.args and ctx.args[0] == "status":
        # `lium mine` is the provider's first command; `lium mine status <node>` is where they look
        # next, so it is the same command as `lium provider node status` (auth from `--hotkey`/`-k`
        # anywhere on the line, else LIUM_PROVIDER_HOTKEY / ~/.lium/config.ini). Extra args are
        # otherwise the validator's.
        raise SystemExit(_mine_status(ctx.args[1:] + (["--help"] if help_ else []), hotkey=hotkey))
    if help_:
        click.echo(ctx.get_help())
        raise SystemExit(0)   # not ctx.exit(): handle_errors would report click's Exit as an unexpected error
    if storage_step:
        try:
            handle_errors(_setup_docker_storage)(mine_dir=Path(dir_).absolute(), choice=storage)
        except SystemExit:
            raise SystemExit(_STORAGE_STEP_FAILED)
        except KeyboardInterrupt:
            raise SystemExit(_STORAGE_STEP_STOPPED)
        return
    # Extra args go to the preflight image at step 6; a stray word there fails only after the install.
    # --debug is the image's one flag; every other --name takes the next word as its value.
    for prev, arg in zip([""] + ctx.args, ctx.args):
        if not arg.startswith("-") and not (prev.startswith("--") and "=" not in prev and prev != "--debug"):
            raise click.UsageError(
                f"Unexpected {arg!r} in the command: it is not a value of any option. Node-check options "
                "go as `--name value`, e.g. `--gpu-utilization-limit 100`."
            )
    from lium.provider.portal_http import DEFAULT_PORTAL_URL
    from lium.provider.token_store import DEFAULT_PORTAL_ORIGIN, portal_origin

    from . import mine_register as reg

    if verbose:
        _show_setup_summary(register=bool(register_token))   # keep the banner only when asked

    token: Optional[reg.RegisterToken] = None
    ask_storage = short_token = False
    if not register_token:
        # typed on the command line only: LIUM_PORTAL_URL in the environment (the `lium provider` group's
        # variable) must not turn a plain `lium mine` into a usage error
        from click.core import ParameterSource

        given = [flag for flag, param in (("--portal-url", "portal_url"), ("--price", "price"),
                                          ("--gpu-type", "gpu_type"), ("--wait", "wait_minutes"))
                 if ctx.get_parameter_source(param) == ParameterSource.COMMANDLINE]
        if given:
            raise click.UsageError(f"{', '.join(given)}: only with --register TOKEN.")
    if register_token:
        # fail on a bad or expired token before the ten-minute install, not after it
        try:
            token = reg.parse_register_token(register_token)
        except reg.RegisterError as e:
            from rich.markup import escape

            console.error(f"❌ {escape(str(e))}")
            raise SystemExit(1)
        if hotkey and hotkey != token.node_hotkey:
            console.error(
                "❌ --hotkey differs from what the register token says this node reports under; drop -k, the token decides."
            )
            raise SystemExit(1)
        # the claims were read without the portal's secret: the portal checks them before anything is installed
        try:
            reg.confirm_register_token(reg.build_http(portal_url, token.token))
        except reg.RegisterError as e:
            from rich.markup import escape

            console.error(f"❌ {escape(str(e))}")
            raise SystemExit(1)
        # what the executor reports under: the account's own key, or the portal's for an account without one
        # (lium-platform#294) — the SS58 check in _setup_executor_env applies to this value, not to the account id
        hotkey = token.node_hotkey
        ask_storage, auto = not auto, True
        left = token.seconds_left()
        short_token = left is not None and left < 15 * 60
        if short_token:
            console.warning(
                f"The register token expires in {left // 60} min; the install alone takes 5–10 min. "
                "If registration fails with an expired token, copy a fresh command from the portal."
            )

    # a rerun keeps the port settings an earlier run wrote; a flag or a prompt answer overrides them
    saved_env = Path(dir_).absolute() / "neurons" / "executor" / ".env"
    # dotenv parsing: a saved value may carry quotes or an inline comment
    parsed = dotenv_values(saved_env) if saved_env.is_file() else {}
    saved = {k: parsed.get(k) or "" for k in ("INTERNAL_PORT", "EXTERNAL_PORT", "SSH_PORT", "SSH_PUBLIC_PORT", "RENTING_PORT_RANGE")}
    internal_port = internal_port or (int(saved["INTERNAL_PORT"]) if saved["INTERNAL_PORT"].isdigit() else None)
    if saved["EXTERNAL_PORT"].isdigit() and saved["EXTERNAL_PORT"] != saved["INTERNAL_PORT"]:  # equal: follows the service port
        external_port = external_port or int(saved["EXTERNAL_PORT"])
    ssh_port = ssh_port or (int(saved["SSH_PORT"]) if saved["SSH_PORT"].isdigit() else None)
    ssh_public = saved["SSH_PUBLIC_PORT"] if saved["SSH_PUBLIC_PORT"] != saved["SSH_PORT"] else ""  # equal: follows SSH_PORT
    if ssh_public_port:
        ssh_public = str(ssh_public_port)
    if renting_port_mappings:
        parsed["RENTING_PORT_MAPPINGS"] = renting_port_mappings
    renting_port_range = renting_port_range or saved["RENTING_PORT_RANGE"] or None
    # a rerun on an installed node keeps its hotkey: after --register it is the portal's, which the provider never saw
    hotkey = hotkey or parsed.get("MINER_HOTKEY_SS58_ADDRESS") or None
    answers = _gather_inputs(hotkey, auto, internal_port, external_port, ssh_port, renting_port_range, ssh_public)
    # the flag and the prompt answer get the same check: spaces dropped, format, size and overlap
    answers["port_range"] = answers["port_range"].replace(" ", "")
    host_ports = _host_ports_from_answers(answers)
    if len(set(host_ports.values())) < len(host_ports):   # compose cannot publish one host port twice
        raise click.UsageError(f"The service port and the SSH port are both {host_ports['SSH port']}; pick different ports.")
    public_ssh = answers["ssh_public_port"] or answers["ssh_port"]
    if int(answers["external_port"]) == int(public_ssh):   # NAT: both would need one public IP:port; int: 08081 is 8081
        raise click.UsageError(f"The service port and the public SSH port are both {int(public_ssh)}; pick different ports.")
    # NAT forwards win over the range in the validator: kept as written unless a different range replaces them
    mappings = ""
    if renting_port_mappings or (
            parsed.get("RENTING_PORT_MAPPINGS") and answers["port_range"] == saved["RENTING_PORT_RANGE"].replace(" ", "")):
        # the value dotenv parsed (spaces around =, quotes, several lines), written back as one line of JSON
        try:
            mappings = json.dumps(json.loads(parsed["RENTING_PORT_MAPPINGS"]), separators=(",", ":"))
        except ValueError:
            raise click.UsageError(f"RENTING_PORT_MAPPINGS in {saved_env} is not valid JSON; fix or remove it and rerun.")
    _check_renting_ports_apart(answers, mappings)
    target_dir = Path(dir_).absolute()
    global _RUNNER_FILE_OPT
    dev_stack = token.dev_stack if token else _env_value(target_dir / "neurons" / "executor" / ".env", _DEV_STACK_KEY) == "1"
    _RUNNER_FILE_OPT = "-f docker-compose.dev.yml " if dev_stack else ""
    # EXECUTORS_FILTER_MIN_GB of production and staging; another portal sets its own, so 1 there: room for Docker to write
    # without a token LIUM_PORTAL_URL is the `lium provider` group's and says nothing about this node
    origin = portal_origin(token and portal_url or DEFAULT_PORTAL_URL)
    if origin == portal_origin("https://provider-api.staging.lium.io"):
        listing_gib = 15
    else:
        listing_gib = 50 if origin == DEFAULT_PORTAL_ORIGIN and not dev_stack else 1

    TOTAL_STEPS = 8 if token else 6

    try:
        _settle_sudo()
        closed_service = os.environ.get("LIUM_MINE_DOCKER_GROUP_RERUN")
        if token and not closed_service and not short_token:   # the early check can take the time the add needs
            closed_service = _warn_closed_ports(reg.build_http(portal_url, token.token), ip,
                                                int(answers["external_port"]), int(answers["ssh_port"]), int(public_ssh))
            ctx.meta["mine_closed_service"] = closed_service
        with timed_step_status(1, TOTAL_STEPS, "Ensuring repository"):
            _clone_or_update_repo(target_dir, branch)

        _check_gpu_driver(target_dir)

        with timed_step_status(2, TOTAL_STEPS, "Installing node tools"):
            _install_executor_tools(target_dir)

        with timed_step_status(3, TOTAL_STEPS, "Checking prerequisites") as show:
            _check_prereqs(target_dir, show)
            show("Docker storage")
            storage_ok = _docker_storage_limited()
        if not storage_ok:
            # outside the spinner: it prints the plan and may ask to confirm
            _setup_docker_storage(auto and not ask_storage, target_dir, storage, registering=ask_storage)
        # Sysbox installs without these, but the node is not listed or not paid: a driver below the validators' minimum,
        # a disk too small for idle pay
        advice = _setup_advice(target_dir, "check_nvidia_driver", "check_total_disk_for_vram")
        if advice:
            from rich.markup import escape

            console.warning(f"This node still needs, while no rental runs on it:\n{escape(advice)}",
                            soft_wrap=True)   # a hard wrap cuts the command the owner copies
        if host_tuning:
            _host_tuning()
        _check_free_disk(target_dir / "neurons" / "executor", listing_gib=listing_gib)

        # Docker is confirmed; fetch the preflight image while steps 4–5 run. Only the node check uses it.
        preflight_pull = None if _rental_pods() else _start_preflight_pull()

        with timed_step_status(4, TOTAL_STEPS, "Configuring environment"):
            executor_dir = target_dir / "neurons" / "executor"
            if not executor_dir.exists():
                raise Exception(f"Node directory not found at {executor_dir}")

            # A taken host port makes `docker compose up` loop on
            # "address already in use" and the health check below time out
            # with no explanation. Catch it here, before .env changes or the 3-minute wait.
            _check_ports_free(host_ports, executor_dir)

            _setup_executor_env(
                str(executor_dir),
                hotkey=answers["hotkey"],
            )

            _apply_env_overrides(
                executor_dir,
                internal=answers["internal_port"],
                external=answers["external_port"],
                ssh=answers["ssh_port"],
                ssh_pub=answers["ssh_public_port"],
                rng=answers["port_range"],
                account_claim=token.account_claim if token else None,
                mappings=mappings,
                central_miner_hotkey=token.central_miner_hotkey if token else None,
                dev_stack=token.dev_stack if token else None,
            )

        with timed_step_status(5, TOTAL_STEPS, "Starting node"):
            # recreate only an executor whose claim or ports differ from .env: a repeat run leaves it alone, and a
            # rerun after a restart skipped under rentals still delivers what .env already holds
            _start_executor(executor_dir, recreate=_executor_env_stale(executor_dir))

        rentals = _rental_pods()
        if rentals:
            # the preflight runs --gpus all with a matrix work-proof: on a rented node it competes with the renters
            console.warning(
                f"{len(rentals)} rental(s) running on this node, so the node check was skipped: it uses all GPUs "
                "for 2–4 minutes. The validator still checks the node; rerun this command once the rentals end "
                "to check it here."
            )
        else:
            console.dim(
                "Validation runs the validator's preflight image: GPU check, matrix "
                "work-proof and VerifyX (RAM, disk throughput, network). Typically 2–4 minutes."
            )
            step6 = _StepMessage("Validating node")
            with timed_step_status(6, TOTAL_STEPS, step6):
                preflight_pull = preflight_pull or _start_preflight_pull()
                if preflight_pull.poll() is None:
                    step6.detail = "pulling preflight image"
                _finish_preflight_pull(preflight_pull)

                def _show_check(name: str) -> None:
                    step6.detail = name

                # Pass any extra arguments to the validator
                _validate_executor(ctx.args if ctx.args else None, on_check=_show_check)

        if token or not rentals:   # the node is listed by what the downloads and the runner's cleanup left free
            _check_disk_after_setup(executor_dir, listing_gib, token)

    except Exception as e:
        # the message carries tool output verbatim (compose `ps -a`, log tails, a stderr tail): escaped, or a
        # `[type=…]` / `[/x]` token in it is Rich markup — eaten, or a MarkupError in place of the diagnosis
        from rich.markup import escape

        # soft_wrap: a hard wrap cuts the command the owner copies
        console.error(f"❌ {escape(str(e))}", soft_wrap=True)
        blocked = _blocked_downloads()
        if blocked:
            console.error(blocked, soft_wrap=True)
        raise SystemExit(1)   # a failed step is a failed command: mine.sh and scripts read the exit code

    if token:
        raise SystemExit(_register_and_wait(
            token,
            executor_dir=executor_dir,
            portal_url=portal_url,
            price=price,
            gpu_type_override=gpu_type,
            wait_minutes=wait_minutes,
            total_steps=TOTAL_STEPS,
            ip_override=ip,
            closed_service=closed_service,
        ))

    # Get executor details for summary
    gpu_info = _get_gpu_info()
    public_ip = ip or _get_public_ip()
    
    # Get the external port from answers
    external_port = answers.get("external_port", "8080")
    
    console.success("\n✨ Node setup complete!")
    console.print()
    
    details_table = Table(show_header=False, box=None)
    details_table.add_column("Key", style="cyan")
    details_table.add_column("Value", style="white")
    
    details_table.add_row("📍 Endpoint", f"{public_ip}:{external_port}")
    details_table.add_row("🎮 GPU", f"{gpu_info['gpu_count']}×{gpu_info['gpu_type']}")
    details_table.add_row("📂 Directory", str(executor_dir))
    details_table.add_row("🔑 Hotkey", answers.get("hotkey", "Not set")[:20] + "..." if len(answers.get("hotkey", "")) > 20 else answers.get("hotkey", "Not set"))
    
    console.print(Panel(details_table, title="[bold]Node Details[/bold]", border_style="green"))
    
    # Generate URL for adding executor via web interface
    from urllib.parse import urlencode
    
    # Build query parameters
    params = {
        'action': 'add',
        'gpu_type': gpu_info.get('gpu_type', 'Unknown'),
        'ip_address': public_ip,
        'port': external_port,
        'gpu_count': gpu_info.get('gpu_count', 0)
    }
    
    # Build full URL with proper encoding
    add_url = f"https://provider.lium.io/nodes?{urlencode(params)}"
    
    console.print("\n[bold cyan]Register this node in the Provider Portal:[/bold cyan]")
    # soft_wrap: a hard wrap split the IP across lines and the clicked link opened Add Node with a wrong address
    console.print(f"[yellow]{add_url}[/yellow]\n", soft_wrap=True)
    console.print("[bold cyan]…or from this terminal:[/bold cyan]")
    console.print(f"[yellow]{_provider_add_command(gpu_info, public_ip, external_port)}[/yellow]", soft_wrap=True)
    console.dim(_registration_note())


def _answer_by(deadline: float, ask):
    """What `ask()` returns or raises; None when it has no answer by `deadline`. A request's own timeout leaves out the
    name lookup and starts again with each page. Daemon thread: a stuck request must not hold up the exit."""
    import threading

    answers = []

    def run() -> None:
        if time.monotonic() >= deadline:   # checked in the thread: it can start late
            return
        try:
            answers.append((ask(), None))
        except Exception as exc:
            answers.append((None, exc))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(max(0, deadline - time.monotonic()))
    answer, error = answers[0] if answers else (None, None)
    if error:
        raise error
    return answer


def _register_and_wait(
    token: "mine_register.RegisterToken",
    *,
    executor_dir: Path,
    portal_url: Optional[str],
    price: Optional[float],
    gpu_type_override: Optional[str],
    wait_minutes: int,
    total_steps: int,
    ip_override: str | None = None,
    closed_service: str | None = None,
) -> int:
    """Steps 7–8 of `lium mine --register`: add the node to the account, then watch its status. Returns the exit code."""
    from rich.markup import escape

    from . import mine_register as reg

    http = reg.build_http(portal_url, token.token)
    node_url = f"{reg.portal_web_url(portal_url)}/nodes"
    try:
        with timed_step_status(7, total_steps, "Registering node in the portal") as show:
            inventory = reg.read_gpu_inventory(_run)
            gpu_type = gpu_type_override or reg.portal_gpu_type(inventory.gpu_type)
            port = reg.executor_port(executor_dir)
            ip = ip_override or reg.public_ipv4_or_fail(_get_public_ip())
            price_per_gpu = reg.resolve_price(gpu_type, price)
            nvlink_pairs = reg.read_nvlink_pairs(_run)   # can take seconds: not in the 4 s kept for the add below
            # a closed port gets the node refused: wait for the owner's port forward instead of ending the install there.
            # At most until 4 s before the token ends: the add needs it too. Ended during the setup: no wait, the add says so
            wait_s, left = wait_minutes * 60, token.seconds_left()
            if left is not None:
                wait_s = min(wait_s, left - 4)
            deadline = time.monotonic() + wait_s
            checked_address, listed_node = False, None
            closed = closed_service == f"{ip}:{port}"
            while time.monotonic() < deadline:
                retry_delays = []
                try:
                    reachable = _answer_by(deadline, lambda: reg.port_reachable(http, ip, port))
                    # a 502, a timeout or a 429 says nothing about the port: one seen closed stays closed
                    closed = reachable is False or (closed and reachable is None)
                    if not closed:
                        break
                # the token is refused: the add below says so, with the way to a new one. 404 or 405: this portal has no port check
                except (reg.ProviderAuthError, reg.ProviderNotFoundError):
                    break
                except reg.ProviderError as exc:
                    retry_delays.append(exc.context.get("retry_after") or 15)
                if not checked_address:
                    try:
                        listed_node = _answer_by(deadline, lambda: reg.find_node(
                            http, miner_hotkey=token.miner_hotkey, ip_address=ip, port=port))
                        if listed_node is not None:
                            break
                        checked_address = True
                    except reg.ProviderError as exc:
                        if exc.code == reg.PORTAL_RATE_LIMIT:
                            retry_delays.append(exc.context.get("retry_after") or 15)
                show(f"port {port} is closed from outside: open it, and this goes on by itself" if closed
                     else "portal rate limit: retrying the port check")
                time.sleep(min(max(1, *(retry_delays or [15])), max(0, deadline - time.monotonic())))
            show("")
            record = reg.register_node(
                http,
                miner_hotkey=token.miner_hotkey,
                gpu_type=gpu_type,
                gpu_count=inventory.gpu_count,
                ip_address=ip,
                port=port,
                price_per_gpu=price_per_gpu,
                price_is_default=price is None,
                nvlink_pairs=nvlink_pairs,
                vram_mib=inventory.vram_mib,
                detected_gpu_type=inventory.gpu_type,
                listed_node=listed_node,
            )
    except Exception as e:   # RegisterError, a portal error, nvidia-smi exiting non-zero, an unreadable .env: same shape as steps 1–6
        console.error(f"❌ {escape(str(e))}")
        return 1

    if record.port_check and record.port_check.get("reachable") is False:
        # the portal dialled the node from outside and got no answer: say so now, not after the listing wait times out
        console.warning(escape(record.port_check.get("message") or f"The portal could not reach {ip}:{port} from outside."))

    if record.node_id is None:
        # the add went through; the list did not show it within ~30 s — nothing to poll, nothing failed, but the node
        # is registered and not listed, which docs/exit-codes.md says is exit 2
        console.success(escape(
            f"\n✨ Node added: {inventory.gpu_count}×{gpu_type} ({inventory.vram_gb} GB) at {ip}:{port} "
            f"— it is not in the node list yet; the page shows it when it is: {node_url}"
        ))
        return 2

    node_url = f"{node_url}/{record.node_id}"
    if record.already_registered:
        # the portal's record, not this run's values, is what stands: name only the address
        console.success(escape(f"\n✨ Node already in the portal at {ip}:{port}"))
    else:
        console.success(escape(
            f"\n✨ Node added: {inventory.gpu_count}×{gpu_type} ({inventory.vram_gb} GB) at {ip}:{port}, "
            f"${record.price_per_gpu or price_per_gpu:g}/GPU/h"
        ))
    console.print(f"[yellow]{escape(node_url)}[/yellow]")
    fix = reg.opt_in_fix(token, portal_url)
    if fix:
        console.warning(escape(fix))
    if wait_minutes == 0:
        return 0

    console.print(escape(f"\n● [8/{total_steps}] Waiting for the validator (up to {wait_minutes} min; Ctrl-C leaves the node registered)"))
    started = time.monotonic()
    try:
        final = reg.wait_until_listed(
            http,
            record.node_id,
            timeout_s=wait_minutes * 60,
            on_change=lambda s, t: console.print(escape(reg.status_line(s, t))),
        )
    except KeyboardInterrupt:
        console.print(escape(f"\nStopped watching; the node stays registered: {node_url}"))
        return 2
    message, code = reg.result_summary(final, node_url=node_url, waited_s=time.monotonic() - started)
    if code == 0:
        console.success(message)
    elif code == 1:
        console.error(escape(message))
    else:
        console.warning(escape(message))
    return code


def _provider_add_command(gpu_info: dict, public_ip: str, external_port: str | int) -> str:
    """The `lium provider node add` equivalent of the portal Add-Node modal."""
    import shlex

    gpu_type = gpu_info.get("gpu_type") or "Unknown"
    # _get_public_ip() answers "Unable to determine" when every IP service failed: printed bare that is three
    # extra argv words, so the placeholder says what to fill in instead
    ip = public_ip if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", public_ip or "") else "<public IPv4>"
    return (
        "lium provider node add "
        f"--gpu-type {shlex.quote(gpu_type)} --gpu-count {gpu_info.get('gpu_count', 0)} "
        f"--ip {ip} --port {external_port} --yes"
    )


def _registration_note() -> str:
    return (
        "If your account is not opted in to the Lium Central Provider Server yet (Profile Settings "
        "in the portal; on by default for new accounts), run `lium provider config opt-in --yes` "
        "or a self-hosted provider, or the node stays VALIDATION_PENDING. The first validation "
        "takes roughly 15 minutes. The node is listed at the model's default price; add --price "
        "to `node add` to set your own within the range the portal shows for the model."
    )
