"""Storage inspection and target planning helpers."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Callable, Optional

from .models import BlockDevice, CandidateEvaluation, CommandResult, MountedFilesystem, MountInfo, TargetPlan

Runner = Callable[[list[str], bool, bool], CommandResult]

# a few GPU images fill a smaller disk, and then the host stalls exactly as it would without the limit
MIN_TARGET_BYTES = 100 * 1024**3
# VerifyX refuses a node with under 100 GiB free, measured after the node images are pulled (executor, runner,
# validator preflight, the GPU's default rental image: 25 GiB with their volumes on 29 Dec 2026). A 150 GB disk, the
# least the docs name, passes. On 7 Oct 2026 a 100 GB disk passed every earlier check and failed only at step 6.
NODE_FREE_DISK_GIB = 100
NODE_IMAGES_GIB = 30
# the validator pays no idle incentive to a node whose total disk is under this many times its total GPU VRAM
MIN_DISK_TO_VRAM_RATE = 1.5
# what mkfs.xfs keeps for its log and metadata, so statfs reports less than the file's size
XFS_OVERHEAD_FIXED_BYTES = 1024**3
XFS_OVERHEAD_FRACTION = 0.01
# Docker storage must outlive a cable pull or a network blip
NON_LOCAL_TRANSPORTS = {"usb", "iscsi", "fc", "mmc"}
# fstab names the filesystem's UUID, so the volume may come back under another name after a reboot
RAID_DEVICE = "/dev/md/lium-docker"
# filesystems that may hold the XFS image file: local ones on a block device, never network or overlay;
# never btrfs or zfs, where copy-on-write makes posix_fallocate reserve no blocks
LOOP_FILE_HOST_FSTYPES = {"ext2", "ext3", "ext4", "xfs", "f2fs"}
# the host keeps this much outside the image file for the OS, logs and apt
LOOP_FILE_RESERVE_FRACTION = 0.10
LOOP_FILE_MIN_RESERVE_BYTES = 20 * 1024**3
LOOP_FILE_NAME = "lium-docker.xfs"
# the path is written into fstab and a udev rule, and the udev rule is parsed as a quoted string
IMAGE_FILE_PATH_PATTERN = re.compile(r"/[A-Za-z0-9_./-]+")


class NoSafeTargetError(RuntimeError):
    """No blank disk or empty partition to format; the caller may fall back to an XFS image file."""


def run_json_command(runner: Runner, args: list[str]) -> dict:
    """Run a JSON-emitting command through the injected runner.

    Typical commands passed here:

    - `lsblk --json --bytes ...`
    - `findmnt --json --canonicalize --evaluate --target /`
    - `findmnt --json --canonicalize --evaluate --target /var/lib/docker`

    Keeping JSON parsing here avoids repeating the same decode/error handling in
    the storage-inspection helpers.
    """
    result = runner(args, True, True)
    try:
        return json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from {' '.join(args)}: {exc}") from exc


def _to_size_bytes(raw: str | int | None) -> int:
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw))
    except ValueError:
        return 0


def _normalize_mountpoints(item: dict) -> list[str]:
    mountpoints = item.get("mountpoints")
    if isinstance(mountpoints, list):
        return [value for value in mountpoints if value]
    mountpoint = item.get("mountpoint")
    return [mountpoint] if mountpoint else []


def _build_block_device(item: dict) -> BlockDevice:
    children = [_build_block_device(child) for child in item.get("children", [])]
    return BlockDevice(
        path=item.get("path") or f"/dev/{item.get('name')}",
        name=item.get("name", ""),
        kernel_name=item.get("kname") or item.get("name", ""),
        type=item.get("type", ""),
        size_bytes=_to_size_bytes(item.get("size")),
        fstype=item.get("fstype"),
        mountpoints=_normalize_mountpoints(item),
        parent_kernel_name=item.get("pkname"),
        model=item.get("model"),
        serial=item.get("serial"),
        is_removable=bool(item.get("rm")),
        transport=item.get("tran"),
        children=children,
    )


def _device_node_exists(device: BlockDevice) -> bool:
    return os.path.exists(device.path) or os.path.exists(f"/dev/{device.kernel_name}")


def load_block_devices(runner: Runner) -> list[BlockDevice]:
    """Load block device inventory from `lsblk`.

    Command run:

    - `lsblk --json --bytes -o NAME,KNAME,PATH,TYPE,SIZE,FSTYPE,FSAVAIL,FSUSE%,MOUNTPOINTS,PKNAME,MODEL,SERIAL,RM,TRAN`

    The result preserves tree structure so callers can reason about both whole
    disks and their child partitions. A disk whose /dev node does not exist is
    left out.
    """
    data = run_json_command(
        runner,
        [
            "lsblk",
            "--json",
            "--bytes",
            "-o",
            "NAME,KNAME,PATH,TYPE,SIZE,FSTYPE,FSAVAIL,FSUSE%,MOUNTPOINTS,PKNAME,MODEL,SERIAL,RM,TRAN",
        ],
    )
    devices = [_build_block_device(item) for item in data.get("blockdevices", [])]
    # a container's lsblk lists the host's disks without their /dev nodes: nothing there can be inspected or used
    devices = [d for d in devices if _device_node_exists(d)]
    for disk in devices:
        family = flatten_devices([disk])
        paths = frozenset({d.path for d in family} | {f"/dev/{d.kernel_name}" for d in family})
        mounted = any(d.mountpoints for d in family)
        for d in family:
            d.family_paths, d.family_mounted = paths, mounted
            if d.type == "part":  # lsblk names the transport on the disk only
                d.is_removable, d.transport = d.is_removable or disk.is_removable, d.transport or disk.transport
    return devices


def flatten_devices(devices: list[BlockDevice]) -> list[BlockDevice]:
    """Flatten nested block devices."""
    flattened: list[BlockDevice] = []
    for device in devices:
        flattened.append(device)
        flattened.extend(flatten_devices(device.children))
    return flattened


def load_mount_info(runner: Runner, target: str) -> MountInfo:
    """Read mount metadata for a path or mountpoint.

    Command run:

    - `findmnt --json --canonicalize --evaluate --target <target>`

    We use this for `/`, `/var/lib/docker`, and the temporary validation
    mountpoint so later safety checks can compare device sources, filesystems,
    and mount options such as project quota (`pquota`/`prjquota`). Sources come
    back canonical (`/dev/sdc1`, not `/dev/disk/by-id/...` or `UUID=`): the
    rollback compares the snapshot with what `mount` later reports.
    """
    data = run_json_command(runner, ["findmnt", "--json", "--canonicalize", "--evaluate", "--target", target])
    filesystems = data.get("filesystems") or []
    if not filesystems:
        raise RuntimeError(f"Unable to determine mount info for {target}")
    item = filesystems[0]
    options = str(item.get("options", "")).split(",") if item.get("options") else []
    return MountInfo(
        target=item.get("target", target),
        source=item.get("source", ""),
        fstype=item.get("fstype", ""),
        options=[value for value in options if value],
    )


def has_project_quota_option(options: list[str]) -> bool:
    """Return true when mount options include XFS project quota.

    We treat both `pquota` and `prjquota` as valid aliases because kernels and
    tools may report either form.
    """
    for option in options:
        key = option.split("=", 1)[0].strip().lower()
        if key in {"pquota", "prjquota"}:
            return True
    return False


def get_device_by_path(devices: list[BlockDevice], path: str) -> Optional[BlockDevice]:
    """Return device matching its canonical path."""
    for device in flatten_devices(devices):
        if device.path == path:
            return device
    return None


def _root_disk_name(root_source: str) -> str:
    name = os.path.basename(root_source)
    if name.startswith("nvme") and "p" in name:
        return name.rsplit("p", 1)[0]
    if name[-1:].isdigit():
        return name.rstrip("0123456789")
    return name


def _mount_device(source: str) -> str:
    """`/dev/sda2[/@]` (a btrfs subvolume) -> `/dev/sda2`."""
    return source.split("[", 1)[0]


SINGLE_DISK_DOC_URL = "https://docs.lium.io/providers/nodes/docker-storage#single-disk-hosts"
IMAGE_STORE_DOC_URL = "https://docs.lium.io/providers/nodes/docker-storage#turn-off-the-containerd-image-store"
SINGLE_DISK_HINT = (
    "On a single-disk host, reinstall the OS with one root partition over the whole disk "
    f"(no separate Docker partition, no unallocated space): {SINGLE_DISK_DOC_URL}"
)


def on_same_disk(source_a: str, source_b: str) -> bool:
    """True when two mount sources are partitions of one disk (`/dev/nvme0n1p2`, `/dev/nvme0n1p3`)."""
    return _root_disk_name(_mount_device(source_a)) == _root_disk_name(_mount_device(source_b))


def _is_protected_device(device: BlockDevice, root_mount: MountInfo, docker_mount: MountInfo) -> bool:
    root_source = _mount_device(root_mount.source)
    docker_source = _mount_device(docker_mount.source)
    if device.path in {root_source, docker_source}:
        return True
    # An LVM or md root (/dev/mapper/vg-root, /dev/md0) names no disk: protect every disk whose tree holds it.
    if {root_source, docker_source, os.path.realpath(root_source), os.path.realpath(docker_source)} & device.family_paths:
        return True

    parent_name = device.parent_kernel_name or device.kernel_name
    protected_names = {_root_disk_name(root_source)}
    if docker_source.startswith("/dev/"):
        protected_names.add(_root_disk_name(docker_source))
    return parent_name in protected_names


def _is_compliant_xfs(runner: Runner, path: str) -> bool:
    """Check whether a partition reports `ftype=1` in XFS metadata.

    Command run:

    - `xfs_info <path>`
    """
    result = runner(["xfs_info", path], False, True)
    text = (result.stdout or "") + (result.stderr or "")
    return "ftype=1" in text


def _partition_appears_to_contain_live_data(runner: Runner, path: str) -> tuple[bool, str]:
    """Read-only probe for obviously non-empty reusable XFS partitions.

    Commands run:

    - `mount -o ro,nouuid <path> <tempdir>`
    - `umount <tempdir>`

    The mount is read-only and temporary. If we cannot safely inspect the
    filesystem or if the mount contains any entries, we treat the partition as
    unsafe to reuse automatically.
    """
    with tempfile.TemporaryDirectory(prefix="lium-gpu-splitting-inspect-", dir="/tmp") as mount_dir:
        mount_result = runner(["mount", "-o", "ro,nouuid", path, mount_dir], False, True)
        if mount_result.returncode != 0:
            return True, "unable to inspect existing filesystem safely"
        try:
            entries = sorted(entry.name for entry in os.scandir(mount_dir))
        finally:
            runner(["umount", mount_dir], False, True)

    meaningful_entries = [entry for entry in entries if entry not in {".", ".."}]
    if meaningful_entries:
        preview = ", ".join(meaningful_entries[:3])
        return True, f"existing filesystem is not empty ({preview})"
    return False, "existing XFS filesystem is empty"


def _parse_parted_free_regions(stdout: str) -> list[tuple[int, int]]:
    free_regions: list[tuple[int, int]] = []
    for line in stdout.splitlines():
        if not line or line.startswith("BYT;"):
            continue
        parts = [part.strip() for part in line.split(":")]
        if len(parts) < 5 or parts[4] != "free":
            continue
        try:
            start = int(parts[1].rstrip("B"))
            end = int(parts[2].rstrip("B"))
        except ValueError:
            continue
        if end > start:
            free_regions.append((start, end))
    return free_regions


def inspect_free_regions(runner: Runner, disk_path: str) -> list[tuple[int, int]]:
    """Inspect free-space regions on a whole disk.

    Command run:

    - `parted -s -m <disk> unit B print free`

    The machine-readable `-m` output is parsed into `(start, end)` byte ranges
    so target selection can allow only the simple case of one unambiguous free
    region.
    """
    # -s: without script mode parted stops to ask (a GPT it reads as damaged, a VM disk) and the check hung on it
    result = runner(["parted", "-s", "-m", disk_path, "unit", "B", "print", "free"], False, True)
    if result.returncode != 0:
        return []
    return _parse_parted_free_regions(result.stdout or "")


def _classify_partition(
    runner: Runner,
    device: BlockDevice,
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> tuple[str, bool]:
    if _is_protected_device(device, root_mount, docker_mount):
        return "protected_root_or_docker", False
    if device.mountpoints:
        return "unsupported_or_ambiguous", False
    if not device.fstype:
        return "unused_partition_no_fs", True
    if device.fstype == "xfs" and _is_compliant_xfs(runner, device.path):
        contains_data, _ = _partition_appears_to_contain_live_data(runner, device.path)
        if contains_data:
            return "unsupported_or_ambiguous", False
        return "unused_partition_xfs_compliant", True
    return "partition_existing_fs_reject", False


def _classify_disk(
    runner: Runner,
    device: BlockDevice,
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> tuple[str, bool, dict[str, Optional[int]]]:
    extra: dict[str, Optional[int]] = {"start": None, "end": None}
    if _is_protected_device(device, root_mount, docker_mount):
        return "protected_root_or_docker", False, extra
    if not device.children and not device.fstype and not device.mountpoints:
        return "blank_whole_disk", True, extra

    if device.family_mounted:
        return "unsupported_or_ambiguous", False, extra

    free_regions = inspect_free_regions(runner, device.path)
    if len(free_regions) == 1:
        start, end = free_regions[0]
        extra["start"] = start
        extra["end"] = end
        return "whole_disk_with_free_space", True, extra
    if len(free_regions) > 1:
        return "unsupported_or_ambiguous", False, extra
    return "unsupported_or_ambiguous", False, extra


def classify_target(
    runner: Runner,
    device: BlockDevice,
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> tuple[str, bool, dict[str, Optional[int]]]:
    """Classify one device into a setup-safe target type.

    This function does not launch commands on its own; it delegates to:

    - `_classify_partition(...)`, which may call `xfs_info` and temporary
      read-only `mount`/`umount`
    - `_classify_disk(...)`, which may call `parted -s -m ... print free`

    The return value is the core policy decision used by both `check` and
    `setup`.
    """
    if device.type == "part":
        classification, allowed = _classify_partition(runner, device, root_mount, docker_mount)
        return classification, allowed, {"start": None, "end": None}
    if device.type == "disk":
        return _classify_disk(runner, device, root_mount, docker_mount)
    return "unsupported_or_ambiguous", False, {"start": None, "end": None}


def _setup_refuses(device: BlockDevice, region: dict[str, Optional[int]]) -> Optional[str]:
    """Why setup would refuse a safe disk: offering it (a VM's floppy, a USB stick) would hide the image file."""
    if device.is_removable:
        return "removable disk"
    if (device.transport or "").lower() in NON_LOCAL_TRANSPORTS:  # most USB disks report RM=0
        return f"attached over {device.transport}, not a local disk"
    start, end = region["start"], region["end"]
    size = end - start if start is not None and end is not None else device.size_bytes
    if size < MIN_TARGET_BYTES:
        return f"smaller than {MIN_TARGET_BYTES // 1024**3} GiB"
    return None


def explain_classification(
    runner: Runner,
    device: BlockDevice,
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> CandidateEvaluation:
    """Return a user-facing explanation for one candidate device.

    This wraps `classify_target(...)` and, for unmounted XFS partitions, may run
    the same read-only data probe (`mount -o ro,nouuid ...`, then `umount`) so
    the `check` command can explain why a candidate was rejected instead of just
    printing a generic classification label.
    """
    classification, allowed, region = classify_target(runner, device, root_mount, docker_mount)
    details = classification
    if device.type == "part" and device.fstype == "xfs" and not device.mountpoints:
        contains_data, data_reason = _partition_appears_to_contain_live_data(runner, device.path)
        if contains_data:
            details = data_reason
    if classification == "protected_root_or_docker":
        details = "protected root or active Docker backing device"
    elif classification == "unused_partition_xfs_compliant":
        details = "empty XFS partition with ftype=1"
    elif classification == "unused_partition_no_fs":
        details = "unmounted partition without a filesystem"
    elif classification == "blank_whole_disk":
        details = "blank whole disk"
    elif classification == "whole_disk_with_free_space":
        details = "whole disk with one unambiguous free-space region"
    elif classification == "partition_existing_fs_reject":
        details = "existing non-XFS filesystem"
    elif classification == "unsupported_or_ambiguous" and device.is_removable:
        details = "removable or ambiguous device"
    elif classification == "unsupported_or_ambiguous" and device.type == "disk" and device.family_mounted:
        details = "a partition on it is mounted"
    if allowed and (refusal := _setup_refuses(device, region)):
        allowed, details = False, refusal
    return CandidateEvaluation(
        path=device.path,
        device_type=device.type,
        classification=classification,
        allowed=allowed,
        details=details,
    )


def evaluate_candidates(
    runner: Runner,
    devices: list[BlockDevice],
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> list[CandidateEvaluation]:
    """Evaluate all disk and partition candidates for `check`.

    No commands are launched directly here; each row delegates to
    `explain_classification(...)`, which in turn may invoke `parted`,
    `xfs_info`, or temporary read-only mount probes depending on device type.
    """
    evaluations = []
    for device in sorted(flatten_devices(devices), key=lambda item: item.path):
        if device.type not in {"disk", "part"}:
            continue
        if device.type == "loop":
            continue
        evaluations.append(explain_classification(runner, device, root_mount, docker_mount))
    return evaluations


def resolve_explicit_target(
    runner: Runner,
    devices: list[BlockDevice],
    root_mount: MountInfo,
    docker_mount: MountInfo,
    requested_device: str,
) -> TargetPlan:
    """Validate an operator-supplied `--device` without auto-fallback.

    Commands are delegated through `classify_target(...)`, which may run:

    - `parted -s -m <disk> unit B print free`
    - `xfs_info <partition>`
    - `mount -o ro,nouuid <partition> <tempdir>`
    - `umount <tempdir>`

    If the explicit device is unsafe, we fail immediately instead of choosing a
    different target behind the operator's back.
    """
    resolved = str(Path(requested_device).resolve(strict=True))
    if not resolved.startswith("/dev/"):
        raise RuntimeError(f"{requested_device} does not resolve to a device path under /dev")
    device = get_device_by_path(devices, resolved)
    if device is None:
        raise RuntimeError(f"Device not found in lsblk inventory: {resolved}")
    if device.type == "loop":
        raise RuntimeError(f"Loop devices are not supported: {resolved}")
    if "/dm-" in resolved or resolved.startswith("/dev/mapper/"):
        raise RuntimeError(f"Device-mapper targets are not supported in v1: {resolved}")

    classification, allowed, extra = classify_target(runner, device, root_mount, docker_mount)
    if not allowed:
        raise RuntimeError(f"Unsafe or unsupported device {resolved}: {classification}")

    return TargetPlan(
        selection_mode="explicit",
        requested_device=requested_device,
        resolved_target=resolved,
        parent_disk=_parent_disk_path(devices, device),
        classification=classification,
        needs_partition_creation=classification in {"blank_whole_disk", "whole_disk_with_free_space"},
        needs_format=classification in {"blank_whole_disk", "whole_disk_with_free_space", "unused_partition_no_fs"},
        existing_fs_type=device.fstype,
        selection_reason="Validated explicit device selection",
        needs_new_gpt=classification == "blank_whole_disk",
        free_region_start_bytes=extra.get("start"),
        free_region_end_bytes=extra.get("end"),
    )


def _parent_disk_path(devices: list[BlockDevice], device: BlockDevice) -> str:
    if device.type == "disk":
        return device.path
    if not device.parent_kernel_name:
        return device.path
    for item in flatten_devices(devices):
        if item.kernel_name == device.parent_kernel_name and item.type == "disk":
            return item.path
    return device.path


def joinable_disks(blank_disks: list[BlockDevice]) -> list[str]:
    """The disks of one size to join into one volume (RAID0): the size with the most space in all, two disks or more."""
    by_size: dict[int, dict[str, str]] = {}
    # path order: the menu and the planner list the disks differently and must break a tie alike
    for disk in sorted(blank_disks, key=lambda d: d.path):
        if (
            disk.size_bytes < MIN_TARGET_BYTES
            or disk.is_removable
            or (disk.transport or "").lower() in NON_LOCAL_TRANSPORTS
        ):
            continue
        # a drive seen twice (two paths, two namespaces) shows one serial and must not be joined with itself
        by_size.setdefault(disk.size_bytes, {}).setdefault(disk.serial or disk.path, disk.path)
    sizes = (size for size, disks in by_size.items() if len(disks) >= 2)
    size = max(sizes, key=lambda s: s * len(by_size[s]), default=None)
    return sorted(by_size[size].values()) if size is not None else []


def auto_select_target(
    runner: Runner,
    devices: list[BlockDevice],
    root_mount: MountInfo,
    docker_mount: MountInfo,
) -> TargetPlan:
    """Select one safe device automatically or fail closed.

    This function does not issue commands directly; it repeatedly delegates to
    `classify_target(...)` for each disk/partition, so the effective inspection
    command set is:

    - `parted -s -m <disk> unit B print free`
    - `xfs_info <partition>`
    - `mount -o ro,nouuid <partition> <tempdir>`
    - `umount <tempdir>`

    Auto-selection is intentionally conservative:

    - prefer blank whole disks, joined when there are several of one size
    - then disks with exactly one free region
    - then empty partitions
    - then empty compliant XFS partitions
    - fail when multiple equally safe candidates exist
    """
    priorities = {
        "blank_whole_disk": 0,
        "whole_disk_with_free_space": 1,
        "unused_partition_no_fs": 2,
        "unused_partition_xfs_compliant": 3,
    }
    candidates: dict[int, list[TargetPlan]] = {value: [] for value in priorities.values()}

    for device in flatten_devices(devices):
        if device.type not in {"disk", "part"}:
            continue
        if device.type == "loop":
            continue
        classification, allowed, extra = classify_target(runner, device, root_mount, docker_mount)
        if not allowed or classification not in priorities or _setup_refuses(device, extra):
            continue
        target = TargetPlan(
            selection_mode="auto",
            requested_device=None,
            resolved_target=device.path,
            parent_disk=_parent_disk_path(devices, device),
            classification=classification,
            needs_partition_creation=classification in {"blank_whole_disk", "whole_disk_with_free_space"},
            needs_format=classification in {"blank_whole_disk", "whole_disk_with_free_space", "unused_partition_no_fs"},
            existing_fs_type=device.fstype,
            selection_reason=f"Auto-selected {classification}",
            needs_new_gpt=classification == "blank_whole_disk",
            free_region_start_bytes=extra.get("start"),
            free_region_end_bytes=extra.get("end"),
        )
        candidates[priorities[classification]].append(target)

    for priority in sorted(candidates):
        items = candidates[priority]
        if not items:
            continue
        if len(items) > 1:
            disks = [get_device_by_path(devices, item.resolved_target) for item in items]
            joined = joinable_disks(disks) if priority == priorities["blank_whole_disk"] else []
            if not joined:
                raise RuntimeError("Multiple equally safe storage targets were found; rerun with --device")
            return TargetPlan(
                selection_mode="auto",
                requested_device=None,
                resolved_target=RAID_DEVICE,
                parent_disk=RAID_DEVICE,
                classification="raid0",
                needs_partition_creation=False,
                needs_format=True,
                existing_fs_type=None,
                selection_reason=f"{len(joined)} blank disks of one size",
                raid_disks=joined,
            )
        return items[0]

    raise NoSafeTargetError("No safe storage target found; rerun with --device or attach additional storage")


def load_mounted_filesystems(runner: Runner, devices: list[BlockDevice]) -> list[MountedFilesystem]:
    """List the real mounted filesystems and mark the local ones that could hold the XFS image file.

    Commands run:

    - `findmnt --json --bytes --list --real -o TARGET,SOURCE,FSTYPE,SIZE,AVAIL`
    - `findmnt --fstab --json --list -o TARGET`

    Network, overlay and pseudo filesystems are not local by type; removable disks and
    disks attached over USB/iSCSI by their lsblk entry.
    """
    data = run_json_command(
        runner, ["findmnt", "--json", "--bytes", "--list", "--real", "-o", "TARGET,SOURCE,FSTYPE,SIZE,AVAIL"]
    )
    boot_targets = _fstab_targets(runner) | {"/"}
    filesystems = []
    for item in data.get("filesystems") or []:
        fstype = str(item.get("fstype") or "")
        source = str(item.get("source") or "")
        filesystems.append(
            MountedFilesystem(
                target=str(item.get("target") or ""),
                source=source,
                fstype=fstype,
                size_bytes=_to_size_bytes(item.get("size")),
                avail_bytes=_to_size_bytes(item.get("avail")),
                local=fstype in LOOP_FILE_HOST_FSTYPES and _source_disk_is_local(source, devices),
                mounted_at_boot=_normalized_mountpoint(str(item.get("target") or "")) in boot_targets,
            )
        )
    return filesystems


def _fstab_targets(runner: Runner) -> set[str]:
    # findmnt exits 1 with no output when fstab lists nothing
    found = runner(["findmnt", "--fstab", "--json", "--list", "-o", "TARGET"], False, True)
    if found.returncode != 0 or not found.stdout.strip():
        return set()
    try:
        entries = json.loads(found.stdout).get("filesystems") or []
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from findmnt --fstab: {exc}") from exc
    return {_normalized_mountpoint(str(entry.get("target") or "")) for entry in entries}


def _normalized_mountpoint(target: str) -> str:
    return target.rstrip("/") or "/"


def _source_disk_is_local(source: str, devices: list[BlockDevice]) -> bool:
    # every ancestor counts: a USB disk stays a USB disk under a partition, LVM or md; lsblk lists a device with
    # several parents once per parent, so the parents are collected from every listing and all of them walked
    source = _mount_device(source)
    listings = flatten_devices(devices)
    by_kernel_name = {item.kernel_name: item for item in listings}
    parents: dict[str, set[str]] = {}
    for item in listings:
        if item.parent_kernel_name:
            parents.setdefault(item.kernel_name, set()).add(item.parent_kernel_name)
    start = next((item for item in listings if source in {item.path, f"/dev/{item.kernel_name}"}), None)
    if start is None:
        # bind sources name no lsblk device; the filesystem type allowlist is the gate for those.
        # A /dev path lsblk does not list is not known to be local
        return not source.startswith("/dev/")
    pending, seen = [start.kernel_name], set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        item = by_kernel_name.get(name)
        if item is None:
            continue
        if item.is_removable or (item.transport or "").lower() in NON_LOCAL_TRANSPORTS:
            return False
        pending.extend(parents.get(name, ()))
    return True


def _filesystem_holding(path: str, filesystems: list[MountedFilesystem]) -> Optional[MountedFilesystem]:
    holders = [fs for fs in filesystems if path.startswith(fs.target.rstrip("/") + "/")]
    return max(holders, key=lambda fs: len(fs.target), default=None)


def plan_loop_file_target(
    filesystems: list[MountedFilesystem],
    docker_root: str,
    image_file: Optional[str] = None,
    image_size_bytes: Optional[int] = None,
    total_vram_bytes: Optional[int] = None,
    docker_data_bytes: int = 0,
    node_images_present: bool = False,
) -> TargetPlan:
    """Plan an XFS image file on the local filesystem with the most free space, or on the one holding `image_file`.

    No commands are run. The file takes the free space minus a reserve of max(10% of the
    filesystem, 20 GiB) that stays with the host. The plan is refused with the numbers, so the
    operator sees what to free or attach, when the file would keep under the listing floor
    (`node_free_disk_floor_bytes`) free once the current Docker data moves into it, or when its filesystem would fall under
    MIN_DISK_TO_VRAM_RATE times the host's GPU VRAM (when that is known).
    """
    requested = bool(image_file) or image_size_bytes is not None
    if image_file:
        image_file = os.path.abspath(image_file)
        if image_file.startswith(docker_root.rstrip("/") + "/"):
            raise RuntimeError(f"{image_file} is inside {docker_root}, which the file will be mounted over; choose another path")
        holder = _filesystem_holding(image_file, filesystems)
        if holder is None or not holder.local or holder.target == docker_root:
            raise RuntimeError(f"{image_file} is not on a local filesystem that can hold the image file")
        if not holder.mounted_at_boot:
            raise RuntimeError(
                f"{holder.target} has no /etc/fstab entry, so it is not mounted at boot and Docker would not start "
                "after a reboot; add it to fstab or choose another path"
            )
    else:
        # a filesystem mounted by hand is gone after a reboot, and with it the image file Docker's root is mounted from
        candidates = [fs for fs in filesystems if fs.local and fs.mounted_at_boot and fs.target != docker_root]
        if not candidates:
            raise RuntimeError("No local filesystem can hold an XFS image file")
        holder = max(candidates, key=lambda fs: fs.avail_bytes)
        image_file = os.path.join("/var/lib" if holder.target == "/" else holder.target, LOOP_FILE_NAME)
        if _filesystem_holding(image_file, filesystems) is not holder:
            # /var or /var/lib is its own filesystem: a file there would be sized from the wrong one
            image_file = os.path.join(holder.target, LOOP_FILE_NAME)

    if os.path.lexists(image_file):
        raise RuntimeError(f"{image_file} already exists; remove it or choose another path")
    if not IMAGE_FILE_PATH_PATTERN.fullmatch(image_file):
        raise RuntimeError(
            f"{image_file}: the image file path may only contain letters, digits, '_', '-', '.' and '/'; "
            "it is written into fstab and a udev rule"
        )

    reserve = max(int(holder.size_bytes * LOOP_FILE_RESERVE_FRACTION), LOOP_FILE_MIN_RESERVE_BYTES)
    room = holder.avail_bytes - reserve
    size = room if image_size_bytes is None else image_size_bytes
    gib = 1024**3
    what = (
        f"An XFS image file on {holder.target} would get {size // gib} GiB ({holder.avail_bytes // gib} GiB free, "
        f"{reserve // gib} GiB kept for the system)"
    )
    free_floor = node_free_disk_floor_bytes(node_images_present)
    usable_bytes = xfs_usable_estimate_bytes(size)
    try:
        check_planned_loop_file_free_after_restore(what, size, docker_data_bytes, docker_root, free_floor)
        if total_vram_bytes is not None and not disk_total_clears_vram_floor(usable_bytes, total_vram_bytes):
            raise RuntimeError(
                f"{what}, about {usable_bytes // gib} GiB of filesystem after XFS metadata; the validator "
                f"pays no idle incentive for a node whose disk is under {MIN_DISK_TO_VRAM_RATE}x its GPU VRAM "
                f"({round(total_vram_bytes / gib, 1)} GiB here, "
                f"{round(total_vram_bytes / gib, 1) * MIN_DISK_TO_VRAM_RATE:.1f} GiB needed). "
                "Free space, attach a spare disk, or pass --size"
            )
    except RuntimeError as exc:
        if requested or holder.target != "/":
            raise
        # root too small for the file: on one disk, the space is often in another partition or left unallocated
        raise RuntimeError(f"{exc}. {SINGLE_DISK_HINT}") from None
    if size > room:
        raise RuntimeError(
            f"--size {size // gib} GiB does not fit on {holder.target}: {holder.avail_bytes // gib} GiB free minus "
            f"{reserve // gib} GiB kept for the system leaves {room // gib} GiB"
        )
    return TargetPlan(
        selection_mode="explicit" if requested else "auto",
        requested_device=None,
        resolved_target=image_file,
        parent_disk=holder.source,
        classification="loop_file",
        needs_partition_creation=False,
        needs_format=True,
        existing_fs_type=None,
        selection_reason=f"No spare disk or partition; XFS image file on {holder.target}",
        loop_file_mountpoint=holder.target,
        loop_file_size_bytes=size,
        loop_file_reserve_bytes=reserve,
        loop_file_total_vram_bytes=total_vram_bytes,
        loop_file_free_floor_bytes=free_floor,
    )


def xfs_usable_estimate_bytes(size_bytes: int) -> int:
    """What statfs would report as the total of an XFS filesystem made on a file of `size_bytes`."""
    return size_bytes - XFS_OVERHEAD_FIXED_BYTES - int(size_bytes * XFS_OVERHEAD_FRACTION)


def disk_total_clears_vram_floor(disk_total_bytes: int, total_vram_bytes: int) -> bool:
    """The validator's own comparison (lium-io rental_price.py): both sides rounded to 0.1 GiB before the ratio."""
    gib = 1024**3
    return round(total_vram_bytes / gib, 1) * MIN_DISK_TO_VRAM_RATE <= round(disk_total_bytes / gib, 1)


def node_free_disk_floor_bytes(node_images_present: bool) -> int:
    """What the Docker filesystem must keep free for the marketplace listing: NODE_FREE_DISK_GIB, plus the node images
    while `lium mine` still has to pull them (its own free-disk check applies the same rule)."""
    return (NODE_FREE_DISK_GIB + (0 if node_images_present else NODE_IMAGES_GIB)) * 1024**3


def node_images_note(free_floor_bytes: int) -> str:
    """The clause after "lists a node only with 100 GiB free" that says whether the node images are still to come."""
    if free_floor_bytes > NODE_FREE_DISK_GIB * 1024**3:
        return f"after about {NODE_IMAGES_GIB} GiB of node images"
    return "(the node images are already in the Docker data)"


def check_planned_loop_file_free_after_restore(
    what: str, size_bytes: int, docker_data_bytes: int, docker_root: str, free_floor_bytes: int
):
    """Refuse a planned image file that keeps under the listing floor free once the current Docker data is restored into it."""
    gib = 1024**3
    usable_bytes = xfs_usable_estimate_bytes(size_bytes)
    free_after_restore = usable_bytes - docker_data_bytes
    if free_after_restore >= free_floor_bytes:
        return
    raise RuntimeError(
        f"{what} and keep {max(free_after_restore, 0) // gib} GiB free once the {docker_data_bytes // gib} GiB of Docker "
        f"data in {docker_root} move into it (after about {(size_bytes - usable_bytes) // gib} GiB "
        f"of XFS metadata); it needs {free_floor_bytes // gib} GiB free: the file is the disk the node reports, "
        f"and the marketplace lists a node only with {NODE_FREE_DISK_GIB} GiB free {node_images_note(free_floor_bytes)}. "
        "Prune Docker (`docker system prune -a --volumes`), free space, attach a spare disk, or pass --size"
    )
