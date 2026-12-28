from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.mine import gpu_splitting, storage
from lium.cli.mine.docker_config import merge_overlay2
from lium.cli.mine.models import (
    BlockDevice,
    CommandResult,
    DockerState,
    MountedFilesystem,
    MountInfo,
    PreflightResult,
    SetupPlan,
    TargetPlan,
    VerificationCheck,
    VerificationResult,
)
from lium.cli.mine.storage import (
    NoSafeTargetError,
    _source_disk_is_local,
    auto_select_target,
    inspect_free_regions,
    load_mounted_filesystems,
    plan_loop_file_target,
    resolve_explicit_target,
)


GIB = 1024**3


def _runner_factory(responses: dict[tuple[str, ...], CommandResult]):
    def runner(args: list[str], check: bool = True, capture: bool = True) -> CommandResult:
        key = tuple(args)
        if key not in responses:
            raise AssertionError(f"Unexpected command: {args}")
        return responses[key]

    return runner


def _root_mount() -> MountInfo:
    return MountInfo(target="/", source="/dev/nvme0n1p2", fstype="ext4", options=["rw"])


def _docker_mount() -> MountInfo:
    return MountInfo(target="/", source="/dev/nvme0n1p2", fstype="ext4", options=["rw"])


def test_resolve_explicit_ext4_partition_rejected(monkeypatch):
    monkeypatch.setattr(Path, "resolve", lambda self, strict=True: Path(str(self)))
    devices = [
        BlockDevice(
            path="/dev/nvme1n1p1",
            name="nvme1n1p1",
            kernel_name="nvme1n1p1",
            type="part",
            size_bytes=1_000_000,
            fstype="ext4",
            mountpoints=[],
            parent_kernel_name="nvme1n1",
            model=None,
            serial=None,
            children=[],
        )
    ]
    runner = _runner_factory({})

    with pytest.raises(RuntimeError, match="partition_existing_fs_reject"):
        resolve_explicit_target(runner, devices, _root_mount(), _docker_mount(), "/dev/nvme1n1p1")


def test_resolve_explicit_xfs_partition_with_data_rejected(monkeypatch):
    monkeypatch.setattr(Path, "resolve", lambda self, strict=True: Path(str(self)))
    monkeypatch.setattr(storage, "_partition_appears_to_contain_live_data", lambda runner, path: (True, "filesystem not empty"))
    devices = [
        BlockDevice(
            path="/dev/nvme1n1p1",
            name="nvme1n1p1",
            kernel_name="nvme1n1p1",
            type="part",
            size_bytes=1_000_000,
            fstype="xfs",
            mountpoints=[],
            parent_kernel_name="nvme1n1",
            model=None,
            serial=None,
            children=[],
        )
    ]
    runner = _runner_factory(
        {
            ("xfs_info", "/dev/nvme1n1p1"): CommandResult(
                args=["xfs_info", "/dev/nvme1n1p1"],
                stdout="naming   =version 2              bsize=4096   ascii-ci=0, ftype=1\n",
                stderr="",
                returncode=0,
            )
        }
    )

    with pytest.raises(RuntimeError, match="unsupported"):
        resolve_explicit_target(runner, devices, _root_mount(), _docker_mount(), "/dev/nvme1n1p1")


def _nvme(number, tib=2, serial=None, **fields):
    name = f"nvme{number}n1"
    return BlockDevice(path=f"/dev/{name}", name=name, kernel_name=name, size_bytes=tib * 1024**4, mountpoints=[],
                       parent_kernel_name=None, model="PM9A3", serial=serial or f"S{number}",
                       **{"type": "disk", "fstype": None, **fields})


@pytest.mark.parametrize("disks,joined", [
    ([_nvme(1), _nvme(2), _nvme(3), _nvme(4)], ["/dev/nvme1n1", "/dev/nvme2n1", "/dev/nvme3n1", "/dev/nvme4n1"]),
    # one with a filesystem, one with a partition: neither is joined
    ([_nvme(1), _nvme(2), _nvme(3, fstype="ext4"), _nvme(4, children=[_nvme(5, type="part")])], ["/dev/nvme1n1", "/dev/nvme2n1"]),
    # two sizes: the one with the most space in all
    ([_nvme(1), _nvme(2), _nvme(3), _nvme(4, tib=4), _nvme(5, tib=4)], ["/dev/nvme4n1", "/dev/nvme5n1"]),
])
def test_blank_disks_of_one_size_are_joined(monkeypatch, disks, joined):
    monkeypatch.setattr(storage, "inspect_free_regions", lambda *a: [])

    target = auto_select_target(_runner_factory({}), disks, _root_mount(), _docker_mount())

    assert (target.classification, target.raid_disks) == ("raid0", joined)
    assert target.resolved_target == "/dev/md/lium-docker" and target.needs_format


def test_a_drive_that_shows_up_twice_is_not_joined_with_itself():
    with pytest.raises(RuntimeError, match="Multiple equally safe storage targets"):
        auto_select_target(_runner_factory({}), [_nvme(1, serial="S1"), _nvme(2, serial="S1")], _root_mount(), _docker_mount())


def test_auto_select_rejects_multiple_blank_disks():
    with pytest.raises(RuntimeError, match="Multiple equally safe storage targets"):
        auto_select_target(_runner_factory({}), [_nvme(1), _nvme(2, tib=4)], _root_mount(), _docker_mount())


# A failed _execute_setup must leave the host as it found it: Docker restarted, daemon.json/fstab and the original
# mount restored, rollback errors reported (moved from test_gpu_splitting_cli.py, DAH-4027 review).
@contextmanager
def _no_spinner(*args, **kwargs):
    yield


def _sample_preflight() -> PreflightResult:
    return PreflightResult(
        os_name="Linux",
        distro_id="ubuntu",
        root_mount=MountInfo(target="/", source="/dev/nvme0n1p2", fstype="ext4", options=["rw"]),
        docker_mount=MountInfo(target="/", source="/dev/nvme0n1p2", fstype="ext4", options=["rw"]),
        docker_state=DockerState(
            docker_root_dir="/var/lib/docker",
            storage_driver="overlay2",
            backing_filesystem="xfs",
            supports_d_type=True,
            service_running=True,
            docker_info_available=True,
            driver_status={"Backing Filesystem": "xfs", "Supports d_type": "true"},
        ),
        block_devices=[],
    )


def _sample_plan() -> SetupPlan:
    return SetupPlan(
        preflight=_sample_preflight(),
        target=TargetPlan(
            selection_mode="auto",
            requested_device=None,
            resolved_target="/dev/nvme1n1",
            parent_disk="/dev/nvme1n1",
            classification="blank_whole_disk",
            needs_partition_creation=True,
            needs_format=True,
            existing_fs_type=None,
            selection_reason="Auto-selected blank_whole_disk",
            needs_new_gpt=True,
        ),
        backup_dir="/var/lib/docker.lium-backup-20260303120000",
        daemon_json_path="/etc/docker/daemon.json",
        daemon_json_changed=True,
        daemon_json_merged={"storage-driver": "overlay2"},
        fstab_path="/etc/fstab",
        fstab_changed=True,
        destructive_actions=[
            "create GPT label on /dev/nvme1n1",
            "create partition on /dev/nvme1n1",
            "format target as XFS: /dev/nvme1n1",
        ],
    )


def _execution_plan(tmp_path, docker_mount: MountInfo | None = None) -> SetupPlan:
    preflight = _sample_preflight()
    if docker_mount is not None:
        preflight.docker_mount = docker_mount

    return SetupPlan(
        preflight=preflight,
        target=TargetPlan(
            selection_mode="explicit",
            requested_device="/dev/vdb1",
            resolved_target="/dev/vdb1",
            parent_disk="/dev/vdb",
            classification="empty_partition",
            needs_partition_creation=False,
            needs_format=False,
            existing_fs_type="xfs",
            selection_reason="Selected explicit empty XFS partition",
            needs_new_gpt=False,
        ),
        backup_dir=str(tmp_path / "docker-backup"),
        daemon_json_path=str(tmp_path / "daemon.json"),
        daemon_json_changed=True,
        daemon_json_merged={"storage-driver": "overlay2"},
        fstab_path=str(tmp_path / "fstab"),
        fstab_changed=True,
        destructive_actions=[],
    )


def _patch_execute_setup_dependencies(monkeypatch, run_command, load_mount_info, verification=None):
    monkeypatch.setattr(gpu_splitting, "timed_step_status", _no_spinner)
    monkeypatch.setattr(gpu_splitting, "_pre_stop_checks", lambda *_: None)
    monkeypatch.setattr(gpu_splitting, "_partition_paths_for_disk", lambda *_: set())
    monkeypatch.setattr(gpu_splitting, "_ensure_xfs_compliant", lambda *_: None)
    monkeypatch.setattr(gpu_splitting, "_mount_validation", lambda *_: None)
    monkeypatch.setattr(gpu_splitting, "_get_uuid", lambda *_: "uuid-test")
    monkeypatch.setattr(gpu_splitting, "run_command", run_command)
    monkeypatch.setattr(gpu_splitting, "load_mount_info", load_mount_info)
    monkeypatch.setattr(
        gpu_splitting,
        "build_verification_result",
        verification
        or (
            lambda runner, docker_root_dir="/var/lib/docker": VerificationResult(
                checks=[
                    VerificationCheck(
                        name="Mount options include project quota",
                        passed=True,
                        actual="rw,pquota",
                        expected="contains pquota or prjquota",
                    )
                ]
            )
        ),
    )


def test_execute_setup_restarts_docker_when_failure_happens_after_stop(monkeypatch, tmp_path):
    plan = _execution_plan(tmp_path)
    commands: list[list[str]] = []

    def run_command(args, check=True, capture=True):
        commands.append(args)
        if args[0] == "systemctl":
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:2] == ["rsync", "-aHAX"]:
            raise RuntimeError("backup failed")
        raise AssertionError(f"Unexpected command: {args}")

    _patch_execute_setup_dependencies(
        monkeypatch,
        run_command,
        lambda runner, target: plan.preflight.docker_mount,
    )

    with pytest.raises(RuntimeError, match="GPU splitting setup failed: backup failed"):
        gpu_splitting._execute_setup(plan)

    assert ["systemctl", "start", "docker"] in commands


def test_execute_setup_restores_config_files_after_config_stage_failure(monkeypatch, tmp_path):
    plan = _execution_plan(tmp_path)
    daemon_path = Path(plan.daemon_json_path)
    daemon_path.write_text('{"debug": true}\n')
    fstab_path = Path(plan.fstab_path)
    fstab_path.write_text("/dev/sda1 / ext4 defaults 0 1\n")
    commands: list[list[str]] = []

    def run_command(args, check=True, capture=True):
        commands.append(args)
        if args[0] == "systemctl":
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:2] == ["rsync", "-aHAX"]:
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:3] == ["blkid", "-s", "UUID"]:
            return gpu_splitting.CommandResult(args=args, stdout="uuid-test\n", stderr="", returncode=0)
        if args == ["mount", "/var/lib/docker"]:
            raise RuntimeError("mount failed")
        raise AssertionError(f"Unexpected command: {args}")

    _patch_execute_setup_dependencies(
        monkeypatch,
        run_command,
        lambda runner, target: plan.preflight.docker_mount,
    )

    with pytest.raises(RuntimeError, match="mount failed"):
        gpu_splitting._execute_setup(plan)

    assert daemon_path.read_text() == '{"debug": true}\n'
    assert fstab_path.read_text() == "/dev/sda1 / ext4 defaults 0 1\n"
    assert ["systemctl", "start", "docker"] in commands


def test_execute_setup_restores_original_mount_after_cutover_failure(monkeypatch, tmp_path):
    docker_mount = MountInfo(
        target="/var/lib/docker",
        source="/dev/mapper/docker-old",
        fstype="xfs",
        options=["rw", "pquota"],
    )
    plan = _execution_plan(tmp_path, docker_mount=docker_mount)
    commands: list[list[str]] = []
    mount_state = {"phase": "original"}

    Path(plan.daemon_json_path).write_text('{"storage-driver": "aufs"}\n')
    Path(plan.fstab_path).write_text("UUID=old /var/lib/docker xfs defaults,pquota 0 0\n")

    def load_mount_info(runner, target):
        if mount_state["phase"] == "original":
            return docker_mount
        return MountInfo(
            target="/var/lib/docker",
            source="/dev/vdb1",
            fstype="xfs",
            options=["rw", "pquota"],
        )

    def run_command(args, check=True, capture=True):
        commands.append(args)
        if args[0] == "systemctl":
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:2] == ["rsync", "-aHAX"]:
            if args[-1] == f"{plan.preflight.docker_state.docker_root_dir}/":
                raise RuntimeError("restore failed")
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:3] == ["blkid", "-s", "UUID"]:
            return gpu_splitting.CommandResult(args=args, stdout="uuid-test\n", stderr="", returncode=0)
        if args == ["umount", "/var/lib/docker"]:
            mount_state["phase"] = "root"
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args == ["mount", "/var/lib/docker"]:
            mount_state["phase"] = "target"
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args == ["mount", "-t", "xfs", "-o", "rw,pquota", "/dev/mapper/docker-old", "/var/lib/docker"]:
            mount_state["phase"] = "original"
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        raise AssertionError(f"Unexpected command: {args}")

    _patch_execute_setup_dependencies(monkeypatch, run_command, load_mount_info)

    with pytest.raises(RuntimeError, match="restore failed"):
        gpu_splitting._execute_setup(plan)

    assert commands.count(["umount", "/var/lib/docker"]) == 2
    assert ["mount", "-t", "xfs", "-o", "rw,pquota", "/dev/mapper/docker-old", "/var/lib/docker"] in commands
    assert ["systemctl", "start", "docker"] in commands


def test_execute_setup_reports_rollback_failures(monkeypatch, tmp_path):
    plan = _execution_plan(tmp_path)
    commands: list[list[str]] = []

    def run_command(args, check=True, capture=True):
        commands.append(args)
        if args[:2] in (["systemctl", "stop"], ["systemctl", "mask"], ["systemctl", "unmask"]):
            return gpu_splitting.CommandResult(args=args, stdout="", stderr="", returncode=0)
        if args[:2] == ["rsync", "-aHAX"]:
            raise RuntimeError("backup failed")
        if args == ["systemctl", "start", "docker"]:
            raise RuntimeError("start failed")
        raise AssertionError(f"Unexpected command: {args}")

    _patch_execute_setup_dependencies(
        monkeypatch,
        run_command,
        lambda runner, target: plan.preflight.docker_mount,
    )

    with pytest.raises(RuntimeError) as exc_info:
        gpu_splitting._execute_setup(plan)

    message = str(exc_info.value)
    assert "GPU splitting setup failed: backup failed" in message
    assert "Rollback encountered additional errors:" in message
    assert "- start docker: start failed" in message
    assert f"Backup remains at {plan.backup_dir}" in message


def _raid_plan(tmp_path) -> SetupPlan:
    plan = _execution_plan(tmp_path)
    plan.preflight.block_devices = [_nvme(1), _nvme(2)]
    plan.target = auto_select_target(_runner_factory({}), plan.preflight.block_devices, _root_mount(), _docker_mount())
    return plan


@pytest.mark.parametrize("command", ["check", "setup"])
def test_the_commands_plan_the_blank_disks_not_an_image_file(monkeypatch, tmp_path, command):
    monkeypatch.setattr(gpu_splitting, "_preflight", lambda: _raid_plan(tmp_path).preflight)
    monkeypatch.setattr(gpu_splitting, "_storage_already_set_up", lambda: False)
    monkeypatch.setattr(gpu_splitting, "_check_target_device", lambda *a: None)
    monkeypatch.setattr(gpu_splitting, "_execute_setup", lambda plan: pytest.fail("changed the host"))
    monkeypatch.setattr(gpu_splitting, "run_command", lambda args, *a: CommandResult(args, "uuid-test", "", 0))

    result = CliRunner().invoke(gpu_splitting.gpu_splitting_command, [command])

    assert result.exit_code == 0, result.output
    assert "erase and join /dev/nvme1n1, /dev/nvme2n1" in result.output


@pytest.mark.parametrize("signature", ["", "gpt"])
def test_every_disk_to_join_is_checked_for_a_hidden_signature(monkeypatch, tmp_path, signature):
    checked = []

    def run_command(args, check=True, capture=True):
        checked.append(args[-1])
        return CommandResult(args=args, stdout=signature if args[-1] == "/dev/nvme2n1" else "", stderr="", returncode=0)

    monkeypatch.setattr(gpu_splitting.shutil, "which", lambda name: f"/usr/sbin/{name}")
    monkeypatch.setattr(gpu_splitting, "run_command", run_command)
    plan = _raid_plan(tmp_path)
    if signature:
        with pytest.raises(RuntimeError, match="Refusing /dev/nvme2n1: it carries a signature .*gpt"):
            gpu_splitting._check_target_device(plan.preflight, plan.target)
    else:
        gpu_splitting._check_target_device(plan.preflight, plan.target)
    assert checked == ["/dev/nvme1n1", "/dev/nvme2n1"]


def test_joining_without_mdadm_names_the_package(monkeypatch, tmp_path):
    monkeypatch.setattr(gpu_splitting.shutil, "which", lambda name: None)
    plan = _raid_plan(tmp_path)
    with pytest.raises(RuntimeError, match="apt install --no-install-recommends mdadm"):
        gpu_splitting._check_target_device(plan.preflight, plan.target)


@pytest.mark.parametrize("typed,one_disk", [("raid0", None), ("/dev/nvme2n1", "/dev/nvme2n1")])
def test_one_question_joins_the_disks_or_takes_one(monkeypatch, tmp_path, typed, one_disk):
    prompts = []
    monkeypatch.setattr(gpu_splitting.console, "print", lambda *a, **k: None)
    monkeypatch.setattr(gpu_splitting.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(gpu_splitting.Prompt, "ask", lambda prompt, **k: prompts.append(prompt) or typed)

    assert gpu_splitting._confirm_plan(_raid_plan(tmp_path), yes=False) == one_disk
    assert len(prompts) == 1


@pytest.mark.parametrize("typed", ["", "no", "yes", "/dev/nvme0n1"])
def test_any_other_answer_to_the_join_question_changes_nothing(monkeypatch, tmp_path, typed):
    monkeypatch.setattr(gpu_splitting.console, "print", lambda *a, **k: None)
    monkeypatch.setattr(gpu_splitting.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(gpu_splitting.Prompt, "ask", lambda *a, **k: typed)
    with pytest.raises(gpu_splitting.click.Abort):
        gpu_splitting._confirm_plan(_raid_plan(tmp_path), yes=False)


@pytest.mark.parametrize("options,planned", [(["--yes"], "loop_file"), (["--raid0", "--yes"], "raid0")])
def test_unattended_setup_joins_two_blank_disks_only_when_told_to(monkeypatch, tmp_path, options, planned):
    executed = []
    preflight = _raid_plan(tmp_path).preflight
    # A larger disk listed first cannot form a RAID0 group by itself.
    preflight.block_devices.insert(0, _nvme(10, tib=8))
    image_file = plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker")
    monkeypatch.setattr(gpu_splitting, "_preflight", lambda: preflight)
    monkeypatch.setattr(gpu_splitting, "_storage_already_set_up", lambda: False)
    monkeypatch.setattr(gpu_splitting, "_check_target_device", lambda *a: None)
    monkeypatch.setattr(gpu_splitting, "_loop_file_target", lambda *a: image_file)
    monkeypatch.setattr(gpu_splitting, "_execute_setup", lambda plan: executed.append(plan.target))
    monkeypatch.setattr(gpu_splitting, "run_command", lambda args, *a: CommandResult(args, "uuid-test", "", 0))

    result = CliRunner().invoke(gpu_splitting.gpu_splitting_command, ["setup", *options])

    assert result.exit_code == 0, result.output
    assert [target.classification for target in executed] == [planned]
    assert executed[0].raid_disks == (["/dev/nvme1n1", "/dev/nvme2n1"] if planned == "raid0" else [])


def test_yes_alone_never_confirms_erasing_a_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(gpu_splitting.console, "print", lambda *a, **k: None)
    assert gpu_splitting._confirm_plan(_raid_plan(tmp_path), yes=True, explicit_disks=True) is None
    for plan in (_raid_plan(tmp_path), _sample_plan()):
        with pytest.raises(RuntimeError, match="needs --device naming the disk, or --raid0"):
            gpu_splitting._confirm_plan(plan, yes=True)


def _run_raid_setup(monkeypatch, tmp_path, fail_at=(), still_mounted=False):
    commands = []
    plan = _raid_plan(tmp_path)

    def run_command(args, check=True, capture=True):
        commands.append(args)
        if (fail_at and args[: len(fail_at)] == fail_at) or (still_mounted and args[0] == "umount"):
            raise RuntimeError(f"{args[0]} failed")
        return CommandResult(args=args, stdout="", stderr="", returncode=0)

    def load_mount_info(runner, target):
        on_volume = ["mount", "/var/lib/docker"] in commands and ["umount", "/var/lib/docker"] not in commands
        if on_volume or (still_mounted and ["mount", "/var/lib/docker"] in commands):
            return MountInfo(target="/var/lib/docker", source="/dev/md127", fstype="xfs", options=["rw", "prjquota"])
        return _docker_mount()

    _patch_execute_setup_dependencies(monkeypatch, run_command, load_mount_info)
    exists = os.path.exists
    monkeypatch.setattr(gpu_splitting.os.path, "exists", lambda path: path == "/dev/md/lium-docker" or exists(path))
    error = None
    try:
        gpu_splitting._execute_setup(plan)
    except RuntimeError as exc:
        error = str(exc)
    return commands, plan, error


TAKEN_APART = [["mdadm", "--stop", "/dev/md/lium-docker"], ["mdadm", "--zero-superblock", "/dev/nvme1n1", "/dev/nvme2n1"]]


def test_setup_joins_the_disks_formats_the_volume_and_mounts_it_by_uuid(monkeypatch, tmp_path):
    commands, plan, error = _run_raid_setup(monkeypatch, tmp_path)

    assert error is None
    create = ["mdadm", "--create", "/dev/md/lium-docker", "--run", "--level=0", "--raid-devices=2", "/dev/nvme1n1", "/dev/nvme2n1"]
    assert commands.index(["systemctl", "mask", "docker"]) < commands.index(create)
    assert commands.index(create) < commands.index(["mkfs.xfs", "-f", "/dev/md/lium-docker"])
    assert not [c for c in commands if c[0] == "parted" or c in TAKEN_APART]
    assert Path(plan.fstab_path).read_text() == "UUID=uuid-test /var/lib/docker xfs defaults,pquota 0 0\n"


def test_a_failed_setup_leaves_the_disks_blank_for_the_next_run(monkeypatch, tmp_path):
    commands, _, error = _run_raid_setup(monkeypatch, tmp_path, fail_at=["mkfs.xfs"])

    assert "mkfs.xfs failed" in error and "The disks are separate again" in error
    assert [c for c in commands if c[0] == "mdadm"][1:] == TAKEN_APART


def test_a_failed_setup_keeps_a_volume_that_is_still_mounted(monkeypatch, tmp_path):
    commands, _, error = _run_raid_setup(monkeypatch, tmp_path, fail_at=["systemctl", "start"], still_mounted=True)

    assert not [c for c in commands if c in TAKEN_APART]


def _lsblk(blockdevices):
    import json

    def runner(args, check=True, capture=True):
        if args[0] == "lsblk":
            return CommandResult(args, json.dumps({"blockdevices": blockdevices}), "", 0)
        if args[0] == "parted":  # one large free region: what made a system disk look offerable before
            return CommandResult(args, "BYT;\n1:1048576B:2000000000000B:1999998951424B:free;\n", "", 0)
        raise AssertionError(f"Unexpected command: {args}")

    return runner


def _dev(name, type_, children=(), mount=None, pkname=None, path=None):
    return {"name": name, "kname": name, "path": path or f"/dev/{name}", "type": type_, "size": 2 * 1024**4,
            "mountpoints": [mount] if mount else [None], "pkname": pkname, "children": list(children)}


def test_raid0_keeps_the_fixed_pair_when_a_usb_disk_reports_rm_zero(monkeypatch):
    disks = [
        dict(_dev("nvme1n1", "disk"), size=101 * GIB, rm=0, tran="nvme"),
        dict(_dev("nvme2n1", "disk"), size=101 * GIB, rm=0, tran="nvme"),
        dict(_dev("sdb", "disk"), size=101 * GIB, rm=0, tran="usb"),
    ]
    monkeypatch.setattr(storage, "_device_node_exists", lambda device: True)
    preflight = _sample_preflight()
    preflight.block_devices = storage.load_block_devices(_lsblk(disks))
    commands = []

    def run_command(args, check=True, capture=True):
        commands.append(args)
        return CommandResult(args, "", "", 0)

    monkeypatch.setattr(gpu_splitting, "run_command", run_command)
    monkeypatch.setattr(gpu_splitting.shutil, "which", lambda name: name)
    monkeypatch.setattr(gpu_splitting, "load_daemon_json", lambda path: {})
    pair = ["/dev/nvme1n1", "/dev/nvme2n1"]
    assert storage.joinable_disks(preflight.block_devices) == pair
    plan = gpu_splitting._build_setup_plan(preflight, None)
    gpu_splitting._prepare_partition(plan, set())

    create = ["mdadm", "--create", storage.RAID_DEVICE, "--run", "--level=0"]
    create += ["--raid-devices=2", *pair]
    assert [cmd for cmd in commands if cmd[0] == "mdadm"] == [create]


def _verdicts(runner, root_source):
    from unittest import mock

    with mock.patch.object(storage, "_device_node_exists", lambda device: True):  # the test host has no such disks
        devices = storage.load_block_devices(runner)
    root = MountInfo(target="/", source=root_source, fstype="ext4", options=["rw"])
    return {c.path: c.classification for c in storage.evaluate_candidates(runner, devices, root, root)}


def test_disk_under_an_lvm_root_is_protected():
    lv = _dev("dm-0", "lvm", mount="/", path="/dev/mapper/ubuntu--vg-root")
    runner = _lsblk([
        _dev("nvme0n1", "disk", [_dev("nvme0n1p1", "part", mount="/boot/efi", pkname="nvme0n1"),
                                 _dev("nvme0n1p3", "part", [lv], pkname="nvme0n1")]),
        _dev("nvme1n1", "disk"),
    ])
    verdicts = _verdicts(runner, "/dev/mapper/ubuntu--vg-root")
    assert verdicts["/dev/nvme0n1"] == "protected_root_or_docker"
    assert verdicts["/dev/nvme0n1p3"] == "protected_root_or_docker"
    assert verdicts["/dev/nvme1n1"] == "blank_whole_disk"


def test_every_disk_under_an_mdraid_root_is_protected():
    def member(disk):
        md = _dev("md0", "raid1", mount="/")
        return _dev(disk, "disk", [_dev(f"{disk}1", "part", [md], pkname=disk)])

    runner = _lsblk([member("sda"), member("sdb"), _dev("sdc", "disk")])
    verdicts = _verdicts(runner, "/dev/md0")
    assert verdicts["/dev/sda"] == verdicts["/dev/sdb"] == "protected_root_or_docker"
    assert verdicts["/dev/sdc"] == "blank_whole_disk"


def test_a_disk_with_a_mounted_partition_is_never_offered_for_a_new_partition():
    runner = _lsblk([
        _dev("nvme0n1", "disk", [_dev("nvme0n1p1", "part", mount="/", pkname="nvme0n1")]),
        _dev("nvme1n1", "disk", [_dev("nvme1n1p1", "part", mount="/data", pkname="nvme1n1")]),
    ])
    assert _verdicts(runner, "/dev/nvme0n1p1")["/dev/nvme1n1"] == "unsupported_or_ambiguous"


def test_auto_select_raises_no_safe_target_error_when_nothing_is_safe():
    with pytest.raises(NoSafeTargetError):
        auto_select_target(_runner_factory({}), [], _root_mount(), _docker_mount())


def _filesystem(
    target, avail_gib, size_gib=500, fstype="ext4", source="/dev/nvme0n1p2", local=True, mounted_at_boot=True
) -> MountedFilesystem:
    return MountedFilesystem(
        target=target, source=source, fstype=fstype, size_bytes=size_gib * 1024**3, avail_bytes=avail_gib * 1024**3, local=local,
        mounted_at_boot=mounted_at_boot,
    )


def _block(path, kernel_name, type, parent=None, transport=None, children=()):
    return BlockDevice(path=path, name=path.rsplit("/", 1)[-1], kernel_name=kernel_name, type=type, size_bytes=1024**4, fstype=None,
                       mountpoints=[], parent_kernel_name=parent, model=None, serial=None, transport=transport, children=list(children))


def test_load_mounted_filesystems_marks_local_block_filesystems_only():
    gib = 1024**3
    findmnt = {
        "filesystems": [
            {"target": "/", "source": "/dev/nvme0n1p2", "fstype": "ext4", "size": 500 * gib, "avail": 300 * gib},
            {"target": "/raid", "source": "/dev/md0", "fstype": "xfs", "size": 4000 * gib, "avail": 3500 * gib},
            {"target": "/mnt/nfs", "source": "nas:/export", "fstype": "nfs4", "size": 9000 * gib, "avail": 8000 * gib},
            {"target": "/media/usb", "source": "/dev/sdb1", "fstype": "ext4", "size": 2000 * gib, "avail": 1900 * gib},
            {"target": "/boot/efi", "source": "/dev/nvme0n1p1", "fstype": "vfat", "size": 1 * gib, "avail": 1 * gib},
        ]
    }
    runner = _runner_factory({
        ("findmnt", "--json", "--bytes", "--list", "--real", "-o", "TARGET,SOURCE,FSTYPE,SIZE,AVAIL"): CommandResult(
            args=[], stdout=json.dumps(findmnt), stderr="", returncode=0
        ),
        ("findmnt", "--fstab", "--json", "--list", "-o", "TARGET"): CommandResult(
            args=[], stdout=json.dumps({"filesystems": [{"target": "/raid/"}, {"target": "/boot/efi"}, {"target": "none"}]}),
            stderr="", returncode=0,
        ),
    })
    usb = BlockDevice(path="/dev/sdb", name="sdb", kernel_name="sdb", type="disk", size_bytes=2000 * gib, fstype=None,
                      mountpoints=[], parent_kernel_name=None, model=None, serial=None, transport="usb", children=[
                          BlockDevice(path="/dev/sdb1", name="sdb1", kernel_name="sdb1", type="part", size_bytes=2000 * gib,
                                      fstype="ext4", mountpoints=["/media/usb"], parent_kernel_name="sdb", model=None, serial=None)])
    nvme = _block("/dev/nvme0n1", "nvme0n1", "disk", transport="nvme", children=[
        _block("/dev/nvme0n1p1", "nvme0n1p1", "part", parent="nvme0n1"), _block("/dev/nvme0n1p2", "nvme0n1p2", "part", parent="nvme0n1")])
    raid = _block("/dev/sda", "sda", "disk", transport="sata", children=[_block("/dev/md0", "md0", "raid1", parent="sda")])

    filesystems = load_mounted_filesystems(runner, [usb, nvme, raid])

    assert {fs.target: fs.local for fs in filesystems} == {
        "/": True, "/raid": True, "/mnt/nfs": False, "/media/usb": False, "/boot/efi": False
    }
    assert filesystems[1].avail_bytes == 3500 * gib
    # / is mounted at boot even without its own fstab line (root= on the kernel command line)
    assert {fs.target for fs in filesystems if fs.mounted_at_boot} == {"/", "/raid", "/boot/efi"}


def test_load_mounted_filesystems_reads_an_empty_fstab_as_root_only():
    findmnt = {"filesystems": [
        {"target": "/", "source": "/dev/vda1", "fstype": "ext4", "size": 1, "avail": 1},
        {"target": "/data", "source": "/dev/vdb1", "fstype": "ext4", "size": 1, "avail": 1},
    ]}
    runner = _runner_factory({
        ("findmnt", "--json", "--bytes", "--list", "--real", "-o", "TARGET,SOURCE,FSTYPE,SIZE,AVAIL"): CommandResult(
            args=[], stdout=json.dumps(findmnt), stderr="", returncode=0
        ),
        ("findmnt", "--fstab", "--json", "--list", "-o", "TARGET"): CommandResult(args=[], stdout="", stderr="", returncode=1),
    })

    filesystems = load_mounted_filesystems(runner, [])

    assert {fs.target: fs.mounted_at_boot for fs in filesystems} == {"/": True, "/data": False}


def test_plan_loop_file_skips_a_filesystem_not_mounted_at_boot():
    # a disk mounted by hand is gone after a reboot, and with it the image file the Docker root is mounted from
    filesystems = [_filesystem("/", 300), _filesystem("/data", 3500, size_gib=4000, source="/dev/sdb1", mounted_at_boot=False)]

    plan = plan_loop_file_target(filesystems, "/var/lib/docker")

    assert plan.resolved_target == "/var/lib/lium-docker.xfs" and plan.loop_file_mountpoint == "/"


def test_plan_loop_file_refuses_an_explicit_file_on_a_filesystem_not_mounted_at_boot():
    filesystems = [_filesystem("/", 300), _filesystem("/data", 3500, size_gib=4000, source="/dev/sdb1", mounted_at_boot=False)]

    with pytest.raises(RuntimeError, match="/data has no /etc/fstab entry"):
        plan_loop_file_target(filesystems, "/var/lib/docker", "/data/pool.xfs")


def test_plan_loop_file_takes_the_filesystem_with_most_free_space_minus_the_reserve():
    plan = plan_loop_file_target([_filesystem("/", 300), _filesystem("/raid", 3500, size_gib=4000, source="/dev/md0")], "/var/lib/docker")

    assert plan.classification == "loop_file" and plan.selection_mode == "auto"
    assert plan.resolved_target == "/raid/lium-docker.xfs" and plan.loop_file_mountpoint == "/raid"
    assert plan.loop_file_reserve_bytes == 400 * 1024**3   # 10% of 4000 GiB beats the 20 GiB floor
    assert plan.loop_file_size_bytes == 3100 * 1024**3
    assert plan.needs_format is True and plan.needs_partition_creation is False


def test_plan_loop_file_on_root_goes_to_var_lib_and_keeps_at_least_20_gib():
    plan = plan_loop_file_target([_filesystem("/", 170, size_gib=190)], "/var/lib/docker")

    assert plan.resolved_target == "/var/lib/lium-docker.xfs"
    assert plan.loop_file_reserve_bytes == 20 * 1024**3 and plan.loop_file_size_bytes == 150 * 1024**3


def test_plan_loop_file_refuses_under_the_140_gib_listing_floor_with_the_numbers():
    # the file is the disk the node reports: 100 GiB free for the marketplace listing after ~40 GiB of node images
    with pytest.raises(RuntimeError, match="would get 130 GiB \\(150 GiB free, 20 GiB kept.*keep 127 GiB free.*needs 140 GiB free.*100 GiB free"):
        plan_loop_file_target([_filesystem("/", 150, size_gib=180)], "/var/lib/docker")


@pytest.mark.parametrize("docker_data_gib, passes", [(5, True), (80, False)])
def test_plan_loop_file_counts_the_docker_data_restored_into_the_file(docker_data_gib, passes):
    # 300 GiB filesystem, 180 GiB free: a 150 GiB file, about 147 GiB after XFS metadata, must keep 140 GiB free
    filesystems = [_filesystem("/", 180, size_gib=300)]
    if passes:
        plan = plan_loop_file_target(filesystems, "/var/lib/docker", docker_data_bytes=docker_data_gib * 1024**3)
        assert plan.loop_file_size_bytes == 150 * 1024**3
    else:
        with pytest.raises(RuntimeError, match="keep 67 GiB free once the 80 GiB of Docker data in /var/lib/docker move into it"):
            plan_loop_file_target(filesystems, "/var/lib/docker", docker_data_bytes=docker_data_gib * 1024**3)


@pytest.mark.parametrize("node_images_present", [False, True])
def test_plan_loop_file_floor_adds_the_node_images_only_while_they_are_not_pulled(node_images_present):
    # 300 GiB filesystem, 180 GiB free: a 150 GiB file, about 147 GiB after XFS metadata; 40 GiB of Docker data leave
    # 107 GiB, enough once the node images are part of that data and 33 GiB short while they are still to be pulled
    filesystems = [_filesystem("/", 180, size_gib=300)]
    if node_images_present:
        plan = plan_loop_file_target(filesystems, "/var/lib/docker", docker_data_bytes=40 * GIB, node_images_present=True)
        assert plan.loop_file_free_floor_bytes == 100 * GIB
    else:
        with pytest.raises(RuntimeError, match="keep 107 GiB free once the 40 GiB of Docker data .* needs 140 GiB free.*after about 40 GiB of node images"):
            plan_loop_file_target(filesystems, "/var/lib/docker", docker_data_bytes=40 * GIB)


@pytest.mark.parametrize("target, single_disk", [("/", True), ("/data", False)])
def test_plan_loop_file_space_refusal_points_single_disk_hosts_to_one_root_partition(target, single_disk):
    # ticket-1091: root too small for the file usually means the disk's space sits in another partition or unallocated
    filesystems = [_filesystem(target, 150, size_gib=180)] + ([_filesystem("/", 10, size_gib=50)] if target != "/" else [])
    with pytest.raises(RuntimeError, match="needs 140 GiB free") as refused:
        plan_loop_file_target(filesystems, "/var/lib/docker")

    assert ("one root partition" in str(refused.value) and storage.SINGLE_DISK_DOC_URL in str(refused.value)) is single_disk


def test_plan_loop_file_space_refusal_skips_the_reinstall_hint_for_an_explicit_size():
    # an explicit --size or --file is the provider's own number; a reinstall is not the fix for it
    with pytest.raises(RuntimeError, match="needs 140 GiB free") as refused:
        plan_loop_file_target([_filesystem("/", 150, size_gib=180)], "/var/lib/docker", image_size_bytes=130 * GIB)

    assert "one root partition" not in str(refused.value)


def test_plan_loop_file_refuses_a_file_under_1_5x_the_gpu_vram():
    with pytest.raises(RuntimeError, match="about 246 GiB of filesystem after XFS metadata.*640.0 GiB here, 960.0 GiB needed"):
        plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker", total_vram_bytes=8 * 80 * 1024**3)


@pytest.mark.parametrize("size_gib, passes", [(242, False), (243, True)])
def test_plan_loop_file_sizes_the_vram_floor_with_xfs_overhead_and_the_validators_rounding(size_gib, passes):
    # two GPUs of 81559 MiB need 238.95 GiB of filesystem: 242 GiB leaves 238.6 after metadata, 243 leaves 239.6
    vram = 2 * 81559 * 1024**2
    if passes:
        plan = plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker", image_size_bytes=size_gib * 1024**3, total_vram_bytes=vram)
        assert plan.loop_file_total_vram_bytes == vram
    else:
        with pytest.raises(RuntimeError, match="159.3 GiB here, 239.0 GiB needed"):
            plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker", image_size_bytes=size_gib * 1024**3, total_vram_bytes=vram)


@pytest.mark.parametrize("total_gib, clears", [(238.94, False), (238.96, True), (960, True)])
def test_disk_total_clears_vram_floor_mirrors_the_validator(total_gib, clears):
    # lium-io rental_price.py: round(vram, 1) * 1.5 <= round(disk, 1); 2 x 81559 MiB = 159.3 GiB -> 238.95 GiB
    assert storage.disk_total_clears_vram_floor(int(total_gib * 1024**3), 2 * 81559 * 1024**2) is clears


def test_plan_loop_file_accepts_a_file_of_1_5x_the_gpu_vram():
    plan = plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker", total_vram_bytes=2 * 80 * 1024**3)

    assert plan.loop_file_size_bytes == 250 * 1024**3


def test_plan_loop_file_skips_a_docker_root_that_is_its_own_mount():
    filesystems = [_filesystem("/", 200), _filesystem("/var/lib/docker", 900, source="/dev/sdc1")]

    plan = plan_loop_file_target(filesystems, "/var/lib/docker")

    assert plan.loop_file_mountpoint == "/"


def test_plan_loop_file_explicit_path_and_size(tmp_path):
    filesystems = [_filesystem("/", 300), _filesystem("/raid", 3500, size_gib=4000, source="/dev/md0")]

    plan = plan_loop_file_target(filesystems, "/var/lib/docker", "/raid/pool/docker.xfs", 500 * 1024**3)

    assert plan.selection_mode == "explicit" and plan.loop_file_mountpoint == "/raid"
    assert plan.resolved_target == "/raid/pool/docker.xfs" and plan.loop_file_size_bytes == 500 * 1024**3


@pytest.mark.parametrize(
    "image_file, size_gib, match",
    [
        ("/var/lib/docker/pool.xfs", None, "inside /var/lib/docker"),
        ("/raid/pool.xfs", 3200, "does not fit on /raid"),
        ("/mnt/nfs/pool.xfs", None, "not on a local filesystem"),
    ],
)
def test_plan_loop_file_refuses_bad_explicit_requests(image_file, size_gib, match):
    filesystems = [
        _filesystem("/", 300),
        _filesystem("/raid", 3500, size_gib=4000, source="/dev/md0"),
        _filesystem("/mnt/nfs", 8000, size_gib=9000, fstype="nfs4", source="nas:/export", local=False),
    ]
    with pytest.raises(RuntimeError, match=match):
        plan_loop_file_target(filesystems, "/var/lib/docker", image_file, size_gib * 1024**3 if size_gib else None)


def test_merge_overlay2_switches_off_the_containerd_snapshotter_when_asked():
    merged, changed = merge_overlay2({"storage-driver": "overlay2", "features": {"buildkit": True}}, disable_containerd_snapshotter=True)

    assert changed is True
    assert merged["features"] == {"buildkit": True, "containerd-snapshotter": False}


@pytest.mark.parametrize("image_file", ["/data/$(reboot).xfs", "/data/lium docker.xfs", '/data/a"b.xfs'])
def test_plan_loop_file_target_refuses_paths_unsafe_for_fstab_and_udev(image_file):
    filesystems = [_filesystem("/", 100, size_gib=250), _filesystem("/data", 1500, size_gib=2000, source="/dev/sdb1")]

    with pytest.raises(RuntimeError, match="may only contain letters, digits"):
        plan_loop_file_target(filesystems, "/var/lib/docker", image_file=image_file)


def test_source_disk_is_local_walks_every_ancestor():
    gib = 1024**3
    lvm = BlockDevice(path="/dev/mapper/vg-data", name="vg-data", kernel_name="dm-0", type="lvm", size_bytes=2000 * gib,
                      fstype="ext4", mountpoints=["/data"], parent_kernel_name="sdb1", model=None, serial=None)
    part = BlockDevice(path="/dev/sdb1", name="sdb1", kernel_name="sdb1", type="part", size_bytes=2000 * gib, fstype="LVM2_member",
                       mountpoints=[], parent_kernel_name="sdb", model=None, serial=None, children=[lvm])
    usb = BlockDevice(path="/dev/sdb", name="sdb", kernel_name="sdb", type="disk", size_bytes=2000 * gib, fstype=None,
                      mountpoints=[], parent_kernel_name=None, model=None, serial=None, transport="usb", children=[part])
    nvme_part = BlockDevice(path="/dev/nvme0n1p2", name="nvme0n1p2", kernel_name="nvme0n1p2", type="part", size_bytes=500 * gib,
                            fstype="ext4", mountpoints=["/"], parent_kernel_name="nvme0n1", model=None, serial=None)
    nvme = BlockDevice(path="/dev/nvme0n1", name="nvme0n1", kernel_name="nvme0n1", type="disk", size_bytes=500 * gib, fstype=None,
                       mountpoints=[], parent_kernel_name=None, model=None, serial=None, transport="nvme", children=[nvme_part])

    assert _source_disk_is_local("/dev/mapper/vg-data", [usb, nvme]) is False
    assert _source_disk_is_local("/dev/sdb1", [usb, nvme]) is False
    assert _source_disk_is_local("/dev/nvme0n1p2", [usb, nvme]) is True


@pytest.mark.parametrize("first_parent", ["sata", "usb"])
def test_source_disk_is_local_walks_every_parent_of_a_multi_disk_volume(first_parent):
    # lsblk lists the LV under each physical volume; a USB member makes it non-local whichever listing comes first
    lv_under_sata = _block("/dev/mapper/vg-data", "dm-0", "lvm", parent="sda1")
    lv_under_usb = _block("/dev/mapper/vg-data", "dm-0", "lvm", parent="sdb1")
    sata = _block("/dev/sda", "sda", "disk", transport="sata", children=[_block("/dev/sda1", "sda1", "part", parent="sda", children=[lv_under_sata])])
    usb = _block("/dev/sdb", "sdb", "disk", transport="usb", children=[_block("/dev/sdb1", "sdb1", "part", parent="sdb", children=[lv_under_usb])])
    devices = [sata, usb] if first_parent == "sata" else [usb, sata]

    assert _source_disk_is_local("/dev/mapper/vg-data", devices) is False
    assert _source_disk_is_local("/dev/dm-0", devices) is False


@pytest.mark.parametrize(
    "source, local",
    [("/dev/dm-0", False), ("/dev/mapper/vg-data", False), ("/dev/sdd1", False), ("/dev/sdd", False), ("tank/root", True), ("/dev/nvme0n1p2", True)],
)
def test_source_disk_is_local_matches_kernel_names_and_distrusts_unlisted_dev_paths(source, local):
    usb = _block("/dev/sdb", "sdb", "disk", transport="usb", children=[_block("/dev/mapper/vg-data", "dm-0", "lvm", parent="sdb")])
    nvme = _block("/dev/nvme0n1", "nvme0n1", "disk", transport="nvme", children=[_block("/dev/nvme0n1p2", "nvme0n1p2", "part", parent="nvme0n1")])

    assert _source_disk_is_local(source, [usb, nvme]) is local


def test_plan_loop_file_target_leaves_var_lib_when_var_is_its_own_filesystem():
    filesystems = [_filesystem("/", 800, size_gib=1000), _filesystem("/var", 120, size_gib=200, source="/dev/nvme0n1p3")]

    plan = plan_loop_file_target(filesystems, "/var/lib/docker")

    assert plan.resolved_target == "/lium-docker.xfs"
    assert plan.loop_file_mountpoint == "/"
    assert plan.loop_file_size_bytes == 700 * GIB


def test_plan_loop_file_target_refuses_an_existing_auto_path(monkeypatch):
    monkeypatch.setattr(os.path, "lexists", lambda path: path == "/var/lib/lium-docker.xfs")

    with pytest.raises(RuntimeError, match="/var/lib/lium-docker.xfs already exists"):
        plan_loop_file_target([_filesystem("/", 300)], "/var/lib/docker")


def test_load_mount_info_asks_findmnt_for_canonical_sources():
    # a mount made through /dev/disk/by-id/... must read as the same device as its later remount, which mount
    # canonicalises; tags (UUID=, LABEL=) are evaluated to devices for the same reason
    seen = []

    def runner(args, check=True, capture=True):
        seen.append(args)
        return CommandResult(args, json.dumps({"filesystems": [
            {"target": "/var/lib/docker", "source": "/dev/sdc1", "fstype": "ext4", "options": "rw,relatime"}
        ]}), "", 0)

    mount = storage.load_mount_info(runner, "/var/lib/docker")

    assert seen == [["findmnt", "--json", "--canonicalize", "--evaluate", "--target", "/var/lib/docker"]]
    assert mount == MountInfo(target="/var/lib/docker", source="/dev/sdc1", fstype="ext4", options=["rw", "relatime"])


def test_free_region_read_runs_parted_in_script_mode():
    # ticket-1262: without -s parted stopped to ask on a provider's VM disk and the check hung 20+ min
    seen = []

    def runner(args, check=True, capture=True):
        seen.append(args)
        return CommandResult(args, "BYT;\n", "", 0)

    inspect_free_regions(runner, "/dev/nvme3n1")
    assert seen == [["parted", "-s", "-m", "/dev/nvme3n1", "unit", "B", "print", "free"]]


def test_a_disk_without_a_dev_node_is_left_out(monkeypatch):
    # a container's lsblk lists the host's disks, but their /dev nodes are not there
    runner = _lsblk([_dev("nvme0n1", "disk", [_dev("nvme0n1p1", "part", pkname="nvme0n1")]), _dev("sda", "disk")])
    monkeypatch.setattr(storage.os.path, "exists", lambda path: path == "/dev/sda")
    assert [d.path for d in storage.load_block_devices(runner)] == ["/dev/sda"]


def test_new_partition_is_read_after_udev_has_processed_it(monkeypatch):
    # udev publishes the new partition only after its add event is processed; settle waits for that
    commands: list[list[str]] = []
    settled = {"done": False}

    def runner(args, check=True, capture=True):
        commands.append(args)
        if args == ["udevadm", "settle"]:
            settled["done"] = True
        return CommandResult(args, "", "", 0)

    monkeypatch.setattr(gpu_splitting, "run_command", runner)
    monkeypatch.setattr(
        gpu_splitting, "_partition_paths_for_disk", lambda *_: {"/dev/vdd1"} if settled["done"] else set()
    )
    target = TargetPlan(
        selection_mode="explicit",
        requested_device="/dev/vdd",
        resolved_target="/dev/vdd",
        parent_disk="/dev/vdd",
        classification="blank_disk",
        needs_partition_creation=True,
        needs_format=True,
        existing_fs_type=None,
        selection_reason="Selected explicit blank disk",
        needs_new_gpt=True,
    )
    plan = type("Plan", (), {"target": target})()

    assert gpu_splitting._prepare_partition(plan, set()) == "/dev/vdd1"
    assert commands.index(["partprobe", "/dev/vdd"]) < commands.index(["udevadm", "settle"])


@pytest.mark.parametrize("settle_code", [1, 2])
def test_a_failed_udev_settle_stops_before_the_partition_is_used(monkeypatch, settle_code):
    # exit 1 is a settle timeout, 2 any other error: the partition is not known to be ready, so nothing goes on
    commands: list[list[str]] = []

    def runner(args, check=True, capture=True):
        commands.append(args)
        code = settle_code if args == ["udevadm", "settle"] else 0
        if check and code:
            raise RuntimeError(f"Command failed ({code}): {' '.join(args)}")
        return CommandResult(args, "", "", code)

    monkeypatch.setattr(gpu_splitting, "run_command", runner)
    monkeypatch.setattr(gpu_splitting, "_partition_paths_for_disk", lambda *_: {"/dev/vdd1"})
    target = TargetPlan(
        selection_mode="explicit",
        requested_device="/dev/vdd",
        resolved_target="/dev/vdd",
        parent_disk="/dev/vdd",
        classification="blank_disk",
        needs_partition_creation=True,
        needs_format=True,
        existing_fs_type=None,
        selection_reason="Selected explicit blank disk",
        needs_new_gpt=True,
    )
    plan = type("Plan", (), {"target": target})()

    with pytest.raises(RuntimeError, match="udevadm settle"):
        gpu_splitting._prepare_partition(plan, set())
    assert commands[-1] == ["udevadm", "settle"]
    assert target.created_partition_path is None
