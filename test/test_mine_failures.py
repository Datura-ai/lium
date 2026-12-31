"""`lium mine` on a fresh Ubuntu 24.04 box, as run by the persona test on 7 Sep 2026 (personas/provider.sh):

* step 2 (`install_executor_on_ubuntu.sh`) died with `apt-get: …/_internal/libstdc++.so.6: version GLIBCXX_3.4.32 not
  found` — the PyInstaller bundle's LD_LIBRARY_PATH leaked into the child;
* the failure panel showed the FIRST 4000 chars of the tool's output (pull progress), not the error at the end (B-83);
* after `❌ Command failed (1)` the command exited 0;
* a blank "Public SSH port" left the template's `SSH_PUBLIC_PORT=2200` beside `SSH_PORT=30311` (B-82) — the executor
  advertises `SSH_PUBLIC_PORT or SSH_PORT`, so validators were sent to a port nothing listens on.
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.commands import mine


def test_frozen_binary_gives_children_the_hosts_ld_library_path(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/root/.lium/versions/0.0.33/lium/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/host/lib")
    env = mine._subprocess_env()
    assert env["LD_LIBRARY_PATH"] == "/opt/host/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_frozen_binary_drops_bundle_ld_library_path_when_host_had_none(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/root/.lium/versions/0.0.33/lium/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    assert "LD_LIBRARY_PATH" not in mine._subprocess_env()


def test_unfrozen_install_leaves_the_environment_alone(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/my/libs")
    assert mine._subprocess_env()["LD_LIBRARY_PATH"] == "/my/libs"


def test_failed_step_shows_the_tail_of_the_output(monkeypatch):
    noise = "\n".join(f"Pulling fs layer {i}" for i in range(400))   # > 4000 chars of progress
    real = "Error response from daemon: error mounting /root/.bittensor/wallets: no such file or directory"

    def fake_run(*a, **k):
        return subprocess.CompletedProcess(a, 1, stdout="", stderr=noise + "\n" + real)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc:
        mine._run("docker compose up -d")
    assert real in str(exc.value)
    assert "Pulling fs layer 0\n" not in str(exc.value)


def test_blank_public_ssh_port_follows_ssh_port(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("INTERNAL_PORT=8001\nEXTERNAL_PORT=8001\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200 # Optional\n")
    mine._apply_env_overrides(tmp_path, internal="30310", external="30310", ssh="30311", ssh_pub="", rng="")
    lines = env.read_text().splitlines()
    assert "SSH_PORT=30311" in lines
    assert "SSH_PUBLIC_PORT=30311" in lines


def test_explicit_public_ssh_port_is_kept(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("SSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n")
    mine._apply_env_overrides(tmp_path, internal="8080", external="8080", ssh="2200", ssh_pub="40022", rng="")
    assert "SSH_PUBLIC_PORT=40022" in env.read_text().splitlines()


def test_a_failed_step_exits_non_zero(monkeypatch):
    monkeypatch.setattr(mine, "_gather_inputs", lambda hotkey, auto, *ports: {
        "hotkey": "5F" + "x" * 46, "internal_port": "8080", "external_port": "8080", "ssh_port": "2200",
        "ssh_public_port": "", "port_range": ""})

    def boom(*a, **k):
        raise RuntimeError("Command failed (1): bash install_executor_on_ubuntu.sh\n--- stderr (tail) ---\napt update failed after 5 attempts")

    monkeypatch.setattr(mine, "_clone_or_update_repo", boom)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", "5F" + "x" * 46])
    assert result.exit_code == 1, result.output
    assert "apt update failed" in result.output


def test_a_failed_step_names_the_download_hosts_the_machine_cannot_reach(monkeypatch):
    import requests

    def head(url, timeout, auth=None):
        if url in ("https://registry-1.docker.io", "https://auth.docker.io"):
            raise requests.ConnectTimeout()

    monkeypatch.setattr(requests, "head", head)
    said = mine._blocked_downloads()
    assert "cannot reach registry-1.docker.io, auth.docker.io. " in said and "run the same command again" in said
    monkeypatch.setattr(requests, "head", lambda url, timeout, auth=None: None)
    assert mine._blocked_downloads() == ""


def test_failed_step_probes_do_not_send_netrc_credentials(monkeypatch):
    import requests

    sent = []

    def send(session, request, **kwargs):
        sent.append(request)
        return requests.Response()

    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda url: ("mirror-user", "mirror-password"))
    monkeypatch.setattr(requests.sessions.Session, "send", send)
    assert mine._blocked_downloads() == ""
    assert len(sent) == len(mine._DOWNLOAD_HOSTS)
    assert all("Authorization" not in request.headers for request in sent)


@pytest.mark.parametrize("dockerd, images_gib, stops", [
    ("/usr/bin/dockerd -H fd:// --containerd=/run/docker/containerd.sock", 46, True),
    ("/usr/bin/dockerd --config-file /custom/daemon.json", 46, True),
    ("/usr/bin/dockerd --config-file=/private/daemon.json", 46, True),
    ("/usr/bin/dockerd --config-file /timeout/daemon.json", 46, False),
    ("/usr/bin/dockerd -H fd://", 30, False),   # its own containerd: the system's one is not asked
])
def test_docker_26_uses_the_daemons_containerd_socket_or_warns(monkeypatch, tmp_path, dockerd, images_gib, stops):
    config = '{"containerd": "/run/docker/containerd.sock"}'

    def read_text(path):
        if path == Path("/etc/docker/daemon.json"):
            return "{}"
        if path == Path("/custom/daemon.json"):
            return config
        raise PermissionError(path)

    def run(cmd, **kwargs):
        if cmd == "sudo -n cat -- /private/daemon.json":
            assert kwargs["timeout"] > 0
            return config, ""
        if cmd == "sudo -n cat -- /timeout/daemon.json":
            raise RuntimeError("timed out")
        if "ctr --address" in cmd:
            assert stops
        return next((value for part, value in answers.items() if part in cmd), ""), ""

    answers = {".DriverStatus": '[["driver-type","io.containerd.snapshotter.v1"]]', ".Driver}": "overlayfs\n",
               ".DockerRootDir": "/docker\n", "docker.pid": f"{dockerd}\n",
               "ctr --address /run/docker/containerd.sock ": "Exports:\n      root      /images\n"}
    warnings = []
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(mine, "_node_images_present", lambda d: False)
    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(
        total=1024**4, used=0, free={"/docker": 135, "/images/snapshots": images_gib}[path] * 1024**3))
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    if stops:
        with pytest.raises(Exception, match="46.0 GiB free on /images/snapshots, 130 GiB needed"):
            mine._check_free_disk(tmp_path)
        assert not warnings
    else:
        mine._check_free_disk(tmp_path)
        assert "only /docker was checked" in warnings[0] and "130 GiB" in warnings[0]


def test_a_failed_step_shows_its_error_before_a_name_lookup_that_hangs(monkeypatch, tmp_path):
    import threading

    import requests

    errors, printed_first, lookup = [], [], threading.Event()

    def head(url, timeout, auth=None):   # requests' timeout does not cover the name lookup
        printed_first.append(list(errors))
        lookup.wait(30)

    monkeypatch.setattr(requests, "head", head)
    monkeypatch.setattr(mine, "_DOWNLOAD_ANSWER_SECS", 0.2)
    monkeypatch.setattr(mine.console, "error", lambda text, **k: errors.append(text))
    monkeypatch.setattr(mine, "_clone_or_update_repo", lambda *a: (_ for _ in ()).throw(Exception("git stopped")))
    started = time.monotonic()
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path)])
    took = time.monotonic() - started
    lookup.set()
    assert result.exit_code == 1 and took < 10
    assert printed_first == [["❌ git stopped"]] * len(mine._DOWNLOAD_HOSTS)
    assert errors[1].startswith("This machine cannot reach github.com, ")


def test_a_failed_step_prints_bracketed_tool_output_as_text(monkeypatch):
    """The failure text carries tool output verbatim (compose `ps -a`, log tails): a `[type=…]` token from a
    pydantic error or a `[/x]` is Rich markup and used to be eaten — or to raise MarkupError in place of the diagnosis."""
    monkeypatch.setattr(mine, "_gather_inputs", lambda hotkey, auto, *ports: {
        "hotkey": "5F" + "x" * 46, "internal_port": "8080", "external_port": "8080", "ssh_port": "2200",
        "ssh_public_port": "", "port_range": ""})

    def boom(*a, **k):
        raise RuntimeError("Command failed (1): docker compose up\n--- docker compose logs ---\n"
                           "validation error for Settings\nPORT\n  Input should be a valid integer "
                           "[type=int_parsing, input_value='', input_type=str] and [/x]")

    monkeypatch.setattr(mine, "_clone_or_update_repo", boom)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", "5F" + "x" * 46])
    assert result.exit_code == 1, result.output
    flat = " ".join(result.output.split())   # Rich wraps the panel at 80 columns
    assert "[type=int_parsing, input_value='', input_type=str]" in flat and "[/x]" in flat, result.output


SERVICE_SOCKET, OWN_SOCKET = "/run/containerd/containerd.sock", "/var/run/docker/containerd/containerd.sock"


V3_PLUGIN = {"Id": "aa", "Name": "vloopback:v3", "Settings": {"Env": ["DATA_DIR=/srv/docker/vloopback-v3"], "Mounts": [
    {"Source": "/dev", "Destination": "/dev"}, {"Source": "/", "Destination": "/srv"}]}}
_IMAGE_DISKS = [
    ("io.containerd.snapshotter.v1", 46, 190, 50, False, SERVICE_SOCKET, True, 0),   # the images fill the system disk, the big disk stays empty
    ("io.containerd.snapshotter.v1", 46, 105, 50, True, SERVICE_SOCKET, True, 0),    # moved there, the images are pulled again: no room
    ("io.containerd.snapshotter.v1", 190, 50, 50, False, SERVICE_SOCKET, False, 0),  # 50 GiB at the plugin's root, 190 on its snapshots disk
    ("io.containerd.snapshotter.v1", 190, 190, 80, False, SERVICE_SOCKET, False, 0),  # the native snapshotter: the same two disks
    ("io.containerd.snapshotter.v1", 190, 46, 50, False, SERVICE_SOCKET, True, 0),   # little room in Docker's own directory
    ("io.containerd.snapshotter.v1", 190, 46, 50, False, SERVICE_SOCKET, False, 4),   # with the idle jobs' cache it is 50: a warning
    ("io.containerd.snapshotter.v1", 190, 45, 50, False, SERVICE_SOCKET, True, 4),    # not even with it
    ("io.containerd.snapshotter.v1", 190, 0, 50, False, SERVICE_SOCKET, True, 50),     # enough cache, but Docker can't write
    ("io.containerd.snapshotter.v1", 190, 40, 50, False, SERVICE_SOCKET, True, 12),   # 12 GiB of sparse cache, 6 GiB used: 46
    ("io.containerd.snapshotter.v1", 190, 190, 46, False, SERVICE_SOCKET, True, 0),
    ("io.containerd.snapshotter.v1", 190, 190, 46, False, SERVICE_SOCKET, True, 4),    # Docker's cache is on another disk
    ("io.containerd.snapshotter.v1", 190, 190, 0, False, SERVICE_SOCKET, True, 4),
    ("io.containerd.snapshotter.v1", 190, 46, None, False, SERVICE_SOCKET, False, 4),  # plugin root shares Docker's disk
    ("io.containerd.snapshotter.v1", 46, 46, None, True, SERVICE_SOCKET, True, 4),     # images there, one disk for all: 100 GiB
    ("io.containerd.snapshotter.v1", 46, 190, 50, False, OWN_SOCKET, True, 0),       # Docker's own containerd: a folder only root may open
    ("overlay2", 46, 190, None, False, SERVICE_SOCKET, False, 0),                      # the images go to Docker's own directory
    ("overlay2", 46, 135, None, False, SERVICE_SOCKET, False, 0),                      # images to pull: 130 GiB are enough
    ("overlay2", 46, 105, None, True, SERVICE_SOCKET, False, 0),                       # images there: 100 GiB are enough
]
_DOWNLOAD_DISKS = [
    ("/content", 46, False, True),
    ("/content/blobs/sha256", 46, False, True),
    ("/bolt/meta.db", 46, False, True),
    ("/content", 55, False, False),   # room now, but 30 GiB of images are still to come: a warning
    ("/content", 45, True, True),     # and that is what they left
    ("/content", 55, True, False),
]


@pytest.mark.parametrize("store, images_gib, docker_gib, plugin_gib, cached, socket, stops, cache_gib, download, free_gib, pulled, listing_gib",
    [(*case, None, 190, False, 50) for case in _IMAGE_DISKS] +
    [("io.containerd.snapshotter.v1", 190, 190, 190, False, SERVICE_SOCKET, stops, 50, path, free, pulled, 50)
     for path, free, pulled, stops in _DOWNLOAD_DISKS] +
    # a portal whose listing limit isn't known: a warning in both checks, until Docker can't write
    [("io.containerd.snapshotter.v1", 190, 190, 190, False, SERVICE_SOCKET, stops, 50, "/content", free, pulled, 1)
     for free, pulled, stops in ((40, False, False), (40, True, False), (0, True, True))] +
    # staging lists from 15 GiB: 14 GiB free on a disk that is 89.1 % full stops in both checks
    [("io.containerd.snapshotter.v1", 190, 190, 190, False, SERVICE_SOCKET, free < 15, 50, "/content", free, pulled, 15)
     for free in (14, 15, 40) for pulled in (False, True)])
def test_the_disk_check_measures_where_docker_keeps_its_images(
        monkeypatch, tmp_path, store, images_gib, docker_gib, plugin_gib, cached, socket, stops, cache_gib, download, free_gib, pulled,
        listing_gib):
    lookups, warnings = [], []
    driver = "native" if plugin_gib == 80 else "overlayfs"
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    stat = f"1 /docker\n{1 if plugin_gib is None else 2} /images\n"
    free = {"/images": docker_gib if plugin_gib is None else plugin_gib, "/images/snapshots": images_gib, "/docker": docker_gib}
    if download:   # /content/ingest is not there yet, and the idle jobs' cache frees nothing on these disks
        stat += "3 /content\n4 /content/blobs/sha256\n5 /bolt/meta.db\n"
        free.update({"/content": 190, "/content/blobs/sha256": 190, "/bolt/meta.db": 190, download: free_gib})

    # 12 GiB: all of it in the sparse cache, else half in the cache and half in the working volume
    volume_gib, cache_bytes = (0, 12 * 1024**3) if cache_gib == 12 else (cache_gib / 2, int(cache_gib * 0.537e9))
    volumes = [{"Name": name, "UsageData": {"Size": size}} for name, size in (
        ("pod_data", 900 * 10**9), ("engy_cache_held", 90 * 10**9), ("job_cache_mydata", 90 * 10**9), ("dphn_cache_c", cache_bytes),
        ("job_cache_1gb_0123456789ab", 90 * 10**9), ("engy_cache_b", 12_500_000), ("engy_cache_unknown", -1))]
    # 29 Dec 2026: 190 GiB free at /var/lib/docker passed, and VerifyX found 48 GB on the system disk at step 6
    answers = {".DriverStatus": f'[["driver-type","{store}"]]', ".Driver}}'": f"{driver}\n", ".DockerRootDir": "/docker\n",
               ".Containerd.Address": f"{socket}\n",
               "id==content": "  root  /content" if download else "", "id==bolt": "  path  /bolt/meta.db" if download else "",
               "stat -Lc '%d %n' -- /docker /images": stat, "stat -f -c '%a %S %b %f' /images/snapshots": f"{images_gib * 1024**2} 1024 {1024**3} {1024**3}\n",
               # liumd counts cache_gib and 1 GB of these: not a provider's volume, nor a job's cache over its limit
               "docker volume ls": "vloopback:v3 volume_a\nvloopback:v3 volume_held\nlocal volume_b\n",
               "docker plugin inspect": json.dumps([V3_PLUGIN]),
               "stat -Lc '%d %b' -- /docker /docker/vloopback-v3/volume_a": f"1 8\n1 {int(volume_gib * 1024**2 * 2)}\n",
               "docker ps -a": "filler_a volume_a,dphn_cache_c,/etc/hosts\nprovider_job /data,engy_cache_held,volume_held\n",
               "/system/df?type=image&type=volume&type=build-cache": json.dumps({"Volumes": volumes}),
               "df --output=source": "Filesystem\n/dev/sda1\n"}

    def run(cmd, **k):
        if ".Containerd.Address" in cmd or ".Driver}}'" in cmd:
            lookups.append(cmd)
        if "ctr --address" in cmd:   # the folder of the store Docker selected, on Docker's own socket
            assert f"--address {socket} " in cmd
            if f"id=={driver}" in cmd:
                assert f"type==io.containerd.snapshotter.v1,id=={driver}" in cmd
                return "Type:  io.containerd.snapshotter.v1\nExports:\n               root      /images\nCapabilities: rebase\n", ""
        return next(value for part, value in answers.items() if part in cmd), ""

    def disk_usage(path):
        if path == "/images/snapshots" and socket == OWN_SOCKET:
            raise PermissionError(path)
        if free[path] == 14:
            return SimpleNamespace(total=128.4 * 1024**3, used=114.4 * 1024**3, free=14 * 1024**3)
        used = 6 if free[path] == 40 else 100
        return SimpleNamespace(total=1024**4, used=used * 1024**3, free=free[path] * 1024**3)

    monkeypatch.setattr(mine, "_node_images_present", lambda d: cached)
    monkeypatch.setattr(mine, "_rental_pods", lambda: [])
    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine.shutil, "disk_usage", disk_usage)
    if stops:
        needed_gib = 100 if cached or pulled else 130
        with pytest.raises(Exception, match="Not enough free disk") as err:
            mine._check_free_disk(tmp_path, pulled=pulled, listing_gib=listing_gib)
        if download:
            assert f"{free_gib}.0 GiB free on {download}, where Docker's image store keeps the downloads, {listing_gib} GiB needed" in str(err.value)
        elif images_gib < needed_gib:
            assert f"46.0 GiB free on /images/snapshots, {needed_gib} GiB needed" in str(err.value)
            assert f"Free space on /images/snapshots until it has at least {needed_gib} GiB available" in str(err.value)
            assert "160 GB" not in str(err.value)
            assert ("(190 GiB free)" in str(err.value)) == (docker_gib == 190)
        elif plugin_gib is not None and plugin_gib < 50:
            assert f"{plugin_gib}.0 GiB free on /images, the directory of Docker's image store, 50 GiB needed" in str(err.value)
        else:
            assert f"{docker_gib}.0 GiB free on /docker, Docker's own directory, {1 if cache_gib == 50 else 50} GiB needed" in str(err.value)
        assert "docker-storage" not in str(err.value)   # its switch steps stop Docker where the storage driver is pinned
    else:
        mine._check_free_disk(tmp_path, pulled=pulled, listing_gib=listing_gib)
    if download:
        warns = not pulled and download.startswith("/content")
        assert sum(f"downloaded to {download} too" in text for text in warnings) == warns
        advised_gib = 50 if listing_gib == 1 else listing_gib
        less = [text for text in warnings if "Less than" in text]
        assert [f"Less than {advised_gib} GiB free on {download}," in text for text in less] == [True] * (not stops and free_gib < advised_gib)
    else:
        assert ["50 GiB free on /docker," in text for text in warnings] == ([True] if not stops and docker_gib < 50 else [])
    assert len(lookups) == (0 if store == "overlay2" else 2)


@pytest.mark.parametrize("directory, total_gib, used_gib, cache_gib, rentals, stops, reads", [
    ("/docker", 1024, 964, 0, [], True, 1),            # 60 GiB free, but 94 % used: the listing hides the idle node
    ("/docker", 1024, 964, 50, [], False, 1),          # 89 % without the idle jobs' cache
    ("/docker", 1024, 964, 0, ["pod_a"], False, 0),    # rented: a warning
    ("/docker", 2048, 1868, 50, ["pod_a"], False, 0),  # 88.8 % without the idle jobs' volumes, but not measured: no amount to free
    ("/docker", 2048, 1868, 50, [], False, 1),
    ("/docker", 1024, 978, 50, ["pod_a"], False, 1),   # rented, but the 50 GiB are there only with them
    ("/images", 1024, 964, 50, [], True, 0),           # Docker's cache is on another disk
    ("/images/snapshots", 4096, 3900, 50, [], True, 0),   # 196 GiB free
    ("/content", 1024, 964, 50, [], True, 0),
])
def test_a_disk_over_90_percent_full_stops_an_idle_node(
        monkeypatch, tmp_path, directory, total_gib, used_gib, cache_gib, rentals, stops, reads):
    answers = {".DriverStatus": "io.containerd.snapshotter.v1", ".DockerRootDir": "/docker\n",
               "stat -Lc": "1 /docker\n2 /images\n3 /images/snapshots\n4 /content\n"}
    sized, warnings, gib = [], [], 1024**3
    monkeypatch.setattr(mine, "_run", lambda cmd, **k: (next((v for part, v in answers.items() if part in cmd), ""), ""))
    monkeypatch.setattr(mine, "_containerd_address", lambda: SERVICE_SOCKET)
    monkeypatch.setattr(mine, "_image_store_root", lambda address: ("/images", "/images/snapshots"))
    monkeypatch.setattr(mine, "_plugin_export", lambda address, selector: "/content" if "content" in selector else "")
    monkeypatch.setattr(mine, "_job_volume_bytes", lambda docker_root: sized.append(docker_root) or cache_gib * gib)
    monkeypatch.setattr(mine, "_rental_pods", lambda: rentals)
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(
        total=total_gib * gib, used=used_gib * gib, free=(total_gib - used_gib) * gib) if path == directory
        else SimpleNamespace(total=1024 * gib, used=0, free=1024 * gib))
    if stops:
        with pytest.raises(Exception, match=f"Not enough free disk: {directory}, .*% full"):
            mine._check_free_disk(tmp_path, pulled=True)
        assert not warnings
    else:
        mine._check_free_disk(tmp_path, pulled=True)
        if rentals and not reads:
            assert warnings == [f"Docker disk usage on /docker is {100 * used_gib / total_gib:.1f}% before any credit for reclaimable "
                                "idle-job volumes. An idle node needs reported utilization of 90% or less."]
        else:
            assert ["free at least 6.4 GiB" in text for text in warnings] == ([False, True] if rentals else [])
    assert len(sized) == reads


def _docker_and_snapshots(monkeypatch, usage, rentals):
    """Docker's directory and the snapshots on two disks, the images downloaded; `usage`: (total, free) GiB. Returns the warnings."""
    answers = {".DriverStatus": "io.containerd.snapshotter.v1", ".DockerRootDir": "/docker\n",
               "stat -Lc": "1 /docker\n1 /images\n2 /images/snapshots\n"}
    warnings, gib = [], 1024**3
    monkeypatch.setattr(mine, "_run", lambda cmd, **k: (next((v for part, v in answers.items() if part in cmd), ""), ""))
    monkeypatch.setattr(mine, "_node_images_present", lambda d: True)
    monkeypatch.setattr(mine, "_containerd_address", lambda: SERVICE_SOCKET)
    monkeypatch.setattr(mine, "_image_store_root", lambda address: ("/images", "/images/snapshots"))
    monkeypatch.setattr(mine, "_job_volume_bytes", lambda docker_root: 0)
    monkeypatch.setattr(mine, "_rental_pods", lambda: rentals)
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(
        total=usage[path][0] * gib, used=(usage[path][0] - usage[path][1]) * gib, free=usage[path][1] * gib))
    return warnings


def test_the_90_percent_limit_stops_only_after_the_runners_cleanup(monkeypatch, tmp_path):
    usage = {"/docker": (2048, 202), "/images/snapshots": (1024, 1024)}   # 90.14 % with a stale 4 GiB executor image
    warnings = _docker_and_snapshots(monkeypatch, usage, [])
    mine._check_free_disk(tmp_path)
    assert len(warnings) == 1 and "is 90.1% full" in warnings[0] and "checked again after the setup" in warnings[0]
    with pytest.raises(Exception, match="Not enough free disk: /docker, .* is 90.1% full"):   # nothing was removed
        mine._check_free_disk(tmp_path, pulled=True)
    # the runner's log: still busy at the check, done at the second look after it, with the stale image gone
    log, looks = ["", "", "Total reclaimed space: 0B\n"], []
    disk_run = mine._run

    def run(cmd, **k):
        if "ps -q executor-runner" not in cmd:
            return disk_run(cmd, **k)
        looks.append(cmd)
        answer = log.pop(0)
        if answer:
            usage["/docker"] = (2048, 206)
        return answer, ""

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    mine._check_disk_after_setup(tmp_path, 50)   # 89.94 %
    assert len(looks) == 3 and len(warnings) == 1
    # a runner that was already running removes nothing more: no wait, and the way to do it by hand
    usage["/docker"] = (2048, 202)
    monkeypatch.setattr(mine, "_runner_cleaned_up", lambda d, timeout: True)
    monkeypatch.setattr(mine.time, "sleep", lambda s: pytest.fail("waited for a cleanup that is over"))
    with pytest.raises(Exception, match="is 90.1% full.*docker image rm"):
        mine._check_disk_after_setup(tmp_path, 50)


@pytest.mark.parametrize("free_gib, left, reads", [
    (300, 20, []),   # the disk passes: a log that takes 25 s to read is not read at all
    (202, 20, [5]),   # 90.14 %: the read ends 15 s before the token does
    (202, 10, []),
    (202, 100, [60, 20]),
])
def test_the_wait_for_the_cleanup_leaves_the_token_time_for_the_add(monkeypatch, tmp_path, free_gib, left, reads):
    _docker_and_snapshots(monkeypatch, {"/docker": (2048, free_gib), "/images/snapshots": (1024, 1024)}, [])
    disk_run, clock, seen = mine._run, [0], []

    def run(cmd, timeout=None, **k):
        if "ps -q executor-runner" not in cmd:
            return disk_run(cmd, timeout=timeout, **k)
        seen.append(timeout)
        clock[0] += min(timeout, 25 if left == 20 else 60)
        raise RuntimeError("did not finish in time")

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    token = SimpleNamespace(seconds_left=lambda: left - clock[0])
    if free_gib == 300:
        mine._check_disk_after_setup(tmp_path, 50, token)
    else:
        with pytest.raises(Exception, match="is 90.1% full"):
            mine._check_disk_after_setup(tmp_path, 50, token)
    assert seen == reads and token.seconds_left() >= min(left, 15)


@pytest.mark.parametrize("rentals, snapshots_gib, stops", [
    ([], 85, "85.0 GiB free on /images/snapshots, 100 GiB needed"),
    (["pod_a"], 85, None),
    (["pod_a"], 46, "46.0 GiB free on /images/snapshots, where Docker unpacks the images, 50 GiB needed"),
])
def test_the_image_disk_limit_with_and_without_a_rental(monkeypatch, tmp_path, rentals, snapshots_gib, stops):
    usage = {"/docker": (1024, 180), "/images/snapshots": (512, snapshots_gib)}
    warnings = _docker_and_snapshots(monkeypatch, usage, rentals)
    if stops:
        with pytest.raises(Exception, match=stops):
            mine._check_free_disk(tmp_path)
    else:
        mine._check_free_disk(tmp_path)
        assert "The node check needs 100 GiB there once no rental runs" in warnings[0]


@pytest.mark.parametrize("data_dir, folder, disk, stops, free_gib, used_gib", [
    # the Sysbox setup's plugin: no mount of it covers its folder, so the volumes are in the plugin's own files
    ("/docker/loopback", "/docker/plugins/bb/rootfs/docker/loopback", 1, False, 46, 100),
    ("/srv/data/volumes", "/old store/volumes", 1, False, 46, 100),
    ("/srv/data/volumes", "/old store/volumes", None, True, 46, 100),   # Docker did not say in time which containers mount them
    ("/srv/data/volumes", "/old store/volumes", 2, True, 46, 100),    # on another disk than Docker's
    ("/srv/data/volumes", "/old store/volumes", 1, False, 180, 1868),   # 91 % full, 89 % without the volume
])
def test_the_disk_check_reads_the_volume_plugins_own_folder(
        monkeypatch, tmp_path, data_dir, folder, disk, stops, free_gib, used_gib):
    # 50 GiB in an idle job's volume
    plugin = {"Id": "bb", "Name": "vloopback:latest", "Settings": {"Env": [f"DATA_DIR={data_dir}"], "Mounts": [
        {"Source": "/", "Destination": "/srv"}, {"Source": "/old store", "Destination": "/srv/data"}]}}
    answers = {".DriverStatus": "io.containerd.snapshotter.v1", ".DockerRootDir": "/docker\n",
               "stat -Lc '%d %n'": "1 /docker\n2 /images\n3 /images/snapshots\n",
               "docker plugin inspect": json.dumps([V3_PLUGIN, plugin]),
               f"stat -Lc '%d %b' -- /docker {shlex.quote(f'{folder}/volume_a')}": f"1 8\n{disk} {50 * 1024**2 * 2}\n",
               "docker volume ls": "vloopback:latest volume_a\n", "docker ps -a": None if disk is None else "filler_a volume_a\n",
               "/system/df?type=image&type=volume&type=build-cache": "{}"}

    def run(cmd, **k):
        answer = next((v for part, v in answers.items() if part in cmd), "")
        if answer is None or "docker system df" in cmd:   # that one also sizes the containers
            raise RuntimeError("did not finish in time")
        return answer, ""

    warnings, gib = [], 1024**3
    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine, "_containerd_address", lambda: SERVICE_SOCKET)
    monkeypatch.setattr(mine, "_image_store_root", lambda address: ("/images", "/images/snapshots"))
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(
        total=2048 * gib, used=used_gib * gib if path == "/docker" else 0, free=(free_gib if path == "/docker" else 190) * gib))
    if stops:
        with pytest.raises(Exception, match="46.0 GiB free on /docker, Docker's own directory, 50 GiB needed"):
            mine._check_free_disk(tmp_path, pulled=True)
    else:
        mine._check_free_disk(tmp_path, pulled=True)
        assert ["50 GiB free on /docker," in text for text in warnings] == ([True] if free_gib < 50 else [])
        answers["/system/df?type=image&type=volume&type=build-cache"] = None
        with pytest.raises(Exception, match="Not enough free disk"):
            mine._check_free_disk(tmp_path, pulled=True)


@pytest.mark.parametrize("source, unused_gib, offered", [
    ("/dev/mapper/ubuntu--vg-ubuntu--lv", "400", True),
    ("/dev/mapper/ubuntu--vg-ubuntu--lv", "20", False),    # still too small after it
    ("/dev/mapper/ubuntu--vg-ubuntu--lv", "", False),      # vgs could not read the group
    ("/dev/mapper/ubuntu--vg-ubuntu--lv--docker", "400", False),
    ("/dev/sdb1", "400", False),                           # Docker's directory is on another disk
])
def test_a_disk_ubuntus_installer_left_unused_is_named_first(monkeypatch, tmp_path, source, unused_gib, offered):
    # the installer's default is a 100 GiB system volume on any disk over 200 GiB
    answers = {"df --output=source": f"Filesystem\n{source}\n",
               "vgs ": f"  {int(unused_gib) * 1024**3}\n" if unused_gib else "", ".DockerRootDir": "/docker\n"}
    monkeypatch.setattr(mine, "_node_images_present", lambda d: False)
    monkeypatch.setattr(mine, "_run", lambda cmd, **k: (next((v for part, v in answers.items() if part in cmd), ""), ""))
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(free=93 * 1024**3))
    with pytest.raises(Exception, match="93.0 GiB free on /docker") as err:
        mine._check_free_disk(tmp_path)
    assert ("left 400 GiB of this disk unused" in str(err.value)) is offered
    assert ("sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv" in str(err.value)) is offered


def test_a_command_in_an_error_is_printed_on_one_line(monkeypatch, tmp_path: Path):
    # 29 Dec 2026: wrapped at 80 columns, the copied driver command installed one package of three
    command = "sudo apt-get install -y linux-modules-nvidia-580-server-generic nvidia-driver-580-server nvidia-dkms-580-server- && sudo reboot"
    monkeypatch.setattr(mine, "_clone_or_update_repo", lambda *a: (_ for _ in ()).throw(Exception(command)))
    monkeypatch.setattr(mine, "_blocked_downloads", lambda: "")
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path)])
    assert result.exit_code == 1 and command in result.output, result.output


def _prereq_host(monkeypatch, runtimes: str):
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (runtimes if "Runtimes" in cmd else "", ""))


@pytest.mark.parametrize(
    "runtimes",
    [
        '{"runc":{"path":"runc"}}',
        '{"custom-sysbox-runc":{"path":"/usr/bin/sysbox-runc"}}',
        "not json",
        '["sysbox-runc"]',
    ],
)
def test_prereqs_fail_without_a_sysbox_runc_runtime_and_print_the_official_installer(monkeypatch, runtimes):
    _prereq_host(monkeypatch, runtimes)
    with pytest.raises(Exception) as err:
        mine._check_prereqs()
    assert mine._SYSBOX_SETUP_COMMAND in str(err.value)


def test_the_driver_check_says_reboot_when_the_driver_was_updated_without_one(monkeypatch, tmp_path):
    # nvidia-smi prints this on stdout and exits 18
    script = "echo 'Failed to initialize NVML: Driver/library version mismatch'; exit 18; #"
    run = mine._run
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: run(f"{script} {cmd}", **kw))
    with pytest.raises(Exception, match="Restart this machine"):
        mine._check_gpu_driver(tmp_path)


@pytest.mark.parametrize("installed", [False, True])
def test_a_machine_without_a_working_driver_stops_with_the_setup_scripts_fix(monkeypatch, tmp_path, installed):
    """Owners stopped here with only "nvidia-smi missing" or nvidia-smi's own error: no command to run next."""
    card = tmp_path / "pci" / "0000:01:00.0"
    card.mkdir(parents=True)
    (card / "vendor").write_text("0x10de\n")
    (card / "class").write_text("0x030200\n")
    (card / "device").write_text("0x15f8\n")
    monkeypatch.setattr(mine, "_PCI_DEVICES", card.parent)
    script = tmp_path / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    script.parent.mkdir(parents=True)
    script.write_text(
        "check_nvidia_driver() { echo '  FIX  no driver'; echo '         sudo apt-get install -y nvidia-driver'\n"
        "echo '         After the reboot: bash setup.sh --check'; return 1; }\n"
    )
    run = mine._run
    monkeypatch.setattr(mine, "_exists", lambda cmd: installed)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: run("exit 9" if "nvidia-smi" in cmd else cmd, **kw))
    with pytest.raises(Exception) as err:
        mine._check_gpu_driver(tmp_path)
    assert str(err.value) == ("If a rental is running, wait until it ends.\n"
                              "  FIX  no driver\n         sudo apt-get install -y nvidia-driver\n"
                              "After the reboot run the same command again.")


@pytest.mark.parametrize("pci_id, pci_class, module, closed, opened, told", [
    ("0x2901", "0x030000", None, "580.126.09", "580.190.01", "install -y nvidia-driver-580-server-open && sudo reboot"),   # B200
    ("0x2901", "0x030000", None, "580.190.01", "580.126.09", "from your vendor (apt's nvidia-driver-580-server-open is 580.126.09 here)"),
    ("0x2330", "0x030000", None, "580.190.01", "580.126.09", "install -y nvidia-driver-580-server && sudo reboot"),   # H100
    ("0x2901", "0x040300", None, "580.190.01", "580.126.09", "install -y nvidia-driver-580-server && sudo reboot"),   # an audio function
    ("0x2901", "0x030200", "vfio-pci", "580.190.01", "580.126.09", "install -y nvidia-driver-580-server && sudo reboot"),
    ("0x2b85", "0x030000", "vfio-pci", "580.190.01", "580.126.09", "install -y nvidia-driver-580-server && sudo reboot"),
    # an H100 host already on the open module, and apt has only that one new enough
    ("0x2901", "0x030200", "vfio-pci", "580.126.09", "580.190.01", "install -y nvidia-driver-580-server-open && sudo reboot"),
])
def test_driver_advice_checks_the_apt_candidate_for_host_gpus(
        monkeypatch, tmp_path, pci_id, pci_class, module, closed, opened, told):
    card = tmp_path / "pci" / "0000:01:00.0"
    card.mkdir(parents=True)
    (card / "vendor").write_text("0x10de\n")
    (card / "device").write_text(f"{pci_id}\n")
    (card / "class").write_text(f"{pci_class}\n")
    selector = "nvidia_driver_package() { echo nvidia-driver-580-server; }\n"
    loaded_open = module and closed == "580.126.09"
    loaded = tmp_path / "version"
    if module:
        loaded.write_text(f"NVRM version: NVIDIA UNIX {'Open ' if loaded_open else ''}Kernel Module for x86_64  580.126.09\n")
    monkeypatch.setattr(mine, "_LOADED_DRIVER", loaded)
    if module:
        (card / "driver").symlink_to(tmp_path / "drivers" / module)
    if module or pci_class == "0x040300":
        p100 = card.parent / "0000:02:00.0"
        p100.mkdir()
        (p100 / "vendor").write_text("0x10de\n")
        (p100 / "device").write_text("0x2330\n" if loaded_open else "0x15f8\n")
        (p100 / "class").write_text("0x030200\n")
    if module:
        listing = 'echo "${domain}01:00.0 NVIDIA B200"\n'
        if pci_id == "0x2b85":
            audio = card.parent / "0000:01:00.1"
            audio.mkdir()
            (audio / "vendor").write_text("0x10de\n")
            (audio / "class").write_text("0x040300\n")
            (audio / "driver").symlink_to(tmp_path / "drivers" / module)
            listing = ('echo "${domain}01:00.0 NVIDIA GB202 [GeForce RTX 5090]"\n'
                       'echo "${domain}01:00.1 NVIDIA GB202 High Definition Audio Controller"\n')
        lspci = tmp_path / "lspci"
        lspci.write_text('#!/bin/sh\n[ "$1" = -D ] && domain=0000:\n' + listing
                         + 'echo "${domain}02:00.0 NVIDIA Tesla P100"\n')
        lspci.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        # Newer setup scripts can see the guest B200 directly in sysfs before trying lspci.
        selector = (f'nvidia_driver_package() {{ if grep -q 0x2901 "{card}/device"; then '
                    "echo nvidia-driver-580-server-open; return; fi; "
                    "case $(lspci) in *B200*|*GB202*) echo nvidia-driver-580-server-open ;; "
                    "*P100*) echo nvidia-driver-580-server ;; esac; }\n")
    script = tmp_path / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    script.parent.mkdir(parents=True)
    # as in lium-io: the package first, then what apt has of it
    script.write_text(
        f"{selector}"
        "check_nvidia_driver() {\n  local pkg version; pkg=$(nvidia_driver_package)\n"
        f"  case $pkg in *-open) version={opened} ;; *) version={closed} ;; esac\n"
        "  echo '  FIX  no driver'\n"
        "  if [ $version = 580.190.01 ]; then echo \"         sudo apt-get install -y $pkg && sudo reboot\"\n"
        "  else echo \"         Install it from your vendor (apt's $pkg is $version here)\"; fi\n}\n"
    )
    monkeypatch.setattr(mine, "_PCI_DEVICES", card.parent)
    monkeypatch.setattr(mine, "_exists", lambda cmd: bool(module) and cmd == "lspci")
    with pytest.raises(Exception) as err:
        mine._check_gpu_driver(tmp_path)
    assert told in str(err.value)
    assert ("sudo apt-get update" in str(err.value)) is ("vendor" in told)


@pytest.mark.parametrize("kernel, sign", [
    ("5.15.167.4-microsoft-standard-WSL2", None),
    ("6.6.87-custom", "/run/WSL"),
    ("6.6.87-custom", "/proc/sys/fs/binfmt_misc/WSLInterop"),
])
def test_wsl_without_nvidia_smi_gets_the_install_scripts_answer_not_a_driver_command(monkeypatch, tmp_path, kernel, sign):
    def install_script(target_dir):
        raise Exception("the script's WSL answer")

    exists = mine.os.path.exists
    monkeypatch.setattr(mine.os.path, "exists", lambda path: path == sign or exists(path))
    monkeypatch.setattr(mine.platform, "release", lambda: kernel)
    monkeypatch.setattr(mine, "_exists", lambda cmd: False)
    monkeypatch.setattr(mine, "_clone_or_update_repo", lambda *a: None)
    monkeypatch.setattr(mine, "_install_executor_tools", install_script)
    monkeypatch.setattr(mine, "_blocked_downloads", lambda: "")
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path)])
    assert result.exit_code == 1 and "the script's WSL answer" in result.output, result.output
    assert "driver" not in result.output.lower()


def _sysbox_install_host(monkeypatch, tmp_path, *, install_ok: bool, registers_before_failing: bool = False,
                         toolkit_present: bool = True):
    script = tmp_path / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    script.parent.mkdir(parents=True)
    script.write_text("")
    ran = []
    installed = {"done": False}

    def run(cmd, **kw):
        ran.append(cmd)
        if "sysbox_setup" in cmd:
            installed["done"] = install_ok or registers_before_failing
            if not install_ok:
                raise RuntimeError("Command failed (1): kernel too old")
        if "Runtimes" in cmd:
            return ('{"sysbox-runc":{}}' if installed["done"] else '{"runc":{}}'), ""
        return "", ""

    # without a toolkit up front, only the installer puts it there
    monkeypatch.setattr(mine, "_exists", lambda cmd: cmd != "nvidia-container-cli" or toolkit_present or installed["done"])
    monkeypatch.setattr(mine, "_run", run)
    return script, ran


def test_prereqs_install_sysbox_from_the_checkout_without_asking(monkeypatch, tmp_path):
    script, ran = _sysbox_install_host(monkeypatch, tmp_path, install_ok=True, toolkit_present=False)

    mine._check_prereqs(tmp_path)

    install = [cmd for cmd in ran if "sysbox_setup" in cmd]
    assert len(install) == 1 and str(script) in install[0] and install[0].endswith("< /dev/null")


@pytest.mark.parametrize("toolkit_present", [True, False])   # a setup that stops early installs no toolkit either
def test_a_failed_sysbox_install_stops_with_the_manual_command_and_the_cause(monkeypatch, tmp_path, toolkit_present):
    _sysbox_install_host(monkeypatch, tmp_path, install_ok=False, toolkit_present=toolkit_present)

    with pytest.raises(Exception) as err:
        mine._check_prereqs(tmp_path)

    assert mine._SYSBOX_SETUP_COMMAND in str(err.value) and "kernel too old" in str(err.value)


def test_a_late_sysbox_installer_failure_with_the_runtime_present_is_printed_as_a_warning(monkeypatch, tmp_path):
    _sysbox_install_host(monkeypatch, tmp_path, install_ok=False, registers_before_failing=True)
    warnings = []
    monkeypatch.setattr(mine.console, "warning", warnings.append)

    mine._check_prereqs(tmp_path)

    assert len(warnings) == 1 and "kernel too old" in warnings[0]


def test_the_setup_scripts_driver_and_disk_fixes_reach_the_provider(tmp_path):
    script = tmp_path / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    script.parent.mkdir(parents=True)
    script.write_text(
        '[ -n "$SYSBOX_SETUP_LIB" ] || exit 9\nset -e\n'
        "check_nvidia_driver() { echo -e '  \\033[31mFIX\\033[0m  driver 570 is below 580'; echo '         sudo apt-get install x'; return 1; }\n"
        "check_total_disk_for_vram() { echo -e '  \\033[32mPASS\\033[0m disk'; }\n"
    )

    advice = mine._setup_advice(tmp_path, "check_nvidia_driver", "check_total_disk_for_vram")
    assert advice == "  FIX  driver 570 is below 580\n         sudo apt-get install x"


@pytest.mark.parametrize("value", ["[[41000,51000]]", "41000:51000", "[[1,2],[3,4],[5,70000]]", "[1,2,3]"])
def test_renting_port_mappings_must_be_three_port_pairs(value):
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--renting-port-mappings", value])
    assert result.exit_code == 2 and "at least 3 [host port, outside port] pairs" in " ".join(result.output.split())


_DENIED = "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock"


def _docker_group_host(monkeypatch, members):
    monkeypatch.delenv("LIUM_MINE_DOCKER_GROUP_RERUN", raising=False)
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: ("", _DENIED))
    monkeypatch.setattr("getpass.getuser", lambda: "provider")
    monkeypatch.setattr("grp.getgrnam", lambda name: SimpleNamespace(gr_mem=members))
    execs = []

    def execvpe(file, args, env):
        execs.append((file, args, env))
        raise SystemExit(0)

    monkeypatch.setattr(mine.os, "execvpe", execvpe)
    monkeypatch.setattr(mine.console, "warning", lambda text: None)
    return execs


@pytest.mark.parametrize("closed_service", [None, "203.0.113.7:8080"])
def test_a_session_without_the_new_docker_group_reruns_the_same_command_under_it(monkeypatch, closed_service):
    # the installer just added the user to the group; `sg docker` gives it to the re-run, no re-login by hand
    execs = _docker_group_host(monkeypatch, ["provider"])
    monkeypatch.setattr("sys.argv", ["/home/provider/.local/bin/lium", "mine", "--register", "tok en"])
    context = mine.click.Context(mine.mine_command) if closed_service else nullcontext()
    with context as ctx, pytest.raises(SystemExit):
        if ctx:
            ctx.meta["mine_closed_service"] = closed_service
        mine._check_prereqs(Path("/tmp/compute"))
    (file, args, env), = execs
    assert args == ["sg", "docker", "-c", "/home/provider/.local/bin/lium mine --register 'tok en'"]
    assert env["LIUM_MINE_DOCKER_GROUP_RERUN"] == (closed_service or "1")
    # the binary's re-run must redo its library setup: setuid sg drops LD_LIBRARY_PATH but keeps _PYI_*
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


@pytest.mark.parametrize("members, rerun", [([], ""), (["provider"], "1")])
def test_prereqs_name_newgrp_when_a_rerun_cannot_help(monkeypatch, members, rerun):
    # not in the group, or already re-run once: say what to do instead of looping
    execs = _docker_group_host(monkeypatch, members)
    if rerun:
        monkeypatch.setenv("LIUM_MINE_DOCKER_GROUP_RERUN", rerun)
    with pytest.raises(Exception, match="newgrp docker"):
        mine._check_prereqs(Path("/tmp/compute"))
    assert execs == []


def test_prereqs_name_newgrp_when_the_session_lacks_the_docker_group(monkeypatch):
    # install_executor_on_ubuntu.sh just added the user to the group; this process does not have it yet
    monkeypatch.setenv("LIUM_MINE_DOCKER_GROUP_RERUN", "1")
    denied = _DENIED
    ran = []
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: ran.append(cmd) or ("", denied))
    with pytest.raises(Exception, match="newgrp docker"):
        mine._check_prereqs(Path("/tmp/compute"))
    assert not any("sysbox" in c.lower() for c in ran)  # the sysbox installer never ran


def test_a_config_file_permission_warning_does_not_stop_a_working_docker(monkeypatch):
    warning = "WARNING: Error loading config file: /home/u/.docker/config.json: open /home/u/.docker/config.json: permission denied"
    sysbox = '{"runc":{"path":"runc"},"sysbox-runc":{"path":"/usr/bin/sysbox-runc"}}'
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (sysbox if "Runtimes" in cmd else "", warning))
    mine._check_prereqs()


@pytest.mark.parametrize("said, told", [
    ("`nvidia-smi` did not finish in 60s and was stopped.", None),   # and no setup advice either
    (None, r"No NVIDIA GPU is available to this system \(missing, or bound to vfio-pci.*GPU passthrough first\.$"),
    ("Failed to initialize NVML: Driver/library version mismatch", "Restart this machine"),
    ("No devices were found", r"(?s)No devices were found.*GPU passthrough.*rebuild DKMS"),
    ("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.",
     r"(?s)No NVIDIA GPU is available to this system.*GPU passthrough.*rebuild DKMS"),
])
def test_the_driver_check_distinguishes_an_old_driver_from_a_missing_gpu(monkeypatch, tmp_path, said, told):
    def nvidia_smi(cmd, **kw):
        if told is None:
            raise RuntimeError(said)
        raise RuntimeError(f"Command failed (18): {cmd}\n--- stdout ---\n{said}\n")

    monkeypatch.setattr(mine, "_exists", lambda cmd: said is not None)
    monkeypatch.setattr(mine, "_run", nvidia_smi)
    monkeypatch.setattr(mine, "_PCI_DEVICES", tmp_path)
    monkeypatch.setattr(mine, "_setup_advice", lambda *args: "  FIX  rebuild DKMS" if told else "")
    with pytest.raises(Exception, match=told) as err:
        mine._check_gpu_driver(tmp_path)
    assert told or str(err.value) == said


def test_prereqs_pass_with_sysbox(monkeypatch):
    _prereq_host(monkeypatch, '{"runc":{"path":"runc"},"sysbox-runc":{"path":"/usr/bin/sysbox-runc"}}')
    mine._check_prereqs()


def _storage_host(monkeypatch, *, root: bool = True, tty: bool = True, typed: str = "",
                  plan_error: Exception | None = None, execute_error: Exception | None = None, spare_disk: bool = True):
    import lium.cli.mine.gpu_splitting as gs
    import lium.cli.mine.storage as st
    from rich.prompt import Prompt

    from lium.cli.mine.models import BlockDevice, CandidateEvaluation

    def disk(path, model):
        return BlockDevice(path=path, name=path[5:], kernel_name=path[5:], type="disk", size_bytes=3576 * 1024**3,
                           fstype=None, mountpoints=[], parent_kernel_name=None, model=model, serial="S6UK")

    calls = []
    preflight = SimpleNamespace(
        block_devices=[disk("/dev/nvme1n1", "Samsung PM9A3"), disk("/dev/sdb", "WDC WD40EFRX"),
                       disk("/dev/nvme0n1", "Micron 7450")],
        root_mount=None, docker_mount=None, docker_state=SimpleNamespace(docker_root_dir="/var/lib/docker"),
    )
    candidates = [
        CandidateEvaluation("/dev/nvme1n1", "disk", "blank_whole_disk", spare_disk, "blank whole disk"),
        CandidateEvaluation("/dev/sdb", "disk", "blank_whole_disk", spare_disk, "blank whole disk"),
        CandidateEvaluation("/dev/nvme0n1", "disk", "protected_root_or_docker", False, "protected root"),
    ]
    image_file_plan = SimpleNamespace(target=SimpleNamespace(
        classification="loop_file", resolved_target="/var/lib/lium-docker.xfs", loop_file_mountpoint="/",
        loop_file_size_bytes=180 * 1024**3, loop_file_reserve_bytes=25 * 1024**3,
    ), destructive_actions=["stop Docker services for /var/lib/docker", "move Docker data aside (same filesystem, no copy)"])
    monkeypatch.setattr("os.geteuid", lambda: 0 if root else 1000)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: tty))
    monkeypatch.setattr(Prompt, "ask", lambda *a, **k: calls.append("asked") or typed)

    def plan(pf, device, mine_dir=None, force_image_file=False, progress=None):
        assert progress is not None  # lium mine names each planning step, as gpu-splitting setup does
        calls.append(("plan", "image-file" if force_image_file else device))
        if plan_error:
            raise plan_error
        if spare_disk and not (device or force_image_file):
            root = SimpleNamespace(source="/dev/nvme0n1p2")
            target = st.auto_select_target(
                lambda *a: pytest.fail("host command"), pf.block_devices, root, root
            )
            return SimpleNamespace(target=target)
        return "plan" if device else image_file_plan

    def execute(p):
        calls.append(("execute", p))
        if execute_error:
            raise execute_error

    monkeypatch.setattr("sys.argv", ["/home/u/.local/bin/lium"])
    monkeypatch.setattr(gs, "_container_kind", lambda: None)
    monkeypatch.setattr(gs, "_preflight", lambda: preflight)
    monkeypatch.setattr(st, "evaluate_candidates", lambda *a: candidates)
    monkeypatch.setattr(gs, "_build_setup_plan", plan)
    monkeypatch.setattr(gs, "_execute_setup", execute)
    return calls


def test_storage_setup_never_formats_without_a_terminal_whatever_the_flags(monkeypatch, capsys):
    calls = _storage_host(monkeypatch, tty=False)
    monkeypatch.setattr(mine, "_says_yes_in_time", lambda q: pytest.fail("asked"))
    mine._setup_docker_storage(registering=True)
    assert calls == []
    assert "sudo /home/u/.local/bin/lium gpu-splitting setup --device" in capsys.readouterr().out


def test_storage_setup_in_a_container_stops_and_says_vm_or_bare_metal(monkeypatch, capsys):
    calls = _storage_host(monkeypatch)
    monkeypatch.setattr("lium.cli.mine.gpu_splitting._container_kind", lambda: "container-other")
    mine._setup_docker_storage()
    out = " ".join(capsys.readouterr().out.split())
    assert calls == []
    assert "full VM or bare metal" in out and "gpu-splitting setup --device" not in out


@pytest.mark.parametrize("answer", [True, False])
def test_register_opens_the_disk_menu_only_after_a_yes(monkeypatch, capsys, answer):
    calls = _storage_host(monkeypatch, typed="/dev/sdb")
    monkeypatch.setattr(mine, "_says_yes_in_time", lambda q: answer)
    mine._setup_docker_storage(registering=True)
    assert calls == (["asked", ("plan", "/dev/sdb"), ("execute", "plan")] if answer else [])
    assert ("Skipped" in capsys.readouterr().out) is not answer


@pytest.mark.parametrize("typed,expected", [("y\n", True), ("\n", False), ("/dev/sdb\n", False), (None, False)])
def test_the_storage_question_needs_a_yes_and_goes_on_without_an_answer(monkeypatch, capsys, typed, expected):
    read_end, write_end = os.pipe()
    if typed is not None:
        os.write(write_end, typed.encode())
    monkeypatch.setattr(mine, "_STORAGE_QUESTION_SECS", 0.1)
    with os.fdopen(read_end) as stdin:
        monkeypatch.setattr("sys.stdin", stdin)
        assert mine._says_yes_in_time("Set it up now?") is expected
    os.close(write_end)
    assert "[y/N]" in capsys.readouterr().out


def test_an_enter_typed_before_the_storage_question_does_not_answer_it(monkeypatch):
    keyboard, terminal = os.openpty()
    os.write(keyboard, b"\n")
    monkeypatch.setattr(mine, "_STORAGE_QUESTION_SECS", 5)
    monkeypatch.setattr(mine.console, "info", lambda text: os.write(keyboard, b"y\n"))
    with os.fdopen(terminal) as stdin:
        monkeypatch.setattr("sys.stdin", stdin)
        assert mine._says_yes_in_time("Set it up now?") is True
    os.close(keyboard)


def test_the_storage_step_alone_installs_nothing_else(monkeypatch):
    calls = _storage_host(monkeypatch)
    monkeypatch.setattr(mine, "_clone_or_update_repo", lambda *a: pytest.fail("installed"))
    result = CliRunner().invoke(mine.mine_command, ["--storage-step", "--dir", "/srv/node", "--storage", "/dev/sdb"])
    assert result.exit_code == 0 and calls == [("plan", "/dev/sdb"), ("execute", "plan")]


@pytest.mark.parametrize("error,code", [
    (OSError("No space left on device"), mine._STORAGE_STEP_FAILED),
    (KeyboardInterrupt(), mine._STORAGE_STEP_STOPPED),
])
def test_a_storage_step_that_fails_or_is_stopped_has_its_own_exit_code(monkeypatch, error, code):
    _storage_host(monkeypatch, execute_error=error)
    result = CliRunner().invoke(mine.mine_command, ["--storage-step", "--storage", "/dev/sdb"])
    assert result.exit_code == code
    assert str(error) in result.output


@pytest.mark.parametrize("code", [mine._STORAGE_STEP_STOPPED, -signal.SIGINT])
def test_ctrl_c_in_the_sudo_storage_step_stops_the_install(monkeypatch, code):
    _storage_host(monkeypatch, root=False)
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: SimpleNamespace(returncode=code))
    with pytest.raises(KeyboardInterrupt):
        mine._setup_docker_storage()


@pytest.mark.parametrize("code,said,unsaid", [
    (0, "", "Docker storage"),
    (1, "sudo did not start it", "did not finish"),
    (mine._STORAGE_STEP_FAILED, "did not finish", "needs root"),
])
def test_only_a_refusing_sudo_is_reported_as_missing_root(monkeypatch, capsys, code, said, unsaid):
    _storage_host(monkeypatch, root=False)
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: SimpleNamespace(returncode=code))
    mine._setup_docker_storage()
    out = " ".join(capsys.readouterr().out.split())
    assert said in out and unsaid not in out


@pytest.mark.parametrize("choice", [None, "file"])
def test_storage_setup_without_root_runs_only_this_step_through_sudo(monkeypatch, capsys, choice):
    calls = _storage_host(monkeypatch, root=False)
    ran = []
    monkeypatch.setattr(mine, "_exists", lambda cmd: True)
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: ran.append(argv) or SimpleNamespace(returncode=1))
    mine._setup_docker_storage(False, Path("/srv/node"), choice)
    assert calls == [] and len(ran) == 1
    step = ran[0][ran[0].index("mine"):]
    assert ran[0][0] == "sudo" and step == ["mine", "--storage-step", "--dir", "/srv/node"] + (["--storage", choice] if choice else [])
    assert "lium gpu-splitting setup --device" in capsys.readouterr().out


def test_storage_setup_lists_every_disk_and_enter_skips(monkeypatch, capsys):
    calls = _storage_host(monkeypatch, typed="")
    mine._setup_docker_storage()
    out = capsys.readouterr().out
    assert calls == ["asked"]
    assert "Samsung PM9A3" in out and "WDC WD40EFRX" in out and "3576 GiB" in out
    assert "Not offered" in out and "/dev/nvme0n1" in out and "Micron 7450" in out
    assert "lium gpu-splitting setup --device" in out


def test_storage_setup_formats_only_the_typed_listed_disk_with_no_second_prompt(monkeypatch):
    calls = _storage_host(monkeypatch, typed="/dev/sdb")
    mine._setup_docker_storage()
    assert calls == ["asked", ("plan", "/dev/sdb"), ("execute", "plan")]


@pytest.mark.parametrize("smaller_than_the_minimum", [False, True])
def test_storage_menu_offers_to_join_only_disks_the_installer_takes(monkeypatch, capsys, smaller_than_the_minimum):
    import lium.cli.mine.gpu_splitting as gs

    calls = _storage_host(monkeypatch, typed="raid0")
    first, second = gs._preflight().block_devices[:2]
    second.serial = "S2"
    if smaller_than_the_minimum:
        first.size_bytes = second.size_bytes = 99 * 1024**3
    mine._setup_docker_storage()
    out = " ".join(capsys.readouterr().out.split())
    if smaller_than_the_minimum:
        assert calls == ["asked"] and "raid0: join" not in out
        return
    assert calls[:2] == ["asked", ("plan", None)] and calls[2][1].target.raid_disks == ["/dev/nvme1n1", "/dev/sdb"]
    assert "raid0: join /dev/nvme1n1, /dev/sdb as one volume, 7152 GiB" in out


@pytest.mark.parametrize("release, image_file", [
    ("7.0.0-1028-nvidia", False), ("7.0.0-1021-aws", False), ("7.0.0-56-generic", True), ("6.8.0-1064-nvidia", True),
])
def test_register_names_the_image_file_only_where_a_kernel_can_allow_it(monkeypatch, capsys, release, image_file):
    import lium.cli.mine.gpu_splitting as gs

    _storage_host(monkeypatch, spare_disk=False)
    monkeypatch.setattr(gs.platform, "release", lambda: release)
    if not image_file:
        monkeypatch.setattr(gs, "_build_setup_plan", lambda pf, device, **kw: gs._loop_file_target(pf, None, None))
    asked = []
    monkeypatch.setattr(mine, "_says_yes_in_time", lambda q: asked.append(q) or True)
    mine._setup_docker_storage(registering=True)
    out = " ".join(capsys.readouterr().out.split())
    assert "setup --device <spare disk>" in out
    assert ("without --device" in out) is image_file
    assert ("image file" in asked[0]) is image_file


@pytest.mark.parametrize("typed", ["/dev/nvme0n1", "yes", "/dev/sdz"])
def test_storage_setup_anything_but_a_listed_disk_changes_nothing(monkeypatch, typed):
    calls = _storage_host(monkeypatch, typed=typed)
    mine._setup_docker_storage()
    assert calls == ["asked"]


def test_storage_setup_refusal_before_docker_stops_does_not_abort_the_install(monkeypatch, capsys):
    calls = _storage_host(monkeypatch, typed="/dev/sdb", execute_error=RuntimeError("Containers are running on this host"))
    mine._setup_docker_storage()
    out = capsys.readouterr().out
    assert calls == ["asked", ("plan", "/dev/sdb"), ("execute", "plan")]
    assert "Containers are running" in out and "lium gpu-splitting setup --device" in out


def test_storage_setup_target_check_refusal_names_the_manual_command(monkeypatch, capsys):
    calls = _storage_host(monkeypatch, typed="/dev/sdb", plan_error=RuntimeError("Refusing /dev/sdb: it is a removable disk"))
    mine._setup_docker_storage()
    out = capsys.readouterr().out
    assert calls == ["asked", ("plan", "/dev/sdb")]
    assert "removable" in out and "lium gpu-splitting setup --device" in out


def test_storage_setup_offers_the_image_file_when_no_disk_is_spare_and_enter_skips(monkeypatch, capsys):
    calls = _storage_host(monkeypatch, spare_disk=False, typed="")
    mine._setup_docker_storage()
    out = capsys.readouterr().out
    assert calls == [("plan", None), "asked"]
    assert "/var/lib/lium-docker.xfs" in out and "180 GiB" in out and "25 GiB stay free" in out
    assert "Skipped" in out and "lium gpu-splitting setup --device" in out


def test_storage_setup_creates_the_image_file_only_when_file_is_typed(monkeypatch):
    calls = _storage_host(monkeypatch, spare_disk=False, typed="file")
    mine._setup_docker_storage()
    assert calls[-1][0] == "execute" and calls[-1][1].target.classification == "loop_file"


@pytest.mark.parametrize("typed", ["yes", "/dev/nvme0n1", "File"])
def test_storage_setup_anything_but_file_leaves_the_single_disk_host_alone(monkeypatch, typed):
    calls = _storage_host(monkeypatch, spare_disk=False, typed=typed)
    mine._setup_docker_storage()
    assert calls == [("plan", None), "asked"]


def test_storage_setup_too_little_free_space_names_the_numbers_and_the_manual_command(monkeypatch, capsys):
    calls = _storage_host(
        monkeypatch, spare_disk=False, plan_error=RuntimeError("An XFS image file on / would get 61 GiB (86 GiB free")
    )
    mine._setup_docker_storage()
    out = capsys.readouterr().out
    assert calls == [("plan", None)]
    assert "61 GiB" in out and "Not offered" in out and "lium gpu-splitting setup --device" in out


_HK = "5F" + "x" * 46


def _capture_answers(monkeypatch) -> dict:
    """Run `lium mine` up to the first step; return the answers it would write into .env."""
    seen = {}
    real = mine._gather_inputs

    def gather(*a):
        seen.update(real(*a))
        return seen

    def stop(*a, **k):
        raise RuntimeError("stop after gathering inputs")

    monkeypatch.setattr(mine, "_gather_inputs", gather)
    monkeypatch.setattr(mine, "_clone_or_update_repo", stop)
    return seen


def test_ssh_port_and_renting_port_range_reach_the_env(monkeypatch, tmp_path: Path):
    """A second node behind one public IP: its own SSH port and renting range go into .env, no hand edit."""
    answers = _capture_answers(monkeypatch)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--external-port", "8081",
                                                   "--ssh-port", "2201", "--renting-port-range", "41000-41100"])
    assert "stop after gathering inputs" in result.output
    env = tmp_path / ".env"
    env.write_text("SSH_PORT=2200\nSSH_PUBLIC_PORT=2200\nRENTING_PORT_RANGE=\n")
    mine._apply_env_overrides(tmp_path, internal=answers["internal_port"], external=answers["external_port"],
                              ssh=answers["ssh_port"], ssh_pub=answers["ssh_public_port"], rng=answers["port_range"])
    lines = env.read_text().splitlines()
    assert {"EXTERNAL_PORT=8081", "SSH_PORT=2201", "SSH_PUBLIC_PORT=2201", "RENTING_PORT_RANGE=41000-41100"} <= set(lines)


def test_defaults_without_the_new_flags(monkeypatch):
    answers = _capture_answers(monkeypatch)
    CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK])
    assert answers["ssh_port"] == "2200" and answers["port_range"] == ""


@pytest.mark.parametrize("value", ["41000-", "41100-41000", "40000-70000", "a-b", "41000,,41001", "0-10", "41000", "41000,41001", "41000-41001"])
def test_bad_renting_port_range_is_a_usage_error(value):
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--renting-port-range", value])
    assert result.exit_code == 2, result.output
    assert "--renting-port-range" in result.output


def test_comma_list_renting_ports_are_accepted(monkeypatch):
    answers = _capture_answers(monkeypatch)
    CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--renting-port-range", "41000, 41001, 41002"])
    assert answers["port_range"] == "41000,41001,41002"


@pytest.mark.parametrize("flags", [["--ssh-port", "41050"], ["--internal-port", "41000"], ["--external-port", "41100"]])
def test_renting_range_overlapping_another_port_is_refused(monkeypatch, flags):
    _capture_answers(monkeypatch)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--renting-port-range", "41000-41100", *flags])
    assert result.exit_code == 2, result.output
    assert "pick a range without it" in result.output


@pytest.mark.parametrize("flags, prompted, ok", [
    (["--ssh-port", "2201"], "2200-2202", False),               # prompt answer overlapping the SSH flag
    (["--renting-port-range", "41000-41100"], "41000, 41001, 41002", True),  # spaced prompt answer over a flag default
    ([], "41000-41100", True),
    ([], "41000,41001", False),
    ([], "41000-x", False),
])
def test_prompted_renting_range_gets_the_flag_checks(monkeypatch, flags, prompted, ok):
    """Interactive answers are normalized and refused exactly like the flag."""
    answers = _capture_answers(monkeypatch)
    monkeypatch.setattr(mine.Prompt, "ask", lambda text, default="", **k: prompted if "Renting" in text else default)
    result = CliRunner().invoke(mine.mine_command, ["-k", _HK, *flags])
    assert (result.exit_code != 2) == ok, result.output
    if ok:
        assert answers["port_range"] == prompted.replace(" ", "")
    else:
        assert "--renting-port-range" in result.output


@pytest.mark.parametrize("running, rentals, up, rerun_without_flags, env_format", [
    (None, False, "docker compose up -d", False, "plain"),                                    # first installation
    ({"SSH_PORT": "2201"}, False, "docker compose up -d", False, "plain"),                    # unchanged rerun
    ({"SSH_PORT": "2200"}, False, "docker compose up -d --force-recreate", False, "plain"),   # changed SSH port
    ({"RENTING_PORT_RANGE": ""}, False, "docker compose up -d --force-recreate", False, "plain"),  # changed renting range
    ({"SSH_PORT": "2200"}, True, "docker compose up -d --no-recreate", False, "plain"),       # changed, but rentals running
    ({"SSH_PORT": "2201"}, False, "docker compose up -d", True, "plain"),                     # rerun without port flags keeps .env
    ({"SSH_PORT": "2201"}, False, "docker compose up -d", True, "commented"),  # saved values with inline comments
    ({"SSH_PORT": "2201"}, False, "docker compose up -d", True, "quoted"),     # quoted saved port values
    ({"SSH_PORT": "2201"}, False, "docker compose up -d", True, "quoted_range"),  # quoted saved renting range
])
def test_rerun_with_changed_ports_recreates_the_executor(
    monkeypatch, tmp_path: Path, running, rentals, up, rerun_without_flags, env_format
):
    env = {"MINER_HOTKEY_SS58_ADDRESS": _HK, "MINER_ACCOUNT_CLAIM": "", "INTERNAL_PORT": "8080", "EXTERNAL_PORT": "8081",
           "SSH_PORT": "2201", "SSH_PUBLIC_PORT": "2201", "RENTING_PORT_RANGE": "41000-41100"}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    container = None if running is None else "\n".join(f"{k}={v}" for k, v in {**env, **running}.items())
    calls, ids = [], iter(["old", "new"])

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter"):
            return ("pod_abc\n" if rentals else ""), ""
        if "ps -aq executor" in cmd:
            return ("cid" if container else ""), ""
        if ".Config.Env" in cmd:
            return container, ""
        if "ps -q executor" in cmd:
            return next(ids, "new"), ""
        if cmd.startswith("docker inspect"):
            return "healthy", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    monkeypatch.setattr(mine.console, "warning", lambda *a: None)
    if rerun_without_flags:
        target = tmp_path / "repo"
        node = target / "neurons" / "executor"
        node.mkdir(parents=True)
        numeric = {"INTERNAL_PORT", "EXTERNAL_PORT", "SSH_PORT", "SSH_PUBLIC_PORT"}
        lines = []
        for key, value in env.items():
            if env_format == "commented" and key in numeric:
                value += " # configured node port"
            elif env_format == "quoted" and key in numeric or env_format == "quoted_range" and key == "RENTING_PORT_RANGE":
                value = f'"{value}"'
            lines.append(f"{key}={value}\n")
        (node / ".env").write_text("".join(lines))
        (node / ".env.template").write_text(
            "MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8080\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n"
        )
        for name in ("_clone_or_update_repo", "_check_gpu_driver", "_install_executor_tools", "_check_prereqs", "_check_free_disk",
                     "_check_ports_free"):
            monkeypatch.setattr(mine, name, lambda *a, **k: None)
        monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)
        monkeypatch.setattr(mine, "_start_preflight_pull", lambda: SimpleNamespace(poll=lambda: 0))

        def stop_after_start(*a):
            raise SystemExit(99)

        monkeypatch.setattr(mine, "_finish_preflight_pull", stop_after_start)
        result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(target)])
        assert result.exit_code == 99, result.output
        assert {key: mine._env_value(node / ".env", key) for key in env} == env
    else:
        mine._start_executor(tmp_path, wait_secs=5, recreate=mine._executor_env_stale(tmp_path))
    assert [c for c in calls if c.startswith("docker compose up")] == [up]


@pytest.mark.parametrize("ssh_port, running, rentals, ok", [
    ("2201", True, False, True),     # unchanged: the running executor's own listener
    ("2201", True, True, True),
    ("2202", True, False, True),     # free replacement port
    ("2202", True, True, True),
    ("22", True, False, False),      # replacement port held by the host's sshd
    ("22", True, True, False),
    ("22", False, False, False),     # nothing of ours running: every port is checked
])
def test_a_rerun_refuses_an_occupied_replacement_port(monkeypatch, tmp_path: Path, ssh_port, running, rentals, ok):
    """Only the ports the running executor publishes are exempt from the free-port check."""
    container = "EXTERNAL_PORT=8081\nSSH_PORT=2201\n"

    def fake_run(cmd, check=True, capture=True, cwd=None):
        if "--status running executor" in cmd:
            return ("cid" if running else ""), ""
        if "ps -aq executor" in cmd:
            return ("cid" if running else ""), ""
        if ".Config.Env" in cmd:
            return container, ""
        if cmd.startswith("docker ps --filter"):
            return ("pod_abc\n" if rentals else ""), ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine, "_port_in_use", lambda port, host="0.0.0.0": port == 22 or running and port in {8081, 2201})
    monkeypatch.setattr(mine, "_listening_process", lambda port: "sshd pid 1" if port == 22 else "docker-proxy pid 2")
    ports = mine._host_ports_from_answers({"external_port": "8081", "ssh_port": ssh_port})
    if ok:
        mine._check_ports_free(ports, tmp_path)
    else:
        with pytest.raises(Exception, match=f"Port {ssh_port} \\(SSH port\\) is already in use"):
            mine._check_ports_free(ports, tmp_path)


def test_an_occupied_port_stops_the_rerun_before_env_changes(monkeypatch, tmp_path: Path):
    """The free-port check runs before .env is rewritten, so a refused port never reaches it."""
    node = tmp_path / "repo" / "neurons" / "executor"
    node.mkdir(parents=True)
    saved = "MINER_HOTKEY_SS58_ADDRESS=x\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8081\nSSH_PORT=2201\nSSH_PUBLIC_PORT=2201\n"
    (node / ".env").write_text(saved)
    (node / ".env.template").write_text(saved)
    for name in ("_clone_or_update_repo", "_check_gpu_driver", "_install_executor_tools", "_check_prereqs", "_check_free_disk"):
        monkeypatch.setattr(mine, name, lambda *a, **k: None)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)
    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: SimpleNamespace(poll=lambda: 0))

    def port_taken(*a, **k):
        raise Exception("Port 22 (SSH port) is already in use on this host")

    monkeypatch.setattr(mine, "_check_ports_free", port_taken)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path / "repo"),
                                                    "--ssh-port", "22"])
    assert result.exit_code != 0
    assert (node / ".env").read_text() == saved


@pytest.mark.parametrize("listener,taken", [("sshd pid 1", True), ("", False)])
def test_a_privileged_port_unprivileged_is_checked_by_listener(monkeypatch, listener, taken):
    """Non-root rerun: bind to port 22 gives EACCES; a listener there must still count as taken."""
    import errno
    import socket

    def deny(self, addr):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(socket.socket, "bind", deny)
    monkeypatch.setattr(mine, "_listening_process", lambda port: listener)
    assert mine._port_in_use(22) is taken


_MAP = "[[41000,51000],[41001,51001],[41002,51002]]"


_MAP_LINE = f"RENTING_PORT_MAPPINGS={_MAP}"


@pytest.mark.parametrize("flags, rentals, mappings, rng, up, mapping_line", [
    ([], False, _MAP, "", "docker compose up -d", _MAP_LINE),                               # unchanged rerun
    (["--ssh-port", "2202"], False, _MAP, "", "docker compose up -d --force-recreate",
     _MAP_LINE),                                                                            # SSH change keeps the forwards
    (["--renting-port-range", "41000-41100"], False, "", "41000-41100",
     "docker compose up -d --force-recreate", _MAP_LINE),                                   # a chosen range replaces them
    (["--renting-port-mappings", "[[42000, 52000], [42001, 52001], [42002, 52002]]"], False,
     "[[42000,52000],[42001,52001],[42002,52002]]", "", "docker compose up -d --force-recreate", _MAP_LINE),
    (["--ssh-port", "2202"], True, _MAP, "", "docker compose up -d --no-recreate",
     _MAP_LINE),                                                                            # restart deferred under rentals
    (["--ssh-port", "2202"], False, _MAP, "", "docker compose up -d --force-recreate",
     f"RENTING_PORT_MAPPINGS = '{_MAP}'"),                                                  # spaces around =
    (["--ssh-port", "2202"], False, _MAP, "", "docker compose up -d --force-recreate",
     "RENTING_PORT_MAPPINGS='" + _MAP.replace("],[", "],\n[") + "'"),                       # quoted JSON on several lines
])
def test_a_rerun_keeps_renting_port_mappings_unless_a_range_replaces_them(
    monkeypatch, tmp_path: Path, flags, rentals, mappings, rng, up, mapping_line
):
    saved = {"MINER_HOTKEY_SS58_ADDRESS": _HK, "INTERNAL_PORT": "8080", "EXTERNAL_PORT": "8081", "SSH_PORT": "2201",
             "SSH_PUBLIC_PORT": "2201", "RENTING_PORT_RANGE": "", "RENTING_PORT_MAPPINGS": _MAP}
    node = tmp_path / "repo" / "neurons" / "executor"
    node.mkdir(parents=True)
    (node / ".env").write_text(
        "".join(f"{k}={v}\n" for k, v in saved.items() if k != "RENTING_PORT_MAPPINGS") + mapping_line + "\n"
    )
    (node / ".env.template").write_text(
        "MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8080\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n"
        "# RENTING_PORT_MAPPINGS=\"[[46681, 56681]]\"\n"
    )
    container = "\n".join(f"{k}={v}" for k, v in saved.items())
    calls, ids = [], iter(["old", "new"])

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter"):
            return ("pod_abc\n" if rentals else ""), ""
        if "ps -aq executor" in cmd:
            return "cid", ""
        if ".Config.Env" in cmd:
            return container, ""
        if "ps -q executor" in cmd:
            return next(ids, "new"), ""
        if cmd.startswith("docker inspect"):
            return "healthy", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    monkeypatch.setattr(mine.console, "warning", lambda *a: None)
    for name in ("_clone_or_update_repo", "_check_gpu_driver", "_install_executor_tools", "_check_prereqs", "_check_free_disk",
                 "_check_ports_free"):
        monkeypatch.setattr(mine, name, lambda *a, **k: None)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)
    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: SimpleNamespace(poll=lambda: 0))

    def stop_after_start(*a):
        raise RuntimeError("stop after start")

    monkeypatch.setattr(mine, "_finish_preflight_pull", stop_after_start)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path / "repo"), *flags])
    # under rentals the node check (and so the preflight pull) is skipped and the run completes
    assert ("Node setup complete" if rentals else "stop after start") in " ".join(result.output.split()), result.output
    assert mine._env_value(node / ".env", "RENTING_PORT_MAPPINGS") == mappings
    assert mine._env_value(node / ".env", "RENTING_PORT_RANGE") == rng
    assert [c for c in calls if c.startswith("docker compose up")] == [up]


@pytest.mark.parametrize("running_map, rentals, up", [
    ("[[41000, 51000], [41001, 51001], [41002, 51002]]", False, "docker compose up -d"),     # unchanged, other format
    ("[[42000,52000],[42001,52001],[42002,52002]]", False, "docker compose up -d --force-recreate"),  # changed
    ("[[42000,52000],[42001,52001],[42002,52002]]", True, "docker compose up -d --no-recreate"),  # deferred under rentals
])
def test_changed_renting_port_mappings_recreate_the_executor(monkeypatch, tmp_path: Path, running_map, rentals, up):
    """The executor reads RENTING_PORT_MAPPINGS only at start; a new value restarts it, a reformatted one does not."""
    env = "INTERNAL_PORT=8080\nEXTERNAL_PORT=8081\nSSH_PORT=2201\nSSH_PUBLIC_PORT=2201\n"
    (tmp_path / ".env").write_text(env + f"RENTING_PORT_MAPPINGS={_MAP}\n")
    container = env + f"RENTING_PORT_MAPPINGS={running_map}\n"
    calls, ids = [], iter(["old", "new"])

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter"):
            return ("pod_abc\n" if rentals else ""), ""
        if "ps -aq executor" in cmd:
            return "cid", ""
        if ".Config.Env" in cmd:
            return container, ""
        if "ps -q executor" in cmd:
            return next(ids, "new"), ""
        if cmd.startswith("docker inspect"):
            return "healthy", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    monkeypatch.setattr(mine.console, "warning", lambda *a: None)
    mine._start_executor(tmp_path, wait_secs=5, recreate=mine._executor_env_stale(tmp_path))
    assert [c for c in calls if c.startswith("docker compose up")] == [up]


@pytest.mark.parametrize("running_hotkey, stale", [(_HK, False), ("5G" + "y" * 46, True)])
def test_a_new_hotkey_makes_the_running_executor_stale(monkeypatch, tmp_path: Path, running_hotkey, stale):
    """A node moved to another account re-runs with the new -k; the executor reads the hotkey only at start."""
    env = "INTERNAL_PORT=8080\nEXTERNAL_PORT=8081\nSSH_PORT=2201\nSSH_PUBLIC_PORT=2201\n"
    (tmp_path / ".env").write_text(env + f"MINER_HOTKEY_SS58_ADDRESS={_HK}\n")
    container = env + f"MINER_HOTKEY_SS58_ADDRESS={running_hotkey}\n"

    def fake_run(cmd, check=True, capture=True, cwd=None):
        if "ps -aq executor" in cmd:
            return "cid", ""
        if ".Config.Env" in cmd:
            return container, ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    assert mine._executor_env_stale(tmp_path) is stale


@pytest.mark.parametrize("top, up", [
    ("  PID COMMAND\n  42 sshd: root@notty\n", "docker compose up -d --no-recreate"),  # a rental being created
    ("  PID COMMAND\n  42 sshd-session: root@notty\n", "docker compose up -d --no-recreate"),  # newer OpenSSH
    ("  PID COMMAND\n  42 sshd: root [priv]\n", "docker compose up -d --force-recreate"),  # pre-auth, no session
    ("  PID COMMAND\n  42 python executor.py\n", "docker compose up -d --force-recreate"),
])
def test_a_new_hotkey_does_not_recreate_the_executor_under_an_open_validator_session(monkeypatch, tmp_path: Path, top, up):
    """A rental being created has no pod_* container yet, only the validator's SSH session in the executor."""
    env = "INTERNAL_PORT=8080\nEXTERNAL_PORT=8081\nSSH_PORT=2201\nSSH_PUBLIC_PORT=2201\n"
    (tmp_path / ".env").write_text(env + f"MINER_HOTKEY_SS58_ADDRESS={_HK}\n")
    container = env + "MINER_HOTKEY_SS58_ADDRESS=5G" + "y" * 46 + "\n"
    calls, ids, warnings = [], iter(["old", "new"]), []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if "ps -aq executor" in cmd:
            return "cid", ""
        if ".Config.Env" in cmd:
            return container, ""
        if cmd.startswith("docker top old "):
            return top, ""
        if "ps -q executor" in cmd:
            return next(ids, "new"), ""
        if cmd.startswith("docker inspect"):
            return "healthy", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    mine._start_executor(tmp_path, wait_secs=5, recreate=mine._executor_env_stale(tmp_path))
    assert [c for c in calls if c.startswith("docker compose up")] == [up]
    assert bool(warnings) is up.endswith("--no-recreate")


@pytest.mark.parametrize("saved, flags, ok", [
    ("RENTING_PORT_RANGE=41000-41100\n", ["--ssh-port", "41050"], False),                    # range vs local SSH
    ("RENTING_PORT_RANGE=41000-41100\nSSH_PUBLIC_PORT=41100\n", [], False),                  # range vs public SSH
    ("RENTING_PORT_RANGE=41000-41100\n", ["--external-port", "41000"], False),               # range vs service
    ("RENTING_PORT_RANGE=41000-41100\n", ["--ssh-port", "2202"], True),
    (f"RENTING_PORT_MAPPINGS={_MAP}\n", ["--ssh-port", "41000"], False),                     # mapping local vs SSH
    (f"RENTING_PORT_MAPPINGS={_MAP}\n", ["--ssh-port", "51001"], False),                     # mapping public vs SSH
    (f"RENTING_PORT_MAPPINGS={_MAP}\nSSH_PUBLIC_PORT=51002\n", [], False),                   # mapping vs public SSH
    (f"RENTING_PORT_MAPPINGS={_MAP}\n", ["--internal-port", "41002"], False),                # mapping vs service
    (f"RENTING_PORT_MAPPINGS={_MAP}\n", ["--ssh-port", "2202"], True),
    (f"RENTING_PORT_MAPPINGS={_MAP}\n", ["--ssh-port", "41000", "--renting-port-range", "42000-42100"], True),
])
def test_renting_ports_apart_from_service_and_ssh_ports(monkeypatch, tmp_path: Path, saved, flags, ok):
    """Saved ranges and NAT forwards are both checked against the local and public service/SSH ports."""
    _capture_answers(monkeypatch)
    node = tmp_path / "neurons" / "executor"
    node.mkdir(parents=True)
    (node / ".env").write_text("INTERNAL_PORT=8080\nEXTERNAL_PORT=8081\nSSH_PORT=2201\n" + saved)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path), *flags])
    if ok:
        assert "stop after gathering inputs" in result.output, result.output
    else:
        assert result.exit_code == 2, result.output
        assert "service or SSH port" in result.output


@pytest.mark.parametrize("saved, flags, ok", [
    (None, ["--external-port", "8081", "--ssh-port", "8081"], False),                         # fresh install
    (None, ["--external-port", "8081", "--ssh-port", "8081", "--renting-port-range", "41000-41100"], False),
    ("EXTERNAL_PORT=8081\nSSH_PORT=2201\n", ["--ssh-port", "8081"], False),                   # rerun
    ("EXTERNAL_PORT=8081\nSSH_PORT=2201\nRENTING_PORT_RANGE=41000-41100\n", ["--ssh-port", "8081"], False),
    ("EXTERNAL_PORT=8081\nSSH_PORT=2201\n", ["--ssh-port", "2202"], True),
    ("SSH_PORT=2201\nSSH_PUBLIC_PORT=8081\n", ["--external-port", "8081"], False),         # NAT: public endpoint
    ("SSH_PORT=2201\nSSH_PUBLIC_PORT=08081\n", ["--external-port", "8081"], False),        # same port, leading zero
    ("SSH_PORT=2201\nSSH_PUBLIC_PORT=8081\n", ["--external-port", "8082", "--ssh-port", "2202"], True),
    ("SSH_PORT=8081\nSSH_PUBLIC_PORT=2201\n", ["--external-port", "8081"], False),         # NAT: local host port
    ("SSH_PORT=2202\nSSH_PUBLIC_PORT=2201\n", ["--external-port", "8081"], True),
])
def test_one_host_port_for_service_and_ssh_is_a_usage_error(monkeypatch, tmp_path: Path, saved, flags, ok):
    """compose cannot publish the same host port for both; refused before anything is installed."""
    answers = _capture_answers(monkeypatch)
    node = tmp_path / "neurons" / "executor"
    if saved:
        node.mkdir(parents=True)
        (node / ".env").write_text("INTERNAL_PORT=8080\n" + saved)
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", _HK, "--dir", str(tmp_path), *flags])
    if ok:
        assert "stop after gathering inputs" in result.output and answers["ssh_port"] == "2202"
    else:
        assert result.exit_code == 2, result.output
        assert "both 8081" in result.output


def test_a_dev_stack_central_miner_lands_in_env(tmp_path: Path):
    """DAH-6051: the executor trusts DEFAULT_MINER_HOTKEY; on a dev stack it must be that stack's central miner."""
    env = tmp_path / ".env"
    env.write_text("INTERNAL_PORT=8080\n")
    central = "5E9mXBKNan8FbRGs71LnXaP8dAVkCVViDvkhbuNsfLwBzLsi"  # gitleaks:allow (public ss58 address)
    mine._apply_env_overrides(tmp_path, internal="8080", external="8080", ssh="2200", ssh_pub="", rng="",
                              central_miner_hotkey=central)
    assert f"DEFAULT_MINER_HOTKEY={central}" in env.read_text().splitlines()
    assert "DEFAULT_MINER_HOTKEY" in mine._RESTART_KEYS   # a changed one recreates a running executor


def test_a_rerun_without_a_token_keeps_the_dev_stack_and_a_prod_token_clears_it(tmp_path: Path):
    """DAH-6051 review: a plain rerun rebuilds .env from the template; the dev-stack choice must survive it."""
    central = "5E9mXBKNan8FbRGs71LnXaP8dAVkCVViDvkhbuNsfLwBzLsi"  # gitleaks:allow (public ss58 address)
    (tmp_path / ".env.template").write_text("MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\n")
    (tmp_path / ".env").write_text(f"LIUM_DEV_STACK=1\nDEFAULT_MINER_HOTKEY={central}\n")
    mine._setup_executor_env(tmp_path, hotkey=central)
    mine._apply_env_overrides(tmp_path, internal="8080", external="8080", ssh="2200", ssh_pub="", rng="")
    lines = (tmp_path / ".env").read_text().splitlines()
    assert "LIUM_DEV_STACK=1" in lines and f"DEFAULT_MINER_HOTKEY={central}" in lines

    mine._apply_env_overrides(tmp_path, internal="8080", external="8080", ssh="2200", ssh_pub="", rng="",
                              dev_stack=False)
    text = (tmp_path / ".env").read_text()
    assert "LIUM_DEV_STACK" not in text and "DEFAULT_MINER_HOTKEY" not in text


def test_a_step_command_that_hangs_is_stopped_at_its_timeout_with_the_command_named():
    # 11 Nov 2026: `lium mine` sat at "[3/8] Checking prerequisites" for 20 min at 0% CPU; the pipe is held
    # by a grandchild here, which a Python-side timeout alone would wait on forever
    start = time.monotonic()
    with pytest.raises(RuntimeError, match=r"`sleep 30 \| cat` did not finish in 1s"):
        mine._run("sleep 30 | cat", timeout=1)
    assert time.monotonic() - start < 15


def test_ctrl_c_during_a_timed_step_stops_the_command_too(monkeypatch, tmp_path):
    # review on lium#440: timeout runs the command in its own process group, so killing only timeout orphans it
    import os
    import subprocess

    pid_file = tmp_path / "pid"
    real_communicate = subprocess.Popen.communicate

    def interrupt(self, *a, **k):
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        mine._run(f"echo $$ > {pid_file}; sleep 30", timeout=60)
    monkeypatch.setattr(subprocess.Popen, "communicate", real_communicate)

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_timed_step_whose_timeout_never_exits_is_killed_and_reported(monkeypatch):
    # review on lium#440: a D-state nvidia-smi keeps `timeout` alive, so communicate() needs its own bound
    import subprocess

    killed = []
    real_communicate = subprocess.Popen.communicate

    def hang(self, *a, timeout=None, **k):
        if not killed:
            time.sleep(0.5)  # let timeout start its own process group
            raise subprocess.TimeoutExpired(self.args, timeout)
        return real_communicate(self, *a, timeout=timeout, **k)

    def killpg(pgid, sig):
        killed.append(sig)
        real_killpg(pgid, sig)

    real_killpg = mine.os.killpg
    monkeypatch.setattr(subprocess.Popen, "communicate", hang)
    monkeypatch.setattr(mine.os, "killpg", killpg)
    with pytest.raises(RuntimeError, match=r"`sleep 30` did not finish in 1s"):
        mine._run("sleep 30", timeout=1)
    assert killed == [mine.signal.SIGKILL]

def test_a_held_dpkg_lock_stops_before_the_sysbox_installer_and_names_the_holder(monkeypatch, tmp_path):
    script, ran = _sysbox_install_host(monkeypatch, tmp_path, install_ok=True)
    plain = mine._run

    def run(cmd, **kw):
        if cmd.startswith(("fuser", "sudo -n fuser")):
            return " 4242", ""
        if cmd.startswith("ps "):
            return "4242 19:58 /usr/bin/python3 /usr/bin/unattended-upgrade", ""
        return plain(cmd, **kw)

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine, "_DPKG_WAIT_SECS", 0)  # the wait itself: test_the_sysbox_install_waits_for_apt_...
    monkeypatch.setattr(mine.console, "warning", lambda text: None)
    with pytest.raises(Exception, match="unattended-upgrade") as err:
        mine._check_prereqs(tmp_path)
    assert "apt/dpkg is still busy" in str(err.value)
    assert not any("sysbox_setup" in cmd for cmd in ran)


def test_prereqs_name_each_sub_check_while_it_runs(monkeypatch, tmp_path):
    _sysbox_install_host(monkeypatch, tmp_path, install_ok=True)
    shown = []

    mine._check_prereqs(tmp_path, shown.append)

    assert shown[0] == "docker info" and any("Sysbox" in s for s in shown)


@pytest.mark.parametrize("busy_checks, installs", [(2, True), (None, False)])
def test_the_sysbox_install_waits_for_apt_instead_of_stopping(monkeypatch, tmp_path, busy_checks, installs):
    # unattended-upgrades right after a boot: wait for the lock; stop only when it outlasts the wait
    script = tmp_path / "neurons" / "executor" / "nvidia_docker_sysbox_setup.sh"
    script.parent.mkdir(parents=True)
    script.touch()
    checks = {"n": 0}

    def holder(sudo):
        checks["n"] += 1
        return "123 00:42 /usr/bin/python3 /usr/bin/unattended-upgrade" if busy_checks is None or checks["n"] <= busy_checks else ""

    clock = {"t": 0.0}
    monkeypatch.setattr(mine, "_dpkg_lock_holder", holder)
    monkeypatch.setattr(mine.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(mine.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(mine.console, "warning", lambda text: None)
    ran = []
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: ran.append(cmd) or ("", ""))
    if installs:
        assert mine._install_sysbox(tmp_path) == ""
        assert len(ran) == 1
    else:
        with pytest.raises(Exception, match="still busy after 15 minutes"):
            mine._install_sysbox(tmp_path)
        assert ran == [] and clock["t"] >= mine._DPKG_WAIT_SECS


def test_a_rerun_with_only_a_new_renting_range_keeps_the_saved_hotkey(monkeypatch, tmp_path: Path):
    # the second-node docs: `lium mine --auto --renting-port-range ...` on the first node; after --register its hotkey
    # is the portal's, which the provider never typed, so the rerun must not ask for or drop it
    node = tmp_path / "repo" / "neurons" / "executor"
    node.mkdir(parents=True)
    (node / ".env").write_text(f"MINER_HOTKEY_SS58_ADDRESS={_HK}\nMINER_ACCOUNT_CLAIM=claim\nRENTING_PORT_RANGE=\n")
    (node / ".env.template").write_text(
        "MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8080\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n"
    )
    for name in ("_clone_or_update_repo", "_check_gpu_driver", "_install_executor_tools", "_check_prereqs", "_check_free_disk",
                 "_check_ports_free"):
        monkeypatch.setattr(mine, name, lambda *a, **k: None)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)
    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: SimpleNamespace(poll=lambda: 0))
    stop = lambda *a, **k: (_ for _ in ()).throw(SystemExit(99))  # noqa: E731
    monkeypatch.setattr(mine, "_finish_preflight_pull", stop)
    monkeypatch.setattr(mine, "_start_executor", stop)

    result = CliRunner().invoke(
        mine.mine_command, ["--auto", "--renting-port-range", "40000-40100", "--dir", str(tmp_path / "repo")]
    )

    assert result.exit_code == 99, result.output
    assert mine._env_value(node / ".env", "MINER_HOTKEY_SS58_ADDRESS") == _HK
    assert mine._env_value(node / ".env", "RENTING_PORT_RANGE") == "40000-40100"
    assert mine._env_value(node / ".env", "MINER_ACCOUNT_CLAIM") == "claim"


@pytest.mark.parametrize("rentals", [["pod_ab12"], []])
def test_a_rerun_runs_the_node_check_only_when_no_rental_runs(monkeypatch, tmp_path: Path, rentals):
    # the node check runs --gpus all with a matrix work-proof: under a rental it competes with the renter for the GPUs
    node = tmp_path / "repo" / "neurons" / "executor"
    node.mkdir(parents=True)
    (node / ".env").write_text(f"MINER_HOTKEY_SS58_ADDRESS={_HK}\nRENTING_PORT_RANGE=\n")
    (node / ".env.template").write_text(
        "MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8080\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n"
    )
    for name in ("_clone_or_update_repo", "_check_gpu_driver", "_install_executor_tools", "_check_prereqs", "_check_free_disk",
                 "_check_ports_free", "_start_executor", "_finish_preflight_pull"):
        monkeypatch.setattr(mine, name, lambda *a, **k: None)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)
    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: SimpleNamespace(poll=lambda: 0))
    monkeypatch.setattr(mine, "_rental_pods", lambda: rentals)
    checks = []
    monkeypatch.setattr(mine, "_validate_executor", lambda *a, **k: checks.append(1))

    result = CliRunner().invoke(
        mine.mine_command, ["--auto", "--renting-port-range", "40000-40100", "--dir", str(tmp_path / "repo")]
    )

    assert checks == ([] if rentals else [1]), result.output
    assert ("node check was skipped" in " ".join(result.output.split())) == bool(rentals)



def test_step_2s_docker_group_exit_reruns_under_the_group(monkeypatch, tmp_path):
    # install_executor_on_ubuntu.sh adds the user to the group, then exits 1 because this session lacks it
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "install_executor_on_ubuntu.sh").touch()
    monkeypatch.setattr(mine, "_wait_for_dpkg", lambda sudo, waiter: None)
    failure = "Command failed (1): Added to the docker group, but this session does not have it yet: run 'newgrp docker'"
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (_ for _ in ()).throw(RuntimeError(failure)))
    reruns = []
    monkeypatch.setattr(mine, "_rerun_in_docker_group", lambda: reruns.append(1))
    with pytest.raises(RuntimeError, match="newgrp docker"):  # reached only when the re-run could not happen
        mine._install_executor_tools(tmp_path)
    assert reruns == [1]


def test_step_2_waits_for_a_held_apt_lock_before_the_install_script(monkeypatch, tmp_path):
    # after a boot unattended-upgrades holds the lock; the script's apt-get would fail on it in about 20s
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "install_executor_on_ubuntu.sh").touch()
    order = []
    monkeypatch.setattr(mine, "_wait_for_dpkg", lambda sudo, waiter: order.append(("wait", waiter)))
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: order.append("script") or ("", ""))
    mine._install_executor_tools(tmp_path)
    assert order == [("wait", "the install script"), "script"]


def test_another_step_2_failure_is_not_rerun(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "install_executor_on_ubuntu.sh").touch()
    monkeypatch.setattr(mine, "_wait_for_dpkg", lambda sudo, waiter: None)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (_ for _ in ()).throw(RuntimeError("Command failed (100): apt")))
    monkeypatch.setattr(mine, "_rerun_in_docker_group", lambda: pytest.fail("re-run"))
    with pytest.raises(RuntimeError, match="apt"):
        mine._install_executor_tools(tmp_path)


@pytest.mark.parametrize("spare_disk", [True, False])
def test_storage_file_flag_creates_the_image_file_without_a_terminal_or_prompt(monkeypatch, spare_disk):
    # --register runs without a terminal; --storage file is the consent given up front
    calls = _storage_host(monkeypatch, tty=False, spare_disk=spare_disk)
    mine._setup_docker_storage(True, None, "file")
    assert calls[0] == ("plan", "image-file") and calls[-1][0] == "execute" and "asked" not in calls


def test_forced_image_file_plan_skips_the_spare_disk_auto_select(monkeypatch):
    import lium.cli.mine.gpu_splitting as gs

    # one spare disk: without the force, --storage file got the disk target and crashed on its missing file size
    monkeypatch.setattr(gs, "auto_select_target", lambda *a: pytest.fail("auto-selected a disk"))
    planned = []
    monkeypatch.setattr(gs, "_loop_file_target", lambda pf, f, size, mine_dir=None: planned.append(f) or SimpleNamespace())
    preflight = SimpleNamespace(docker_state=SimpleNamespace(docker_root_dir=gs.DEFAULT_DOCKER_ROOT))
    with pytest.raises(AttributeError):  # the rest of the plan needs a real host; only the target choice is under test
        gs._build_setup_plan(preflight, None, force_image_file=True)
    assert planned == [None]


def test_storage_disk_flag_formats_only_a_listed_spare_disk_without_a_prompt(monkeypatch):
    calls = _storage_host(monkeypatch, tty=False)
    mine._setup_docker_storage(True, None, "/dev/sdb")
    assert calls == [("plan", "/dev/sdb"), ("execute", "plan")]


@pytest.mark.parametrize("choice", ["/dev/nvme0n1", "/dev/sdz", "yes"])
def test_storage_flag_naming_no_listed_disk_changes_nothing(monkeypatch, capsys, choice):
    calls = _storage_host(monkeypatch, tty=False)
    mine._setup_docker_storage(True, None, choice)
    assert calls == []
    assert "nothing was changed" in capsys.readouterr().out


def test_host_tuning_turns_on_ntp_and_holds_only_installed_packages(monkeypatch):
    ran = []

    def run(cmd, **kw):
        ran.append(cmd)
        if cmd.startswith("dpkg-query"):
            return "ii  nvidia-driver-580\nun  libnvidia-gl-580\nii  docker-ce\nii  containerd.io\n", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mine.console, "warning", lambda text: None)
    mine._host_tuning()
    assert ran[0] == "timedatectl set-ntp true"
    assert ran[-1] == "apt-mark hold nvidia-driver-580 docker-ce containerd.io"


def test_an_invalid_hotkey_is_not_repeated_in_the_error(monkeypatch, tmp_path):
    # providers send us this error: a pasted API key or seed phrase must not be in it
    (tmp_path / ".env.template").write_text("")
    monkeypatch.setattr(mine.Prompt, "ask", lambda label, default: default)
    answers = mine._gather_inputs("pasted secret", auto=False)
    with pytest.raises(Exception, match="Invalid hotkey format") as error:
        mine._setup_executor_env(tmp_path, hotkey=answers["hotkey"])
    assert "pasted secret" not in str(error.value)
