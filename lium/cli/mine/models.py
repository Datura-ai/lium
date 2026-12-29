"""Typed models for mine command workflows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# written by the loop-file setup: the drop-in mounts the image before Docker, the udev rule turns on direct I/O
# and refuses discard on the loop device (fstrim would otherwise punch holes in the preallocated file)
DOCKER_DROP_IN_PATH = "/etc/systemd/system/docker.service.d/lium-docker-storage.conf"
LOOP_DEVICE_UDEV_RULE_PATH = "/etc/udev/rules.d/99-lium-docker-storage.rules"


@dataclass
class CommandResult:
    """Structured subprocess result."""

    args: list[str]
    stdout: str
    stderr: str
    returncode: int


@dataclass
class BlockDevice:
    """Flattened block device details from lsblk."""

    path: str
    name: str
    kernel_name: str
    type: str
    size_bytes: int
    fstype: Optional[str]
    mountpoints: list[str]
    parent_kernel_name: Optional[str]
    model: Optional[str]
    serial: Optional[str]
    is_removable: bool = False
    transport: Optional[str] = None
    children: list["BlockDevice"] = field(default_factory=list)
    # Every path (and /dev/<kname>) in the tree of the physical disk this device sits on, LVM/md holders included,
    # and whether anything in that tree is mounted: set by load_block_devices.
    family_paths: frozenset = frozenset()
    family_mounted: bool = False


@dataclass
class MountedFilesystem:
    """One real mounted filesystem from findmnt; `local` ones mounted at boot may hold the XFS image file."""

    target: str
    source: str
    fstype: str
    size_bytes: int
    avail_bytes: int
    local: bool
    mounted_at_boot: bool


@dataclass
class MountInfo:
    """Mount information from findmnt."""

    target: str
    source: str
    fstype: str
    options: list[str]


@dataclass
class DockerState:
    """Current Docker storage state."""

    docker_root_dir: str
    storage_driver: Optional[str]
    backing_filesystem: Optional[str]
    supports_d_type: Optional[bool]
    service_running: bool
    docker_info_available: bool
    docker_info_error: Optional[str] = None
    driver_status: dict[str, str] = field(default_factory=dict)
    server_version: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PreflightResult:
    """Host-level requirements and collected facts."""

    os_name: str
    distro_id: Optional[str]
    root_mount: MountInfo
    docker_mount: MountInfo
    docker_state: DockerState
    block_devices: list[BlockDevice]


@dataclass
class TargetPlan:
    """Resolved target device/partition and required changes."""

    selection_mode: str
    requested_device: Optional[str]
    resolved_target: str
    parent_disk: str
    classification: str
    needs_partition_creation: bool
    needs_format: bool
    existing_fs_type: Optional[str]
    selection_reason: str
    # raid0 targets only: the blank disks to join
    raid_disks: list[str] = field(default_factory=list)
    created_partition_path: Optional[str] = None
    needs_new_gpt: bool = False
    free_region_start_bytes: Optional[int] = None
    free_region_end_bytes: Optional[int] = None
    # loop_file targets only: the filesystem holding the image file, the file's size, what the host keeps free
    loop_file_mountpoint: Optional[str] = None
    loop_file_size_bytes: Optional[int] = None
    loop_file_reserve_bytes: Optional[int] = None
    # the GPU VRAM the file was sized against; None when nvidia-smi could not be read
    loop_file_total_vram_bytes: Optional[int] = None
    # what the file must keep free once the Docker data is back: the listing floor, node images included until pulled
    loop_file_free_floor_bytes: Optional[int] = None


@dataclass
class SetupPlan:
    """Full setup plan for GPU splitting."""

    preflight: PreflightResult
    target: TargetPlan
    backup_dir: str
    daemon_json_path: str
    daemon_json_changed: bool
    daemon_json_merged: dict[str, Any]
    fstab_path: str
    fstab_changed: bool
    destructive_actions: list[str]
    drop_in_path: str = DOCKER_DROP_IN_PATH
    udev_rule_path: str = LOOP_DEVICE_UDEV_RULE_PATH


@dataclass
class CandidateEvaluation:
    """Read-only evaluation for a discovered storage candidate."""

    path: str
    device_type: str
    classification: str
    allowed: bool
    details: str


@dataclass
class VerificationCheck:
    """One verification row for verify/setup output."""

    name: str
    passed: bool
    actual: str
    expected: str


@dataclass
class VerificationResult:
    """Aggregate verification result."""

    checks: list[VerificationCheck]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)
