"""Lium SDK - Clean, Unix-style SDK for GPU pod management."""

import codecs
import errno
import functools
import getpass
import hashlib
import ipaddress
import math
import os
import posixpath
import re
import shlex
import socket
import stat
import subprocess
import threading
import time
import uuid
import warnings
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence, Tuple, Union
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import requests

from lium.__about__ import __version__ as fallback_version

from . import detach
from ._ssh_reuse import PooledConnection, close_pool, ssh_reuse_enabled, start_command
from .config import Config
from .exceptions import (
    ClusterNotListedError,
    LiumAuthError,
    LiumBudgetExceededError,
    LiumCardTopUpError,
    LiumChargeOutcomeUnknownError,
    LiumMoveInterruptedError,
    LiumTransferInterruptedError,
    LiumRentOutcomeUnknownError,
    LiumError,
    LiumGpuOperationError,
    LiumHostKeyError,
    LiumNotFoundError,
    LiumInsufficientBalanceError,
    OutputLimitExceeded,
    LiumPermissionError,
    LiumRateLimitError,
    LiumScopeError,
    LiumServerError,
    PodStartError,
    RemoteExecutionError,
)
from .bounded_job import JobResult, run_job
from .jobs import (
    DEFAULT_JOB_DIR,
    _NAME_RE,
    Job,
    build_job_launcher,
    build_port_probe,
    default_job_name,
    job_paths,
    validate_job_name,
)
from .models import (
    BackupConfig,
    BackupLog,
    Cluster,
    ClusterOffer,
    ExecutorInfo,
    GpuClockOutcome,
    GpuClockResult,
    GpuResetOutcome,
    GpuResetResult,
    GpuStats,
    JobQuote,
    PodInfo,
    RentResult,
    RestoreLog,
    SPOT_OFFER_SUFFIX,
    SSHKey,
    Template,
    VolumeInfo,
)
from .ssh_key_cache import fingerprint, load_cache, save_cache
from .utils import (
    MAX_REDIRECTS,
    extract_gpu_type,
    generate_huid,
    gpu_name_matches,
    logger,
    parse_api_timestamp,
    request_same_origin,
    spend_cap_deadline,
    TRANSIENT_ERRORS,
    with_retry,
)
from .api_keys import ApiKeysClient, UNSET
from .workspaces import WorkspacesClient, acts_elsewhere, has_workspace_key, no_saved_id


TRANSFER_OUTCOME_UNKNOWN_HINT = (
    "Do not send it again, with this key or a new one: a late commit can still land. Check transfer history on the "
    "Billing page of the account that owns the billing key; if the transfer is not there, contact support with the "
    "idempotency key."
)


def _transfer_outcome_unknown(key: str, exc: Exception) -> LiumChargeOutcomeUnknownError:
    return LiumChargeOutcomeUnknownError(
        "The transfer may or may not have happened: its answer was lost or not recorded. Do not repeat it; check the "
        "Billing page and contact support with the idempotency_key.",
        idempotency_key=key,
        code="transfer_outcome_unknown",
        hint=TRANSFER_OUTCOME_UNKNOWN_HINT,
        request_id=getattr(exc, "request_id", None),
    )


# The backend feature `Lium.rent` looks for on GET /version before using POST /executors/rent-by-spec.
RENT_BY_SPEC = "rent_by_spec"
# The backend feature that says GET /pods/{id}/record is served (lium-platform#1204).
RUN_RECORD = "run_record"
# The backend feature that takes a build-context upload (POST /build-contexts) for a custom-Dockerfile rent.
BUILD_CONTEXT = "build_context"
# Advertised by a backend whose rent, rent-by-spec and cluster rent honour Idempotency-Key, so a rent
# whose response was lost can be resent with the same key without renting twice.
RENT_IDEMPOTENCY = "rent_idempotency"
# A confirmed-only caller gets one same-key resend, so it waits out a rent slower than the 30 s request
# timeout first: a resend while the first call still runs is only answered idempotency_in_progress.
RENT_CONFIRMED_RESEND_DELAY_S = 60
# Node specs report RAM and disk in KiB and GPU memory in MiB.
_KIB_PER_GB = 1024 * 1024
_MIB_PER_GB = 1024

# A POSIX shell identifier: what ``export`` accepts on the pod.
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # checked with fullmatch: `$` would let a trailing newline through
# HTTP methods that are safe to repeat after a lost response; see ``Lium._request``.
# Default limit on the output bytes (stdout and stderr together) exec keeps; see Lium.exec.
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024 * 1024

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MOVE_APPROVAL_HINT = "Preview the current target, price and backup without --yes. Get fresh approval for the move"
MOVE_CHANGED_HINTS = {
    "backup_gone": "The pod was not changed. Look at its current backup, then decide again",
    "price_changed": "The pod was not changed. Look at its current price and backup, then decide again",
    "conflict": "Check 'lium ps' or lium.io for the pod's status and any replacement. If no move has started and "
                "the pod can still be moved, review its current price and backup, then decide again",
    "rate_limited": "The pod was not changed. Wait a minute, look at its current price and backup, then decide again",
    "BACKUP_STORAGE_BUSY": "The pod was not changed. When that backup or restore has ended, look at the pod's current "
                           "price and backup, then decide again",
    "own_rent_in_progress": "Wait for your earlier request's result and check 'lium ps'. Then look at the target, "
                            "price and backup, and decide again",
    "node_rent_in_progress": "Another rental is starting on that machine. Wait and check 'lium ps', then look at the "
                             "target, price and backup, and decide again",
    "node_rented_in_other_mode": MOVE_APPROVAL_HINT,
    "node_unavailable": "That machine is not available. Check 'lium ps', then look at the target, price and backup, "
                        "and decide again",
}
# "retry", "rent again": the API words most refusals of a move for a rent
_REPEAT = r"(?:(?<![./:-])(?<!image )retry(?:ing)?(?![/@-]|[.:]\w)|(?:rent|try|move)(?: it)? again)\b"
_THEN_REPEAT = re.compile(rf",? (?:then|and|before) {_REPEAT}[^.;(]*(?<!\s)", re.IGNORECASE)
# The rent answer's backup_notice repeated as a header (same text as the body field)
BACKUP_NOTICE_HEADER = "X-Lium-Backup-Notice"
# `request_same_origin` in `.utils` follows redirects for the credential-bearing HTTP paths of this package — renter SDK,
# provider portal, signup (DAH-3543); `_MAX_REDIRECTS` stays as the name the tests read.
_MAX_REDIRECTS = MAX_REDIRECTS


# Set LIUM_SSH_INSECURE=1 to restore the old behaviour (accept any host key, never pin).
_SSH_INSECURE_ENV = "LIUM_SSH_INSECURE"
_POD_ID_SAFE = re.compile(r"[^A-Za-z0-9._-]")
# A pod-to-pod copy's source path: what the source's transfer-key script can compare word for word (no space:
# rsync escapes it on the way to the source)
_TRANSFER_PATH = re.compile(r"[A-Za-z0-9./=_][A-Za-z0-9./=_-]*")


# Every ssh the SDK starts toward a pod sets these: command-line options beat ~/.ssh/config, so a
# "ForwardAgent yes" or "ForwardX11 yes" there never hands the local agent or display to a pod.
# (The gateway hop runs with -F /dev/null and only relays a TCP stream, so it needs none.)
OPENSSH_NO_FORWARDING_OPTIONS = ("-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ForwardX11Trusted=no")

_RSYNC_DOWNLOAD_SAFETY = ("--munge-links", "--no-owner", "--no-group", "--no-devices", "--no-specials", "--chmod=u-s,g-s")


@functools.cache
def _rsync_download_safety_options() -> Tuple[str, ...]:
    # openrsync (stock macOS) and rsync < 3.1 reject some of these: probe once, add them only where accepted
    try:
        probe = subprocess.run(["rsync", *_RSYNC_DOWNLOAD_SAFETY, "--version"], capture_output=True)
    except OSError:
        return ()
    return _RSYNC_DOWNLOAD_SAFETY if probe.returncode == 0 else ()


def _challenge_bytes(value: object) -> bytes:
    if (
        not isinstance(value, str)
        or not 40 <= len(value) <= 1024
        or value.startswith("0x")
        or any(char != "\n" and not char.isprintable() for char in value)
    ):
        raise LiumError("The server's challenge is not plain readable text. Nothing was signed.")
    return value.encode("utf-8")


def ssh_insecure() -> bool:
    """True when host-key pinning is disabled via ``LIUM_SSH_INSECURE=1``."""
    return os.getenv(_SSH_INSECURE_ENV, "").strip().lower() in ("1", "true", "yes")


def known_hosts_path(pod: Union[PodInfo, str]) -> Path:
    """Per-pod known_hosts file: ``~/.lium/known_hosts/<pod id>``.

    Pods are ephemeral and executors reuse ``host:port`` for new rentals, so a
    single OpenSSH-style file keyed by address would flag every new pod on a
    recycled address as a key change. Keying by pod id pins the key for the
    lifetime of the pod and lets a fresh pod on the same address start clean.
    """
    pod_id = pod if isinstance(pod, str) else pod.id
    if pod_id in (".", ".."):
        # as a name these are the pin directory and its parent, and "_"/"__" are other pods' pins
        path = Path.home() / ".lium" / "known_hosts_dot_ids" / ("dot" if pod_id == "." else "dotdot")
    else:
        path = Path.home() / ".lium" / "known_hosts" / _POD_ID_SAFE.sub("_", pod_id or "unknown")
    _require_pin_directory(Path.home() / ".lium" / "known_hosts")
    return path


def _require_pin_directory(pins: Path) -> None:
    """Older releases could leave a file at ~/.lium/known_hosts (pod "." collapsed to it). While it is there no pod's
    pin can be saved, so ssh would accept a new key on every connection: refuse instead, and never move it ourselves
    (an automatic move races a concurrent forget or an older SDK sharing this home)."""
    try:
        os.lstat(pins)
    except FileNotFoundError:
        return  # created on first pin; any other error propagates (fail closed)
    try:
        if stat.S_ISDIR(os.stat(pins).st_mode):
            return
    except FileNotFoundError:
        pass  # a dangling symlink: its target (maybe the old pin) is unreachable
    raise NotADirectoryError(
        errno.ENOTDIR,
        "is not a directory of pod host-key pins; an older lium release may have kept pod '.'s pin there. To keep "
        "that pin run: mkdir -p ~/.lium/known_hosts_dot_ids && mv ~/.lium/known_hosts ~/.lium/known_hosts_dot_ids/dot",
        str(pins),
    )


def _has_rent_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def forget_host_key(pod: Union[PodInfo, str]) -> None:
    """Drop the pinned host key of a pod (its container, and so its key, is being replaced)."""
    try:
        known_hosts_path(pod).unlink()
    except FileNotFoundError:
        pass  # nothing pinned yet: forgetting is idempotent
    except OSError:
        pass  # best effort; a pin we cannot delete surfaces as LiumHostKeyError on the next connection, which names the file


def _ensure_known_hosts_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass  # best effort (read-only or foreign filesystem); the per-file 0600 mode below is what protects the pins


def _ensure_known_hosts_file(path: Path) -> None:
    _ensure_known_hosts_dir(path)
    if not path.exists():
        path.touch(mode=0o600)


def openssh_host_key_options(pod: Union[PodInfo, str], *, create_pin_file: bool = True) -> List[str]:
    """The ``-o`` arguments that make the OpenSSH client check a pod's host key.

    Pinned per pod under ``~/.lium/known_hosts/<pod id>`` (created here), accepted
    on the first connection and refused by ssh itself when the pod later presents
    a different key — the same rule :meth:`Lium.ssh_connection` applies through
    paramiko. ``LIUM_SSH_INSECURE=1`` returns the old accept-anything options.
    ``create_pin_file=False`` creates only the directory (a listing that prints the
    command should not leave a file per pod behind; ssh writes the file itself).
    """
    if ssh_insecure():
        return ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
    hosts_file = known_hosts_path(pod)
    if create_pin_file:
        _ensure_known_hosts_file(hosts_file)
    else:
        _ensure_known_hosts_dir(hosts_file)  # an error propagates: ssh given an unwritable pin path accepts any key
    # OpenSSH splits an unquoted UserKnownHostsFile value on whitespace (it takes several files); the
    # quotes keep a home directory with a space in it as one path.
    return ["-o", "StrictHostKeyChecking=accept-new", "-o", f'UserKnownHostsFile="{hosts_file}"']


_SSH_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")   # no leading "-": ssh would read the destination as an option
_SSH_HOSTNAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")


def _ssh_user_host(token: str) -> Optional[tuple[str, str]]:
    """``(user, host)`` from ``user@host``, or None when either part is not a plain name or address."""
    user, sep, host = token.partition("@")
    if not sep or len(user) > 32 or len(host) > 253 or not _SSH_USER_RE.fullmatch(user):
        return None
    if not _SSH_HOSTNAME_RE.fullmatch(host):
        try:
            if "%" in host:  # an IPv6 scope id is not an address the API sends
                return None
            ipaddress.ip_address(host)
        except ValueError:
            return None
    return user, host


def _ssh_parts(ssh_cmd: Optional[str]) -> tuple[Optional[tuple[str, str]], str, str, int]:
    """``(jump, user, host, port)`` of :func:`ssh_target`; ``jump`` is ``(user, host)`` of ``-J`` or None."""
    if not ssh_cmd:
        raise ValueError("No SSH command for this pod")
    bad = ValueError(f"Unexpected ssh command from the API: {ssh_cmd!r}")
    try:
        tokens = shlex.split(ssh_cmd)
    except ValueError as e:
        raise ValueError(f"Unexpected ssh command from the API: {ssh_cmd!r} ({e})") from e
    if not tokens or tokens[0] != "ssh":
        raise bad
    tokens = tokens[1:]
    jump = None
    if tokens[:1] == ["-J"]:
        # shortcut: a jump of exactly user@host (port 22), the gateway form the API sends; widen if it ever adds a port
        jump = _ssh_user_host(tokens[1]) if len(tokens) > 1 else None
        if jump is None:
            raise bad
        tokens = tokens[2:]
    if len(tokens) not in (1, 3):
        raise bad
    target = _ssh_user_host(tokens[0])
    if target is None:
        raise bad
    port = 22
    if len(tokens) == 3:
        if tokens[1] != "-p" or not re.fullmatch(r"[0-9]{1,5}", tokens[2]) or not 1 <= int(tokens[2]) <= 65535:
            raise bad
        port = int(tokens[2])
    return jump, *target, port


def ssh_target(ssh_cmd: Optional[str]) -> tuple[str, str, int]:
    """``(user, host, port)`` from the API's ``ssh_connect_cmd``, or ``ValueError``.

    The API sends ``ssh <user>@<host> -p <port>``, or through the Lium gateway
    ``ssh -J <user>@<gateway> <user>@<host>`` (:func:`ssh_jump`), and nothing else.
    Only those shapes (``-p <port>`` optional, default 22) are accepted — every token
    is checked, so a value that carries anything besides a jump, a user, an address and
    a port (an extra ssh option, a shell character) is refused instead of being handed
    to ssh or to a shell.
    """
    _jump, user, host, port = _ssh_parts(ssh_cmd)
    return user, host, port


def ssh_jump(ssh_cmd: Optional[str]) -> Optional[tuple[str, str]]:
    """``(user, host)`` of the gateway the pod is reached through (``-J``), or None for a direct pod."""
    return _ssh_parts(ssh_cmd)[0]


def openssh_jump_options(pod: PodInfo, key_path: Optional[str] = None, *, create_pin_file: bool = True) -> List[str]:
    """``-o ProxyCommand=...`` reaching the pod through its gateway, or ``[]`` for a direct pod.

    Not ``-J``: options given on ssh's command line do not reach a ProxyJump hop, so the
    gateway's key would be checked against ``~/.ssh/known_hosts`` with whatever the user's
    config says. The ProxyCommand's ssh gets the same key and pinning as the pod itself;
    the gateway's key is pinned under ``~/.lium/known_hosts/gateway-<host>``.
    """
    jump = ssh_jump(pod.ssh_cmd)
    if jump is None:
        return []
    user, host = jump
    hop = ["ssh", "-F", "/dev/null"]
    if key_path:
        hop += ["-i", str(Path(key_path).expanduser()), "-o", "IdentitiesOnly=yes"]
    hop += [*openssh_host_key_options(f"gateway-{host}", create_pin_file=create_pin_file), f"{user}@{host}"]
    # ssh expands %-tokens in a ProxyCommand: a literal "%" in a path must not be read as one
    hop = [arg.replace("%", "%%") for arg in hop]
    return ["-o", "ProxyCommand=" + shlex.join([*hop[:-1], "-W", "%h:%p", hop[-1]])]


def pod_ssh_command(pod: PodInfo) -> Optional[str]:
    """The pod's ssh command for a shell, with the host-key options and without a key.

    ``ssh -p <port> -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=<pin> <user>@<host>``
    (:func:`ssh_target` + :func:`openssh_host_key_options`, shell-quoted): what
    ``lium ps --format json`` and ``lium describe`` show as ``ssh_command``. It
    carries no ``-i <key>`` — the key path lives in the SDK config, not in the pod
    record; :meth:`Lium.ssh` adds it. Unlike :meth:`Lium.ssh` it creates no pin
    file (only the directory): a listing leaves nothing per pod behind. None when
    the pod has no ssh command yet or the API's value is not ``ssh <user>@<host>
    [-p <port>]``; both views keep the raw ``ssh_cmd`` next to it.
    """
    try:
        user, host, port = ssh_target(pod.ssh_cmd)
    except ValueError:
        return None
    try:
        options = [
            *openssh_jump_options(pod, create_pin_file=False),
            *openssh_host_key_options(pod, create_pin_file=False),
        ]
    except OSError:
        return None  # the pin could not be moved (read-only home): no command beats one that skips the pin
    return shlex.join(["ssh", "-p", str(port), *options, *OPENSSH_NO_FORWARDING_OPTIONS, f"{user}@{host}"])


class _LazyModule:
    """A module imported on first attribute access, so `paramiko.X` anywhere in this file stays lazy.

    Reading an attribute imports the module and reads it there; setting or deleting one does it on
    the module, so `monkeypatch.setattr(client.paramiko, "SSHClient", Fake)` patches paramiko itself.
    """

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)

    def __getattr__(self, attr: str) -> Any:
        return getattr(import_module(self._name), attr)

    def __setattr__(self, attr: str, value: Any) -> None:
        setattr(import_module(self._name), attr, value)

    def __delattr__(self, attr: str) -> None:
        delattr(import_module(self._name), attr)


# paramiko is a quarter of the CLI's import time (about 100 ms on a pod, 450 ms on a fresh box) and only
# ssh_connection() uses it (DAH-3053). The host-key policies that subclass it live in _hostkeys, imported
# by ssh_connection(); these three names still resolve on this module for callers and tests (DAH-2904).
paramiko = _LazyModule("paramiko")
_HOSTKEY_NAMES = ("host_key_fingerprint", "_PinOnFirstUsePolicy", "_InsecureAcceptPolicy")


def _satisfies_spec(executor: ExecutorInfo, spec: Dict[str, Any]) -> bool:
    """The client-side reading of a rent spec, for backends without ``rent_by_spec``.

    Mirrors the server's constraints on the fields ``GET /executors`` carries; a node that
    does not report a figure fails the floor on it, as on the server.
    """
    specs = executor.specs or {}
    gpu_details = (specs.get("gpu") or {}).get("details") or []
    gpu_detail = gpu_details[0] if gpu_details and isinstance(gpu_details[0], dict) else {}
    ram = specs.get("ram") or {}
    disk = specs.get("hard_disk") or {}
    disk_kib = disk.get("free") if disk.get("free") is not None else disk.get("total")
    floors = {
        # whole GB, as listed: a 24 GB card reports 24,564 MiB
        "min_vram_gb": math.ceil(gpu_detail["capacity"] / _MIB_PER_GB) if gpu_detail.get("capacity") else None,
        "min_cpus": (specs.get("cpu") or {}).get("count"),
        # the RAM a pod gets: the host total less the reserve GET /executors serves (as the server's rent-by-spec);
        # an older backend sends no pod_reserve, so it counts as 0; never below the server's 1 GiB pod floor
        "min_ram_gb": max(ram.get("total") - (ram.get("pod_reserve") or 0), _KIB_PER_GB) / _KIB_PER_GB if ram.get("total") else None,
        "min_disk_gb": disk_kib / _KIB_PER_GB if disk_kib else None,
        "min_download_mbps": executor.effective_download_speed_mbps,
        "min_ports": executor.available_port_count,
    }
    if executor.gpu_count != spec.get("gpu_count", 1):
        return False
    for key, have in floors.items():
        wanted = spec.get(key)
        if wanted is not None and (have is None or have < wanted):
            return False
    if spec.get("max_price_per_gpu_hour") is not None and (
        executor.price_per_gpu is None or executor.price_per_gpu > spec["max_price_per_gpu_hour"]
    ):
        return False
    if spec.get("country") and ((executor.location or {}).get("country_code") or "").upper() != spec["country"].upper():
        return False
    if spec.get("docker_in_docker") and not executor.docker_in_docker:
        return False
    # ExecutorInfo.nvlink is the top-level verdict when the row carries one (the summary view does, lium-platform#522)
    # and specs.interconnect.nvlink on an older full row; a summary row has no specs.interconnect at all
    if spec.get("interconnect") == "nvlink" and executor.nvlink is not True:
        return False
    return True


_USD = r"\$([0-9][0-9,]*(?:\.[0-9]+)?)"
# The platform's balance refusals: "Insufficient balance" from the auth dependency and
# "Insufficient balance. This node costs $X/hour, so renting it requires at least $Y
# (N minutes of runtime). Your balance is $Z." from the rent path.
_REQUIRED_RE = re.compile(r"requires (?:at least|more than) " + _USD, re.I)


def _signed_usd(match: Optional[re.Match]) -> Optional[float]:
    if not match:
        return None
    value = float(match.group(2).replace(",", ""))
    return -abs(value) if match.group(1) else value
# a negative balance prints as "-$0.30" (zero-balance refusal) or "$-0.30"; both keep the sign
_AVAILABLE_RE = re.compile(r"balance is (-?)\$(-?[0-9][0-9,]*(?:\.[0-9]+)?)", re.I)


def _response_error_code(response: requests.Response) -> Optional[str]:
    """The stable ``error.code`` of the platform's error body, when it sends one.

    The platform answers every 4xx/5xx with
    ``{"error": {"code", "message", "hint", "request_id"}, ...}``; older servers
    send ``error`` as a string or not at all, and then this is ``None``.
    """
    try:
        payload = response.json()
    except ValueError:  # not a JSON body: older servers answer plain text, and then there is no code
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code else None


# The 402 codes `POST /payments/topup` answers with (lium-platform services/api_card_topup.py); a 402 with any
# other code (a spend cap, an older server, or a key budget refusal) stays a plain LiumError.
# `API_KEY_BUDGET_EXCEEDED` is owned by the keys PR (LiumBudgetExceededError, exit 6): this helper is
# shared, so a rent 402 must not become LiumCardTopUpError.
CARD_TOPUP_ERROR_CODES = frozenset(
    {
        "CARD_AUTHENTICATION_REQUIRED",
        "CARD_AUTHENTICATION_NOT_COMPLETED",
        "CARD_AUTHENTICATION_UNAVAILABLE",
        "CARD_AUTHENTICATION_EXPIRED",
        "CARD_DECLINED",
        "NO_SAVED_CARD",
        "NO_DEFAULT_CARD",
        "WALLET_NOT_SUPPORTED",
    }
)
# 502s from the same route that fire before Stripe is asked to charge (or that Stripe refused
# before processing). A 5xx without one of these still means the charge may have gone through.
# Not `TOP_UP_BUSY`: that 503 only says this attempt submitted nothing; a same-key repeat after an
# open step-up or a lost answer can still find that earlier payment going through, so it stays an
# unknown outcome that carries the key.
CARD_TOPUP_NOT_CHARGED_CODES = frozenset({"STRIPE_UNAVAILABLE", "STRIPE_REFUSED"})

CHECKOUT_SUCCESS_PATH = "/billing?success=true"
CHECKOUT_CANCEL_PATH = "/billing"
# below the smallest top-up by far, above float noise in the balance the API returns
CREDIT_EPSILON_USD = 0.005


def card_topup_error(response: requests.Response, **context: Optional[str]) -> LiumCardTopUpError:
    """The exception for a card top-up 402: the server's sentence as the message, and the fields
    of its structured body (``status``, ``decline_code``, ``dashboard_url``, ``payment_intent_id``,
    and on a 3-D Secure step-up ``transaction_id`` and ``next_action_url``). The body does not carry
    the idempotency key; :meth:`Lium.topup_card` sets the one it sent."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    detail = payload.get("message") if isinstance(payload, dict) else None
    detail = detail if isinstance(detail, dict) else {}

    def text(value: Any) -> Optional[str]:
        return value if isinstance(value, str) and value else None

    return LiumCardTopUpError(
        _response_error_message(response),
        status=text(detail.get("status")),
        decline_code=text(detail.get("decline_code")),
        dashboard_url=text(detail.get("dashboard_url")),
        payment_intent_id=text(detail.get("payment_intent_id")),
        transaction_id=text(detail.get("transaction_id")),
        next_action_url=text(detail.get("next_action_url")),
        **context,
    )


def permission_error(
    detail: str, code: Optional[str] = None, key: Optional[str] = None, **context: Optional[str]
) -> LiumPermissionError:
    """The exception for a 403: :class:`LiumInsufficientBalanceError` when the server
    refused for lack of funds (with ``required``/``available`` when it said them),
    else a plain :class:`LiumPermissionError`.

    ``code`` is the platform's structured ``error.code`` when the response carried
    one (:func:`_response_error_code`); it decides. Without it the message text
    decides, as it does for a server whose error body carries no code. ``key``
    (the API key's fingerprint and source) is appended so the message says which
    key the server refused. ``code`` and ``context`` (:func:`_error_context`'s
    hint/request_id) are carried on the exception.
    """
    message = f"Permission denied: {detail}" + (f" ({key})" if key else "")
    scope = _missing_scope(detail, code)
    if scope is not None:
        # the platform's wording (utils/auth.py require_api_key_scope): "API key '<name>' does not have the
        # '<scope>' scope" — the fix is a key with that scope, not funds, so the class says so
        return LiumScopeError(message, scope=scope or None, code="missing_scope", request_id=context.get("request_id"))
    if code is not None:
        insufficient = code == "insufficient_balance"
    else:
        insufficient = "insufficient balance" in (detail or "").lower()
    if not insufficient:
        return LiumPermissionError(message, code=code, **context)

    def usd(match: Optional[re.Match]) -> Optional[float]:
        return float(match.group(1).replace(",", "")) if match else None

    return LiumInsufficientBalanceError(
        message,
        required=usd(_REQUIRED_RE.search(detail)),
        available=_signed_usd(_AVAILABLE_RE.search(detail)),
        code=code,
        **context,
    )


# "API key 'ci' does not have the 'rent' scope" (lium-platform utils/auth.py, require_api_key_scope)
_MISSING_SCOPE_RE = re.compile(r"does not have the '([a-z_]+)' scope", re.I)
# error.code values a scope refusal may carry once the platform sends one; the message decides otherwise
_SCOPE_CODES = frozenset({"api_key_scope", "missing_scope", "insufficient_scope", "scope_required"})


def _missing_scope(detail: Optional[str], code: Optional[str]) -> Optional[str]:
    """The scope a 403 says the key lacks: the name when the message states it, ``""`` when only the
    code says it is a scope refusal, ``None`` when this 403 is about something else."""
    match = _MISSING_SCOPE_RE.search(detail or "")
    if match:
        return match.group(1).lower()
    return "" if code in _SCOPE_CODES else None


def budget_error(detail: str, key: Optional[str] = None, **context: Optional[str]) -> LiumBudgetExceededError:
    """The exception for a 402: the key's budget refused the request (``API_KEY_BUDGET_EXCEEDED``).

    One mapping for every route the budget guards — rent, a pod's schedule/extend, `fund`, `topup` and `topup
    card` all come through :meth:`Lium._request`, so they surface the same sentence. The message is the
    server's own, plus the key it refused; it names the window hit (daily / monthly / max) — when the server's
    sentence does not and the body's ``window`` does, the window is appended so the reader knows which budget
    to raise. ``budget_usd``, ``spent_usd`` and ``window`` come from ``context`` when the error body carried
    them (``_error_context`` passes only code/hint/request_id; the caller adds the body's ``data`` fields).
    """
    data = context.pop("data", None) or {}
    window = data.get("window")
    window = window if isinstance(window, str) and window else None
    # the server says "lifetime budget" for the `max` window
    words = {"max": ("max", "lifetime", "total")}.get((window or "").lower(), (window or "",))
    named = window and any(word in detail.lower() for word in words)
    message = f"Budget exceeded: {detail}" + ("" if not window or named else f" ({window} budget)") + (f" ({key})" if key else "")

    def usd(value: Any) -> Optional[float]:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    key_id = data.get("api_key_id")
    return LiumBudgetExceededError(
        message,
        budget_usd=usd(data.get("budget_usd")),
        spent_usd=usd(data.get("spent_usd")),
        window=window,
        api_key_id=str(key_id) if key_id else None,
        **context,
    )


def _gpu_reset_outcome(gpu: Dict[str, Any]) -> GpuResetOutcome:
    return GpuResetOutcome(
        index=int(gpu.get("index", -1)), uuid=gpu.get("uuid") or "", result=gpu.get("result") or "",
        detail=gpu.get("detail"),
    )


def _gpu_clock_outcome(gpu: Dict[str, Any]) -> GpuClockOutcome:
    return GpuClockOutcome(
        index=int(gpu.get("index", -1)), uuid=gpu.get("uuid") or "", result=gpu.get("result") or "",
        applied_min_mhz=gpu.get("applied_min_mhz"), applied_max_mhz=gpu.get("applied_max_mhz"),
        detail=gpu.get("detail"),
    )


GPU_RESET_POLL_SECONDS = 3
GPU_RESET_POLL_TIMEOUT_SECONDS = 30
# the server keeps a reset's state for 1 h (then the poll answers 404); a server unanswered that long has lost it
GPU_RESET_SERVER_KEEPS_SECONDS = 3600
GPU_RESET_MAY_STILL_RUN = "The reset may still finish; check the pod's GPUs (nvidia-smi) before you reset again"
GPU_CLOCKS_MAY_HAVE_CHANGED = "The clocks may already have changed; check them in the pod (nvidia-smi -q -d CLOCK) before you try again"


def _gpu_reset_result(pod: PodInfo, body: Dict[str, Any]) -> GpuResetResult:
    """The final GPU reset answer as the result, or its error. An old backend's 200 has no ``status``."""
    status = body.get("status") or ("failed" if body.get("ok") is False else "done")
    error = body.get("error") or {}
    gpus = [_gpu_reset_outcome(g) for g in body.get("gpus") or []]
    if status == "timeout":
        raise LiumServerError(
            f"GPU reset: {error.get('message') or 'no answer in time'}",
            code=error.get("code") or "gpu_reset_unavailable", hint=GPU_RESET_MAY_STILL_RUN,
        )
    if status == "failed":
        message = f"GPU reset failed: {error.get('message') or 'the GPUs could not be reset'}"
        code = error.get("code") or "reset_not_supported"
        if gpus:
            raise LiumGpuOperationError(
                message, gpus=gpus, container_restarted=body.get("container_restarted"), code=code,
            )
        raise LiumError(message, code=code)
    return GpuResetResult(
        pod_id=str(body.get("pod_id", pod.id)),
        ok=bool(body.get("ok")),
        container_restarted=bool(body.get("container_restarted")),
        gpus=gpus,
    )


def _error_data(response: requests.Response) -> Dict[str, Any]:
    """The structured fields of an error body beyond code/message/hint/request_id.

    The platform's envelope (``core/exception_handlers.py error_response``) keeps ``HTTPException.detail`` as
    the top-level ``message`` (``detail`` on older servers): a budget refusal's ``window``, ``budget_usd``,
    ``spent_usd`` and ``api_key_id`` live there. ``error.data`` is read first should a server nest them.
    """
    try:
        payload = response.json()
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error")
    nested = error.get("data") if isinstance(error, dict) else None
    if isinstance(nested, dict):
        return nested
    for key in ("message", "detail"):
        if isinstance(payload.get(key), dict):
            return payload[key]
    return {}


def __getattr__(name: str) -> Any:
    if name in _HOSTKEY_NAMES:
        from . import _hostkeys

        return getattr(_hostkeys, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _response_error_message(response: requests.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return response.text or "Request failed"

    detail = payload.get("detail") if isinstance(payload, dict) else None
    response_message = payload.get("message") if isinstance(payload, dict) else None
    validation_errors = (
        payload.get("validation_errors") if isinstance(payload, dict) else None
    )
    structured_error = (
        detail
        if isinstance(detail, dict)
        else response_message if isinstance(response_message, dict) else None
    )
    if isinstance(validation_errors, list) and validation_errors:
        messages: list[str] = []
        for error in validation_errors:
            if not isinstance(error, dict):
                messages.append(str(error))
                continue
            field = error.get("field")
            reason = error.get("message") or error.get("msg") or "Invalid value"
            messages.append(f"{field}: {reason}" if field else str(reason))
        validation_summary = "; ".join(messages)
        message = (
            f"{response_message}: {validation_summary}"
            if isinstance(response_message, str)
            else validation_summary
        )
    elif isinstance(detail, list) and detail:
        message = detail[0].get("msg") if isinstance(detail[0], dict) else str(detail[0])
    elif structured_error:
        message = structured_error.get("message") or "Request failed"
        if structured_error.get("active_operation_id"):
            message += f" (active operation: {structured_error['active_operation_id']})"
    else:
        message = detail or response_message
    return str(message or "Request failed")


def _int_or_none(row: Dict[str, Any], key: str) -> Optional[int]:
    """``int(row[key])``, or None when the key is absent, null or not a number."""
    try:
        return int(row[key])
    except (KeyError, TypeError, ValueError):
        return None


def _secure_available_gpu_count(row: Dict[str, Any]) -> Optional[int]:
    """The node's free GPUs for a Secure rent.

    A Secure node held by its own Spot-offer rentals (``spot_offer_only``) lists those GPUs as taken, but a Secure
    rent ends those rentals and takes them, so they are free to us. Same rule as lium.io's Secure tab.
    """
    free = _int_or_none(row, "available_gpu_count")
    held = _int_or_none(row, "spot_offer_gpu_count")
    if row.get("tier") != "secure" or not row.get("spot_offer_only") or not held:
        return free
    return (free or 0) + held


def _pull_progress(row: Dict[str, Any]) -> Optional[str]:
    """Keep only the validator's numeric progress, never the image name or arbitrary log text."""
    progress = row.get("create_progress")
    if row.get("phase") != "pulling image" or not isinstance(progress, dict) or progress.get("stage") != row["phase"]:
        return None
    message = progress.get("message")
    if not isinstance(message, str):
        return None
    match = re.fullmatch(
        r"Pulling docker image .+: ([0-9]+ of [0-9]+ layers done, [0-9]+\.[0-9]+ GB downloaded)", message
    )
    # a layer counts as done once it is unpacked, which on a large image goes on for minutes after the download
    return match.group(1).replace("done", "unpacked") if match else None


def _pod_gpu_count(row: Dict[str, Any]) -> Optional[int]:
    """The pod's own billed GPU count from a ``/pods`` row (a string in the payload), or None."""
    return _int_or_none(row, "gpu_count")


def _pod_api_key_id(row: Dict[str, Any]) -> Optional[str]:
    """The id of the key that rented the pod from a ``/pods`` row: ``api_key_id`` as the per-key-budgets server
    names it, else the row's own ``created_by_api_key_id`` column. Read on presence, not truthiness — an id of
    ``0`` or ``""`` is still a stamp; only ``null`` (a browser rental) or no field at all is None."""
    key_id = row.get("api_key_id")
    if key_id is None:
        key_id = row.get("created_by_api_key_id")
    return None if key_id is None else str(key_id)


# 402 codes that mean "this account has no balance": BALANCE_REQUIRED (GET /pods with an API key on a
# $0 account, which sends no hint of its own) and account_unfunded (any other write by such a key)
FUNDING_REQUIRED_CODES = ("account_unfunded", "BALANCE_REQUIRED")
_FUNDING_OPTIONS = "Add funds with 'lium topup' or 'lium fund', or on the Billing page"
FUNDING_HINT = f"{_FUNDING_OPTIONS}, then retry."


def _without_repeat_advice(text: str) -> str:
    sentences = re.split(r"(?<=[.;!?])\s+", _THEN_REPEAT.sub("", text))
    return " ".join(s for s in sentences if not re.search(rf"\b{_REPEAT}", s, re.IGNORECASE)).rstrip(";")


def _reword_move_refusal(error: LiumError) -> None:
    """Take "retry" and "rent again" out of a refused move: a second ``--yes`` accepts a price and backup unseen."""
    code = "rate_limited" if isinstance(error, (LiumRateLimitError, LiumServerError)) else error.code
    if isinstance(error, LiumInsufficientBalanceError) or code in (*FUNDING_REQUIRED_CODES, "insufficient_balance"):
        funding = _without_repeat_advice(error.hint or "") or _FUNDING_OPTIONS
        error.hint = f"{funding.rstrip('.')}. {MOVE_APPROVAL_HINT}"
    elif code in MOVE_CHANGED_HINTS:
        error.hint = MOVE_CHANGED_HINTS[code]
    elif "Pod has no template" in str(error):  # built from a Dockerfile; the API sends no code of its own for it
        error.hint = (
            "This pod cannot be moved. Keep it, rent a new pod with 'lium up --dockerfile' and restore the saved backup "
            "there with 'lium bk restore'"
        )
    else:
        hint = error.hint or ""
        kept = _without_repeat_advice(hint)
        if kept == hint and _without_repeat_advice(str(error)) == str(error):
            return
        cause = f"{kept.rstrip('.')}. " if kept else ""
        error.hint = f"{cause}Look at the current target, price and backup, then decide again"
    error.data.pop("hint", None)
    error.args = (_without_repeat_advice(str(error)) or "The move was refused",)
    if isinstance(error.data.get("message"), str):
        error.data["message"] = _without_repeat_advice(error.data["message"]) or "The move was refused"


def _error_context(response: requests.Response) -> dict:
    """code/hint/request_id from the API's error envelope (``error: {...}``) and the
    ``X-Request-Id`` header, for the exception's attributes. Empty when absent (older servers)."""
    try:
        error = response.json().get("error")
    except Exception:
        error = None
    error = error if isinstance(error, dict) else {}
    headers = getattr(response, "headers", None) or {}

    def text(value: Any) -> Optional[str]:
        # only non-empty strings: the fields are printed and compared as text, and a server
        # (or a proxy) sending a number or an object here must not break the error path
        return value if isinstance(value, str) and value else None

    return {
        "code": _response_error_code(response),  # the same field; #219 reads it through this helper too
        "hint": text(error.get("hint")),
        "request_id": text(error.get("request_id")) or text(headers.get("X-Request-Id")),
    }


def _get_client_version() -> str:
    try:
        return version("lium.io")
    except PackageNotFoundError:
        return os.environ.get("LIUM_BUILD_VERSION", fallback_version)


@dataclass(frozen=True)
class AlphaQuote:
    """USD -> alpha quote from ``GET /tao/pay/balance/convert/alpha``.

    ``netuid`` is the subnet the alpha transfer goes to. The API sets it, and the
    transfer uses the value from the quote.
    """

    usd: Decimal           # echoes the API's ``original``
    alpha_amount: Decimal  # the API's ``converted`` (raw Decimal; floored by the caller)
    rate: Decimal          # the API's ``rate`` = USD per alpha
    netuid: int            # the API's ``netuid`` — drives the transfer


@dataclass(frozen=True)
class AlphaSubnet:
    """One subnet whose alpha Lium accepts as payment (``GET /tao/pay/balance/alpha/subnets``)."""

    netuid: int
    name: str
    symbol: str


@dataclass(frozen=True)
class AlphaSubnets:
    """The accepted-subnet set from ``GET /tao/pay/balance/alpha/subnets``.

    ``primary`` is the subnet a quote without a ``netuid`` is made on; the set itself
    follows pool liquidity on the pay API, so it changes without a CLI release.
    """

    subnets: tuple[AlphaSubnet, ...]
    primary: int

    @property
    def netuids(self) -> tuple[int, ...]:
        return tuple(s.netuid for s in self.subnets)

    def get(self, netuid: int) -> Optional[AlphaSubnet]:
        return next((s for s in self.subnets if s.netuid == netuid), None)


@contextmanager
def _transfer_deadline(client: Any, timeout: Optional[float], what: str):
    """Close ``client`` once ``timeout`` runs out, which ends a stalled or dripping SFTP read or
    write at once, and turn the error that follows into :class:`TimeoutError`."""
    if timeout is None:
        yield
        return
    if timeout <= 0:
        raise TimeoutError(f"no time left for the {what}")
    cut = threading.Event()

    def stop() -> None:
        cut.set()
        client.close()

    timer = threading.Timer(timeout, stop)
    timer.daemon = True
    timer.start()
    try:
        yield
    except Exception as exc:
        if cut.is_set() and not isinstance(exc, TimeoutError):
            raise TimeoutError(f"the {what} did not finish within {timeout:.0f}s") from exc
        raise
    finally:
        timer.cancel()
    if cut.is_set():
        raise TimeoutError(f"the {what} did not finish within {timeout:.0f}s")


def _connect_by(client: Any, connect_kwargs: Dict[str, Any], deadline: float, what: str) -> None:
    """``client.connect`` that ends by ``deadline`` however many auth attempts paramiko makes:
    the client is closed at the deadline, and again every 50 ms until connect returns, since
    its transport may not exist yet at the first close."""
    done, late = threading.Event(), threading.Event()

    def cut() -> None:
        while not done.wait(0.05 if late.is_set() else max(0.0, deadline - time.monotonic())):
            late.set()
            client.close()

    watcher = threading.Thread(target=cut, daemon=True)
    watcher.start()
    try:
        client.connect(**connect_kwargs)
    except Exception as exc:
        if late.is_set():
            raise TimeoutError(f"the {what} did not finish in time") from exc
        raise
    finally:
        done.set()
        watcher.join()
    if late.is_set():
        raise TimeoutError(f"the {what} did not finish in time")


# Main SDK Class
def _remote_file_path(sftp: Any, local: str, remote: str) -> str:
    """Resolve an SFTP upload destination: a directory becomes ``<dir>/<basename(local)>``.

    Relative paths stay relative (the SFTP session starts in the login home);
    a leading ``~/`` is dropped because SFTP does not expand it.
    """
    if remote.startswith("~/"):
        remote = remote[2:] or "."
    if remote.endswith("/"):
        _sftp_mkdir_p(sftp, remote)
    else:
        try:
            if not stat.S_ISDIR(sftp.stat(remote).st_mode):
                return remote
        except IOError:
            return remote  # a new file at that path
    return posixpath.join(remote.rstrip("/") or "/", os.path.basename(local))


def _sftp_mkdir_p(sftp: Any, path: str) -> None:
    current = "/" if path.startswith("/") else ""
    for part in [p for p in path.split("/") if p]:
        current = posixpath.join(current, part)
        try:
            sftp.stat(current)
        except IOError:
            sftp.mkdir(current)


class Lium:
    """Clean Unix-style SDK for Lium."""

    def __init__(self, config: Optional[Config] = None, source: str = "sdk", workspace: Optional[str] = None):
        """``workspace`` picks the API key saved for that workspace (``[workspace.<name>]`` in
        ~/.lium/config.ini, written by ``lium keys create --workspace … --save``); a key acts in exactly
        one workspace, so choosing the workspace means choosing the key, and
        ``ValueError`` is raised when none is saved for it rather than running as another key."""
        self.config = config or Config.load(workspace=workspace)
        self.source = source
        self.headers = {
            "X-API-KEY": self.config.api_key,
            "X-Source": source,
            "X-Lium-Client-Version": _get_client_version(),
        }
        self._features: Optional[set] = None
        # pod id -> (new pod id, request id) if confirmed, None otherwise. rental() keeps both: a failed move can
        # leave the only copy of the files on the old pod, and Lium already deletes a moved one
        self._moves: Dict[str, Optional[Tuple[str, Optional[str]]]] = {}
        self.workspaces = WorkspacesClient(self)
        self.api_keys = ApiKeysClient(self)
        self._ssh_sessions: Dict[str, paramiko.SSHClient] = {}  # pod id -> connection held by ssh_session()
        self._ssh_session_entries: Dict[str, PooledConnection] = {}  # pod id -> kept connection ssh_session() holds
        # (pod id, ssh_cmd) -> connection kept between calls; a new ssh_cmd (reboot) never reuses the old one
        self._ssh_pool: Dict[Tuple[str, Optional[str]], PooledConnection] = {}
        self._ssh_pool_lock = threading.Lock()
        weakref.finalize(self, close_pool, self._ssh_pool)

    def close(self) -> None:
        """Close the SSH connections this client keeps open between calls.

        :meth:`exec`, :meth:`stream_exec`, :meth:`upload` and :meth:`download` keep one
        connection per pod open after they return, so the next call to that pod skips the
        TCP + SSH handshake. They are closed here, when the client is garbage-collected,
        or at interpreter exit; ``with Lium() as lium:`` closes them at the end of the block.
        """
        close_pool(self.__dict__.get("_ssh_pool", {}))

    def __enter__(self) -> "Lium":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def features(self) -> set:
        """Optional API capabilities the backend advertises on ``GET /version``.

        Read once per client. A backend that predates the list advertises nothing; one
        that cannot be reached advertises nothing for now and is asked again next time,
        so a passing outage does not switch a feature off for the client's lifetime.
        """
        if self._features is None:
            try:
                data = self._request("GET", "/version").json()
            except Exception:  # noqa: BLE001 — an unreachable /version is "no features", not an error
                return set()
            names = data.get("features") if isinstance(data, dict) else None
            self._features = {str(name) for name in names} if isinstance(names, list) else set()
        return self._features

    def supports(self, feature: str) -> bool:
        """Whether the backend advertises ``feature`` (see :meth:`features`)."""
        return feature in self.features()

    def _request(
        self,
        method: str,
        endpoint: str,
        base_url: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        retry: Optional[bool] = None,
        **kwargs,
    ) -> requests.Response:
        """Make API request with error handling.

        Transient failures (429, 5xx, network errors) are retried up to three
        times for idempotent methods (``GET``, ``HEAD``, ``OPTIONS``). Anything
        that mutates (``POST``, ``PUT``, ``PATCH``, ``DELETE``) is repeated only
        after a 429: the server answered instead of running the request, so
        sending it again cannot duplicate anything. A 5xx or a lost connection
        is not repeated for them — a timed-out POST may well have succeeded
        server-side, and repeating it blindly creates a second template, volume,
        backup or pod; a repeated DELETE turns a completed removal into "not
        found". ``retry=True`` retries every transient failure, ``retry=False``
        sends exactly once, whatever the method.

        A redirect is followed only to the same scheme, host and port; one that
        points anywhere else raises ``LiumError`` instead of sending the API key
        (and a 307/308 body) to that host.
        """
        if retry is True or (retry is None and method.upper() in IDEMPOTENT_METHODS):
            return self._request_with_retry(method, endpoint, base_url=base_url, headers=headers, **kwargs)
        if retry is False:
            return self._request_once(method, endpoint, base_url=base_url, headers=headers, **kwargs)
        return self._request_backing_off_rate_limits(method, endpoint, base_url=base_url, headers=headers, **kwargs)

    @with_retry()
    def _request_with_retry(self, method: str, endpoint: str, **kwargs) -> requests.Response:
        return self._request_once(method, endpoint, **kwargs)

    @with_retry(exceptions=(LiumRateLimitError,))
    def _request_backing_off_rate_limits(self, method: str, endpoint: str, **kwargs) -> requests.Response:
        return self._request_once(method, endpoint, **kwargs)

    def _request_once(
        self,
        method: str,
        endpoint: str,
        base_url: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        parse_gpu_outcome: Callable[[Dict[str, Any]], Any] = _gpu_reset_outcome,
        **kwargs,
    ) -> requests.Response:
        url = f"{base_url or self.config.base_url}/{endpoint.lstrip('/')}"
        request_headers = headers or self.headers
        timeout = kwargs.pop("timeout", 30)
        # Redirects are followed by `request_same_origin`, not by `requests`: `requests` drops only `Authorization`
        # when the host changes, so the key in `X-API-KEY` (and a 307/308 body) would be replayed to whatever host a
        # `Location` names. Only a redirect that keeps scheme, host and port is followed (ticket-0260 report 7).
        resp = request_same_origin(
            lambda m, u, **kw: requests.request(m, u, headers=request_headers, timeout=timeout, **kw),
            method,
            url,
            **kwargs,
        )
        try:
            self._raise_for_status(resp, key=self.config.api_key_description, parse_gpu_outcome=parse_gpu_outcome)
        except Exception:
            # A streamed response (logs) that is never read keeps its socket
            # until garbage collection; the caller only gets the exception.
            close = getattr(resp, "close", None)
            if callable(close):
                close()
            raise
        return resp

    @staticmethod
    def _raise_for_status(
        resp: requests.Response, key: str = "", parse_gpu_outcome: Callable[[Dict[str, Any]], Any] = _gpu_reset_outcome,
    ) -> None:
        """Map a non-2xx response to the SDK exception for its status.

        The single place this mapping lives; every HTTP path (``_request`` and
        the streaming ``logs``) goes through it so a 403 reads the same
        everywhere. ``key`` is the caller's ``api_key_description``; it is named
        in the 401/403 message so the user knows which key to fix. ``parse_gpu_outcome``
        parses each GPU of a 409 GPU-operation failure (the caller's endpoint picks it).
        """
        if resp.ok:
            return
        context = _error_context(resp)
        # Auth failures name the key that was sent: two commands can resolve
        # different keys (environment versus config file), and "invalid API key"
        # alone does not say which one to fix.
        if resp.status_code == 401:
            raise LiumAuthError(f"Invalid API key ({key})" if key else "Invalid API key", **context)
        if resp.status_code == 402 and context.get("code") in (None, "API_KEY_BUDGET_EXCEEDED"):
            # the key's daily or total budget is reached (error.code
            # API_KEY_BUDGET_EXCEEDED). A 402 for a Stripe card decline is not this.
            raise budget_error(_response_error_message(resp), key=key, data=_error_data(resp), **context)
        if resp.status_code == 402 and context.get("code") in FUNDING_REQUIRED_CODES:
            # an API key on an account with no balance: a write (account_unfunded) or the pod list (BALANCE_REQUIRED,
            # the first call of a first rental) — the same funding refusal as a 403, its code kept, a hint always given
            context["hint"] = context.get("hint") or FUNDING_HINT
            raise LiumInsufficientBalanceError(
                f"Insufficient balance: {_response_error_message(resp)}" + (f" ({key})" if key else ""), **context
            )
        if resp.status_code == 403:
            raise permission_error(_response_error_message(resp), key=key, **context)
        if resp.status_code == 404:
            raise LiumNotFoundError(f"Resource not found: {_response_error_message(resp)}", **context)
        if resp.status_code == 429:
            exc = LiumRateLimitError("Rate limit exceeded", **context)
            try:  # seconds only; the HTTP-date form is ignored
                exc.retry_after = float((getattr(resp, "headers", None) or {}).get("Retry-After"))
            except (TypeError, ValueError):
                pass  # no or non-numeric Retry-After: the caller backs off on its own schedule
            raise exc
        if resp.status_code == 402 and context.get("code") in CARD_TOPUP_ERROR_CODES:
            raise card_topup_error(resp, **context)
        if 500 <= resp.status_code < 600:
            raise LiumServerError(f"Server error: {resp.status_code}", **context)
        data = _error_data(resp) if resp.status_code == 409 else {}
        if data.get("gpus"):
            # a GPU operation ran and failed (a GPU, or the container restart): keep each GPU's outcome (and container state) for the caller;
            # a precheck refusal (``gpus: []``) stays a plain LiumError
            raise LiumGpuOperationError(
                f"API error 409: {_response_error_message(resp)}",
                gpus=[parse_gpu_outcome(g) for g in data["gpus"]], container_restarted=data.get("container_restarted"), **context,
            )
        raise LiumError(f"API error {resp.status_code}: {_response_error_message(resp)}", data=_error_data(resp), **context)

    def _dict_to_backup_config(self, config_dict: Dict) -> BackupConfig:
        """Convert backup config dict to BackupConfig object."""
        return BackupConfig(
            id=config_dict.get("id", ""),
            huid=generate_huid(config_dict.get("id", "")),
            pod_executor_id=config_dict.get("pod_executor_id", ""),
            backup_frequency_hours=config_dict.get("backup_frequency_hours", 0),
            retention_days=config_dict.get("retention_days", 0),
            backup_path=config_dict.get("backup_path", ""),
            is_active=config_dict.get("is_active", True),
            created_at=config_dict.get("created_at", ""),
            updated_at=config_dict.get("updated_at")
        )

    def _dict_to_backup_log(self, log_dict: Dict) -> BackupLog:
        """Convert backup log dict to BackupLog object."""
        return BackupLog(
            id=log_dict.get("id", ""),
            huid=generate_huid(log_dict.get("id", "")),
            backup_config_id=log_dict.get("backup_config_id", ""),
            status=log_dict.get("status", "unknown"),
            started_at=log_dict.get("started_at", ""),
            completed_at=log_dict.get("completed_at"),
            error_message=log_dict.get("error_message"),
            progress=log_dict.get("progress"),
            backup_volume_id=log_dict.get("backup_volume_id"),
            created_at=log_dict.get("created_at"),
            stage=log_dict.get("stage"),
            total_files=log_dict.get("total_files"),
            processed_files=log_dict.get("processed_files"),
            total_bytes=log_dict.get("total_bytes"),
            processed_bytes=log_dict.get("processed_bytes"),
            deletion_state=log_dict.get("deletion_state"),
            physical_cleanup_at=log_dict.get("physical_cleanup_at"),
            status_message=log_dict.get("status_message"),
            elapsed_seconds=log_dict.get("elapsed_seconds"),
            throughput_bytes_per_second=log_dict.get("throughput_bytes_per_second"),
            estimated_remaining_seconds=log_dict.get("estimated_remaining_seconds"),
        )

    def _dict_to_restore_log(self, log_dict: Dict) -> RestoreLog:
        """Convert restore log dict to RestoreLog object."""
        return RestoreLog(
            id=log_dict.get("id", ""),
            huid=generate_huid(log_dict.get("id", "")),
            backup_id=log_dict.get("backup_id", ""),
            pod_id=log_dict.get("pod_id", ""),
            status=log_dict.get("status", "unknown"),
            progress=log_dict.get("progress", 0),
            started_at=log_dict.get("started_at"),
            completed_at=log_dict.get("completed_at"),
            error_message=log_dict.get("error_message"),
            logs=log_dict.get("logs"),
            restore_path=log_dict.get("restore_path"),
            created_at=log_dict.get("created_at", ""),
            backup_engine=log_dict.get("backup_engine"),
            restore_mode=log_dict.get("restore_mode"),
            stage=log_dict.get("stage"),
            last_heartbeat_at=log_dict.get("last_heartbeat_at"),
            total_files=log_dict.get("total_files"),
            processed_files=log_dict.get("processed_files"),
            total_bytes=log_dict.get("total_bytes"),
            processed_bytes=log_dict.get("processed_bytes"),
            elapsed_seconds=log_dict.get("elapsed_seconds"),
            throughput_bytes_per_second=log_dict.get("throughput_bytes_per_second"),
            estimated_remaining_seconds=log_dict.get("estimated_remaining_seconds"),
        )

    def _dict_to_volume_info(self, volume_dict: Dict) -> VolumeInfo:
        """Convert volume dict to VolumeInfo object."""
        return VolumeInfo(
            id=volume_dict.get("id", ""),
            huid=generate_huid(volume_dict.get("id", "")),
            name=volume_dict.get("name", ""),
            description=volume_dict.get("description", ""),
            created_at=volume_dict.get("created_at", ""),
            updated_at=volume_dict.get("updated_at"),
            current_size_bytes=volume_dict.get("current_size_bytes", 0),
            current_file_count=volume_dict.get("current_file_count", 0),
            current_size_gb=volume_dict.get("current_size_gb", 0.0),
            current_size_mb=volume_dict.get("current_size_mb", 0.0),
            last_metrics_update=volume_dict.get("last_metrics_update")
        )

    def _dict_to_executor_info(self, executor_dict: Dict) -> Optional[ExecutorInfo]:
        """Convert executor dict to ExecutorInfo object."""
        if not executor_dict:
            return None

        # Extract GPU info from specs or machine_name
        specs = executor_dict.get("specs") or {}
        gpu_info = specs.get("gpu") or {}
        gpu_details = gpu_info.get("details") or []
        # The top-level gpu_count is the Executor.gpu_count column the rent path
        # multiplies price_per_gpu by, so it comes first; then the count in the
        # scraped specs, then the listed GPUs. Only assume a single GPU when the
        # API gives us nothing at all, so a missing count cannot silently turn an
        # 8-GPU node into a "1×" line with a 1-GPU price. Counts arrive as
        # strings in some payloads (see _pod_gpu_count), so each is parsed.
        gpu_count = (
            _int_or_none(executor_dict, "gpu_count")
            or _int_or_none(gpu_info, "count")
            or len(gpu_details)
            or 1
        )

        # Extract GPU type from machine_name or specs
        machine_name = executor_dict.get("machine_name") or ""
        gpu_type = extract_gpu_type(machine_name)

        # If we couldn't extract from machine_name (empty, blank, or no known pattern), try specs
        words = machine_name.split()
        unresolved = not words or gpu_type == words[-1]
        if unresolved and gpu_details:
            gpu_name = (gpu_details[0] or {}).get("name", "")
            if gpu_name:
                gpu_type = extract_gpu_type(gpu_name)

        price_per_gpu = executor_dict.get("price_per_gpu") or 0
        price_per_hour = price_per_gpu * gpu_count

        # Typed top-level fields when the backend sends them; the raw specs object from an older
        # backend otherwise, so the CLI reads the same thing either way.
        interconnect = executor_dict.get("interconnect")
        if not isinstance(interconnect, dict):
            interconnect = specs.get("interconnect") if isinstance(specs.get("interconnect"), dict) else None
        nvlink = executor_dict.get("nvlink")
        if not isinstance(nvlink, bool):
            nvlink = (interconnect or {}).get("nvlink")
            nvlink = nvlink if isinstance(nvlink, bool) else None
        # The backend's power-limit verdict and its watts; anything but a JSON boolean / number is unknown,
        # so null (the platform could not judge the node) or a missing key reads as "cannot say", never "limited".
        gpu_power_limited = executor_dict.get("gpu_power_limited")
        gpu_power_limited = gpu_power_limited if isinstance(gpu_power_limited, bool) else None

        return ExecutorInfo(
            id=executor_dict.get("id", ""),
            ip=executor_dict.get("executor_ip_address", ""),
            huid=generate_huid(executor_dict.get("id", "")),
            machine_name=machine_name,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            price_per_hour=price_per_hour,
            price_per_gpu=price_per_gpu,
            location=executor_dict.get("location", {}),
            specs=specs,
            status=executor_dict.get("status", "unknown"),
            docker_in_docker=specs.get("sysbox_runtime", False),
            available_port_count=specs.get("available_port_count"),
            effective_upload_speed_mbps=executor_dict.get("effective_upload_speed_mbps"),
            effective_download_speed_mbps=executor_dict.get("effective_download_speed_mbps"),
            max_cuda_version=executor_dict.get("max_cuda_version"),
            tier=executor_dict.get("tier"),
            available_gpu_count=_secure_available_gpu_count(executor_dict),
            whole_host_only=(
                executor_dict["min_gpu_count_for_rental"] is None
                if "min_gpu_count_for_rental" in executor_dict
                else None
            ),
            whole_host_only_ssh_only=(
                executor_dict["min_gpu_count_for_ssh_only_rental"] is None
                if "min_gpu_count_for_ssh_only_rental" in executor_dict
                else (executor_dict["min_gpu_count_for_rental"] is None
                      if "min_gpu_count_for_rental" in executor_dict else None)
            ),
            min_gpu_count=_int_or_none(executor_dict, "min_gpu_count_for_rental"),
            min_gpu_count_ssh_only=_int_or_none(
                executor_dict,
                "min_gpu_count_for_ssh_only_rental"
                if "min_gpu_count_for_ssh_only_rental" in executor_dict else "min_gpu_count_for_rental",
            ),
            interconnect=interconnect,
            nvlink=nvlink,
            gpu_power_limited=gpu_power_limited,
            gpu_power_limit_w=_int_or_none(executor_dict, "gpu_power_limit_w"),
            gpu_power_limit_default_w=_int_or_none(executor_dict, "gpu_power_limit_default_w"),
            frequent_rent_failures=(
                executor_dict["frequent_rent_failures"]
                if isinstance(executor_dict.get("frequent_rent_failures"), bool) else None
            ),
            last_verified_at=executor_dict.get("last_verified_at"),
            scheduled_notice=(
                executor_dict["scheduled_notice"] if isinstance(executor_dict.get("scheduled_notice"), dict) else None
            ),
            removal_at=executor_dict["removal_at"] if isinstance(executor_dict.get("removal_at"), str) else None,
            intro_price_per_gpu=(
                float(executor_dict["intro_price_per_gpu"])
                if isinstance(executor_dict.get("intro_price_per_gpu"), (int, float))
                and not isinstance(executor_dict.get("intro_price_per_gpu"), bool) else None
            ),
            intro_hours=_int_or_none(executor_dict, "intro_hours"),
            spot_price_per_gpu=executor_dict.get("spot_price_per_gpu"),
            spot_available_gpu_count=(
                _int_or_none(executor_dict, "available_gpu_count") if executor_dict.get("spot_price_per_gpu") else None
            ),
            provider_notes=(
                [n for n in executor_dict["provider_notes"] if isinstance(n, str)]
                if isinstance(executor_dict.get("provider_notes"), list) else None
            ),
            # the score lium.io shows: the node's own once the per-node gate sends it, none while it is new
            reliability_score=(
                None
                if executor_dict.get("node_reliability_new")
                else next(
                    (executor_dict[k] for k in ("node_reliability_pct", "reliability_score")
                     if executor_dict.get(k) is not None),
                    None,
                )
            ),
        )

    def list_ssh_keys(self) -> List[SSHKey]:
        """Return SSH keys registered for the current user."""
        data = self._request("GET", "/ssh-keys").json()
        if not isinstance(data, list):
            return []
        return [
            SSHKey(
                id=str(row.get("id", "")),
                name=row.get("name", ""),
                public_key=row.get("public_key", ""),
                created_at=row.get("created_at"),
            )
            for row in data
            if isinstance(row, dict)
        ]

    def register_ssh_key(self, *, name: str, public_key: str) -> SSHKey:
        """Register a new SSH public key under the current user."""
        payload = {"name": name, "public_key": public_key}
        data = self._request("POST", "/ssh-keys", json=payload).json()
        if not isinstance(data, dict):
            data = {}
        return SSHKey(
            id=str(data.get("id", "")),
            name=data.get("name", name),
            public_key=data.get("public_key", public_key),
            created_at=data.get("created_at"),
        )

    @staticmethod
    def default_ssh_key_name() -> str:
        """``cli-<user>@<host>`` sanitised to ``[A-Za-z0-9._@-]``."""
        user = getpass.getuser() or "user"
        host = socket.gethostname() or "host"
        return re.sub(r"[^A-Za-z0-9._@-]", "-", f"cli-{user}@{host}")[:64]

    def _ensure_ssh_keys_registered(
        self,
        public_keys: List[str],
        name: Optional[str] = None,
    ) -> None:
        """Make sure each pubkey in ``public_keys`` is registered server-side.

        Lazy + cached: skips the network call when every fingerprint is already
        in ``~/.lium/ssh_keys_cache.json``. On any registration failure we warn
        and return — the rent that follows must never be blocked by this step.
        """
        if not public_keys:
            return

        fps = {pk: fingerprint(pk) for pk in public_keys if pk.strip()}
        cached = load_cache(self.config)
        missing_locally = [pk for pk, fp in fps.items() if fp not in cached]
        if not missing_locally:
            return

        try:
            server_keys = {k.public_key.strip() for k in self.list_ssh_keys() if k.public_key}
        except LiumError as exc:
            warnings.warn(
                f"lium: could not list ssh-keys ({exc}); skipping registration",
                stacklevel=2,
            )
            return

        new_fps = set(cached)
        default_name = name or self.default_ssh_key_name()

        for pk in missing_locally:
            stripped = pk.strip()
            if stripped in server_keys:
                new_fps.add(fps[pk])
                continue
            try:
                self.register_ssh_key(name=default_name, public_key=stripped)
                new_fps.add(fps[pk])
            except LiumError as exc:
                warnings.warn(
                    f"lium: could not register ssh key ({exc}); continuing rent",
                    stacklevel=2,
                )

        if new_fps != cached:
            try:
                save_cache(self.config, new_fps)
            except OSError as exc:
                warnings.warn(f"lium: could not write ssh-keys cache ({exc})", stacklevel=2)

    def upload_build_context(self, archive: bytes, timeout: float = 30) -> str:
        """Upload a gzipped tar of a custom build's context (see :func:`lium.sdk.build_context.pack`).

        Returns the archive's sha256, which :meth:`up` and :meth:`rent` take as
        ``build_context_sha256``. Needs a backend that advertises ``build_context``
        (:meth:`supports`); the archive is kept for a limited time, so upload it right
        before the rent. Uploading the same archive again is harmless. ``timeout`` is the
        requests timeout in seconds (each connect/send/read, not the whole upload).
        """
        data = self._request(
            "POST",
            "/build-contexts",
            data=archive,
            headers={**self.headers, "Content-Type": "application/gzip"},
            timeout=timeout,
        ).json()
        return data["sha256"]

    def up(
        self,
        *,
        executor_id: str,
        name: str = "Your Pod",
        template_id: Optional[str] = None,
        image: Optional[str] = None,
        dockerfile_content: Optional[str] = None,
        build_context_sha256: Optional[str] = None,
        volume_id: Optional[str] = None,
        ports: Optional[int] = None,
        ssh_keys: Optional[List[str]] = None,
        ssh_name: Optional[str] = None,
        enable_volume_encryption: bool | None = None,
        backup_id: Optional[str] = None,
        restore_path: Optional[str] = None,
        gpu_count: Optional[int] = None,
        wait: bool = False,
        timeout: int = 600,
        idempotency_key: Optional[str] = None,
        confirmed_only: bool = False,
        before_send: Optional[Callable[[Dict[str, Any]], None]] = None,
        resend: bool = True,
        termination_hours: Optional[int] = None,
        enable_backups: bool = True,
        enable_jupyter: bool = False,
        expected_intro_price_per_gpu_hour: Optional[float] = None,
    ) -> Union[Dict[str, Any], PodInfo]:
        """Start a new pod on a specific node.

        Args:
            executor_id: Target node ID string. ``"<id>:spot"``, the id of :meth:`ExecutorInfo.spot_offer`, rents a
                Secure node as Spot at its Spot price; the plain id rents it as Secure.
            name: Human-friendly pod name (defaults to ``"Your Pod"``).
            template_id: Template ID, or the name or HUID of one of your templates. Defaults to the node's
                default template.
                Mutually exclusive with ``image`` and ``dockerfile_content``.
            image: Docker image to run, passed to the backend whole
                (``"repo/name:tag"``, ``"registry:5000/team/img"``,
                ``"repo/name@sha256:<hex>"``; the backend splits name, tag and
                digest and defaults the tag to ``latest``), the same as
                ``lium up --image``: a private one-time template is created for it
                with port 22 exposed and the image's own entrypoint/command, and
                deleted with the pod. Mutually exclusive with ``template_id`` and
                ``dockerfile_content``.
            dockerfile_content: Raw Dockerfile text to build the pod image from on
                the node (custom build). Mutually exclusive with ``template_id`` —
                pass exactly one. The image is built remotely with no network
                access, so the Dockerfile must be self-contained (no ``ADD <url>``
                or ``ADD ${var}`` directives).
            build_context_sha256: What :meth:`upload_build_context` returned: the files
                the Dockerfile's ``COPY``/``ADD`` read, unpacked next to it on the node.
                Needs ``dockerfile_content`` and a backend that advertises ``build_context``.
            volume_id: Optional volume ID to attach on spawn.
            ports: Number of exposed ports to request.
            ssh_keys: SSH public keys to authorize. Defaults to the keys discovered by the Config.
            ssh_name: Optional name to use when registering a new SSH key with the
                backend. Defaults to ``cli-<user>@<hostname>``. Only applied to keys
                that are not already registered server-side.
            enable_volume_encryption: Whether to request encryption for the local
                pod volume. ``None`` (the default) requests it only when the template
                advertises support (``Template.supports_volume_encryption``); a
                Dockerfile build or a plain ``image`` does not. ``True`` requests it
                for any image; an image without support then gets a plain volume.
            backup_id: Optional backup ID to restore after the pod starts.
            restore_path: New or empty subdirectory where the backup is restored.
                Required when ``backup_id`` is provided.
            wait: When ``True``, block until the pod is RUNNING with an SSH
                endpoint and return it as a :class:`PodInfo`. A timeout
                leaves the pod rented and raises a :class:`LiumError` that
                names the pod id.
            timeout: Seconds to wait for readiness when ``wait`` is set.
            gpu_count: Rent only this many of the node's GPUs (GPU splitting). ``None``
                takes every GPU that is free on the node right now (the whole node when
                none of it is rented). The API rejects a count above the free GPUs, below
                the provider's minimum, or on nodes that do not allow splitting; a count below
                the free GPUs on a node listed whole-host-only (:attr:`ExecutorInfo.whole_host_only` with
                ``enable_jupyter``, :attr:`ExecutorInfo.whole_host_only_ssh_only` without)
                raises ``ValueError`` after the node listing is read and before the rent request
                is sent; requesting all its free GPUs rents as usual.
            idempotency_key: The ``Idempotency-Key`` the rent request carries (a new UUID when ``None``).
                The API keeps a key only for a limited time and per account, so a key sent again later
                can rent a second pod.
            confirmed_only: Return only a pod the rent response named. Pods are never looked up by
                name, since a same-name pod may belong to another order: an unconfirmed rent raises
                :class:`LiumRentOutcomeUnknownError`. An unanswered rent is retried once, after 60 s,
                only with the same key on servers advertising ``rent_idempotency``.
            before_send: Called with ``{"endpoint", "payload", "idempotency_key"}`` right before the first
                rent request is sent, e.g. to journal it. If it raises, nothing is sent and the exception
                propagates.
            resend: ``False`` with ``confirmed_only``: a first rent request that got no answer raises
                :class:`LiumRentOutcomeUnknownError` at once instead of being resent here, for a caller that
                journals the request and replays its key itself. A replay answered with a :class:`LiumError` whose
                code is ``idempotency_in_progress`` or ``idempotency_outcome_unknown`` is still unresolved: the pod
                may exist and be billed, so do not rent again with a new key.
            termination_hours: Sent with the rent (1 to 720): the server removes the pod this
                many hours after it starts, even if this process never gets to schedule it.
            enable_backups: Lium backs up a new pod's volume automatically by default when the
                account has a paid deposit or existing backup storage. Without either, the pod is
                still rented but gets no backup, and the result's ``backup_notice`` says so: check
                it. ``False`` turns the backup off for this pod.
            expected_intro_price_per_gpu_hour: The node's intro price per GPU-hour
                (:attr:`ExecutorInfo.intro_price_per_gpu`) shown to the renter. The quote is checked
                only on the billing account's first rental of that node (rentals by the account that
                pays, a team's shared account included, count). The API then refuses the rent with a
                409 ``price_changed`` :class:`LiumError` instead of renting at the full price when the
                intro no longer applies or rose by more than one cent per GPU-hour; a rise of exactly
                one cent is accepted. On a repeat rental of the node the quote is not checked and the
                rent starts at the regular ``price_per_gpu``.

        Returns:
            Pod metadata as returned by the rent API (id, name, status, ssh command,
            etc.), or the ready :class:`PodInfo` when ``wait`` is ``True``.
        """
        created = self._rent(
            executor_id=executor_id,
            name=name,
            template_id=template_id,
            image=image,
            dockerfile_content=dockerfile_content,
            build_context_sha256=build_context_sha256,
            volume_id=volume_id,
            ports=ports,
            ssh_keys=ssh_keys,
            ssh_name=ssh_name,
            enable_volume_encryption=enable_volume_encryption,
            backup_id=backup_id,
            restore_path=restore_path,
            gpu_count=gpu_count,
            idempotency_key=idempotency_key,
            confirmed_only=confirmed_only,
            before_send=before_send,
            resend=resend,
            termination_hours=termination_hours,
            enable_backups=enable_backups,
            enable_jupyter=enable_jupyter,
            expected_intro_price_per_gpu_hour=expected_intro_price_per_gpu_hour,
        )
        if not wait:
            return created

        ready = self.wait_ready(created, timeout=timeout)
        if ready is None:
            raise LiumError(
                f"Pod {created.get('id')} ({created.get('name') or name}) was created but "
                f"did not become ready within {timeout}s; it is still billing — "
                f"check 'lium ps' and remove it if unwanted"
            )
        ready.backup_notice = created.get("backup_notice")  # wait_ready re-reads the pod from /pods, which has no notice
        return ready

    def _rent(
        self,
        *,
        executor_id: str,
        name: str,
        template_id: Optional[str],
        image: Optional[str],
        dockerfile_content: Optional[str],
        volume_id: Optional[str],
        ports: Optional[int],
        ssh_keys: Optional[List[str]],
        ssh_name: Optional[str],
        enable_volume_encryption: bool | None,
        backup_id: Optional[str],
        restore_path: Optional[str],
        gpu_count: Optional[int] = None,
        idempotency_key: Optional[str] = None,
        confirmed_only: bool = False,
        before_send: Optional[Callable[[Dict[str, Any]], None]] = None,
        resend: bool = True,
        termination_hours: Optional[int] = None,
        build_context_sha256: Optional[str] = None,
        enable_backups: bool = True,
        enable_jupyter: bool = False,
        expected_intro_price_per_gpu_hour: Optional[float] = None,
    ) -> Dict[str, Any]:
        """The rent call itself. :meth:`up` adds the optional wait on top."""
        if sum(x is not None for x in (template_id, image, dockerfile_content)) > 1:
            raise ValueError(
                "Provide only one of template_id, image or dockerfile_content"
            )
        if bool(backup_id) != bool(restore_path):
            raise ValueError("backup_id and restore_path must be provided together")

        executor_info = self.get_executor(executor_id)
        if not executor_info:
            raise ValueError(self.executor_not_found_message(executor_id))
        rent_as_spot = executor_info.id.endswith(SPOT_OFFER_SUFFIX)
        if rent_as_spot:
            executor_info = replace(executor_info, id=executor_info.id.removesuffix(SPOT_OFFER_SUFFIX))
        # Same check as `lium up -c` (DAH-5146): the API refuses a partial count on a node listed
        # whole-host-only, so say so before anything is created or posted.
        # a rent without Jupyter holds one port fewer, so its own minimum applies (DAH-5806)
        whole = "whole_host_only" if enable_jupyter else "whole_host_only_ssh_only"
        if gpu_count and getattr(executor_info, whole, None):
            free = executor_info.available_gpu_count or executor_info.gpu_count
            if gpu_count < free:
                raise ValueError(f"{executor_info.huid} rents whole only. Request all {free} GPUs.")

        # before the one-time template is created: a refusal here must leave nothing on the account
        ssh_material = ssh_keys or self.config.ssh_public_keys
        if not ssh_material:
            raise ValueError("No SSH keys found")

        template_id = self._resolve_template_id(template_id)
        if image is not None:
            template_id = self.create_template(
                name=f"ephemeral-{hashlib.md5(image.encode()).hexdigest()[:8]}",
                docker_image=image,
                docker_image_tag="",  # backend splits name/tag/digest
                ports=[22],
                is_private=True,
                one_time_template=True,
            ).id

        selected_template: Optional[Template] = None
        if template_id is None and dockerfile_content is None:
            selected_template = self.default_docker_template(executor_info.id)
            template_id = selected_template.id

        if enable_volume_encryption is None:
            enable_volume_encryption = self._template_offers_volume_encryption(template_id, selected_template)

        self._ensure_ssh_keys_registered(ssh_material, name=ssh_name)

        payload = {
            "pod_name": name,
            "template_id": template_id,
            "dockerfile_content": dockerfile_content,
            "volume_id": volume_id,
            "user_public_key": ssh_material,
            "initial_port_count": ports,
            "enable_volume_encryption": enable_volume_encryption,
            "backup_log_id": backup_id,
            "restore_path": restore_path,
            "enable_backups": enable_backups,
        }
        # said either way: the server installs Jupyter and holds its port when True, and a request that does not say
        # gets that port held too (DAH-3698), which an SSH-only pod should not pay for
        payload["enable_jupyter"] = bool(enable_jupyter)
        if gpu_count is not None:
            payload["gpu_count"] = gpu_count
        if termination_hours is not None:
            payload["termination_hours"] = termination_hours
        if build_context_sha256 is not None:
            payload["build_context_sha256"] = build_context_sha256
        if expected_intro_price_per_gpu_hour is not None:
            payload["expected_intro_price_per_gpu_hour"] = expected_intro_price_per_gpu_hour
        if rent_as_spot:
            payload["rent_as_spot"] = True

        # The rent call is not idempotent, so it is never retried blindly. A
        # timeout or a 5xx may have created the pod anyway; look for it before
        # sending the request a second time. The Idempotency-Key lets a server
        # that honours it collapse the two requests; one that does not ignores it.
        rent_endpoint = f"/executors/{executor_info.id}/rent"
        rent_headers = {**self.headers, "Idempotency-Key": idempotency_key or str(uuid.uuid4())}

        def unconfirmed(message: str, candidates: List[str]) -> LiumRentOutcomeUnknownError:
            return LiumRentOutcomeUnknownError(
                message + ". A pod may be billing. Check ps() before renting again.",
                idempotency_key=rent_headers["Idempotency-Key"],
                pod_name=name,
                executor_id=executor_info.id,
                candidates=candidates,
                code="rent_outcome_unknown",
                endpoint=rent_endpoint,
                payload=payload,
            )
        # Pods that exist before the rent can never be the one this call created.
        # With GPU splitting a node hosts several pods, and the default pod name
        # is the node huid, so a stale same-name pod on the same node would
        # otherwise be handed back for a rent the server never received.
        known_pod_ids = self._pod_ids_before_rent()
        if before_send is not None:
            before_send({"endpoint": rent_endpoint, "payload": payload, "idempotency_key": rent_headers["Idempotency-Key"]})
        try:
            rent_reply = self._request("POST", rent_endpoint, json=payload, headers=rent_headers, retry=False)
            response = rent_reply.json()
        except (requests.RequestException, LiumServerError, LiumRateLimitError) as first:
            # A listing can fail along with the POST. It is never proof of ownership. In confirmed-only mode the
            # same-key replay comes first: it names this rent's pod, so the caller can own (and end) it.
            if confirmed_only and not self.supports(RENT_IDEMPOTENCY):
                # A name never proves which order made a pod, so confirmed-only never looks one up.
                raise unconfirmed("The server did not confirm the rent and does not advertise safe replay", []) from first
            if not confirmed_only:
                existing = self._find_pod_by_name(
                    name, executor_info.id, attempts=3, interval=3, exclude=known_pod_ids
                )
                if existing:
                    return existing
            rate_limited = isinstance(first, LiumRateLimitError)  # refused outright: no first rent is still running
            if confirmed_only and not resend and not rate_limited:
                raise unconfirmed(f"The rent of pod {name!r} got no answer ({type(first).__name__}: {first})", []) from first
            time.sleep(RENT_CONFIRMED_RESEND_DELAY_S if confirmed_only and not rate_limited else 1)
            try:
                rent_reply = self._request("POST", rent_endpoint, json=payload, headers=rent_headers, retry=False)
                response = rent_reply.json()
            except Exception as second:
                if (
                    isinstance(first, LiumRateLimitError)
                    and isinstance(second, LiumError)
                    and not isinstance(second, LiumServerError)
                ):
                    raise  # both attempts were refused outright: neither rented
                # One attempt went unanswered (the first, or the second after a 429) and the server may
                # still be working on it; the repeat being refused (409 idempotency_in_progress, 400 while
                # the rent is pending) says nothing about it.
                if isinstance(first, LiumRateLimitError):
                    what = f"the first attempt was rate-limited and the second got no answer ({type(second).__name__}: {second})"
                else:
                    what = (
                        f"the first attempt got no answer ({type(first).__name__}: {first}) and the repeat failed "
                        f"({type(second).__name__}: {second})"
                    )
                raise LiumRentOutcomeUnknownError(
                    f"The rent of pod {name!r} could not be confirmed: {what}; a pod may have been created and "
                    f"be billing — check `lium ps` before renting again",
                    idempotency_key=rent_headers["Idempotency-Key"],
                    pod_name=name,
                    executor_id=executor_info.id,
                    endpoint=rent_endpoint,
                    payload=payload,
                    code="rent_outcome_unknown",
                    hint="Do not rent again until 'lium ps' shows whether the first request created a pod.",
                    request_id=getattr(second, "request_id", None),
                ) from second

        if confirmed_only and (
            not isinstance(response, dict)
            or response.get("success") is False
            or response.get("dry_run")
            or ("id" in response and not _has_rent_id(response["id"]))
            or ("pod_id" in response and not _has_rent_id(response["pod_id"]))
            or ("id" in response and response.get("pod_id", response["id"]) != response["id"])
        ):
            raise unconfirmed("The rent returned no usable confirmation", [])

        # Set when backups were asked for but the account cannot have one yet: the pod rents without it.
        # The body field first; the server sends the same text as a header.
        notice = (response or {}).get("backup_notice") or (getattr(rent_reply, "headers", None) or {}).get(BACKUP_NOTICE_HEADER)

        # API should return pod info
        if response and "id" in response:
            return {**response, "backup_notice": notice} if notice else response

        # The rent route answers {"success": true, "pod_id": ...}: the id is
        # exact, so the pod is read back by it rather than guessed by name. If
        # the listing cannot be read, the id alone is still the truth: the pod
        # exists, and the caller gets its id rather than an error.
        pod_id = (response or {}).get("pod_id")
        if pod_id:
            existing = self._find_pod_by_id(str(pod_id), executor_info.id, attempts=3, interval=2)
            pod = existing or {
                "id": str(pod_id),
                "name": name,
                "status": "PENDING",
                "huid": generate_huid(str(pod_id)),
                "ssh_cmd": None,
                "executor_id": executor_info.id,
            }
            if notice:
                pod["backup_notice"] = notice
            return pod

        if confirmed_only:
            # A name never proves which order made a pod, so confirmed-only never looks one up.
            raise unconfirmed(f"The rent of pod {name!r} was answered without a pod id", [])

        # Fallback: find pod by name after creation
        existing = self._find_pod_by_name(
            name, executor_info.id, attempts=2, interval=3, exclude=known_pod_ids
        )
        if existing:
            return existing

        # A 2xx without a pod id, and no new pod listed: the rent may well have gone through.
        raise LiumRentOutcomeUnknownError(
            f"Failed to create pod{' ' + name if name else ''}: the API answered without a pod id and "
            f"no new pod is listed yet; one may still appear — check `lium ps` before renting again",
            idempotency_key=rent_headers["Idempotency-Key"],
            pod_name=name,
            executor_id=executor_info.id,
            endpoint=rent_endpoint,
            payload=payload,
        )

    def _replay_rent(self, error: LiumRentOutcomeUnknownError) -> Dict[str, Any]:
        """Send the rent behind ``error`` once more with the same ``Idempotency-Key``.

        Private: this checks neither the key's age nor the account. Past the API's retention of the key, or
        under another account, the same key is a new rent; only the MCP server calls this, after its
        ``_replay_blocker`` checks both.

        The API answers a repeated key with the first request's stored outcome: the pod it created, or
        its refusal. Only that one POST is sent (no node check, no lookup by name), so a node that our
        own lost rent made busy cannot be mistaken for a refusal.

        Only a refusal the API marks as the first request's stored answer (``Idempotent-Replayed: true``)
        proves that request rented nothing. A fresh refusal of the replay (a balance or auth check that runs
        before the key is looked up, say) says nothing about a first request that may still be running.

        Returns:
            ``{"id", "name", "executor_id"}`` of the pod the rent created.

        Raises:
            LiumRentOutcomeUnknownError: no answer, the first request is still running or its outcome is
                unknown (``idempotency_in_progress``/``idempotency_outcome_unknown``, replayed or not), or a
                refusal that is not the stored answer to the first request.
            LiumError: the API's stored refusal of the first request: it rented nothing.
        """
        if not (error.endpoint and error.payload is not None):
            raise ValueError("this error does not carry the rent request; it cannot be replayed")
        headers = {**self.headers, "Idempotency-Key": error.idempotency_key}

        def still_unknown(cause: Exception) -> LiumRentOutcomeUnknownError:
            return LiumRentOutcomeUnknownError(
                f"Replaying the rent of pod {error.pod_name!r} did not establish its outcome "
                f"({type(cause).__name__}: {cause})",
                idempotency_key=error.idempotency_key, pod_name=error.pod_name, executor_id=error.executor_id,
                candidates=error.candidates, endpoint=error.endpoint, payload=error.payload,
            )

        url = f"{self.config.base_url}/{error.endpoint.lstrip('/')}"
        try:
            resp = request_same_origin(
                lambda m, u, **kw: requests.request(m, u, headers=headers, timeout=30, **kw), "POST", url, json=error.payload
            )
        except requests.RequestException as e:
            raise still_unknown(e) from e
        replayed = str((getattr(resp, "headers", None) or {}).get("Idempotent-Replayed", "")).lower() == "true"
        try:
            self._raise_for_status(resp, key=self.config.api_key_description)
        except LiumError as e:
            # a stored 409 (price changed, rentals paused, no ports) is a refusal like any other. The in-progress and
            # outcome-unknown 409s say nothing about the first request, even replayed: a backend release older than
            # pending rows replays the stored pending answer (idempotency_outcome_unknown) for a rent that did rent
            if (
                replayed
                and not isinstance(e, (LiumServerError, LiumRateLimitError))
                and e.code not in ("idempotency_in_progress", "idempotency_outcome_unknown")
            ):
                raise
            raise still_unknown(e) from e
        try:
            response = resp.json()
        except ValueError as e:
            raise still_unknown(e) from e
        pod_id = (response or {}).get("id") or (response or {}).get("pod_id")
        if not pod_id:
            raise still_unknown(ValueError("the answer named no pod"))
        # the stored first answer carries the same backup_notice the lost response did
        notice = (response or {}).get("backup_notice") or (getattr(resp, "headers", None) or {}).get(BACKUP_NOTICE_HEADER)
        return {"id": str(pod_id), "name": error.pod_name, "executor_id": error.executor_id,
                **({"backup_notice": notice} if notice else {})}

    def _list_pods_or_none(self) -> Optional[List[PodInfo]]:
        """``ps()`` for the rent lookups: ``None`` when the listing itself failed,
        so a network that is down for the POST is not mistaken for "no pod"."""
        try:
            return self.ps()
        except (requests.RequestException, LiumError):
            return None

    def _find_pod_by_id(
        self, pod_id: str, executor_id: str, *, attempts: int, interval: float
    ) -> Optional[Dict[str, Any]]:
        """The pod ``pod_id`` from ``ps``; the server already committed it, so the
        listing is read at once and only re-read if the row is not there yet."""
        for attempt in range(attempts):
            if attempt:
                time.sleep(interval)
            for pod in self._list_pods_or_none() or []:
                if pod.id == pod_id:
                    return self._created_pod_record(pod, executor_id)
        return None

    def _pod_ids_before_rent(self) -> frozenset:
        """Ids of the pods that exist right now, taken before a rent is sent.

        A listing failure must not turn into a failed ``up``. An empty
        snapshot cannot rule out older pods in a name lookup.
        """
        try:
            return frozenset(pod.id for pod in self.ps())
        except Exception:  # noqa: BLE001 - best effort by design
            return frozenset()


    def _find_pod_by_name(
        self,
        name: Optional[str],
        executor_id: str,
        *,
        attempts: int,
        interval: float,
        exclude: frozenset = frozenset(),
    ) -> Optional[Dict[str, Any]]:
        """The dict :meth:`up` returns for a pod called ``name`` on ``executor_id``, if one
        shows up in ``ps`` (see :meth:`_find_pod_info_by_name`)."""
        pod = self._find_pod_info_by_name(name, executor_id, attempts=attempts, interval=interval, exclude=exclude)
        return None if pod is None else self._created_pod_record(pod, executor_id)

    def _find_pod_info_by_name(
        self,
        name: Optional[str],
        executor_id: Optional[str],
        *,
        attempts: int,
        interval: float,
        exclude: frozenset = frozenset(),
    ) -> Optional[PodInfo]:
        """A pod called ``name`` if one shows up in ``ps``.

        Used when the rent response did not say what it created. With ``executor_id`` the
        executor is matched when the listing includes one, so two pods sharing a generic
        name on different nodes are not confused; ``None`` (a rent-by-spec, where the server
        chose the node) matches on the name alone. Pods whose id is in ``exclude`` (the ones
        that existed before the rent) are never returned.
        """
        if not name:
            return None
        for _ in range(attempts):
            time.sleep(interval)
            for pod in self._list_pods_or_none() or []:
                if pod.id in exclude or pod.name != name:
                    continue
                if (
                    executor_id
                    and pod.executor is not None
                    and pod.executor.id
                    and pod.executor.id != executor_id
                ):
                    continue
                return pod
        return None

    @staticmethod
    def _created_pod_record(pod: PodInfo, executor_id: str) -> Dict[str, Any]:
        """The dict :meth:`up` returns for a pod read back from the listing."""
        return {
            "id": pod.id,
            "name": pod.name,
            "status": pod.status,
            "huid": pod.huid,
            "ssh_cmd": pod.ssh_cmd,
            "executor_id": executor_id,
        }

    def pod_by_name(self, name: str) -> Optional[PodInfo]:
        """The pod called ``name`` — or whose huid or id is ``name`` — if it exists.

        Names are chosen by the caller and huids are what ``lium ps`` prints, so
        both are accepted; the first match wins when several pods share a name.

        Args:
            name: Pod name, huid, or id.

        Returns:
            The matching :class:`PodInfo`, or ``None``.
        """
        for pod in self.ps():
            if name in (pod.name, pod.huid, pod.id):
                return pod
        return None

    @contextmanager
    def rental(
        self,
        *,
        executor_id: str,
        timeout: int = 600,
        **up_kwargs: Any,
    ) -> Generator[PodInfo, None, None]:
        """Rent a pod for a ``with`` block and clean up only its confirmed ID.

        (:meth:`rent` is the other way to rent: by spec, returning a :class:`RentResult`
        the caller owns; ``rental`` is the scoped form that cleans up after itself.)

        Once the response confirms the pod ID, removal runs on return, error,
        interruption and boot failure. If the ID is unknown, the block does not
        run and no pod is removed by name. Check :meth:`ps` before trying again
        because the original request may have started a billing pod; pass
        ``termination_hours`` so such a pod still ends on its own (the hours
        count from when the pod is running, not from the request).
        If :meth:`move` fails on this client, the block keeps the pod and logs a warning
        because the pod may hold the only copy of its files. After a confirmed move Lium deletes
        the old pod; the new one is yours to remove.

        Args:
            executor_id: Target node ID.
            timeout: Seconds to wait for the pod to become ready.
            **up_kwargs: These :meth:`up` arguments: ``name``, ``template_id``, ``image``, ``dockerfile_content``,
                ``volume_id``, ``ports``, ``ssh_keys``, ``ssh_name``, ``enable_volume_encryption``, ``backup_id``,
                ``restore_path``, ``gpu_count``, ``enable_backups``, ``termination_hours``. Any other name raises
                ``TypeError`` before anything is rented.

        Yields:
            The ready :class:`PodInfo`.

        Example:
            >>> with lium.rental(executor_id=node.id, name="job") as pod:
            ...     lium.exec(pod, command="nvidia-smi")
        """
        rent_args = dict(
            name="Your Pod", template_id=None, image=None, dockerfile_content=None, volume_id=None,
            ports=None, ssh_keys=None, ssh_name=None, enable_volume_encryption=None,
            backup_id=None, restore_path=None, gpu_count=None, enable_backups=True, termination_hours=None,
        )
        unknown = set(up_kwargs) - set(rent_args)
        if unknown:
            raise TypeError(f"rental() got unexpected keyword arguments: {sorted(unknown)}")
        rent_args.update(up_kwargs)

        # Another client can rent on the same node under the same name during this request.
        created: Optional[Dict[str, Any]] = None
        try:
            created = self._rent(executor_id=executor_id, confirmed_only=True, **rent_args)
            ready = self.wait_ready(created, timeout=timeout)
            if ready is None:
                raise LiumError(
                    f"Pod {created.get('id')} did not become ready within {timeout}s"
                )
            yield ready
        finally:
            if created is not None:
                moved = self._moves.get(created["id"], UNSET)
                if moved is UNSET:
                    self._remove_quietly(created)
                elif moved is None:
                    logger.warning(
                        "lium: pod %s was not removed: its move failed, and it may hold the only copy of its files",
                        created["id"],
                    )

    def run_job(
        self,
        *,
        command: str,
        gpu_type: str,
        max_cost_usd: float,
        deadline_s: float,
        gpu_count: int = 1,
        inputs: Optional[Dict[str, str]] = None,
        outputs: Optional[Dict[str, str]] = None,
        env: Optional[Dict[str, str]] = None,
        name: Optional[str] = None,
        boot_timeout: float = 600,
        output_reserve_s: float = 120,
        output_tail_bytes: int = 16 << 20,
        max_download_bytes: int = 10 << 30,
        **rent_kwargs: Any,
    ) -> JobResult:
        """Run one bounded job on a rented GPU and remove the pod; never raises for the job's outcome.

        Rents the cheapest node that fits (:meth:`rent`), schedules the pod's removal server-side
        for the earlier of ``deadline_s`` and the moment the rental has cost ``max_cost_usd`` at
        its initial hourly price (both counted from just before the rent request), waits for it,
        uploads ``inputs``, runs ``command`` under ``bash -c`` bounded by the time left, downloads
        ``outputs`` (after a failure or a timeout too; each transfer bounded by the time left),
        then deletes the pod, waits until it is gone and reads its billed cost.

        An interruption before the rental response can leave a billing pod. Check :meth:`ps`.
        The job never deletes by name. With no confirmed ID, the timer sent with the rent
        (``termination_hours``) still applies if the pod starts. The limits are best
        effort: scheduled removal is processed periodically, so charges can exceed the budget.

        Args:
            command: Shell command to run on the pod.
            gpu_type, gpu_count: What to rent, as in :meth:`rent`.
            max_cost_usd: Approximate compute budget in USD, boot and copying included.
            deadline_s: Wall-clock ceiling in seconds from this call, boot and copying included.
            inputs: ``{local path: remote path}`` uploaded before the command runs.
            outputs: ``{remote path: local path}`` downloaded after it ends.
            env: Environment for the command, sent as :meth:`exec` sends it.
            name: Pod name prefix (default ``job``). An eight-digit hex suffix helps find it in :meth:`ps`.
            boot_timeout: Seconds to wait for the pod to become ready (never past the limits).
            output_reserve_s: Seconds kept back from the command for copying outputs.
            output_tail_bytes: Keep the last this many bytes of stdout and of stderr each (16 MiB;
                ``0`` keeps none). The timeout check does not depend on it.
            max_download_bytes: Refuse an output file past this size (10 GiB); it is reported
                in ``missing_outputs``.
            **rent_kwargs: Jobs require ``confirmed_only=True`` and set it internally; neither it nor
                ``dry_run`` can be passed. Other :meth:`rent`
                constraints (``max_price_per_gpu_hour``, ``template_id``, ``min_vram_gb``, ``country``, ...)
                pass through. The timer sent with the rent is the smallest of ``termination_hours``, the
                deadline rounded up to whole hours, and 720; the server counts it from pod start. Once the
                pod runs, the job stops at the earlier of that end and the budget/deadline cutoff. If
                the pod never became ready and its deletion fails, the cleanup only retries the
                removal sent right after the rent (when the budget/deadline cutoff is the earlier end);
                otherwise the server's own ``termination_hours`` ends the pod (``cleanup`` is ``"unknown"``).

        Returns:
            A :class:`JobResult`: ``status`` is one of ``succeeded``, ``failed``, ``timed_out``,
            ``budget_exhausted``, ``rent_failed``, ``boot_failed`` or ``error``; ``cleanup`` says
            whether the pod's removal was confirmed (``removed``), left to the acknowledged schedule
            (``scheduled``) or neither (``unknown``); ``cost_usd`` is the billed cost, read only
            after a confirmed removal, ``estimated_cost_usd`` the price times the rented time.

        Example:
            >>> r = lium.run_job(command="python train.py", gpu_type="H100", max_cost_usd=5,
            ...                  deadline_s=1800, inputs={"train.py": "/root/train.py"},
            ...                  outputs={"/root/model.pt": "model.pt"})
            >>> r.status, r.exit_code, r.cleanup, r.cost_usd
        """
        return run_job(
            self, command=command, gpu_type=gpu_type, max_cost_usd=max_cost_usd, deadline_s=deadline_s,
            gpu_count=gpu_count, inputs=inputs, outputs=outputs, env=env, name=name,
            boot_timeout=boot_timeout, output_reserve_s=output_reserve_s,
            output_tail_bytes=output_tail_bytes, max_download_bytes=max_download_bytes, **rent_kwargs,
        )

    def _remove_quietly(self, pod: Union[Dict[str, Any], PodInfo]) -> None:
        """Best-effort removal for cleanup paths; a failure here must not mask the real error."""
        pod_id = pod.id if isinstance(pod, PodInfo) else pod.get("id")
        if not pod_id:
            return
        try:
            self._request("DELETE", f"/pods/{pod_id}")
        except Exception as exc:  # noqa: BLE001 - cleanup must not raise
            warnings.warn(
                f"lium: could not remove pod {pod_id} ({exc}); remove it with 'lium rm'",
                stacklevel=3,
            )

    def rent(
        self,
        *,
        gpu_type: str,
        gpu_count: int = 1,
        name: str = "Your Pod",
        template_id: Optional[str] = None,
        dockerfile_content: Optional[str] = None,
        build_context_sha256: Optional[str] = None,
        min_vram_gb: Optional[float] = None,
        min_cpus: Optional[int] = None,
        min_ram_gb: Optional[float] = None,
        min_disk_gb: Optional[float] = None,
        min_download_mbps: Optional[float] = None,
        min_ports: Optional[int] = None,
        max_price_per_gpu_hour: Optional[float] = None,
        country: Optional[str] = None,
        docker_in_docker: Optional[bool] = None,
        interconnect: Optional[str] = None,
        volume_id: Optional[str] = None,
        ports: Optional[int] = None,
        ssh_keys: Optional[List[str]] = None,
        ssh_name: Optional[str] = None,
        enable_volume_encryption: bool | None = None,
        backup_id: Optional[str] = None,
        restore_path: Optional[str] = None,
        dry_run: bool = False,
        confirmed_only: bool = False,
        termination_hours: Optional[int] = None,
        enable_backups: bool = True,
        enable_jupyter: bool = False,
    ) -> RentResult:
        """Rent the cheapest available node that satisfies a spec, without listing the fleet.

        When the backend advertises ``rent_by_spec`` (``GET /version``), one call to
        ``POST /executors/rent-by-spec`` selects and rents: the server picks the cheapest
        ``$/GPU·h`` node that meets every constraint (ties: faster ingress, then reliability,
        then id), rents it under its own locks and, if that node is taken meanwhile, tries the
        next candidate. Against an older backend the same arguments make today's client-side
        pick — list, filter, cheapest exact match — and rent it with :meth:`up`.

        Args:
            gpu_type: Short or full GPU name — ``"H100"``, ``"RTX4090"``, ``"NVIDIA H200"``.
            gpu_count: GPUs to rent (default 1). Server-side this also admits a split of a
                larger node when its provider allows one; client-side it is the node's size.
            name: Pod name.
            template_id: Template to run: its ID, or the name or HUID of one of your templates.
                Omitted: the node's recommended image.
                Mutually exclusive with ``dockerfile_content``.
            dockerfile_content: Build the image from this Dockerfile instead (see :meth:`up`).
            build_context_sha256: The build context of ``dockerfile_content`` (see :meth:`up`).
            min_vram_gb, min_cpus, min_ram_gb, min_disk_gb, min_download_mbps, min_ports:
                Floors on the host; a host that does not report the figure does not qualify.
            max_price_per_gpu_hour: Ceiling on ``price_per_gpu``.
            country: ISO country code.
            docker_in_docker: Require a sysbox host.
            interconnect: ``"nvlink"`` — every GPU pair on NVLink (unreported counts as no).
                Client-side only: a rent-by-spec backend has no such field, so the call is
                refused there rather than sent with a constraint the server would not check.
            volume_id, ports, ssh_keys, ssh_name, enable_volume_encryption, backup_id,
                restore_path, termination_hours, enable_backups: as in :meth:`up`.
            confirmed_only: Require the rent response or its same-key replay to identify the pod.
                Use this before running commands or deleting a new pod. By default a lost response
                can be recovered by name, which another caller can reuse. If the outcome is unknown,
                the pod may be billing. Check :meth:`ps` before renting again. A preview needs no ID.
            dry_run: Choose and price only; nothing is rented and no SSH key is registered
                with the account. Against a rent-by-spec backend the request still carries
                your SSH public key (``ssh_keys`` or the configured key: the server validates
                a dry run as a rent); the client-side pick needs no key.

        Returns:
            :class:`RentResult` — the node, the GPUs rented, the hourly price, the pod (``None``
            on a dry run), the template used, how many nodes qualified and the runners-up.

        Raises:
            LiumError: No node satisfies the spec. The message names the constraint that
                left no candidate and the best value on offer, e.g.
                ``min_cpus=64: none of the 12 node(s) matching the earlier constraints
                satisfies it; the best on offer is 48``.
            LiumError: ``interconnect`` was given and the backend rents by spec (nothing is
                registered or rented).
            LiumServerError, LiumRateLimitError, requests.RequestException: the rent-by-spec
                response was lost. By default, the pod is looked up by name for ~9 s and returned when it
                appears. If it does not appear, a backend that honours the Idempotency-Key
                (``rent_idempotency``) gets the rent once more with the same key, which replays
                the first answer instead of renting again; after an ambiguous resend the pod is
                looked up once more, and no third request is sent. A backend without the key
                gets no resend, since a repeat could rent a second node; if no pod is found there,
                the error propagates and the pod may still exist — check :meth:`ps`.
            LiumError: code ``rent_outcome_unknown``: a confirmed-only rent could not be confirmed,
                or the resend got no usable answer (lost,
                5xx, 429, ``idempotency_in_progress``/``idempotency_outcome_unknown``, or refused for
                authentication, permission or balance) and the pod was not listed; either request may
                have rented it — check :meth:`ps` before renting again.
        """
        if template_id is not None and dockerfile_content is not None:
            raise ValueError("Provide either template_id or dockerfile_content, not both")
        if bool(backup_id) != bool(restore_path):
            raise ValueError("backup_id and restore_path must be provided together")

        spec = {
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "min_vram_gb": min_vram_gb,
            "min_cpus": min_cpus,
            "min_ram_gb": min_ram_gb,
            "min_disk_gb": min_disk_gb,
            "min_download_mbps": min_download_mbps,
            "min_ports": min_ports,
            "max_price_per_gpu_hour": max_price_per_gpu_hour,
            "country": country,
            "docker_in_docker": docker_in_docker,
            "interconnect": interconnect,
        }
        spec = {key: value for key, value in spec.items() if value is not None}
        template_id = self._resolve_template_id(template_id)
        if enable_volume_encryption is None and (template_id is not None or dockerfile_content is not None):
            enable_volume_encryption = self._template_offers_volume_encryption(template_id)
        # with no template, None stays: _rent_on_server defaults it, up() reads the default template
        rental = {
            "confirmed_only": confirmed_only,
            "name": name,
            "template_id": template_id,
            "dockerfile_content": dockerfile_content,
            "build_context_sha256": build_context_sha256,
            "volume_id": volume_id,
            "ports": ports,
            "ssh_keys": ssh_keys,
            "ssh_name": ssh_name,
            "enable_volume_encryption": enable_volume_encryption,
            "backup_id": backup_id,
            "restore_path": restore_path,
            "termination_hours": termination_hours,
            "enable_backups": enable_backups,
            "enable_jupyter": enable_jupyter,
        }
        if self.supports(RENT_BY_SPEC):
            return self._rent_on_server(spec, rental, dry_run)
        return self._rent_client_side(spec, rental, dry_run)

    def _rent_on_server(self, spec: Dict[str, Any], rental: Dict[str, Any], dry_run: bool) -> RentResult:
        # RentBySpecRequest has no `interconnect` field: the server would drop the key and rent a
        # node without checking it. Refuse before anything is registered or rented.
        if "interconnect" in spec:
            raise LiumError(
                "interconnect is not a constraint this backend's rent-by-spec accepts, so it would "
                "rent a node without checking it. Drop interconnect, or pick the node with ls() and "
                "rent it with up()."
            )
        # The server's RentBySpecRequest requires user_public_key on a dry run too (it validates
        # the request as a rent), so the key is needed either way; only the registration is skipped.
        ssh_material = rental["ssh_keys"] or self.config.ssh_public_keys
        if not ssh_material:
            raise ValueError("No SSH keys found")
        if not dry_run:
            self._ensure_ssh_keys_registered(ssh_material, name=rental["ssh_name"])

        payload = {
            **spec,
            "pod_name": rental["name"],
            "template_id": rental["template_id"],
            "dockerfile_content": rental["dockerfile_content"],
            "volume_id": rental["volume_id"],
            "user_public_key": ssh_material,
            "initial_port_count": rental["ports"],
            # the server picks Lium's recommended template for the node, which supports it
            "enable_volume_encryption": (
                True if rental["enable_volume_encryption"] is None else rental["enable_volume_encryption"]
            ),
            "backup_log_id": rental["backup_id"],
            "restore_path": rental["restore_path"],
            "enable_backups": rental["enable_backups"],
            "dry_run": dry_run,
            **({"build_context_sha256": rental["build_context_sha256"]} if rental["build_context_sha256"] else {}),
        }
        if rental["termination_hours"] is not None:
            payload["termination_hours"] = rental["termination_hours"]
        payload["enable_jupyter"] = bool(rental.get("enable_jupyter"))
        gpu_count = int(spec.get("gpu_count") or 1)
        # A rent is billable and a lost response may have succeeded server-side, so it is never
        # retried blindly; a dry run rents nothing and keeps the retries. Pods that exist before
        # the rent can never be the one it created (see `up`).
        require_id = rental["confirmed_only"] and not dry_run
        known_pod_ids = frozenset() if dry_run or require_id else self._pod_ids_before_rent()
        # No key on a dry run: the backend keeps a key whose request failed as pending, so its
        # transient retry would get a permanent 409 idempotency_outcome_unknown for a rent of nothing.
        rent_headers = self.headers if dry_run else {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        try:
            data = self._request(
                "POST", "/executors/rent-by-spec", json=payload, headers=rent_headers, retry=dry_run
            ).json()
        except (requests.RequestException, LiumServerError, LiumRateLimitError) as first:
            if dry_run:
                raise
            # The server may have rented before the response was lost: hand back the pod it
            # created rather than an error next to a billing pod. When no pod appears, the rent is
            # resent once with the same key only on a backend that honours it (it replays the first
            # answer); elsewhere a second rent-by-spec could pick another node, so the error
            # propagates and the docstring tells the caller to check `ps`.
            found = self._rented_pod_result(rental, gpu_count, known_pod_ids)
            if found is not None:
                return found
            if not self.supports(RENT_IDEMPOTENCY):
                if require_id:
                    raise LiumError(
                        "The rent got no answer. A pod may be billing. Check ps() before renting again.",
                        code="rent_outcome_unknown",
                    )
                raise
            # a 429 was refused outright, so no first rent is still running to wait out
            time.sleep(RENT_CONFIRMED_RESEND_DELAY_S if require_id and not isinstance(first, LiumRateLimitError) else 1)
            try:
                data = self._request(
                    "POST", "/executors/rent-by-spec", json=payload, headers=rent_headers, retry=False
                ).json()
            except (requests.RequestException, LiumError) as exc:
                # Either POST may have rented: an ambiguous resend is answered by looking again,
                # never by a third POST. A definite refusal propagates as it is. An auth or balance
                # refusal only refuses the resend (the first rent may have spent the balance), so
                # it says nothing about the first request's outcome (review).
                transient = isinstance(exc, (requests.RequestException, LiumServerError, LiumRateLimitError))
                refused_resend_only = isinstance(exc, (LiumAuthError, LiumPermissionError))
                if (
                    not transient
                    and not refused_resend_only
                    and exc.code not in ("idempotency_in_progress", "idempotency_outcome_unknown")
                ):
                    raise
                found = self._rented_pod_result(rental, gpu_count, known_pod_ids)
                if found is not None:
                    return found
                # Every unresolved resend keeps the warning: a plain 502/429 would get the CLI's
                # "Retry", and a re-run sends a fresh key that can rent a second node (review).
                raise LiumError(
                    f"The rent got no answer and its resend did not settle it ({exc}); the pod may be "
                    "rented: check ps() before renting again",
                    code="rent_outcome_unknown",
                ) from exc
        try:
            result = self._server_rent_result(data, rental["name"], gpu_count, dry_run)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, LiumError) as exc:
            # A malformed reply is not a refusal. Do not invite another billable request.
            if not require_id:
                raise
            raise LiumError(
                "The rent response could not be read. A pod may be billing. Check ps() before renting again.",
                code="rent_outcome_unknown",
            ) from exc
        if require_id and (
            data.get("success", True) is not True
            or result.dry_run
            or not result.pod
            or not _has_rent_id(result.pod.get("id"))
            or not _has_rent_id(result.executor.id)
        ):
            raise LiumError(
                "The rent returned no usable confirmation. A pod may be billing. Check ps() before renting again.",
                code="rent_outcome_unknown",
            )
        return result

    def _server_rent_result(self, data: Dict[str, Any], name: str, gpu_count: int, dry_run: bool) -> RentResult:
        executor = self._dict_to_executor_info(data.get("selected_executor") or {})
        if executor is None:
            raise LiumError("rent-by-spec returned no node")
        pod_id = data.get("pod_id")
        return RentResult(
            executor=executor,
            price_per_hour=float(data.get("price_per_hour") or executor.price_per_hour),
            gpu_count=gpu_count,
            pod=None
            if pod_id is None
            else {"id": pod_id, "name": name, "status": "PENDING", "executor_id": executor.id},
            template_id=data.get("template_id"),
            candidates=int(data.get("candidates") or 1),
            alternatives=list(data.get("alternatives_considered") or []),
            attempts=int(data.get("attempts") or 0),
            dry_run=bool(data.get("dry_run", dry_run)),
            server_side=True,
            backup_notice=data.get("backup_notice"),
        )

    def _rented_pod_result(
        self, rental: Dict[str, Any], gpu_count: int, known_pod_ids: frozenset
    ) -> Optional[RentResult]:
        """Best-effort name recovery only for callers that allow it."""
        if rental["confirmed_only"]:
            return None
        pod = self._find_pod_info_by_name(rental["name"], None, attempts=3, interval=3, exclude=known_pod_ids)
        if pod is None or pod.executor is None:
            return None
        return RentResult(
            executor=pod.executor,
            price_per_hour=pod.executor.price_per_hour,  # ps() anchors it on the pod's billed price
            gpu_count=gpu_count,
            pod=self._created_pod_record(pod, pod.executor.id),
            template_id=rental["template_id"],
            candidates=1,
            attempts=1,
            server_side=True,
        )

    def _rent_client_side(self, spec: Dict[str, Any], rental: Dict[str, Any], dry_run: bool) -> RentResult:
        # Today's pick, for a backend without rent-by-spec: cheapest $/GPU·h node with exactly
        # gpu_count GPUs that meets the constraints; ties keep the faster ingress, then the id.
        executors = self.ls(gpu_type=spec["gpu_type"])
        matches = [e for e in executors if _satisfies_spec(e, spec)]
        if not matches:
            on_offer = sorted({f"{e.gpu_count}x{e.gpu_type} ${e.price_per_hour:.2f}/h" for e in executors})
            hint = f" Available: {', '.join(on_offer)}." if on_offer else ""
            wanted = ", ".join(f"{key}={value}" for key, value in spec.items())
            raise LiumError(f"No node matches {wanted}.{hint}")
        matches.sort(key=lambda e: (e.price_per_gpu or float("inf"), -e.download_speed, e.id))
        executor = matches[0]
        alternatives = [
            {
                "id": e.id,
                "machine_name": e.machine_name,
                "gpu_count": e.gpu_count,
                "price_per_gpu": e.price_per_gpu,
                "price_per_hour": e.price_per_hour,
                "download_mbps": e.download_speed,
                "country_code": (e.location or {}).get("country_code"),
            }
            for e in matches[1:6]
        ]
        pod = None
        if not dry_run:
            pod = self.up(
                executor_id=executor.id,
                name=rental["name"],
                confirmed_only=rental["confirmed_only"],
                template_id=rental["template_id"],
                dockerfile_content=rental["dockerfile_content"],
                build_context_sha256=rental["build_context_sha256"],
                volume_id=rental["volume_id"],
                ports=rental["ports"],
                ssh_keys=rental["ssh_keys"],
                ssh_name=rental["ssh_name"],
                enable_volume_encryption=rental["enable_volume_encryption"],
                backup_id=rental["backup_id"],
                restore_path=rental["restore_path"],
                termination_hours=rental["termination_hours"],
                enable_backups=rental["enable_backups"],
                enable_jupyter=rental["enable_jupyter"],
            )
        return RentResult(
            executor=executor,
            price_per_hour=executor.price_per_hour,
            gpu_count=executor.gpu_count,  # exact match on gpu_count: the whole node is rented
            pod=pod,
            template_id=rental["template_id"],
            candidates=len(matches),
            alternatives=alternatives,
            attempts=0 if dry_run else 1,
            dry_run=dry_run,
            server_side=False,
            backup_notice=(pod or {}).get("backup_notice"),
        )

    def pod(
        self,
        pod_id: str
    ) -> Dict[str, Any]:
        """Retrieve detailed information about a specific pod.

        Args:
            pod_id: The unique identifier of the pod to retrieve.

        Returns:
            Raw pod data dictionary including template, node, status, and connection info.
        """
        return self._request("GET", f"/pods/{pod_id}").json()

    def logs(
        self,
        pod_id: str,
        *,
        tail: int = 100,
        follow: bool = False,
    ) -> Generator[bytes, None, None]:
        """Stream logs from a pod.

        Args:
            pod_id: The unique identifier of the pod.
            tail: Number of lines to retrieve from the end of the logs (default: 100).
            follow: If True, stream logs continuously (default: False).

        Yields:
            Log lines as bytes.
        """
        params = {"tail": tail, "follow": str(follow).lower()}

        try:
            response = self._request(
                "GET",
                # the id comes from the caller: quoted so a stray "/" or "?" cannot point the request at another route
                f"/pods/{quote(str(pod_id), safe='')}/logs",
                params=params,
                stream=True,
                timeout=None if follow else 30,
            )
        except LiumNotFoundError as e:
            raise LiumNotFoundError(
                f"Pod not found: {pod_id}", code=e.code, hint=e.hint, request_id=e.request_id
            ) from None

        with response:
            for line in response.iter_lines():
                if line:
                    yield line

    def edit(
        self,
        pod_id: str,
        **kwargs
    ) -> Dict[str, Any]:
        """Edit a pod's template configuration.

        Updates the template associated with a pod by merging the provided
        keyword arguments with the existing template settings.

        Args:
            pod_id: The unique identifier of the pod whose template to edit.
            **kwargs: Template fields to update. Common fields include:
                - docker_image (str): Docker image repository.
                - docker_image_tag (str): Docker image tag.
                - startup_commands (str): Commands to run on container start.
                - internal_ports (List[int]): Ports to expose.
                - environment (Dict[str, str]): Environment variables.
                - volumes (List[str]): Volume mount paths.

        Returns:
            Updated template data dictionary from the API.

        Example:
            >>> lium.edit(pod_id, startup_commands="python main.py", environment={"DEBUG": "1"})
        """
        pod = self.pod(pod_id=pod_id)
        template_id = pod["template"]["id"]
        # The pod row's template omits docker_credential_id, supports_docker, ...; the PUT writes every
        # field it is given, so the base is the template row itself. Its NULL columns (volumes, environment,
        # entrypoint on most older templates) are dropped: the PUT accepts none of them as null.
        template = self._request("GET", f"/templates/{template_id}").json()

        payload = {
            **{k: v for k, v in template.items() if v is not None},
            **kwargs,
        }
        # Public pod templates are temporary, but the PUT requires temporary templates to be private.
        # Keep a true one_time_template: omitting it resets the backend's cleanup flag.
        payload.pop("is_temporary", None)
        if not payload.get("one_time_template"):
            payload.pop("one_time_template", None)

        result = self._request("PUT", f"/templates/{template_id}", json=payload).json()
        # The backend routes this PUT into a container reboot (pod_service.edit_pod ->
        # reboot_rental_container), so the pod's SSH host key changes with it.
        forget_host_key(pod_id)
        # a PodInfo with the pod's ssh address, so the lium exec control master into the old container is closed too
        self._release_ssh(PodInfo(
            id=pod_id, name=pod.get("pod_name", ""), status=pod.get("status", ""), huid=generate_huid(pod_id),
            ssh_cmd=pod.get("ssh_connect_cmd"), ports={}, created_at="", updated_at="", executor=None, template={},
            removal_scheduled_at=None, jupyter_installation_status=None, jupyter_url=None,
        ))
        return result

    def ls(
        self,
        *,
        gpu_type: Optional[str] = None,
        gpu_count: Optional[int] = None,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        max_distance_miles: Optional[int] = None,
        min_cuda_version: Optional[float] = None,
        min_cpus: Optional[int] = None,
        nvlink: Optional[bool] = None,
        min_download_mbps: Optional[float] = None,
        reliable: Optional[bool] = None,
        include_split: bool = False,
        view: str = "summary",
    ) -> List[ExecutorInfo]:
        """List available nodes.

        Args:
            gpu_type: Optional GPU filter such as ``"A100"`` or ``"H200"``.
            gpu_count: Only nodes with exactly this many GPUs free (default ``None``: any count). A larger
                node that would rent this many of its free GPUs is left out unless ``include_split`` is set.
            lat: Optional latitude for geospatial filtering. Must be used together with ``lon`` and ``max_distance_miles``.
            lon: Optional longitude for geospatial filtering. Must be used together with ``lat`` and ``max_distance_miles``.
            max_distance_miles: Optional radius (in miles) for geospatial filtering. Must be used together with ``lat`` and ``lon``.
            min_cuda_version: Optional minimum CUDA version to require (e.g. ``12.4``). Nodes whose
                ``max_cuda_version`` is ``None`` or below this threshold are excluded. NVIDIA drivers are
                backward compatible, so a node with a higher driver CUDA version satisfies the requirement.
            min_cpus: Optional minimum CPU thread count (``specs.cpu.count``). Nodes that report fewer
                CPUs, or none, are excluded.
            nvlink: ``True`` keeps only nodes where Lium's node checks saw every GPU pair on NVLink
                (:attr:`ExecutorInfo.nvlink`). Nodes with no verdict yet are excluded — a renter who asks
                for NVLink must not be handed a PCIe box. ``False``/``None`` do not filter.
            min_download_mbps: Minimum Download in Mbps, judged on
                :attr:`ExecutorInfo.effective_download_speed_mbps` (the figure ``lium ls`` shows as
                Download). Nodes with no figure are excluded.
            reliable: ``True`` hides nodes whose rents often fail to start: 2 or more failed starts in the
                last 7 days, at least 30% of the node's rents (:attr:`ExecutorInfo.frequent_rent_failures`).
                ``False``/``None`` do not filter.
            include_split: With ``gpu_count``, also list nodes with more GPUs free that rent ``gpu_count`` of
                them (without Jupyter: :attr:`ExecutorInfo.min_gpu_count_ssh_only`). Pass the same ``gpu_count``
                to :meth:`up`: without it the rent takes, and bills, every free GPU of the node.
            view: ``"summary"`` (default) asks the API for the fields a listing reads — price, GPU/CPU/RAM/disk
                headline specs, location, tier, network; an API that does not know the parameter returns the
                full row. ``"full"`` asks for the whole public node-check scrape in :attr:`ExecutorInfo.specs` (verified
                ports, checksums, per-GPU card fields). What the renters' pods are doing (docker containers, GPU
                processes, per-GPU load, memory in use, current clocks and PCIe link) is not served; a renter reads
                their own pod's load with :meth:`gpu_stats`.

        Returns:
            A list of :class:`ExecutorInfo` objects that satisfy the filters.
        """
        # no `size`: the API applies it only together with `page`, and a bare `size` made the
        # request miss the server's listing cache (DAH-3052)
        params: Dict[str, Any] = {"view": view}
        # Sent to the server (which filters when it knows the parameters) AND applied below, so the
        # result is the same against a backend that predates them.
        if nvlink:
            params["nvlink"] = "true"
        if min_download_mbps is not None:
            params["min_download_mbps"] = min_download_mbps
        if reliable:
            params["reliable_only"] = "true"
        if gpu_type:
            # Try to map short GPU name to full machine name
            machine_name = self._resolve_machine_name(gpu_type)
            if machine_name:
                params["machine_names"] = machine_name
            else:
                # If no match found, use the input as-is (might be already a full name)
                params["machine_names"] = gpu_type
        if gpu_count:
            params["gpu_count_gte"] = gpu_count
            if not include_split:
                params["gpu_count_lte"] = gpu_count
        if lat is not None and lon is not None:
            params["lat"] = lat
            params["lon"] = lon
            if max_distance_miles is not None:
                params["max_distance_mile"] = max_distance_miles
        elif max_distance_miles is not None:
            params["max_distance_mile"] = max_distance_miles

        data = self._request("GET", "/executors", params=params).json()
        executors = [self._dict_to_executor_info(d) for d in data]
        executors = [e for e in executors if e]  # Filter None values

        if min_cuda_version is not None:
            executors = [
                e for e in executors
                if e.max_cuda_version is not None and e.max_cuda_version >= min_cuda_version
            ]
        if nvlink:
            executors = [e for e in executors if e.nvlink is True]
        if reliable:
            executors = [e for e in executors if e.frequent_rent_failures is not True]
        if min_download_mbps is not None:
            executors = [
                e for e in executors
                if e.effective_download_speed_mbps is not None and e.effective_download_speed_mbps >= min_download_mbps
            ]

        if min_cpus is not None:
            executors = [e for e in executors if e.cpu_count is not None and e.cpu_count >= min_cpus]
        if gpu_count and include_split:
            executors = [
                e for e in executors
                if (e.available_gpu_count if e.available_gpu_count is not None else e.gpu_count) == gpu_count
                or (not e.whole_host_only_ssh_only and (e.min_gpu_count_ssh_only or 1) <= gpu_count)
            ]

        return executors

    def ps(self, *, api_key_id: Optional[str] = None) -> List[PodInfo]:
        """List active pods.

        Args:
            api_key_id: Only the pods rented through this API key (``GET /pods?api_key_id=…``).
                A server without the filter ignores the parameter and lists every pod the caller can see.

        Returns:
            List of :class:`PodInfo` objects: the caller's pods, starting and stopped ones too.
        """
        params = {"api_key_id": api_key_id} if api_key_id else None
        data = self._request("GET", "/pods", params=params).json()

        pods = []
        for d in data:
            executor = self._dict_to_executor_info(d.get("executor") or {}) if d.get("executor") else None
            # The /pods endpoint returns the authoritative total $/h as pod.price; the
            # nested executor.price_per_gpu is not populated in this payload. Anchor
            # executor.price_per_hour on pod.price and derive per-GPU from it. The
            # executor describes the WHOLE host and stays so; for a GPU-split rental
            # (1 GPU of a 3×3090 node) the pod row's own gpu_count is the billed count,
            # so per-GPU is pod.price over that count when the API sent one.
            pod_price = d.get("price")
            pod_gpu_count = _pod_gpu_count(d)
            if executor is not None and pod_price is not None:
                executor.price_per_hour = float(pod_price)
                executor.price_per_gpu = float(pod_price) / max(1, pod_gpu_count or executor.gpu_count)
            pods.append(PodInfo(
                id=d.get("id", ""),
                name=d.get("pod_name", ""),
                status=d.get("status", "unknown"),
                huid=generate_huid(d.get("id", "")),
                ssh_cmd=d.get("ssh_connect_cmd"),
                ports=d.get("ports_mapping", {}),
                created_at=d.get("created_at", ""),
                updated_at=d.get("updated_at", ""),
                executor=executor,
                template=d.get("template", {}),
                removal_scheduled_at=d.get("removal_scheduled_at"),
                jupyter_installation_status=d.get("jupyter_installation_status"),
                jupyter_url=d.get("jupyter_url"),
                enable_volume_encryption=d.get("enable_volume_encryption"),
                volume_encryption_status=d.get("volume_encryption_status"),
                estimated_ready_seconds=d.get("estimated_ready_seconds"),
                eta_basis=d.get("eta_basis"),
                phase=d.get("phase"),
                pull_progress=_pull_progress(d),
                gpu_count=pod_gpu_count,
                workspace_id=d.get("workspace_id"),
                cluster_id=d.get("cluster_id"),
                cluster_node_index=d.get("cluster_node_index"),
                cluster_overlay_ip=d.get("cluster_overlay_ip"),
                # the key that rented the pod (the server names it `api_key_id`; the pod row's own
                # column is `created_by_api_key_id`); None for a session rent or an older server
                api_key_id=_pod_api_key_id(d),
                api_key_name=d.get("api_key_name"),
                api_key_stamped="api_key_id" in d or "created_by_api_key_id" in d,
                local_volume_path=d.get("local_volume_path"),
                billing_paused=d.get("billing_paused") is True,
                node_offline=d.get("node_offline") is True,
                node_runtime_down=d.get("node_runtime_down") is True,
            ))

        return pods

    def billing_statement(
        self,
        *,
        start_day: Optional[str] = None,
        end_day: Optional[str] = None,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The account's pod charges grouped by pod (``GET /billing/statement``), most recently billed first.

        Every pod the account was charged for in the period — removed pods included — with ``days``, one
        entry per ledger row, oldest first; a UTC day can have more than one row (for example when billing
        stops and resumes). Each pod's ``total`` is what the ledger
        debited. ``start_day`` / ``end_day`` are UTC billing days (``YYYY-MM-DD``), both inclusive and
        optional. ``api_key_id`` keeps only the pods rented
        through that key (the rows then carry ``api_key_name``); a server without the
        filter ignores it. Returns the server's ``{"start_day", "end_day", "total", "pods": [...]}``.
        A key needs the ``read`` scope.
        """
        params: Dict[str, Any] = {}
        for name, value in (("start_day", start_day), ("end_day", end_day), ("api_key_id", api_key_id)):
            if value:
                params[name] = value
        data = self._request("GET", "/billing/statement", params=params or None).json()
        if not isinstance(data, dict):
            return {"start_day": start_day, "end_day": end_day, "total": 0.0, "pods": []}
        pods = data.get("pods")
        return {**data, "pods": pods if isinstance(pods, list) else []}

    def pod_statement(self, pod_id: str) -> Dict[str, Any]:
        """One pod's charges from the billing ledger (``GET /pods/{id}/statement``): ``total`` is what was debited,
        ``days`` the ledger rows. Readable by any key that may read the pod, unlike :meth:`billing_statement`,
        which needs account-wide ``read`` (a team read key gets 403 there)."""
        data = self._request("GET", f"/pods/{pod_id}/statement").json()
        return data if isinstance(data, dict) else {}

    def pod_feedback(
        self, pod: PodInfo, text: str = "", rating: Optional[int] = None, reason: Optional[str] = None
    ) -> Dict[str, Any]:
        """Leave feedback on a pod's node (``POST /pods/{id}/feedback``): ``rating`` 1-5, ``text``, ``reason``.

        The feedback and its optional rating are recorded and reach Lium support. The pod must still exist; to
        rate a pod you are removing, pass the feedback to :meth:`down` instead.
        """
        if rating is not None and not 1 <= rating <= 5:
            raise ValueError("rating must be 1-5")
        payload = {"feedback_text": text, "rating": rating, "reason": reason}
        return self._request("POST", f"/pods/{pod.id}/feedback", json=payload).json()

    def down(
        self, pod: PodInfo, feedback: Optional[str] = None, rating: Optional[int] = None
    ) -> Dict[str, Any]:
        """Stop a pod.

        Args:
            pod: Pod to terminate.
            feedback: Optional note about the pod's node, sent as the body of the delete call.
            rating: Optional 1-5 rating of the node, sent the same way.

        Returns:
            API response payload from the delete call. The feedback is recorded once per pod, so a
            retried removal does not rate the node twice. It never blocks the removal: feedback the
            API edge refuses (403) is dropped and the pod is removed with a plain delete.
        """
        if rating is not None and not 1 <= rating <= 5:
            raise ValueError("rating must be 1-5")
        payload = None
        if feedback is not None or rating is not None:
            payload = {"feedback_text": feedback or "", "rating": rating, "reason": "unrent"}
        try:
            result = self._request("DELETE", f"/pods/{pod.id}", json=payload).json()
        except LiumPermissionError:
            # the edge WAF refuses some bodies (an http://IPv4 URL, ../../, >64 KB): drop the feedback, not the removal
            if payload is None:
                raise
            result = self._request("DELETE", f"/pods/{pod.id}").json()
        forget_host_key(pod)
        self._release_ssh(pod)
        return result

    def rm(
        self, pod: PodInfo, feedback: Optional[str] = None, rating: Optional[int] = None
    ) -> Dict[str, Any]:
        """Remove pod (alias for :meth:`down`).

        Args:
            pod: Pod to terminate.
            feedback: Optional note about the pod's node.
            rating: Optional 1-5 rating of the node.

        Returns:
            API response payload from the delete call.
        """
        return self.down(pod, feedback=feedback, rating=rating)

    def reboot(self, pod: PodInfo, volume_id: Optional[str] = None) -> Dict[str, Any]:
        """Reboot a pod. This replaces the container and stops its processes.
        Files in the container's writable layer, including those in /tmp, survive only if
        the node still has the old container. Otherwise only the pod's volume and /mnt survive.
        If Docker inside the pod uses an anonymous volume at /var/lib/docker, rebooting
        deletes that volume and the images and named volumes stored there.

        Args:
            pod: Pod to reboot.
            volume_id: Optional volume ID to attach for the reboot request.

        Returns:
            Pod data from the API response after issuing the reboot.
        """
        payload: Dict[str, Optional[str]] = {}
        if volume_id is not None:
            payload["volume_id"] = volume_id

        result = self._request("POST", f"/pods/{pod.id}/reboot", json=payload or {}).json()
        # The reboot replaces the container and with it the SSH host key; the next
        # connection re-pins rather than tripping over the old key.
        forget_host_key(pod)
        self._release_ssh(pod)
        return result

    def move_targets(self, pod: PodInfo) -> Dict[str, Any]:
        """Where :meth:`move` can put a pod (``GET /pods/{id}/move-targets``).

        The API refuses cluster members before listing targets. If the pod stopped for low balance, top up and reboot
        it during the disk grace period if the node still has enough free GPUs. Files on its local volume are kept,
        its other local files are gone. If a reboot failed but the node and its container runtime are up, use Reboot for
        the pod. Otherwise, use Replace node if available on the cluster bar on lium.io.
        A pod without a template gets targets too, but :meth:`move` cannot move it.

        Returns:
            The API's answer: ``targets``, up to 10 of the cheapest free machines with the pod's GPUs (``executor_id``,
            ``machine_name``, ``gpu_count``, ``price_per_gpu``, ``hourly_price``, ``tier``, ``country_code``, ...), and
            ``backup_completed_at`` and ``backup_id``, when the backup that a move restores was made (UTC) and its ID,
            None without a backup.
        """
        try:
            options = self._request("GET", f"/pods/{pod.id}/move-targets").json()
        except LiumNotFoundError as e:
            raise self._move_unavailable(e)
        except LiumError as e:
            _reword_move_refusal(e)
            if e.code == "conflict" and pod.cluster_id:
                e.hint = (
                    "If the pod stopped for low balance, top up and reboot it during the disk grace period if the node "
                    "still has enough free GPUs. Files on its local volume are kept, its other local files are gone. "
                    "For a failed reboot on a healthy node, reboot the pod again from the portal. "
                    "Otherwise, open the cluster on lium.io and use Replace node if available on the cluster bar"
                )
            raise
        if "backup_id" not in options:  # the API cannot honor the choice of backup
            raise self._move_unavailable()
        return options

    def _check_workspace_key(self) -> None:
        """Refuse a move with a key saved for a workspace unless the server says the key acts there."""
        if not has_workspace_key(self):
            return
        requested = self.config.workspace
        # without a saved ID the error names the workspace: read it now, apart from the answer this client shares
        reader = self.workspaces if self.config.workspace_id else WorkspacesClient(self)
        try:
            workspace, reason = reader.current(), "GET /users/me names no workspace for it"
        except (LiumError, requests.RequestException) as e:
            workspace, reason = None, f"GET /users/me failed: {type(e).__name__}"
        if workspace is None:
            raise LiumError(
                f"The workspace of the key saved for '{requested}' could not be checked ({reason}). The pod was not changed",
                code="workspace_unverified", hint=MOVE_APPROVAL_HINT,
            )
        if acts_elsewhere(workspace, requested, self.config.workspace_id):
            raise LiumError(
                f"The key saved for '{requested}' acts in {workspace.name}. The pod was not changed",
                code="workspace_mismatch",
                hint=f"Save a key that acts there: lium keys create <name> --workspace {shlex.quote(requested)} --save. "
                     f"{MOVE_APPROVAL_HINT}",
            )
        if not self.config.workspace_id:
            raise LiumError(
                f"The pod was not changed: {no_saved_id(workspace, requested)}",
                code="workspace_unverified", hint=MOVE_APPROVAL_HINT,
            )

    @staticmethod
    def _move_unavailable(error: Optional[LiumNotFoundError] = None) -> LiumError:
        if error and (
            error.code not in (None, "not_found", "route_not_found") or str(error) != "Resource not found: Not Found"
        ):
            return error  # keep the API's error for a missing pod, node or template
        return LiumError(
            "This API does not support moves from the CLI or SDK. The pod was not changed.",
            code="move_unavailable",
            request_id=error.request_id if error else None,
            hint="Move it on its page on lium.io. If there is no Move there (bare metal), write to support@lium.io",
        )

    @staticmethod
    def pick_move_target(targets: List[Dict[str, Any]], executor_id: Optional[str] = None) -> Dict[str, Any]:
        """Match a node ID or HUID, or choose the lowest price per GPU (first listed on ties)."""
        if executor_id is None:
            matches = sorted(targets, key=lambda target: target["price_per_gpu"])[:1]
        else:
            matches = [t for t in targets if t["executor_id"] == executor_id] or [
                t for t in targets if generate_huid(t["executor_id"]) == executor_id
            ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise LiumError(
                f"'{executor_id}' names {len(matches)} machines: {', '.join(t['executor_id'] for t in matches)}",
                code="no_move_target", hint="Pass the full ID of the one you want",
            )
        if targets:
            raise LiumError(
                f"The pod cannot move to '{executor_id}': it is not among the cheapest free machines with the pod's GPUs",
                code="no_move_target", hint="Leave the machine out to see the cheapest one, look at its price and the pod's current backup, "
                     "then decide again",
            )
        raise LiumError(
            "No free machine with the pod's GPUs right now; the pod was not changed",
            code="no_move_target", hint="When one is free, look at the machine, its price and the pod's current backup, then decide again. "
                     "Or rent another GPU type with 'lium up'",
        )

    def move(
        self,
        pod: PodInfo,
        executor_id: Optional[str] = None,
        allow_empty: bool = False,
        *,
        expected_price_per_gpu_hour: Optional[float] = None,
        expected_backup_id: Optional[str] = UNSET,
        expected_tier: Optional[str] = None,
        receipt: Optional[Dict[str, Optional[str]]] = None,
    ) -> Dict[str, Any]:
        """Move a standalone pod to another machine with the same GPUs.

        Cluster members: If the pod stopped for low balance, top up and reboot it during the disk grace period if the
        node still has enough free GPUs. Files on its local volume are kept, its other local files are gone.
        If a reboot failed but the node and its container runtime are up, use Reboot for the pod.
        Otherwise, use Replace node if available on the portal's cluster bar.

        A pod built from a Dockerfile has no template and cannot be moved, even if :meth:`move_targets` lists targets and
        a backup. Rent a new pod with :meth:`up` and ``dockerfile_content``, and restore the saved backup there with
        :meth:`restore`. Keep the old pod until the restore has completed.

        Rents the machine with the pod's template, name, SSH keys and scheduled termination, restores the latest backup
        into ``restored`` under the pod's volume, and requests deletion of the old pod as soon as the new one is rented,
        before the files are restored: if the new pod does not start or the restore fails, the files are only in the
        backup. The new pod can start before the old machine confirms it has stopped the old one. If the new pod writes to
        an attached volume at startup, check that the old workload has stopped before you move. Otherwise write to that
        volume only once :meth:`pod_events` of the old pod has an event with ``to_status`` ``DELETED`` and ``reason``
        ``user_initiated``. If history is unavailable, check with an account-wide read key in the original workspace
        or ask support before writing. After ``undeploy_failed`` or on bare metal (a whole server without a container),
        ask support first regardless of the event.
        You can move a pod when its machine is down (:attr:`PodInfo.node_offline`), its container runtime is down
        (:attr:`PodInfo.node_runtime_down`) or a reboot failed. If a standalone pod stopped for low balance, top up first.
        During the disk grace period you can then move it even if the machine is online and its GPUs are rented again.
        After a conflict, check :meth:`ps` for the pod's current status and any replacement.
        Moving ends any reserved term on this pod and may forfeit its deposit.

        Args:
            pod: Pod to move.
            executor_id: Node ID or HUID from :meth:`move_targets`. Default: the cheapest one.
            allow_empty: Allow a move without a backup, losing files outside attached volumes. By default the API
                refuses a move without a backup (:class:`LiumError` with code ``backup_gone``).
            expected_price_per_gpu_hour: The price you agreed to. The API refuses a price more than $0.01 per GPU-hour
                above it (code ``price_changed``). If the price rises later, while the machine is being rented, the
                code can also be ``conflict``. Default: the price :meth:`move_targets` gives at the start of this call.
            expected_backup_id: Pass the ``backup_id`` from :meth:`move_targets`, including ``None`` for an empty
                preview. If it changed by the time this call checks, the move is refused (``backup_gone``).
                Omit this argument to use the latest backup at the start of this call.
            expected_tier: The ``tier`` you agreed to from :meth:`move_targets`. If the machine has another one by the
                time this call checks, the move is refused (``conflict``). Default: its tier at the start of this call.
            receipt: A dict cleared on entry. Only a confirmed move sets ``pod_id`` and ``request_id`` (None if
                unavailable). Check it if a plain ``KeyboardInterrupt`` interrupts the return to your code.

        Returns:
            The new pod as :meth:`up` returns it. It is still starting: pass it to :meth:`wait_ready`.

        Raises:
            LiumError: with code ``already_moved`` when the pod had been moved before. ``data`` has the new pod's
                ``id`` and ``executor_id``. Keep that pod and do not move again. With code ``workspace_mismatch`` or
                ``workspace_unverified`` when the key saved for a workspace acts in another one, or that could not be
                checked. No move was sent.
            LiumRentOutcomeUnknownError: no usable answer, an earlier move of this pod is not finished, or the new pod of
                a refused move could not be removed. The request is sent once and the pod may have moved: remove no pod,
                do not move it again, and write to support@lium.io with the pod's ID and ``request_id``.
            LiumMoveInterruptedError: Ctrl-C while sending the move or processing its reply; a ``KeyboardInterrupt``.
                After confirmation, ``pod_id`` identifies the new pod. Wait for it to start and, if the move used
                a backup, for the restore to finish before using those files.
        """
        if receipt is not None:
            receipt.clear()
        self._moves.setdefault(pod.id, None)
        self._check_workspace_key()
        options = self.move_targets(pod)
        target = self.pick_move_target(options["targets"], executor_id)
        backup_id = options["backup_id"]
        if expected_backup_id is not UNSET and expected_backup_id != backup_id:
            raise LiumError(
                "The current backup does not match your selection. The pod was not changed.",
                code="backup_gone",
                hint=MOVE_CHANGED_HINTS["backup_gone"],
            )
        tier = target.get("tier")
        if expected_tier is not None and tier != expected_tier:
            raise LiumError(
                f"The machine's tier is now {tier}, not {expected_tier}. The pod was not changed.",
                code="conflict", hint=MOVE_APPROVAL_HINT,
            )
        price = target["price_per_gpu"] if expected_price_per_gpu_hour is None else expected_price_per_gpu_hour
        payload = {
            "executor_id": target["executor_id"],
            "expected_price_per_gpu_hour": price,
            "allow_empty": allow_empty,
            "backup_id": backup_id,
            "move_on_failed_start": False,
        }
        if tier is not None:
            payload["expected_tier"] = tier
        candidate_id = confirmed_id = request_id = None

        def submit_move() -> Dict[str, Any]:
            nonlocal candidate_id, confirmed_id, request_id

            # Rent and deletion can take longer than 30 s. Only v2 honors the backup and machine choices,
            # so even a same-origin redirect must not replay the POST on another route.
            reply = self._request(
                "POST",
                f"/pods/{pod.id}/move/v2",
                json=payload,
                retry=False,
                allow_redirects=False,
                timeout=120,
            )
            request_id = reply.headers.get("X-Request-Id")
            try:
                created = reply.json() if 200 <= reply.status_code < 300 else None
            except ValueError:
                created = None
            new_id = created.get("id") if isinstance(created, dict) else None
            candidate_id = new_id if _has_rent_id(new_id) and new_id != pod.id else None
            if candidate_id is None:
                raise LiumServerError("the answer does not confirm a new pod", request_id=request_id)
            moved_to = created.get("executor_id")
            replayed = created.get("replayed")
            if replayed is True or (moved_to and moved_to != target["executor_id"]):
                raise LiumError(
                    f"Pod {pod.id} had already been moved. The new pod is {candidate_id}"
                    + (f" on machine {moved_to}" if moved_to else "") + ". Nothing was rented for this move",
                    code="already_moved", data={"id": candidate_id, "executor_id": moved_to},
                    hint="Keep the new pod and do not move again. 'lium ps' shows its machine and price",
                    request_id=request_id,
                )
            if replayed is not False:
                raise LiumRentOutcomeUnknownError(
                    f"The API returned pod {candidate_id} but did not confirm whether this request moved pod {pod.id}",
                    code="rent_outcome_unknown", executor_id=moved_to, candidates=[candidate_id],
                    hint="Remove no pod and do not move it again. Send both pod IDs and any request ID to support@lium.io",
                    request_id=request_id,
                )
            confirmed_id = candidate_id
            self._moves[pod.id] = (confirmed_id, request_id)
            if receipt is not None:
                receipt.update(pod_id=confirmed_id, request_id=request_id)
            self._release_ssh(pod)  # waits up to 10 s for ssh; the old pod can still answer, so its host key stays pinned
            return {
                "id": confirmed_id,
                "name": created.get("pod_name"),
                "status": created.get("status"),
                "huid": generate_huid(confirmed_id),
                "ssh_cmd": created.get("ssh_connect_cmd") or None,
                "executor_id": created.get("executor_id"),
            }

        try:
            return submit_move()
        except (requests.RequestException, LiumError, KeyboardInterrupt) as e:
            if candidate_id is not None and not isinstance(e, KeyboardInterrupt):
                raise
            if confirmed_id is not None:
                raise LiumMoveInterruptedError.after_confirmation(
                    pod.id, confirmed_id, executor_id=target["executor_id"], request_id=request_id,
                ) from e
            # rental() keeps this pod (_moves) even if the caller catches this error.
            reason = f"{type(e).__name__}: {e}"
            if isinstance(e, KeyboardInterrupt):
                reason = "interrupted"
            elif isinstance(e, LiumError) and not isinstance(e, LiumServerError):
                if e.code != "rent_outcome_unknown":
                    if isinstance(e, LiumNotFoundError):
                        raise self._move_unavailable(e)
                    _reword_move_refusal(e)
                    raise
                reason = "a move may still be in progress"
            request_id = getattr(e, "request_id", None) or request_id
            message = (
                f"The move of pod {pod.id} could not be confirmed ({reason}); a new pod may be running on "
                f"machine {target['executor_id']} and the old one may still be billed"
                + (f". The API named pod {candidate_id}" if candidate_id else "")
            )
            hint = f"Remove no pod and do not move it again: write to support@lium.io with pod ID {pod.id}" + (
                f" and request ID {request_id}" if request_id else "")
            if isinstance(e, KeyboardInterrupt):
                raise LiumMoveInterruptedError(
                    message, executor_id=target["executor_id"], hint=hint, pod_id=candidate_id, request_id=request_id,
                ) from e
            raise LiumRentOutcomeUnknownError(
                message, executor_id=target["executor_id"], code="rent_outcome_unknown", hint=hint,
                request_id=request_id,
            ) from e

    def reset_gpu(
        self,
        pod: PodInfo,
        gpu_indices: Optional[List[int]] = None,
        on_progress: Optional[Callable[[float], None]] = None,
    ) -> GpuResetResult:
        """Reset a pod's hung GPUs: stops the container, resets the GPUs, starts it again.

        Every process in the pod is stopped, even when one GPU is named; files are kept and the
        SSH host key stays. ``POST /pods/{id}/reset-gpu`` starts the reset (202 with a ``request_id``),
        then ``GET /pods/{id}/reset-gpu/{request_id}`` is polled until the server gives a final status; a reset
        takes 1 to 2 minutes. There is no client-side limit on a running reset: the server ends it on the GPU
        host's answer, when the host disconnects, or, on a server with a fixed reset time limit, when that limit
        is reached while the reset may still run.

        Args:
            pod: Pod whose GPUs to reset.
            gpu_indices: Pod GPU indices as ``nvidia-smi`` numbers them inside the pod; ``None`` resets all.
            on_progress: Called with the seconds since the start before each poll.

        Returns:
            :class:`GpuResetResult`, one :class:`GpuResetOutcome` per GPU.

        Raises:
            LiumGpuOperationError: the reset operation failed and returned per-GPU outcomes. Inspect ``gpus`` and
                ``container_restarted``; the container can fail to restart even when every GPU reset succeeds.
            LiumError: refusals with the API's ``code`` (``invalid_gpu_index``, ``mig_enabled``, ...).
            LiumServerError: ``gpu_reset_unavailable`` (the request was not sent, the GPU host disconnected
                before answering, or a server with a fixed reset time limit reached it while the reset still runs)
                or ``gpu_reset_timeout`` (the connection was lost while the reset was sent, or the server did not
                answer a poll for an hour); after both the reset may still finish.
        """
        started = time.monotonic()
        try:
            # sent once: a 429 is the 1/min limit and a second reset must not follow a lost answer;
            # an old backend answers 200 with the result after up to 50 s, past the 30 s default timeout
            try:
                body = self._request(
                    "POST", f"/pods/{pod.id}/reset-gpu", json={"gpu_indices": gpu_indices}, retry=False, timeout=120,
                ).json()
            except requests.RequestException as e:
                raise LiumServerError(
                    f"GPU reset: no answer from the server ({e})", code="gpu_reset_timeout", hint=GPU_RESET_MAY_STILL_RUN,
                ) from e
            request_id = body.get("request_id")
            answered = time.monotonic()
            while body.get("status") == "running":
                if on_progress:
                    on_progress(time.monotonic() - started)
                time.sleep(GPU_RESET_POLL_SECONDS)
                if time.monotonic() - answered > GPU_RESET_SERVER_KEEPS_SECONDS:
                    raise LiumServerError(
                        f"GPU reset {request_id}: the server did not answer for {GPU_RESET_SERVER_KEEPS_SECONDS} s",
                        code="gpu_reset_timeout", hint=GPU_RESET_MAY_STILL_RUN,
                    )
                try:
                    body = self._request(
                        "GET", f"/pods/{pod.id}/reset-gpu/{request_id}",
                        retry=False, timeout=GPU_RESET_POLL_TIMEOUT_SECONDS,
                    ).json()
                    answered = time.monotonic()
                except TRANSIENT_ERRORS:
                    continue  # 5xx, 429 or a lost connection: the reset runs on, poll again
                except LiumError as e:
                    e.hint = GPU_RESET_MAY_STILL_RUN  # the reset was sent: a "Retry" could start a second one
                    raise
        finally:
            self._release_ssh(pod)  # a failed reset stops the container too; held connections are dead
        return _gpu_reset_result(pod, body)

    def lock_gpu_clocks(
        self, pod: PodInfo, min_mhz: int, max_mhz: int, gpu_indices: Optional[List[int]] = None,
    ) -> GpuClockResult:
        """Lock a pod's GPU core clocks to ``min_mhz``..``max_mhz``. Nothing in the pod is stopped.

        ``POST /pods/{id}/gpu-clocks``.

        Args:
            pod: Pod whose GPU clocks to lock.
            min_mhz: Lowest core clock in MHz.
            max_mhz: Highest core clock in MHz.
            gpu_indices: Pod GPU indices as ``nvidia-smi`` numbers them inside the pod; ``None`` means all.

        Returns:
            :class:`GpuClockResult`, one :class:`GpuClockOutcome` per GPU.

        Raises:
            LiumGpuOperationError: 409, the change ran and a GPU failed; ``gpus`` says what each GPU has now.
            LiumError: 400/409 with the API's ``code`` (``invalid_clock_range``, ``pod_not_running``,
                ``clock_lock_not_supported``, ``mig_enabled``, ``operation_in_progress``, ...);
                ``LiumServerError`` ``gpu_clocks_unavailable`` on a 503 or a lost answer (the clocks may
                already have changed).
        """
        return self._gpu_clocks(pod, gpu_indices, min_mhz=min_mhz, max_mhz=max_mhz)

    def reset_gpu_clocks(self, pod: PodInfo, gpu_indices: Optional[List[int]] = None) -> GpuClockResult:
        """Return a pod's GPU clocks to the driver default; same response and errors as ``lock_gpu_clocks``."""
        return self._gpu_clocks(pod, gpu_indices, reset=True)

    def _gpu_clocks(
        self, pod: PodInfo, gpu_indices: Optional[List[int]],
        min_mhz: Optional[int] = None, max_mhz: Optional[int] = None, reset: bool = False,
    ) -> GpuClockResult:
        body: Dict[str, Any] = {"gpu_indices": gpu_indices}
        if reset:
            body["reset"] = True
        else:
            body.update(min_mhz=min_mhz, max_mhz=max_mhz)
        # sent once (a lost answer must not stack a second operation); the backend waits up to 60 s
        try:
            answer = self._request(
                "POST", f"/pods/{pod.id}/gpu-clocks", json=body, retry=False, timeout=90,
                parse_gpu_outcome=_gpu_clock_outcome,
            ).json()
        except requests.RequestException as e:
            raise LiumServerError(
                f"GPU clocks: no answer from the server ({e})", code="gpu_clocks_unavailable",
                hint=GPU_CLOCKS_MAY_HAVE_CHANGED,
            ) from e
        except LiumServerError as e:
            # a 5xx (the backend's 503 past its wait, a gateway 502/504) may come after the change was applied
            e.code, e.hint = e.code or "gpu_clocks_unavailable", GPU_CLOCKS_MAY_HAVE_CHANGED
            raise
        return GpuClockResult(
            pod_id=str(answer.get("pod_id", pod.id)), ok=bool(answer.get("ok")),
            gpus=[_gpu_clock_outcome(g) for g in answer.get("gpus") or []],
        )

    # -- multi-node clusters ---------------------------------------------------------------------

    #: Only an image with this prefix reads the injected overlay config; the API refuses any other.
    CLUSTER_IMAGE_PREFIX = "daturaai/lium-cluster"

    def clusters(self) -> List[ClusterOffer]:
        """Groups of free nodes that sit on one RDMA fabric and can be rented as one cluster.

        ``GET /executors/infiniband-clusters``. Each offer names the fabric, whether it is
        InfiniBand or RoCE, whether the wire between the members was measured, how many
        nodes the fabric has and which of them are free right now.
        """
        data = self._request("GET", "/executors/infiniband-clusters").json()
        offers: List[ClusterOffer] = []
        for d in data or []:
            nodes = [self._dict_to_executor_info(n) for n in d.get("nodes") or []]
            offers.append(ClusterOffer(
                fabric_id=d.get("fabric_id", ""),
                fabric_type=d.get("fabric_type") or "infiniband",
                link_rate=d.get("link_rate"),
                fabric_measured=bool(d.get("fabric_measured", False)),
                node_count=int(d.get("node_count") or len(nodes)),
                nodes=[n for n in nodes if n is not None],
            ))
        return offers

    def cluster_offer(self, fabric_id: str) -> Optional[ClusterOffer]:
        """The offer for one fabric (exact id, or a unique prefix of it)."""
        offers = self.clusters()
        exact = [o for o in offers if o.fabric_id == fabric_id]
        if exact:
            return exact[0]
        prefix = [o for o in offers if o.fabric_id.startswith(fabric_id)]
        return prefix[0] if len(prefix) == 1 else None

    def cluster_template(self) -> Template:
        """The official template a cluster rental uses by default (``daturaai/lium-cluster``); newest tag wins."""
        candidates = [t for t in self.templates() if t.official and t.docker_image == self.CLUSTER_IMAGE_PREFIX]
        if not candidates:
            raise LiumNotFoundError(f"No official template with image {self.CLUSTER_IMAGE_PREFIX} is available")
        # "0.0.13-cuda13.0" -> [0, 0, 13, 13, 0]
        return max(candidates, key=lambda t: [int(n) for n in re.findall(r"\d+", t.docker_image_tag or "")])

    def up_cluster(
        self,
        executor_ids: List[str],
        *,
        name: str,
        template_id: Optional[str] = None,
        ssh_keys: Optional[List[str]] = None,
        ssh_name: Optional[str] = None,
        ports: Optional[int] = None,
        enable_volume_encryption: bool | None = True,
        wait: bool = False,
        timeout: int = 900,
        enable_backups: bool = True,
    ) -> Cluster:
        """Rent several nodes of one fabric as a single all-or-nothing cluster.

        ``POST /executors/cluster/rent``. Every node is taken whole and runs the cluster
        template, which raises the private overlay each member uses to find its peers.
        The same ``name`` is given to every member pod; the members share ``cluster_id``.

        Args:
            executor_ids: Nodes to rent; they must all be on one fabric (see :meth:`clusters`).
            name: Pod name applied to every member.
            template_id: Defaults to :meth:`cluster_template`.
            ssh_keys: Public keys to install; defaults to the configured key.
            ports: Ports to expose per node.
            enable_volume_encryption: As for :meth:`up`.
            wait: Block until every member is RUNNING with SSH (``timeout`` seconds).
            enable_backups: As for :meth:`up`; applies to every member.

        Raises:
            ValueError: fewer than two nodes, or no SSH key.
            ClusterNotListedError: the nodes are, or may be, rented, but the listing did not show a
                whole cluster: the API confirmed the order and named the member pods but the listing
                did not show every one of them (or failed); or the order got no answer and the
                by-name lookup found fewer members than requested, none at all, or could not list.
                Do not rent again.
            LiumError: the API refused the group (mixed fabrics, split hosts, wrong image), or the pod
                listing before the order failed (nothing was rented).
        """
        ids = [str(i) for i in executor_ids]
        if len(ids) < 2:
            raise ValueError("A cluster needs at least two nodes")
        if len(set(ids)) != len(ids):
            raise ValueError("executor_ids contains duplicates")
        ssh_material = ssh_keys or self.config.ssh_public_keys
        if not ssh_material:
            raise ValueError("No SSH keys found")
        self._ensure_ssh_keys_registered(ssh_material, name=ssh_name)
        if template_id is None:
            template_id = self.cluster_template().id

        payload = {
            "pod_name": name,
            "template_id": template_id,
            "executor_uuids": ids,
            "user_public_key": ssh_material,
            "initial_port_count": ports,
            "enable_volume_encryption": enable_volume_encryption,
            "enable_backups": enable_backups,
            # said, so a member holds no Jupyter port: an unsaid rent holds one (DAH-3698)
            "enable_jupyter": False,
        }
        # Not retried blindly: a timeout may have rented the group anyway. A backend that honours
        # the Idempotency-Key (RENT_IDEMPOTENCY) gets the order once more with the same key and
        # replays the first answer; elsewhere a second order would rent a second group. Either
        # way, without an answer the group is looked for by name before reporting failure. The
        # by-name lookup only accepts a cluster that did not exist before this call: an older
        # cluster reusing the pod name must not be handed back (and then, say, --ttl'd). That is
        # why the snapshot is taken before the order and a failure to take it aborts the order:
        # nothing is rented yet, so failing here costs nothing, while an empty snapshot would let
        # the lookup hand back the older cluster.
        known_clusters = self._cluster_ids_now()
        rent_headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        try:
            response = self._request("POST", "/executors/cluster/rent", json=payload, headers=rent_headers).json()
        except (requests.RequestException, LiumServerError, LiumRateLimitError):
            response = None
            if self.supports(RENT_IDEMPOTENCY):
                time.sleep(1)
                try:
                    response = self._request(
                        "POST", "/executors/cluster/rent", json=payload, headers=rent_headers, retry=False
                    ).json()
                except (requests.RequestException, LiumServerError, LiumRateLimitError):
                    pass  # the resend was lost too: the lookup by name below finds what was rented
                except (LiumAuthError, LiumPermissionError):
                    # refuses the resend only (the first order may have spent the balance): the
                    # first order's outcome is still found by name below (review)
                    pass
                except LiumError as exc:
                    # the first order is still running, or its answer was not recorded: either way it
                    # may have rented, so its outcome is found by name below
                    if exc.code not in ("idempotency_in_progress", "idempotency_outcome_unknown"):
                        raise
        if response is not None and not response.get("success", True):
            # a definite refusal: nothing was rented, so there is nothing to look for
            raise LiumError(f"Cluster rental refused: {response.get('message') or response}")
        pod_ids: List[str] = [str(p) for p in (response or {}).get("pod_ids") or []]
        backup_notice = (response or {}).get("backup_notice")  # read now: a not-listed error below must carry it

        cluster, listed, listing_error = self._find_cluster(
            pod_ids=pod_ids, name=name, size=len(ids), attempts=3, interval=3, exclude=known_clusters,
        )
        if cluster is None:
            if pod_ids:
                # The API confirmed the order and named the members: the nodes are rented and
                # billing whatever the listing shows (or whether it fails), so this is not a
                # "nothing happened" error and must never be answered with a second `up_cluster`.
                shown = (
                    f"failed ({listing_error})" if listing_error is not None
                    else f"shows {len(listed)} of {len(pod_ids)} members"
                )
                raise ClusterNotListedError(
                    f"Cluster rental of {len(ids)} nodes is confirmed (pods {', '.join(pod_ids)}) but the pod "
                    f"listing {shown}; the nodes are rented and billing: do not rent again, list the pods to "
                    "find the cluster",
                    pod_ids=pod_ids, listed=listed, confirmed=True, backup_notice=backup_notice,
                )
            if listing_error is not None:
                # No answer to the order and no listing either: the rent may have gone through.
                raise ClusterNotListedError(
                    f"Cluster rental of {len(ids)} nodes got no answer and the pod listing failed ({listing_error}); "
                    "the nodes may be rented: do not rent again before the pod list shows whether they are",
                    listed=[], confirmed=False,
                )
            if listed:
                # No answer to the order, and a new cluster of that name is listed short of the
                # requested count: the rent may have gone through in full, with members still to
                # appear, so this is not a "nothing happened" error either.
                raise ClusterNotListedError(
                    f"Cluster rental of {len(ids)} nodes got no answer and the pod listing shows {len(listed)} new "
                    f"pod(s) named {name!r} where {len(ids)} members were requested; the nodes may be rented: do not "
                    "rent again, list the pods to find the cluster",
                    listed=listed, confirmed=False,
                )
            # No member listed, but the order was never refused: it may still land (an in-progress
            # resend, a late commit), so a blind retry could rent a second cluster.
            raise ClusterNotListedError(
                f"Cluster rental of {len(ids)} nodes was not confirmed and the pod listing shows no new pods named "
                f"{name!r}; the nodes may be rented: do not rent again before the pod list shows whether they are",
                listed=[], confirmed=False,
            )
        if wait:
            cluster = self.wait_cluster_ready(cluster, timeout=timeout)
        cluster.backup_notice = backup_notice
        return cluster

    def _cluster_ids_now(self) -> frozenset:
        """Cluster ids present in ``ps`` right now.

        A listing failure propagates: the caller takes this snapshot before an order and must not
        place the order without it (see :meth:`up_cluster`).
        """
        return frozenset(p.cluster_id for p in self.ps() if p.cluster_id)

    def _find_cluster(
        self, *, pod_ids: List[str], name: str, size: int, attempts: int, interval: float,
        exclude: frozenset = frozenset(),
    ) -> Tuple[Optional[Cluster], List[str], Optional[Exception]]:
        """The cluster the rental produced, the ids of its members the last listing showed, and the
        error of the last listing when it failed.

        By member pod ids when the API named them, and then only once EVERY named id is listed,
        so a cluster is never handed back with a member missing (a `--ttl` would skip it and a
        `wait` would not wait for it). Else the cluster of that ``name`` that is not in ``exclude``
        (the ones that existed before), and then only once it has ``size`` members, for the same
        reason. A listing that fails counts as an attempt; the error of the last one is returned,
        so the caller can tell "the listing showed too few" from "the listing did not answer".
        """
        listed: List[str] = []
        listing_error: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                pods = self.ps()
            except (requests.RequestException, LiumError) as exc:
                listing_error = exc
                pods = None
            if pods is not None:
                listing_error = None
                if pod_ids:
                    members = [p for p in pods if p.id in pod_ids]
                    listed = [p.id for p in members]
                    if len(members) != len(pod_ids):
                        members = []
                else:
                    members = [p for p in pods if p.name == name and p.cluster_id and p.cluster_id not in exclude]
                    listed = [p.id for p in members]
                cluster_ids = {p.cluster_id for p in members if p.cluster_id}
                if members and len(cluster_ids) == 1:
                    cid = cluster_ids.pop()
                    found = Cluster(id=cid, pods=[p for p in pods if p.cluster_id == cid])
                    if pod_ids or found.size >= size:
                        return found, listed, None
            if attempt < attempts - 1:
                time.sleep(interval)
        return None, listed, listing_error

    def my_clusters(self) -> List[Cluster]:
        """The caller's cluster rentals, one :class:`Cluster` per ``cluster_id`` found in :meth:`ps`."""
        groups: Dict[str, List[PodInfo]] = {}
        for pod in self.ps():
            if pod.cluster_id:
                groups.setdefault(pod.cluster_id, []).append(pod)
        return [Cluster(id=cid, pods=members) for cid, members in groups.items()]

    def cluster(self, cluster_id: str) -> Cluster:
        """One cluster by id (exact, or a unique prefix), from the caller's pods.

        Raises:
            LiumNotFoundError: no pod carries that cluster id.
        """
        mine = self.my_clusters()
        exact = [c for c in mine if c.id == cluster_id]
        if exact:
            return exact[0]
        prefix = [c for c in mine if c.id.startswith(cluster_id)]
        if len(prefix) == 1:
            return prefix[0]
        raise LiumNotFoundError(
            f"No cluster {cluster_id!r} among your pods" + (" (ambiguous prefix)" if len(prefix) > 1 else "")
        )

    def wait_cluster_ready(self, cluster: Cluster, *, timeout: int = 900, poll_interval: int = 10) -> Cluster:
        """Poll until every member of ``cluster`` is RUNNING with SSH metadata.

        The members waited for are the pods of ``cluster`` as given: one of them missing from any
        poll, the first included, is a member that vanished, not one that is slow.

        Raises:
            PodStartError: a member reached a terminal status (``FAILED``, ``STOPPED``, …) or is missing from
                the pod list. Reported at once, not at the deadline, since the other members keep billing.
            TimeoutError: some member was still not ready after ``timeout`` seconds (all members keep billing).
        """
        deadline = time.time() + timeout
        expected = {p.id for p in cluster.pods}
        while True:
            try:
                pods = [p for p in self.ps() if p.cluster_id == cluster.id]
            except (requests.RequestException, LiumServerError, LiumRateLimitError) as exc:
                # A listing that fails is not a member that failed: keep polling until the
                # deadline, then say so (the members keep billing either way).
                if time.time() >= deadline:
                    raise TimeoutError(
                        f"Cluster {cluster.id} not ready after {timeout}s: the pod listing failed ({exc})"
                    ) from exc
                time.sleep(poll_interval)
                continue
            fresh = Cluster(id=cluster.id, pods=pods)
            missing = expected - {p.id for p in pods}
            if pods and not missing and all(p.status.upper() == "RUNNING" and p.ssh_cmd for p in pods):
                return fresh
            dead = [p for p in pods if (p.status or "").upper() in self.TERMINAL_POD_STATUSES]
            if dead:
                p = dead[0]
                raise PodStartError(
                    f"Cluster {cluster.id}: member {p.name or p.huid} is {p.status.upper()}; the other members keep "
                    f"billing: remove the cluster or the member",
                    pod_id=p.id, pod=p, status=p.status.upper(), history=[p.status.upper()],
                )
            if missing:
                raise PodStartError(
                    f"Cluster {cluster.id}: {len(missing)} member(s) vanished from the pod list "
                    f"({', '.join(sorted(missing))}); the rest keep billing: remove the cluster",
                    pod_id=cluster.id, pod=None, status=None, history=[],
                )
            if time.time() >= deadline:
                pending = [f"{p.name or p.huid}={p.status}" for p in pods if p.status.upper() != "RUNNING" or not p.ssh_cmd]
                raise TimeoutError(
                    f"Cluster {cluster.id} not ready after {timeout}s: {', '.join(pending) or 'members missing'}"
                )
            time.sleep(poll_interval)

    def rm_cluster(self, cluster: Cluster) -> List[Dict[str, Any]]:
        """Remove every member pod of a cluster with one ``DELETE /clusters/{cluster_id}``.

        Returns one ``{"pod", "huid", "name", "node_rank", "success", "message", "error"}`` per
        member, in the order the server reports them (``huid`` is the short name ``lium rm`` accepts). The server finds the members by the
        cluster id, checks ownership and API-key scope on every one of them before the first
        delete, then tears them down one by one; a member that failed is reported with ``success``
        false and its error text while the others are still removed, so nothing is left billing by
        accident. Call again to retry the members that failed. A cluster still provisioning with no member
        yet answers ``[]``: the delete is accepted and nothing is billing. The pinned ssh host key of every
        member the server accepted is dropped, as :meth:`rm` does for a single pod.

        There is no per-pod fallback: a 404 from the route removes nothing and is raised.

        Raises:
            LiumNotFoundError: no pod carries the id (the cluster is already gone, as on a repeated
                delete), or the server
                has no ``DELETE /clusters/{id}`` route yet. Nothing was removed.
            LiumPermissionError: a member belongs to another user, or the API key lacks the
                ``manage`` scope for a pod it did not create. Nothing was removed.
            LiumError: 409 — a member is still being created and the platform is set not to cancel
                in-flight creates; nothing was removed, call again later. Also a 200 without the
                per-member rows, so an unexpected answer is never read as "removed".
        """
        data = self._request("DELETE", f"/clusters/{quote(str(cluster.id), safe='')}").json()
        rows = data.get("pods") if isinstance(data, dict) else None
        if rows == [] and data.get("success") is True:
            return []   # a still-provisioning cluster with no member yet: the delete is accepted, nothing to report per member
        if not isinstance(rows, list) or not rows:
            raise LiumError(f"Cluster {cluster.id}: the API answered without per-member results ({data!r})")
        results: List[Dict[str, Any]] = []
        members = {p.id: p for p in cluster.pods}   # their ssh addresses, so each member's control master is closed too
        for row in rows:
            ok = bool(row.get("success"))
            message = row.get("message")
            pod_id = str(row.get("pod_id") or "")
            results.append({
                "pod": pod_id,
                "huid": generate_huid(pod_id) if pod_id else None,
                "name": row.get("pod_name"),
                "node_rank": row.get("cluster_node_index"),
                "success": ok,
                "message": message,
                "error": None if ok else (message or "Pod deletion failed"),
            })
            if ok and results[-1]["pod"]:
                forget_host_key(results[-1]["pod"])
                self._release_ssh(members.get(results[-1]["pod"], results[-1]["pod"]))
        return results

    def get_default_images(self, gpu_model: Optional[str], driver_version: Optional[str]) -> list[dict]:
        """Get default images for GPU type and driver version."""
        params = {
            "gpu_model": gpu_model,
            "driver_version": driver_version
        }
        data = self._request("GET", "/executors/default-docker-image", params=params).json()
        return data

    def _select_fallback_template(self, max_cuda_version: Optional[float] = None) -> Optional[Template]:
        """Pick the official PyTorch template a node with no default image can run.

        Only Lium's own `daturaai/pytorch` templates count: any user can publish a PYTORCH-category template, and a date
        tag such as 26022026 outranked 2.12.0, so a node with no default image got a community ComfyUI
        image with no torch (DAH-5795). The newest CUDA the driver supports wins; a driver older than
        every official image gets the lowest-CUDA one."""
        templates = self.templates()
        if not templates:
            return None

        def cuda_of(template: Template) -> float:
            match = re.search(r"cuda(\d+\.\d+)", template.docker_image_tag or "")
            return float(match.group(1)) if match else 0.0

        def torch_of(template: Template) -> tuple:
            match = re.match(r"(\d+)\.(\d+)\.(\d+)", template.docker_image_tag or "")
            return tuple(int(part) for part in match.groups()) if match else ()

        official = [t for t in templates if t.official and t.docker_image == "daturaai/pytorch" and cuda_of(t)]
        if not official:
            return templates[0]
        runnable = [t for t in official if max_cuda_version is None or cuda_of(t) <= max_cuda_version]
        if runnable:
            return max(runnable, key=lambda t: (cuda_of(t), torch_of(t)))
        return min(official, key=lambda t: (cuda_of(t), tuple(-v for v in torch_of(t))))

    def _resolve_template_id(self, template_id: Optional[str]) -> Optional[str]:
        """A rent takes only a template's UUID: a name or HUID is looked up as :meth:`get_template` does."""
        if template_id is None:
            return None
        try:
            uuid.UUID(str(template_id))
            return template_id
        except ValueError:
            template = self.get_template(template_id)
        if template is None:
            raise LiumNotFoundError(
                f"Could not look up template {template_id!r}: none of your templates has that name. "
                "A public template is chosen by its ID ('lium templates' lists them)."
            )
        return template.id

    def _template_offers_volume_encryption(
        self, template_id: Optional[str], template: Optional[Template] = None
    ) -> bool:
        """Request an encrypted volume only where the template says its image supports one, so a
        rent never asks for something it cannot get. A Dockerfile build has no template."""
        if template is None and template_id is not None:
            template = self.get_template(template_id)
            if template is None:
                # an unknown capability must not quietly become an unencrypted volume
                raise LiumError(
                    f"Could not look up template {template_id} to tell whether it supports volume "
                    "encryption. Retry, or pass enable_volume_encryption explicitly."
                )
        return bool(template and template.supports_volume_encryption)

    def default_docker_template(self, executor_id: str) -> Template:
        """Resolve the best default template for a node ID.

        Args:
            executor_id: Node identifier returned by :meth:`ls`.

        Returns:
            :class:`Template` best suited for the node.

        Raises:
            ValueError: If no matching node or template exists.
        """
        executor = self.get_executor(executor_id)
        if not executor:
            raise ValueError(self.executor_not_found_message(executor_id))

        default_images = self.get_default_images(executor.gpu_model, executor.driver_version)

        pytorch_image = next(
            (img for img in default_images if "pytorch" in img.get("docker_image", "").lower()), None
        )
        # set pytorch_image as first image
        if pytorch_image:
            default_images = [pytorch_image] + default_images
        for img in default_images:
            template = self.get_template_by_image_name(img.get("docker_image"), img.get("docker_image_tag"))
            if template:
                return template

        fallback = self._select_fallback_template(executor.max_cuda_version)
        if fallback:
            return fallback

        raise ValueError("No templates available to use for node")


    def templates(self, filter: Optional[str] = None, only_my: bool = False) -> List[Template]:
        """List available templates.

        Args:
            filter: Optional substring to filter by image or name.
            only_my: When ``True`` return only templates owned by the caller.

        Returns:
            List of :class:`Template`.
        """
        data = self._request("GET", "/templates").json()

        if only_my:
            user_id = self.get_my_user_id()
            data = [d for d in data if d.get("user_id") == user_id]

        templates = [
            Template(
                id=d.get("id", ""),
                huid=generate_huid(d.get("id", "")),
                name=d.get("name", ""),
                docker_image=d.get("docker_image", ""),
                docker_image_tag=d.get("docker_image_tag", "latest"),
                category=d.get("category", "general"),
                status=d.get("status", "unknown"),
                supports_volume_encryption=bool(d.get("supports_volume_encryption")),
                official=d.get("user_id") is None,
            )
            for d in data
        ]
        if filter:
            filter_lower = filter.lower()
            templates = [
                t for t in templates
                if filter_lower in t.docker_image.lower() or filter_lower in t.name.lower()
            ]

        return templates


    def get_executor(self, executor: str) -> Optional[ExecutorInfo]:
        """Resolve a node by UUID or HUID against the same listing :meth:`ls` returns.

        Args:
            executor: Node UUID, or the HUID ``lium ls`` prints for it (``cosmic-hawk-f2``). With ``:spot`` at the
                end: the node's Spot offer (:meth:`ExecutorInfo.spot_offer`).

        Returns:
            Matching :class:`ExecutorInfo` or ``None`` if no listed node has that id.

        Raises:
            ValueError: the HUID names more than one listed node. HUIDs are
                client-side draws (10 adjectives × 10 nouns × 256 tails), so a
                full listing can hold two nodes with the same one; picking the
                first in API order would rent a different node than the one
                ``lium ls`` showed, so the caller is asked for the UUID instead.
        """
        nodes = self.ls()
        if executor.endswith(SPOT_OFFER_SUFFIX):
            nodes = [offer for e in nodes if (offer := e.spot_offer())]
        matches = [e for e in nodes if executor in (e.id, e.huid)]
        if len(matches) > 1:
            exact = [e for e in matches if e.id == executor]
            if len(exact) == 1:
                return exact[0]
            raise ValueError(self.ambiguous_executor_message(executor, matches))
        return matches[0] if matches else None

    def pod_record(self, pod_id: str) -> Dict[str, Any]:
        """What one run ran on and what it cost, readable after the pod is removed.

        ``GET /pods/{id}/record``: GPU model and count, the image (with its digest when the template pins
        one), the node's driver/CUDA/interconnect when the container came up (``launch_snapshot``, null for
        older runs), start and end, ``close_reason``, ``billed_seconds``, ``total`` (what the ledger
        charged) and ``price_segments``. A 404 is ``LiumNotFoundError`` (no such pod of yours) on a server that
        lists ``run_record`` on ``GET /version``; on one that does not, it is a ``LiumError`` saying the server
        does not serve run records yet, so a removed pod is not reported as missing.
        """
        try:
            return self._request("GET", f"/pods/{uuid.UUID(str(pod_id))}/record").json()
        except LiumNotFoundError as exc:
            if self.supports(RUN_RECORD):
                raise
            raise LiumError(
                "This Lium server does not serve run records yet (GET /version does not list 'run_record').",
                hint="Until it does, 'lium billing history' shows what the pod was charged.",
                request_id=exc.request_id,
            ) from exc

    def quote(
        self,
        executor: str,
        *,
        hours: float,
        gpu_count: Optional[int] = None,
        volume_gb: float = 0.0,
        backup_gb: float = 0.0,
    ) -> JobQuote:
        """What renting a node for ``hours`` costs, line by line, at the rates billing charges.

        ``GET /executors/{uuid}/quote``: compute (price per GPU × ``gpu_count``; without it the server
        quotes the node's free GPUs, which is what ``lium up <node>`` rents without ``-c``), volume and backup storage per GB-hour, and an egress line with no amount (billed
        at what AWS charges). Returns the API's answer: ``price_per_hour``, ``lines`` (``item``,
        ``unit``, ``rate_usd``, ``quantity``, ``amount_usd``, ``note``), ``total_usd`` (egress not
        included), ``pod_balance_floor_usd`` (this pod's part of the balance floor: 15 minutes of
        ``price_per_hour``) and, when supplied by the server for a signed-in caller, ``rent_balance_required_usd`` (what the balance must be more than
        for this rent: 15 minutes of this pod and of each open pod, more for some older accounts; 0 when
        the renter is exempt from this pod-cost reserve: an admin, or a validator renting a node on its own
        validator; also 0 for a free pod when the hourly prices of the open pods counted toward the reserve sum
        to zero, which the server does not tell apart from an exempt renter). Who pays must still have a balance
        above zero, except the Lium validator paying from its own account. Nothing is reserved. Returned as a :class:`JobQuote`.

        Args:
            executor: Node UUID, or the HUID ``lium ls`` prints for it.

        Raises:
            LiumNotFoundError: no listed node has that HUID, the server knows no node with that UUID, or it
                has no quote route yet. A UUID is sent as given, with no listing read.
            ValueError: the HUID names more than one listed node.
        """
        if executor.endswith(SPOT_OFFER_SUFFIX):
            raise ValueError("No quote for a Secure node's Spot offer yet; `lium ls --tier spot` shows its price.")
        try:
            node_id = str(uuid.UUID(executor))
        except ValueError:
            node = self.get_executor(executor)
            if node is None:
                raise LiumNotFoundError(f"No listed node '{executor}'. Try: lium ls")
            node_id = node.id
        params: Dict[str, Any] = {"hours": hours, "volume_gb": volume_gb, "backup_gb": backup_gb}
        if gpu_count is not None:
            params["gpu_count"] = gpu_count
        return JobQuote.from_api(self._request("GET", f"/executors/{node_id}/quote", params=params).json())

    @staticmethod
    def ambiguous_executor_message(executor: str, matches: List[ExecutorInfo]) -> str:
        """The sentence for a HUID that is shared by several listed nodes."""
        ids = ", ".join(f"{e.id} ({e.gpu_count}×{e.gpu_type})" for e in matches)
        return (
            f"Node id '{executor}' matches {len(matches)} listed nodes: {ids}. "
            "Use the UUID ('lium ls --format json' shows both) so the right node is rented."
        )

    @staticmethod
    def executor_not_found_message(executor: str) -> str:
        """The one sentence every caller prints when a node id resolves to nothing."""
        return (
            f"Node '{executor}' is not in the current listing (looked up by UUID and HUID). "
            "It may have been rented or gone offline since 'lium ls'; "
            "run 'lium ls --format json' for the ids rentable now."
        )

    def _resolve_machine_name(self, gpu_short: str) -> Optional[str]:
        """Resolve a short GPU name to all matching full machine names from API.

        Args:
            gpu_short: Short GPU name like "A100", "H200", etc.

        Returns:
            Comma-separated string of all matching machine names, or None if not found.
        """
        try:
            available_machines = self._request("GET", "/machines").json()
            matching_machines = []

            for machine in available_machines:
                machine_name = machine.get("name", "")
                if gpu_name_matches(gpu_short, machine_name):
                    matching_machines.append(machine_name)

            # Return comma-separated list of all matches
            if matching_machines:
                return ",".join(matching_machines)
        except Exception:
            pass
        return None

    def gpu_types(self) -> set[str]:
        """Get list of available GPU types.

        Returns:
            Set of GPU type strings advertised by the API.
        """
        available_machines = self._request("GET", "/machines").json()
        gpu_types = {machine.get("name") or "" for machine in available_machines}
        return gpu_types

    def gpu_short_types(self) -> List[str]:
        """The short GPU types the marketplace knows (``H100``, ``RTX4090``, ...), sorted.

        These are the values ``--gpu`` / ``ls(gpu_type=)`` accept; a bare model number
        (``4090``) and spacing/case variants (``rtx 4090``) resolve to them too. Names
        the extractor could not type (it falls back to the last word: ``Ti``, ``SUPER``,
        ``V``) are left out — they are not something ``--gpu`` can usefully take.
        """
        types = {extract_gpu_type(name) for name in self.gpu_types() if name}
        return sorted(t for t in types if re.fullmatch(r"[A-Z]*\d{2,4}[A-Z]*", t))

    def unknown_gpu_type(self, gpu_short: str) -> Optional[List[str]]:
        """``None`` when ``gpu_short`` names a known GPU type; otherwise the list of known types.

        Lets a caller tell "every 4090 is rented" from "nothing is called 4090" — the
        second case is what a typo or an unsupported spelling produces, and the two need
        different messages. Never raises: on an API failure the answer is ``None``
        (assume known), so a listing failure is reported as such and not as a typo.
        """
        try:
            names = [name for name in self.gpu_types() if name]
        except (LiumError, requests.RequestException, ValueError):
            # the listing failed (API error, transport, or a non-JSON body): assume known — the
            # caller reports the listing failure it already has, not a typo
            return None
        if not names:
            # an empty marketplace has no types to show back — "Types on the marketplace:" with
            # nothing after it would read as a typo; the caller's rented-out/no-match message fits
            return None
        # "known" is decided the way _resolve_machine_name matches, so a
        # spelling the listing resolves is never called a typo; the list shown back is the typed
        # one gpu_short_types keeps (the fall-through words are not something --gpu can usefully take).
        if any(gpu_name_matches(gpu_short, name) for name in names):
            return None
        return sorted({t for t in (extract_gpu_type(n) for n in names) if re.fullmatch(r"[A-Z]*\d{2,4}[A-Z]*", t)})

    def request_machine(
        self,
        gpu: str,
        count: Optional[int] = None,
        *,
        auto_rent: bool = False,
        max_price_per_gpu_hour: Optional[float] = None,
        hours: Optional[int] = None,
        template_id: Optional[str] = None,
        ssh_public_keys: Optional[List[str]] = None,
        start_after: Optional[datetime] = None,
        start_before: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Ask providers for a GPU type that is sold out (``POST /machine-requests``).

        ``gpu`` is a short type (``B300``, ``4090``) or a full catalog name. The providers who
        list that type may be notified, and the request shows in ``lium.io/machine-requests``. A short
        type that covers several catalog names must be given by one of them.

        With ``auto_rent`` the server rents the cheapest matching node itself, once one lists at or below
        ``max_price_per_gpu_hour`` within ``start_after``..``start_before`` (UTC), for ``hours`` (default:
        until the pod is deleted or the balance runs out), with the
        template (ID, HUID or name; default: the server picks one for the node's GPU and driver) and SSH
        keys given (default: the configured keys). A node where your rental failed to start in the last
        24 hours comes last. It needs ``count``, a paid top-up on the account, the personal workspace and,
        through an API key, the ``rent`` scope.

        Returns:
            The API's answer: ``provider_notified_count`` and, when present, ``confirmation``.
        """
        names = sorted(name for name in self.gpu_types() if name)
        if gpu in names:
            machine_name = gpu
        else:
            matches = [name for name in names if gpu_name_matches(gpu, name)]
            if not matches:
                raise ValueError(f"No GPU type matches '{gpu}'")
            if len(matches) > 1:
                raise ValueError(f"'{gpu}' covers several GPU types; name one: {', '.join(matches)}")
            machine_name = matches[0]
        payload: Dict[str, Any] = {"machine_name": machine_name}
        if count:
            payload["gpu_count"] = count
        if auto_rent:
            if template_id:
                template = self.get_template(template_id)
                if template is None:
                    raise ValueError(f"No template matches '{template_id}'")
                payload["template_id"] = template.id
            payload.update(
                auto_rent=True,
                max_price_per_gpu_hour=max_price_per_gpu_hour,
                hours=hours,
                ssh_public_keys=ssh_public_keys or self.config.ssh_public_keys,
            )
        for key, value in (("start_after", start_after), ("start_before", start_before)):
            if value is not None:
                payload[key] = value.isoformat()
        return self._request("POST", "/machine-requests", json=payload).json()

    def get_template(self, template_id: str) -> Optional[Template]:
        """Fetch a template by ID/HUID/name.

        Args:
            template_id: Template ID, HUID, or name to match. A HUID or name picks only the
                caller's own templates; someone else's public template is chosen by its ID.

        Returns:
            Matching :class:`Template` or ``None`` if not found.

        Raises:
            LiumError: the HUID or name matches several of the caller's templates, or matches only
                public templates of other users (the message names their IDs and images).
        """
        try:
            uuid.UUID(str(template_id))
        except ValueError:  # GET /templates/{id} takes only a UUID (422 otherwise)
            return self._template_by_huid_or_name(template_id, name_public=True)
        try:
            d = self._request("GET", f"/templates/{quote(str(template_id), safe='')}").json()
        except LiumNotFoundError:  # a name may itself be a UUID; only the caller's own templates, never a public one that borrows the ID
            return self._template_by_huid_or_name(template_id)
        return Template(
            id=d.get("id", ""),
            huid=generate_huid(d.get("id", "")),
            name=d.get("name", ""),
            docker_image=d.get("docker_image", ""),
            docker_image_tag=d.get("docker_image_tag", "latest"),
            category=d.get("category", "general"),
            status=d.get("status", "unknown"),
            supports_volume_encryption=bool(d.get("supports_volume_encryption")),
        )

    def _own_templates(self) -> List[Template]:
        try:
            return self.templates(only_my=True)
        except LiumAuthError:
            if self.config.api_key:  # a configured client's refused key (revoked meanwhile) is an error, not "not found"
                raise
            return []  # an anonymous caller has no templates of its own

    def _template_by_huid_or_name(self, selector: str, name_public: bool = False) -> Optional[Template]:
        # Only the caller's own templates are picked by HUID or name. Whoever publishes a template picks its name, and
        # a HUID has only 25,600 values, so a publisher could pick or grind a public look-alike of either: someone
        # else's template is never chosen silently. Names are not unique either: never pick one of several.
        matches = [t for t in self._own_templates() if selector in (t.huid, t.name)]
        if len(matches) > 1:
            raise LiumError(f"Template {selector!r} is ambiguous ({len(matches)} templates match); use its ID")
        if matches:
            return matches[0]
        public = [t for t in self.templates() if selector in (t.huid, t.name)] if name_public else []
        if public:
            # listed but someone else's: name each match's ID and image, so the caller chooses one knowingly
            found = "; ".join(f"{t.id} ({t.docker_image}:{t.docker_image_tag})" for t in public[:5])
            raise LiumError(
                f"Template {selector!r} is not one of yours; a public template is chosen by its ID. "
                f"Matching public template{'s' if len(public) > 1 else ''}: {found}"
            )
        return None

    def get_template_by_image_name(self, image_name: Optional[str] = None, image_tag: Optional[str] = None) -> Optional[Template]:
        """Fetch a template by its Docker image + tag.

        Args:
            image_name: Repository/image name.
            image_tag: Tag to match.

        Returns:
            Matching :class:`Template` or ``None`` if not found.
        """
        templates = self.templates()
        for t in templates:
            if t.docker_image == image_name and t.docker_image_tag == image_tag:
                return t

    @contextmanager
    def ssh_connection(self, pod: PodInfo, timeout: int = 30, deadline: Optional[float] = None):
        """SSH connection context manager.

        Args:
            pod: Pod whose SSH metadata is used.
            timeout: Connection timeout in seconds.
            deadline: A ``time.monotonic()`` instant the whole connect (TCP, banner and every
                auth attempt) must end by; no wait runs past it (:class:`TimeoutError`).

        Yields:
            An active ``paramiko.SSHClient``.

        Raises:
            ValueError: no ``ssh_cmd`` or no SSH key configured, or ``pod.ssh_cmd`` is not
                ``ssh <user>@<host> [-p <port>]`` (:func:`ssh_target`, the check the
                OpenSSH path applies). Nothing is connected then.
        """
        held = self._ssh_sessions.get(pod.id)
        if held is not None:
            yield held
            return

        if not pod.ssh_cmd:
            raise ValueError(f"No SSH for pod {pod.name}")

        if not self.config.ssh_key_path:
            raise ValueError("No SSH key configured")

        from ._hostkeys import _InsecureAcceptPolicy, _PinOnFirstUsePolicy, host_key_fingerprint

        # The same shape check the OpenSSH path (ssh_argv, pod_ssh_command) applies: only
        # `ssh <user>@<host> [-p <port>]` reaches connect(); anything else is a ValueError here.
        user, host, port = ssh_target(pod.ssh_cmd)
        jump = ssh_jump(pod.ssh_cmd)
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no time left to connect to pod {pod.name}")
            timeout = min(timeout, left)

        # Load SSH key
        key = None
        for key_type in [paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey]:
            try:
                key = key_type.from_private_key_file(str(self.config.ssh_key_path))
                break
            except (paramiko.SSHException, FileNotFoundError, PermissionError):
                continue

        # Connect. Host keys are pinned per pod under ~/.lium/known_hosts/ (trust
        # on first use, reject on change) unless LIUM_SSH_INSECURE=1.
        def pinned_client(pin: Union[PodInfo, str]) -> Any:
            client = paramiko.SSHClient()
            if ssh_insecure():
                client.set_missing_host_key_policy(_InsecureAcceptPolicy())
            else:
                hosts_file = known_hosts_path(pin)
                _ensure_known_hosts_file(hosts_file)
                client.load_host_keys(str(hosts_file))
                client.set_missing_host_key_policy(_PinOnFirstUsePolicy())
            return client

        client = pinned_client(pod)
        connect_kwargs = {
            "hostname": host,
            "port": port,
            "username": user,
            "timeout": timeout,
            # paramiko's banner (15s) and auth (30s) waits are separate; keep them inside timeout
            "banner_timeout": min(15, timeout),
            "auth_timeout": timeout,
            "look_for_keys": False,
        }
        if key:
            connect_kwargs["pkey"] = key
            connect_kwargs["allow_agent"] = False
        else:
            # System ssh can still work for encrypted keys via ssh-agent even when
            # Paramiko cannot parse the private key file directly.
            connect_kwargs["key_filename"] = str(self.config.ssh_key_path)
            connect_kwargs["allow_agent"] = True
        gateway = None
        try:
            if jump is not None:
                # the Lium gateway (DAH-3799): same key, its own pin (gateway-<host>), then a tunnel to the pod
                gateway = pinned_client(f"gateway-{jump[1]}")
                hop_kwargs = {**connect_kwargs, "hostname": jump[1], "port": 22, "username": jump[0]}
                if deadline is None:
                    gateway.connect(**hop_kwargs)
                else:
                    _connect_by(gateway, hop_kwargs, deadline, f"SSH connection to the gateway of pod {pod.name}")
                connect_kwargs["sock"] = gateway.get_transport().open_channel(
                    "direct-tcpip", (host, port), ("127.0.0.1", 0), timeout=timeout
                )
            if deadline is None:
                client.connect(**connect_kwargs)
            else:
                _connect_by(client, connect_kwargs, deadline, f"SSH connection to pod {pod.name}")
        except paramiko.BadHostKeyException as e:
            if gateway is not None:
                gateway.close()
            if jump is not None and "sock" not in connect_kwargs:
                raise LiumHostKeyError(
                    f"Host key for the Lium gateway {jump[1]} changed: got {host_key_fingerprint(e.key)}, pinned "
                    f"{host_key_fingerprint(e.expected_key)}; the connection may be intercepted. If you trust the "
                    f"new key, delete {known_hosts_path(f'gateway-{jump[1]}')} and reconnect."
                ) from e
            hosts_file = known_hosts_path(pod)
            raise LiumHostKeyError(
                f"Host key for pod {pod.name} ({host}:{port}) changed: got "
                f"{host_key_fingerprint(e.key)}, pinned "
                f"{host_key_fingerprint(e.expected_key)}. The container, and its key, were "
                f"replaced: a reboot or template change made outside this SDK, or the platform "
                f"restarting the pod on its own (it retries failed pods); it can also mean the "
                f"connection is being intercepted. If you trust the new key, delete {hosts_file} "
                f"and reconnect; {_SSH_INSECURE_ENV}=1 disables pinning."
            ) from e
        except BaseException:
            if gateway is not None:
                gateway.close()
            raise

        # A kept connection suspends here for as long as it is kept, and the pool holds this generator:
        # a frame that still named the client would keep it from ever being collected (and so from
        # closing the pool in its finalizer). Nothing below needs it.
        del self
        try:
            yield client
        finally:
            client.close()
            if gateway is not None:
                gateway.close()

    @staticmethod
    def _env_exports(env: Dict[str, str]) -> str:
        """``export NAME=value`` statements for ``env``, shell-quoted so each value
        reaches the pod byte-for-byte (spaces, quotes, ``$``, newlines).

        Names must be valid shell identifiers; anything else raises
        :class:`ValueError` here, before anything runs on the pod, and the
        message names the variable.
        """
        exports = []
        for name, value in env.items():
            if not ENV_NAME.fullmatch(name):
                raise ValueError(
                    f"Invalid environment variable name {name!r}: use letters, digits and "
                    "underscores, not starting with a digit"
                )
            exports.append(f"export {name}={shlex.quote(str(value))}")
        return " && ".join(exports)

    # Read the exports from stdin and evaluate them in the remote shell. Nothing
    # here names a value, so the pod's argv never carries one.
    _ENV_FROM_STDIN = 'eval "$(cat)"'

    @contextmanager
    def ssh_session(self, pod: PodInfo, timeout: int = 30):
        """Keep one SSH connection to ``pod`` open for the whole block.

        Every :meth:`exec`, :meth:`stream_exec`, :meth:`upload` and :meth:`download`
        inside it runs over this connection, so the TCP + SSH handshake (several
        seconds to a distant node) is paid once for the whole block. It is the
        connection the client keeps for the pod between calls, so it stays open
        after the block too (until :meth:`close`); with ``LIUM_SSH_REUSE=0`` it is
        a connection of its own, closed when the block ends.

        Yields:
            The active ``paramiko.SSHClient``.
        """
        if ssh_reuse_enabled() and self._held_session(pod) is None:
            entry = self._pooled_connection(pod)   # in use until the block ends
            sessions = self.__dict__.setdefault("_ssh_sessions", {})
            entries = self.__dict__.setdefault("_ssh_session_entries", {})
            sessions[pod.id], entries[pod.id] = entry.client, entry
            try:
                yield entry.client
            finally:
                sessions.pop(pod.id, None)
                current = entries.pop(pod.id, entry)   # a reconnect inside the block moved it
                current.release()
            return

        with self.ssh_connection(pod, timeout) as client:
            self._ssh_sessions[pod.id] = client
            try:
                yield client
            finally:
                self._ssh_sessions.pop(pod.id, None)

    def _held_session(self, pod: PodInfo) -> Optional["paramiko.SSHClient"]:
        return self.__dict__.get("_ssh_sessions", {}).get(pod.id)

    def _pooled_connection(self, pod: PodInfo) -> PooledConnection:
        """The connection kept for ``pod``, marked in use: the open one when it is up and in use or
        used recently, else a new one. The caller calls ``release()`` when its call ends."""
        pool = self.__dict__.setdefault("_ssh_pool", {})
        lock = self.__dict__.setdefault("_ssh_pool_lock", threading.Lock())
        connecting = self.__dict__.setdefault("_ssh_connecting", {})
        key = (pod.id, getattr(pod, "ssh_cmd", None))

        def take_kept() -> Optional[PooledConnection]:
            # checked and taken under one lock: an idle check never closes a connection being taken
            with lock:
                entry = pool.get(key)
                if entry is not None and not entry.usable():
                    stale, entry = pool.pop(key), None
                else:
                    stale = None
                    if entry is not None:
                        entry.acquire()
            if stale is not None:
                stale.close()
            return entry

        entry = take_kept()
        if entry is not None:
            return entry
        with lock:
            connect_lock = connecting.setdefault(key, threading.Lock())
        with connect_lock:   # calls to one pod that start together share one new connection
            entry = take_kept()
            if entry is None:
                entry = PooledConnection.open(lambda: self.ssh_connection(pod))
                entry.acquire()
                entry.listed_in(pool, lock)
                with lock:
                    pool[key] = entry
        return entry

    def _drop_pooled(self, pod: Union[PodInfo, str], entry: Optional[PooledConnection] = None) -> None:
        """Close the kept connection(s) to a pod: all of them, or only ``entry``."""
        pod_id = pod if isinstance(pod, str) else getattr(pod, "id", None)
        pool = self.__dict__.get("_ssh_pool")
        if not pool or pod_id is None:
            return
        with self.__dict__.setdefault("_ssh_pool_lock", threading.Lock()):
            keys = [key for key, kept in pool.items() if key[0] == pod_id and (entry is None or kept is entry)]
            dropped = [pool.pop(key) for key in keys]
        for kept in dropped:
            kept.close()

    def _release_ssh(self, pod: Union[PodInfo, str]) -> None:
        """Close every connection held to a pod whose container is going away or being replaced:
        the one kept in this client and the ``lium exec`` control master (:mod:`lium.sdk.ssh_mux`)."""
        self._drop_pooled(pod)
        if isinstance(pod, PodInfo) and pod.ssh_cmd:
            from . import ssh_mux

            if ssh_mux.available():
                ssh_mux.stop(self, pod)

    def has_open_connection(self, pod: PodInfo) -> bool:
        """Whether this client holds a live SSH connection to ``pod`` (kept from an earlier call, or an open :meth:`ssh_session`)."""
        if self._held_session(pod) is not None:
            return True
        entry = self.__dict__.get("_ssh_pool", {}).get((pod.id, getattr(pod, "ssh_cmd", None)))
        return entry is not None and entry.usable()

    @contextmanager
    def _remote_command(self, pod: PodInfo, command: str, **exec_kwargs):
        """``(stdin, stdout, stderr)`` of ``command`` started on the pod.

        Runs over the :meth:`ssh_session` connection when one is open for the pod, else over
        the connection this client keeps for it (opened on first use), else — with
        ``LIUM_SSH_REUSE=0`` — over a connection of its own that is closed afterwards.
        """
        entry = self.__dict__.get("_ssh_session_entries", {}).get(pod.id)
        held = self._held_session(pod)
        if held is not None and entry is None:
            yield held.exec_command(command, **exec_kwargs)
            return
        if entry is None and not ssh_reuse_enabled():
            with self.ssh_connection(pod) as client:
                yield client.exec_command(command, **exec_kwargs)
            return

        entry = self._use(pod, entry)
        entry, channel = self._on_kept_connection(pod, entry, PooledConnection.open_channel)
        try:
            if channel is None:
                streams = entry.client.exec_command(command, **exec_kwargs)
            else:
                streams = start_command(channel, command, get_pty=bool(exec_kwargs.get("get_pty")))
            yield streams
        finally:
            if channel is not None:
                channel.close()
            self._done_with(pod, entry)

    def _use(self, pod: PodInfo, session_entry: Optional[PooledConnection]) -> PooledConnection:
        """The connection a call runs on, marked in use: the :meth:`ssh_session` one, else the kept one."""
        if session_entry is None:
            return self._pooled_connection(pod)
        session_entry.acquire()
        return session_entry

    def _done_with(self, pod: PodInfo, entry: PooledConnection) -> None:
        entry.release()
        if entry.one_off:
            entry.close()
        elif not entry.alive():
            self._drop_pooled(pod, entry)

    def _on_kept_connection(self, pod: PodInfo, entry: PooledConnection, open_on: Callable[[PooledConnection], Any]):
        """``(entry, open_on(entry))``; when that fails, the same on a new connection, once.

        ``open_on`` opens a channel (or an SFTP session). When it cannot, the kept connection
        died while idle and nothing reached the pod, so connecting again and sending once is safe.
        The caller holds one use of ``entry`` and gets one use of the returned entry; when this
        raises it holds none.
        """
        try:
            return entry, open_on(entry)
        except paramiko.ChannelException:
            # An idle kept SFTP session may hold the only channel the server allows: free it and try once more.
            if entry.drop_idle_sftp():
                try:
                    return entry, open_on(entry)
                except paramiko.ChannelException:
                    pass
                except BaseException:
                    entry.release()
                    raise
            # The server refused this one channel (its session limit): the connection is fine and other
            # calls are running on it. Outside ssh_session() (which shares one connection, as before) this call
            # gets a connection of its own, closed when it ends, as every call had before connections were kept.
            entry.release()
            if self.__dict__.get("_ssh_session_entries", {}).get(pod.id) is entry:
                raise
            own = PooledConnection.open(lambda: self.ssh_connection(pod))
            own.one_off = True
            own.acquire()
            try:
                return own, open_on(own)
            except BaseException:
                own.close()
                raise
        except (paramiko.SSHException, EOFError, OSError):
            entry.release()
            self._drop_pooled(pod, entry)
            entries = self.__dict__.get("_ssh_session_entries", {})
            sessions = self.__dict__.get("_ssh_sessions", {})
            in_session = entries.get(pod.id) is entry
            if in_session:
                # ssh_connection() would hand back the closed client from these: clear them before connecting
                entries.pop(pod.id, None)
                sessions.pop(pod.id, None)
            entry = self._pooled_connection(pod)
            if in_session:  # inside ssh_session(): the block moves over too, with its own use
                entry.acquire()
                entries[pod.id] = entry
                sessions[pod.id] = entry.client
        except BaseException:
            entry.release()
            raise
        try:
            return entry, open_on(entry)
        except BaseException:
            entry.release()
            raise

    @contextmanager
    def _sftp(self, pod: PodInfo):
        """An SFTP session on the pod's connection (see :meth:`_remote_command`): the kept one when no
        other transfer is using it, else one of its own for this call."""
        entry = self.__dict__.get("_ssh_session_entries", {}).get(pod.id)
        held = self._held_session(pod)
        if held is not None and entry is None:
            sftp = held.open_sftp()
            try:
                yield sftp
            finally:
                sftp.close()
            return
        if entry is None and not ssh_reuse_enabled():
            with self.ssh_connection(pod) as client:
                sftp = client.open_sftp()
                try:
                    yield sftp
                finally:
                    sftp.close()
            return

        entry = self._use(pod, entry)
        entry, (sftp, shared) = self._on_kept_connection(pod, entry, PooledConnection.take_sftp)
        try:
            yield sftp
        finally:
            entry.give_back_sftp(sftp, shared)
            self._done_with(pod, entry)

    @contextmanager
    def _timed_sftp(self, pod: PodInfo, timeout: Optional[float], what: str):
        """:meth:`_sftp`; with ``timeout``, an SFTP session on a connection that one deadline bounds
        (connect, auth and transfer) and that is closed when it runs out, so never the kept one
        other calls share."""
        if timeout is None:
            with self._sftp(pod) as sftp:
                yield sftp
            return
        deadline = time.monotonic() + timeout
        with self.ssh_connection(pod, deadline=deadline) as client:
            with _transfer_deadline(client, deadline - time.monotonic(), what):
                sftp = client.open_sftp()
                try:
                    yield sftp
                finally:
                    sftp.close()

    def _prep_command(self, command: str, env: Optional[Dict[str, str]] = None) -> str:
        """Prefix ``command`` with the exports spelled out inline.

        The values end up in the remote argv, so this form is for pty transports
        only: :meth:`stream_exec` requests a pty, which echoes stdin back into the
        output and never delivers the client's EOF, so the exports cannot travel
        the way :meth:`exec` sends them. Anything that runs through
        :meth:`exec` (a detached launcher, a background job) passes ``env=`` to
        it instead — the launching shell exports over stdin and its children
        inherit the environment without a value ever reaching ``ps``.
        """
        if env:
            return f"{self._env_exports(env)} && {command}"
        return command

    def exec(
        self,
        pod: PodInfo,
        *,
        command: str,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        detach: bool = False,
        log_path: Optional[str] = None,
        output_tail_bytes: Optional[int] = None,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        on_output: Optional[Callable[[str, bytes], None]] = None,
    ) -> Dict[str, Any]:
        """Execute a shell command on a pod over SSH.

        The connection stays open after the call, so the next call to the same pod
        starts at once (:meth:`close` closes it; ``LIUM_SSH_REUSE=0`` connects per call).

        Args:
            pod: Pod to target.
            command: Shell command to run remotely.
            env: Optional environment variables exported before the command runs.
                The values are sent over the session's stdin, not in the remote
                command line, so ``ps`` on the pod never shows them.
            timeout: Seconds to wait for the command to finish. When it runs
                out the channel is closed and :class:`TimeoutError` is raised;
                the remote process may keep running. With ``detach`` it bounds
                only the launcher (default 60 s), never the job.
            detach: Start the command in the background on the pod and return
                at once. The command runs under ``nohup setsid`` with stdin
                closed and stdout/stderr to ``log_path``, so it survives the
                SSH session ending — the shape every user otherwise rediscovers
                by hand. ``env`` still travels over stdin, and is applied inside
                the detached login shell after its profile, so the given value
                wins.
            log_path: Log file for ``detach`` (default
                ``/workspace/logs/exec-<UTC timestamp>-<id>.log``, the ``<id>`` a
                6-hex tail that keeps two launches in the same second apart).
            output_tail_bytes: Keep only the last this many bytes of stdout and of stderr
                each (``0`` keeps none); the rest is read and dropped while the command runs,
                and ``truncated`` is ``True`` in the result. The call still succeeds: this
                keeps a tail, it is not a limit that fails the call. ``timeout`` then also bounds reading the
                output, so a host that never stops sending cannot hold the call.

            max_output_bytes: Limit on the output bytes, stdout and stderr
                together (default 64 MiB). It bounds output bytes, not memory:
                the raw bytes and the text decoded from them are both held, so
                peak memory is about twice the limit for ASCII or Latin-1 output,
                and more when a wider character such as an emoji makes the text
                take up to 4 bytes per character. Past the limit the channel is
                closed and :class:`OutputLimitExceeded` is raised.
            on_output: Called with ``"stdout"`` or ``"stderr"`` and the raw bytes as they arrive,
                from one thread per stream; it must not raise. Not used with ``output_tail_bytes``.

        Returns:
            Dict containing stdout, stderr, exit_code, and success flag; with
            ``detach`` a dict with ``pid``, ``log_path`` and ``command``.

        Raises:
            OutputLimitExceeded: stdout and stderr together are more than ``max_output_bytes``.
            ValueError: an ``env`` name is not a shell identifier, or ``output_tail_bytes``
                is negative. Raised before the connection is opened, so nothing reaches the pod.
        """
        if output_tail_bytes is not None and output_tail_bytes < 0:
            raise ValueError(f"output_tail_bytes must be 0 or more, got {output_tail_bytes!r}")
        if log_path is not None and not detach:
            raise ValueError("log_path only applies with detach=True")
        if detach:
            return self._exec_detached(pod, command=command, env=env, log_path=log_path, timeout=timeout)

        # Build (and so name-check) the exports first: once ``eval "$(cat)" && cmd``
        # has been sent, a failure here would leave ``cmd`` running with no env.
        exports = self._env_exports(env) if env else ""
        if exports:
            command = f"{self._ENV_FROM_STDIN} && {command}"

        with self._remote_command(pod, command) as (stdin, stdout, stderr):
            if exports:
                stdin.write(exports.encode("utf-8"))
            # Send EOF: a remote command that reads stdin waits forever otherwise,
            # and this call has no stdin to give it.
            stdin.close()
            channel = stdout.channel
            if output_tail_bytes is not None:
                return self._drain_capped(channel, output_tail_bytes, timeout, pod, command)
            # Drain both streams while waiting: output past the SSH channel window (2 MiB) blocks the
            # remote command, which then never sends the exit status waited for below.
            total, over, lock = [0], threading.Event(), threading.Lock()

            def drain(read, stream) -> bytearray:
                # ``read`` returns as soon as any bytes arrive (paramiko's ``stream.read(n)`` waits for
                # n of them), so the limit is checked per chunk and a slow trickle cannot outrun it.
                # One bytearray per stream, returned as is: no list of parts, no join or bytes() copy.
                buf = bytearray()
                while True:
                    chunk = read(65536)
                    if not chunk:
                        return buf
                    # count before appending: the chunk that would cross the limit is never added
                    with lock:
                        total[0] += len(chunk)
                        if total[0] > max_output_bytes:
                            over.set()
                            channel.close()
                            return b""
                    buf += chunk
                    if on_output:
                        on_output(stream, chunk)

            raw = hasattr(channel, "recv_stderr")
            read_out = channel.recv if raw else stdout.read
            read_err = channel.recv_stderr if raw else stderr.read
            readers = ThreadPoolExecutor(max_workers=2)
            out, err = readers.submit(drain, read_out, "stdout"), readers.submit(drain, read_err, "stderr")
            readers.shutdown(wait=False)
            if timeout is not None:
                deadline = time.monotonic() + timeout
                while not channel.exit_status_ready() and not over.is_set():
                    if time.monotonic() >= deadline:
                        channel.close()
                        raise TimeoutError(
                            f"Command did not finish within {timeout}s on pod {pod.name or pod.huid}: {command}"
                        )
                    time.sleep(0.1)
            out_bytes, err_bytes = out.result(), err.result()
            del out, err  # the futures keep their results alive
            if over.is_set():
                # a held session (ssh_session) outlives this call: close the channel, or a command that sent EOF
                # without closing it keeps a remote session slot; the shared SSH connection stays open
                channel.close()
                raise OutputLimitExceeded(
                    f"Output of the command on pod {pod.name or pod.huid} is more than {max_output_bytes} bytes"
                )
            out_text = out_bytes.decode("utf-8", errors="replace")
            err_text = err_bytes.decode("utf-8", errors="replace")
            exit_code = channel.recv_exit_status()
            return {
                "stdout": out_text,
                "stderr": err_text,
                "exit_code": exit_code,
                "success": exit_code == 0
            }

    @staticmethod
    def _drain_capped(channel: Any, cap: int, timeout: Optional[float], pod: PodInfo, command: str) -> Dict[str, Any]:
        """Read both streams as they arrive, keeping the last ``cap`` bytes of each, until the remote
        closes them and exits; ``timeout`` bounds the whole read, the remote's data included."""
        deadline = None if timeout is None else time.monotonic() + timeout
        kept = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = False
        while True:
            moved = False
            for key, ready, recv in (("stdout", channel.recv_ready, channel.recv),
                                     ("stderr", channel.recv_stderr_ready, channel.recv_stderr)):
                if ready():
                    data, moved = recv(65536), True
                    kept[key] += data
                    if len(kept[key]) > cap:  # the tail: an error, or the timeout marker, comes last
                        truncated = True
                        del kept[key][: len(kept[key]) - cap]  # not [:-cap]: cap 0 would keep all
            if not moved and channel.exit_status_ready() and channel.eof_received:
                break
            if deadline is not None and time.monotonic() >= deadline:
                channel.close()
                raise TimeoutError(f"Command did not finish within {timeout}s on pod {pod.name or pod.huid}: {command}")
            if not moved:
                time.sleep(0.05)
        exit_code = channel.recv_exit_status()
        return {
            "stdout": kept["stdout"].decode("utf-8", errors="replace"),
            "stderr": kept["stderr"].decode("utf-8", errors="replace"),
            "exit_code": exit_code,
            "success": exit_code == 0,
            "truncated": truncated,
        }

    @staticmethod
    def default_detach_log_path() -> str:
        """``/workspace/logs/exec-<UTC stamp>-<6 hex>.log``; the tail keeps two
        jobs started in the same second from sharing (and truncating) one file."""
        return detach.default_detach_log_path(detach.detach_token())

    # The launcher line has one home, lium.sdk.detach, shared with `lium exec
    # --detach`; this is the SDK's public name for it.
    build_detached_command = staticmethod(detach.build_detached_command)

    # A detached command and a background job run under ``bash -lc``, and a login
    # shell runs the pod's profile after inheriting the environment, so a value
    # merely inherited loses to any name the profile assigns (Debian's
    # ``/etc/profile`` reassigns PATH unconditionally). The exports therefore
    # travel as the value of this one variable — over stdin, so no value is in
    # argv (DAH-2984) — and are re-applied inside the login shell, after the
    # profile, where the given value wins. Only the name below is in argv.
    JOB_ENV_VAR = "LIUM_JOB_ENV"

    @classmethod
    def login_shell_env(cls, env: Optional[Dict[str, str]]) -> Tuple[str, Optional[Dict[str, str]]]:
        """``(prelude, exec_env)`` that make a ``bash -lc`` job see ``env``.

        ``prelude`` goes in front of the job's command inside the login shell;
        ``exec_env`` is what the launching :meth:`exec` call exports over stdin.
        Both are empty when ``env`` is. ``lium exec --detach`` uses it the same
        way for the launcher it builds itself. An export the job shell cannot
        apply (a name bash keeps read-only, such as ``UID``, or one the pod's
        profile marked ``readonly``) ends the shell with exit 1 and the reason
        in the log; the command never runs with a different environment than
        the one asked for.

        Raises:
            ValueError: an ``env`` name is not a shell identifier, or is
                :attr:`JOB_ENV_VAR` itself (the carrier, unset before the
                command runs).
        """
        if not env:
            return "", None
        if cls.JOB_ENV_VAR in env:
            raise ValueError(f"{cls.JOB_ENV_VAR} is reserved: it carries the other variables to the job shell")
        prelude = f'eval "${cls.JOB_ENV_VAR}" || exit 1; unset {cls.JOB_ENV_VAR}; '
        return prelude, {cls.JOB_ENV_VAR: cls._env_exports(env)}

    def _exec_detached(
        self,
        pod: PodInfo,
        *,
        command: str,
        env: Optional[Dict[str, str]],
        log_path: Optional[str],
        timeout: Optional[float],
    ) -> Dict[str, Any]:
        log_path = log_path or self.default_detach_log_path()
        prelude, exec_env = self.login_shell_env(env)
        launcher = self.build_detached_command(prelude + command, log_path)
        result = self.exec(pod, command=launcher, env=exec_env, timeout=timeout or 60)
        pid = self._parse_pid(result.get("stdout", ""))
        if pid is None:
            raise LiumError(
                f"Could not start detached command on pod {pod.name or pod.huid}: "
                f"{result.get('stderr', '').strip() or 'launcher printed no PID'}"
            )
        return {"pid": pid, "log_path": log_path, "command": command}

    @staticmethod
    def _parse_pid(stdout: str) -> Optional[int]:
        for line in reversed(stdout.strip().splitlines()):
            line = line.strip()
            if line.isdigit():
                return int(line)
        return None

    # -- background jobs -------------------------------------------------------------------------

    def run_background(
        self,
        pod: PodInfo,
        command: str,
        *,
        name: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        workdir: Optional[str] = None,
        job_dir: str = DEFAULT_JOB_DIR,
        timeout: float = 60,
    ) -> Job:
        """Start ``command`` in the background on a pod and return a :class:`Job` to follow it.

        The job survives this SSH session and this process: it runs under
        ``nohup setsid`` with stdin closed, logs to ``<job_dir>/<name>.log``, records
        its PID in ``<name>.pid`` (with the process's boot id and start time in
        ``<name>.id``, so a reused PID never passes as the job; a job without
        that file is never trusted either) and its exit code
        in ``<name>.exit`` when it ends.
        :meth:`job` re-attaches later by name.

        Args:
            pod: Pod to run on.
            command: Shell command (run through ``bash -lc``, so the login
                environment — conda, PATH — applies).
            name: Job name, also the stem of its files; default ``job-<UTC timestamp>``.
                Refused when a job of that name is still running on the pod.
            env: Environment variables for the job. Sent over the session's
                stdin like :meth:`exec` does, never in a command line, and
                applied inside the job shell after its login profile, so the
                given value wins.
            workdir: Directory to ``cd`` into first.
            job_dir: Where the job files live (default ``/workspace/logs``;
                gone with the pod unless that path is on a volume).
            timeout: Seconds allowed for the launcher itself (not the job).

        Raises:
            LiumError: the launcher printed no PID, or the name is taken by a live job.
        """
        name = validate_job_name(name or default_job_name())
        # The raw command goes to the launcher (so the .cmd file job() reads back
        # never carries a value) and env goes to exec() as one variable the job
        # shell re-applies after its profile — see login_shell_env.
        prelude, exec_env = self.login_shell_env(env)
        launcher = build_job_launcher(command, name=name, job_dir=job_dir, workdir=workdir, prelude=prelude)
        result = self.exec(pod, command=launcher, env=exec_env, timeout=timeout)
        pid = self._parse_pid(result.get("stdout", "")) if result.get("success") else None
        if pid is None:
            detail = result.get("stderr", "").strip() or result.get("stdout", "").strip() or "launcher printed no PID"
            raise LiumError(f"Could not start job {name} on pod {pod.name or pod.huid}: {detail}")
        return Job(self, pod, name=name, pid=pid, command=command, job_dir=job_dir)

    def job(self, pod: PodInfo, name: str, *, job_dir: str = DEFAULT_JOB_DIR) -> Job:
        """Re-attach to a job started earlier with :meth:`run_background`, by name.

        Raises:
            LiumNotFoundError: no job of that name has files on the pod.
        """
        name = validate_job_name(name)
        paths = job_paths(name, job_dir)
        command = (
            f"cat {shlex.quote(paths['pid_file'])} 2>/dev/null && echo && echo ---cmd--- && "
            f"cat {shlex.quote(paths['cmd_file'])} 2>/dev/null"
        )
        stdout = self.exec(pod, command=command, timeout=30).get("stdout", "")
        head, _, cmd = stdout.partition("---cmd---")
        pid = self._parse_pid(head)
        if pid is None:
            raise LiumNotFoundError(f"No job named {name} under {job_dir} on pod {pod.name or pod.huid}")
        return Job(self, pod, name=name, pid=pid, command=cmd.strip("\n"), job_dir=job_dir)

    def jobs(self, pod: PodInfo, *, job_dir: str = DEFAULT_JOB_DIR) -> List[Job]:
        """Every job that has a PID file under ``job_dir`` on the pod, running or finished."""
        q = shlex.quote(job_dir.rstrip("/"))
        command = f"for f in {q}/*.pid; do [ -f \"$f\" ] || continue; printf '%s %s\\n' \"$(basename \"$f\" .pid)\" \"$(cat \"$f\")\"; done"
        stdout = self.exec(pod, command=command, timeout=30).get("stdout", "")
        found: List[Job] = []
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit() and _NAME_RE.match(parts[0]):
                found.append(Job(self, pod, name=parts[0], pid=int(parts[1]), command="", job_dir=job_dir))
        return found

    def wait_for_port(
        self,
        pod: PodInfo,
        port: int,
        *,
        timeout: float = 600,
        host: str = "127.0.0.1",
        poll_interval: float = 3,
    ) -> None:
        """Block until TCP ``port`` accepts connections inside the pod (a server that is up).

        The probe runs on the pod over SSH (bash ``/dev/tcp``, no ``nc`` needed),
        so it sees the port as the pod does. For a job started with
        :meth:`run_background` prefer :meth:`Job.wait_for_port`, which also
        stops early when the job dies.

        Raises:
            TimeoutError: the port did not answer within ``timeout`` seconds.
        """
        probe = build_port_probe(port, host)
        deadline = time.monotonic() + timeout
        last_error: Optional[str] = None
        while True:
            try:
                stdout = self.exec(pod, command=probe, timeout=30).get("stdout", "")
                last_error = None
            except (OSError, LiumError, paramiko.SSHException) as exc:  # not reachable yet: keep polling
                stdout, last_error = "", str(exc)
            if "port open" in stdout:
                return
            if time.monotonic() >= deadline:
                why = f" (last SSH error: {last_error})" if last_error else ""
                raise TimeoutError(f"Port {port} on pod {pod.name or pod.huid} did not answer within {timeout}s{why}")
            time.sleep(poll_interval)

    GPU_QUERY_FIELDS = (
        "index", "name", "utilization.gpu", "memory.used", "memory.total",
        "temperature.gpu", "power.draw",
    )
    GPU_QUERY_COMMAND = (
        "nvidia-smi --query-gpu=" + ",".join(GPU_QUERY_FIELDS) + " --format=csv,noheader,nounits"
    )

    @staticmethod
    def parse_gpu_stats(csv_text: str) -> List[GpuStats]:
        """Parse ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits`` output.

        ``[N/A]`` and ``[Not Supported]`` become ``None`` and the rest of the
        reading is kept; a GPU whose power sensor is missing still has a
        utilization figure worth showing.
        """

        def number(value: str) -> Optional[float]:
            value = value.strip()
            if not value or value.startswith("["):
                return None
            try:
                return float(value)
            except ValueError:
                return None

        stats: List[GpuStats] = []
        for raw in csv_text.strip().splitlines():
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) < 7 or not parts[0].isdigit():
                continue
            # The name may itself contain a comma; re-join the middle.
            name = ", ".join(parts[1:-5])
            util, mem_used, mem_total, temp, power = parts[-5:]
            stats.append(GpuStats(
                index=int(parts[0]),
                name=name,
                utilization_pct=number(util),
                memory_used_mib=number(mem_used),
                memory_total_mib=number(mem_total),
                temperature_c=number(temp),
                power_draw_w=number(power),
            ))
        return stats

    def gpu_stats(self, pod: PodInfo, *, timeout: float = 30) -> List[GpuStats]:
        """Per-GPU utilization, memory, temperature and power on a pod, via ``nvidia-smi``.

        Raises:
            LiumError: when ``nvidia-smi`` failed or printed nothing usable.
        """
        result = self.exec(pod, command=self.GPU_QUERY_COMMAND, timeout=timeout)
        if not result["success"]:
            raise LiumError(
                f"nvidia-smi failed on pod {pod.name or pod.huid} "
                f"(exit {result['exit_code']}): {result['stderr'].strip() or result['stdout'].strip()}"
            )
        stats = self.parse_gpu_stats(result["stdout"])
        if not stats:
            raise LiumError(f"nvidia-smi on pod {pod.name or pod.huid} reported no GPUs")
        return stats

    def stream_exec(
        self,
        pod: PodInfo,
        *,
        command: str,
        env: Optional[Dict[str, str]] = None,
        pty: bool = True,
        check: bool = False,
    ) -> Generator[Dict[str, str], None, int]:
        """Execute a shell command and stream incremental output.

        Args:
            pod: Pod to target.
            command: Shell command to run remotely.
            env: Optional environment variables exported before the command runs.
            pty: Request a pseudo-terminal (default). A pty merges stderr into stdout
                and turns ``\n`` into ``\r\n``; pass ``False`` to keep the two
                streams apart, as :func:`lium.machine` does to relay a function's output.
            check: Raise :class:`RemoteExecutionError` when the command exits
                non-zero, after its last chunk, so a plain ``for`` loop fails
                with the command instead of finishing silently.

        Yields:
            Streaming output chunks as ``{"type": "stdout"|"stderr", "data": str}``.

        Returns:
            The command's exit status (the generator's ``StopIteration.value``).

        Raises:
            RemoteExecutionError: with ``check=True``, the command exited non-zero;
                ``exit_code`` holds the status.
        """
        remote_command = self._prep_command(command, env)  # ``command`` alone goes in errors: no env values

        with self._remote_command(pod, remote_command, get_pty=pty) as (stdin, stdout, stderr):
            stdin.close()

            channel = stdout.channel
            # one decoder per stream: a UTF-8 character split across two reads must not become U+FFFD
            out_text = codecs.getincrementaldecoder("utf-8")(errors="replace")
            err_text = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while True:
                got = False
                if channel.recv_ready():
                    data = out_text.decode(channel.recv(4096))
                    if data:
                        got = True
                        yield {"type": "stdout", "data": data}

                if channel.recv_stderr_ready():
                    data = err_text.decode(channel.recv_stderr(4096))
                    if data:
                        got = True
                        yield {"type": "stderr", "data": data}

                if got:
                    continue
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    # a command that ends mid-character still shows it, as U+FFFD
                    for kind, decoder in (("stdout", out_text), ("stderr", err_text)):
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            yield {"type": kind, "data": tail}
                    exit_code = channel.recv_exit_status()
                    if check and exit_code != 0:
                        raise RemoteExecutionError(
                            f"Command exited with status {exit_code} on pod {pod.name or pod.huid}: {command}",
                            exit_code=exit_code,
                        )
                    return exit_code
                time.sleep(0.05)  # nothing pending: do not spin at 100% CPU until the command ends

    def exec_all(
        self,
        pods: List[PodInfo],
        *,
        command: str,
        env: Optional[Dict[str, str]] = None,
        max_workers: int = 10,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> List[Dict]:
        """Execute a shell command on multiple pods in parallel.

        Args:
            pods: List of pods to target.
            command: Shell command to run on each pod.
            env: Optional environment variables exported before each command.
            max_workers: Maximum number of SSH workers to spawn.
            max_output_bytes: Output byte limit for each pod, as in :meth:`exec`.

        Returns:
            List of result dictionaries mirroring :meth:`exec`, each with the pod
            id under ``"pod"``. When SSH fails for a pod its entry is
            ``{"pod": <id>, "error": <message>, "success": False}`` — same key,
            same type as the successful entries, so callers can index results
            by pod id without checking which shape they got.

        Raises:
            ValueError: an ``env`` name is not a shell identifier. Checked once,
                before any pod is contacted — a caller's mistake is not one
                failure entry per pod.
        """
        if env:
            self._env_exports(env)  # the name check; exec() builds the exports again per pod

        def exec_single(pod: PodInfo):
            try:
                result = self.exec(pod, command=command, env=env, max_output_bytes=max_output_bytes)
                result["pod"] = pod.id
                return result
            except Exception as e:
                return {"pod": pod.id, "error": str(e), "success": False}

        with ThreadPoolExecutor(max_workers=min(max_workers, len(pods))) as executor:
            return list(executor.map(exec_single, pods))

    # Statuses a pod never leaves. Seeing one while waiting means "stop waiting",
    # not "keep polling until the timeout".
    TERMINAL_POD_STATUSES = frozenset(
        {
            "FAILED",
            "STOPPED",
            "ERROR",
            "TERMINATED",
            "DELETED",
            "REMOVED",
            "CANCELLED",
            # The backend's own names for a rent that will not come up: a failed create is
            # CREATION_FAILED for three minutes before its row is deleted, a force-closed pod is
            # BROKEN, a reboot the host never came back from is REBOOT_FAILED, a delete in flight
            # is DELETING.
            "CREATION_FAILED",
            "BROKEN",
            "REBOOT_FAILED",
            "DELETING",
        }
    )
    # How long a pod that was never listed may stay out of ``ps`` before it is declared
    # missing (a wrong id, or a rent the backend dropped). A time budget, not a poll count:
    # at the 2 s schedule a count of 3 gave a pod ~4 s to appear instead of the ~20 s it had
    # at 10 s, so one listing hiccup would have failed ``lium up`` on a pod already billing.
    MISSING_GRACE_SECONDS = 20
    # DAH-3002: the backend marks a cached-template pod RUNNING at p50 22.5 s after the rent
    # (7 d to 6 Sep 2026); polled every 10 s the caller learnt it 0–10 s late. Poll every
    # 2 s while a normal start is still plausible, then fall back to the old 10 s.
    # A 2 s poll still reports RUNNING 1 s late on average; cached pods are RUNNING at p50 16 s /
    # p90 31 s (6 Oct 2026), so the first 40 s poll every second.
    FIRST_POLL_SECONDS = 1
    FIRST_POLL_WINDOW_SECONDS = 40
    FAST_POLL_SECONDS = 2
    FAST_POLL_WINDOW_SECONDS = 90
    SLOW_POLL_SECONDS = 10

    @classmethod
    def poll_delay(cls, elapsed: float, poll_interval: Optional[int] = None) -> float:
        """Seconds to sleep between two ``wait_ready`` polls.

        A caller-given ``poll_interval`` is used as-is; ``None`` selects the adaptive
        schedule (:attr:`FIRST_POLL_SECONDS` for the first :attr:`FIRST_POLL_WINDOW_SECONDS`
        seconds, :attr:`FAST_POLL_SECONDS` until :attr:`FAST_POLL_WINDOW_SECONDS`,
        :attr:`SLOW_POLL_SECONDS` after that).
        """
        if poll_interval is not None:
            return poll_interval
        if elapsed < cls.FIRST_POLL_WINDOW_SECONDS:
            return cls.FIRST_POLL_SECONDS
        return cls.FAST_POLL_SECONDS if elapsed < cls.FAST_POLL_WINDOW_SECONDS else cls.SLOW_POLL_SECONDS

    def pod_events(self, pod_id: str) -> List[Dict[str, Any]]:
        """The pod's event log, oldest first — creation, reboots, failures with their error, and
        lifecycle entries saying why it left RUNNING. Answers for a pod whose row is already gone.

        Returns ``[]`` against a backend that predates the endpoint.
        """
        try:
            # One attempt: this is read on the failure path, after the wait's budget is spent, so the
            # retry backoff would only delay the PodStartError the caller is about to see.
            data = self._request("GET", f"/pods/{quote(str(pod_id), safe='')}/events", retry=False).json()
        except LiumNotFoundError:
            return []
        # dict entries only: pod_failure_cause reads them on a failure path and must not raise there
        return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []

    def pod_failure_cause(self, pod_id: str) -> Optional[str]:
        """What the backend recorded as the reason the pod failed or was closed, or ``None``.

        The latest event carrying an ``error`` (a failed create or reboot: the node's error headline)
        or a lifecycle ``reason``/``detail`` wins. Never raises — this is read on a failure path.
        """
        try:
            events = self.pod_events(pod_id)
        except Exception:
            # ``_request`` raises ``requests.RequestException`` or a ``LiumError`` on a failed call, and a
            # network blip here must not turn a ``PodStartError`` into "Unexpected error".
            return None
        for event in reversed(events):
            if event.get("error"):
                return event["error"]
            if event.get("reason"):
                detail = event.get("detail")
                return f"{event['reason']}: {detail}" if detail else event["reason"]
        return None

    def _never_listed_error(self, pod_id: str, missing_polls: int, elapsed: float) -> PodStartError:
        """The error for an id that was never in the pod list once :attr:`MISSING_GRACE_SECONDS` are spent."""
        cause = self.pod_failure_cause(pod_id)
        return PodStartError(
            f"Pod {pod_id} is not in the pod list after {missing_polls} checks over {elapsed:.0f} s"
            + (f"; cause: {cause}" if cause else ""),
            pod_id=pod_id, cause=cause,
        )

    def wait_ready(
        self,
        pod: Union[str, PodInfo, Dict],
        *,
        timeout: Optional[int] = 300,
        poll_interval: Optional[int] = None,
        on_poll: Optional[Callable[[Optional[PodInfo], str, float], None]] = None,
        ready_port: Optional[int] = None,
    ) -> Optional[PodInfo]:
        """Poll until a pod reports RUNNING + SSH metadata.

        Args:
            pod: Pod identifier, PodInfo, or dict with an ``id`` field.
            timeout: Maximum number of seconds to wait; ``None`` waits until the
                pod is ready or fails.
            poll_interval: Fixed interval between successive ``ps`` calls; ``None``
                (default) polls every :attr:`FIRST_POLL_SECONDS` for the first
                :attr:`FIRST_POLL_WINDOW_SECONDS` seconds, every :attr:`FAST_POLL_SECONDS`
                until :attr:`FAST_POLL_WINDOW_SECONDS`, then every
                :attr:`SLOW_POLL_SECONDS` — see :meth:`poll_delay`.
            on_poll: Called after every poll with the pod as last listed (or
                ``None``), its status (``"missing"`` when not listed) and the
                seconds elapsed, so a caller can show progress while waiting.
            ready_port: When given, also wait until this TCP port answers inside
                the pod (a template that serves a model on start is not usable
                when RUNNING, only when its port accepts). The same ``timeout``
                bounds both phases together; with ``timeout=None`` the port wait
                uses :meth:`wait_for_port`'s own default.

        Returns:
            PodInfo when the pod is ready, otherwise ``None`` if the timeout
            expires while the pod is still starting (or, with ``ready_port``,
            while the port has not answered yet).

        Raises:
            PodStartError: The pod reached a terminal status (``FAILED``,
                ``CREATION_FAILED``, ``STOPPED``, …), vanished from the pod list
                after being seen, or was still not listed
                :attr:`MISSING_GRACE_SECONDS` seconds after the first poll. The error carries the
                last ``PodInfo``, its status, the status history and the cause
                the backend recorded (``cause``), so a caller can tell a dead pod
                from a slow one and clean up instead of retrying.
        """
        if isinstance(pod, PodInfo):
            pod_id = pod.id
        elif isinstance(pod, dict) and 'id' in pod:
            pod_id = pod['id']
        else:
            pod_id = pod

        start = time.time()
        history: List[str] = []
        last_seen: Optional[PodInfo] = None
        missing_polls = 0
        throttled = 0  # consecutive 429s
        while True:
            elapsed = time.time() - start
            if timeout is not None and elapsed >= timeout:
                if last_seen is None and missing_polls and not throttled and elapsed >= self.MISSING_GRACE_SECONDS:
                    # The budget and the grace ran out together: an id that was never listed in
                    # 20 s is a missing pod, not a slow one — say so instead of answering None
                    # (wait_ready('00000000-…', timeout=20), the DAH-1942 audit case).
                    raise self._never_listed_error(pod_id, missing_polls, elapsed)
                break
            try:
                fresh_pods = self.ps()
            except LiumRateLimitError as exc:
                # A 429 says the API is busy, not that the pod is (the poll cap is 60/min per account, so a few
                # parallel `lium up` exceed it, DAH-4993): back off (Retry-After when sent, else a doubling
                # interval up to 30 s) and keep waiting inside the budget; when it runs out the loop ends as a
                # still-starting pod.
                throttled += 1
                backoff = min(self.poll_delay(elapsed, poll_interval) * 2 ** throttled, 30)
                delay = max(exc.retry_after or 0, backoff)
                if timeout is not None:
                    delay = min(delay, max(0.0, timeout - (time.time() - start)))
                time.sleep(delay)
                continue
            throttled = 0
            current = next((p for p in fresh_pods if p.id == pod_id), None)

            if current is None:
                missing_polls += 1
                if on_poll:
                    on_poll(last_seen, "missing", elapsed)
                if last_seen is not None:
                    cause = self.pod_failure_cause(pod_id)
                    raise PodStartError(
                        f"Pod {last_seen.huid} ({pod_id}) disappeared while starting; "
                        f"last status {history[-1] if history else 'unknown'}"
                        + (f"; cause: {cause}" if cause else ""),
                        pod_id=pod_id, pod=last_seen, status=history[-1] if history else None,
                        history=history, cause=cause,
                    )
                if elapsed >= self.MISSING_GRACE_SECONDS:
                    raise self._never_listed_error(pod_id, missing_polls, elapsed)
                time.sleep(self.poll_delay(elapsed, poll_interval))
                continue

            missing_polls = 0
            last_seen = current
            status = (current.status or "unknown").upper()
            if not history or history[-1] != status:
                history.append(status)
            if on_poll:
                on_poll(current, status, elapsed)

            if status == "RUNNING" and current.ssh_cmd:
                if ready_port is None:
                    return current
                port_wait: Dict[str, Any] = {}
                if timeout is not None:
                    remaining = timeout - (time.time() - start)
                    if remaining <= 0:
                        return None
                    port_wait["timeout"] = remaining
                try:
                    self.wait_for_port(current, ready_port, **port_wait)
                except TimeoutError:
                    return None
                return current
            if status in self.TERMINAL_POD_STATUSES:
                cause = self.pod_failure_cause(pod_id)
                raise PodStartError(
                    f"Pod {current.huid} ({pod_id}) will not start: status {status}"
                    f" (seen: {' → '.join(history)})" + (f"; cause: {cause}" if cause else ""),
                    pod_id=pod_id, pod=current, status=status, history=history, cause=cause,
                )

            time.sleep(self.poll_delay(elapsed, poll_interval))
        return None

    def scp(self, pod: PodInfo, *, local: str, remote: str, timeout: Optional[float] = None) -> None:
        """Upload a local file to a pod via SFTP.

        ``remote`` is a file path, or a directory: an existing remote directory, or a
        path ending in ``/`` (created if missing), receives the file under its own name.
        ``timeout`` bounds the whole transfer, connecting included (:class:`TimeoutError`).
        """
        with self._timed_sftp(pod, timeout, f"upload of {local}") as sftp:
            sftp.put(local, _remote_file_path(sftp, local, remote))

    def download(
        self, pod: PodInfo, *, remote: str, local: str,
        max_bytes: Optional[int] = None, timeout: Optional[float] = None,
    ) -> None:
        """Download a file from a pod via SFTP.

        Args:
            pod: The pod to download from.
            remote: Remote file path on the pod.
            local: Local destination path.
            max_bytes: Refuse a file larger than this; the transfer stops there.
            timeout: Seconds for the whole transfer, connecting included; the
                connection is closed when they run out.

        Raises:
            ValueError: If SSH is not configured for the pod, or the file passes ``max_bytes``.
            IsADirectoryError: If ``remote`` is a directory (SFTP copies one file);
                nothing is written locally.
            TimeoutError: The transfer did not finish within ``timeout``.
        """
        with self._timed_sftp(pod, timeout, f"download of {remote}") as sftp:
            # sftp.get creates the local file before it reads the remote one, so check first.
            if stat.S_ISDIR(sftp.stat(remote).st_mode):
                raise IsADirectoryError(f"{remote} is a directory on the pod; download copies one file")
            existed = os.path.lexists(local)  # lexists: a dangling symlink is the user's too
            try:
                if max_bytes is None and timeout is None:
                    sftp.get(remote, local)
                else:  # chunked, so the size limit and the deadline's close cut it mid-file
                    with sftp.open(remote, "rb") as src, open(local, "wb") as dst:
                        total = 0
                        while chunk := src.read(32768):
                            total += len(chunk)
                            if max_bytes is not None and total > max_bytes:
                                raise ValueError(f"{remote} is larger than the {max_bytes}-byte limit")
                            dst.write(chunk)
            except BaseException:
                if not existed:  # never leave a partial or 0-byte file behind, never delete the user's own file
                    Path(local).unlink(missing_ok=True)
                raise

    def upload(self, pod: PodInfo, *, local: str, remote: str, timeout: Optional[float] = None) -> None:
        """Upload a file to a pod via SFTP.

        This is an alias for :meth:`scp` for parity with the CLI.

        Args:
            pod: The pod to upload to.
            local: Local file path to upload.
            remote: Remote destination path on the pod.
            timeout: Seconds for the whole transfer, as in :meth:`scp`.

        Raises:
            ValueError: If SSH is not configured for the pod.
        """
        self.scp(pod, local=local, remote=remote, timeout=timeout)

    def ssh_argv(self, pod: PodInfo) -> List[str]:
        """The OpenSSH argument list that opens a shell on a pod.

        Built from the user, host and port the API's ``ssh_connect_cmd`` names
        (:func:`ssh_target`; any other shape is refused), with ``-i <configured
        key>`` when one is configured and the host-key options of
        :func:`openssh_host_key_options`. Run it with ``subprocess.run(argv)`` —
        no shell is involved, so nothing in the API's value is ever interpreted.

        Raises:
            ValueError: The pod has no SSH command, or it is not ``ssh <user>@<host> [-p <port>]``.
        """
        user, host, port = ssh_target(pod.ssh_cmd)
        argv = ["ssh"]
        if self.config.ssh_key_path:
            argv += ["-i", str(Path(self.config.ssh_key_path).expanduser())]
        # no ClearAllForwardings: port forwards the user set up for this pod in ~/.ssh/config keep working
        argv += ["-p", str(port), *openssh_jump_options(pod, self.config.ssh_key_path), *openssh_host_key_options(pod),
                 *OPENSSH_NO_FORWARDING_OPTIONS, f"{user}@{host}"]
        return argv

    def refresh_pod(self, pod: Union[str, PodInfo]) -> PodInfo:
        """Re-read one pod from the API.

        A ``PodInfo`` is a snapshot: after a restart the pod's host, port and
        ``ssh_cmd`` can all change, and the copy a caller holds says nothing
        about it. Call this before reconnecting to a pod held for a while.

        Args:
            pod: A ``PodInfo``, a pod id or a huid.

        Returns:
            The current ``PodInfo`` for that pod (one ``/pods`` call).

        Raises:
            LiumNotFoundError: The pod is no longer in the account's pod list.
        """
        pod_id = pod.id if isinstance(pod, PodInfo) else pod
        current = next((p for p in self.ps() if pod_id in (p.id, p.huid)), None)
        if current is None:
            raise LiumNotFoundError(f"Pod not found: {pod_id}")
        return current

    def ssh(self, pod: PodInfo, *, refresh: bool = False) -> str:
        """Get SSH command string for connecting to a pod.

        The shell-quoted form of :meth:`ssh_argv`: the configured key, the pinned
        host-key options and the pod's ``user@host``, ready to paste into a POSIX shell.
        Building it creates the pod's ``~/.lium/known_hosts/<pod id>`` file when it does
        not exist yet (empty until the first connection pins the key).

        Args:
            pod: The pod to generate SSH command for.
            refresh: Re-read the pod first (see :meth:`refresh_pod`), so the
                command reflects the host and port the pod has *now*, not the
                ones it had when ``pod`` was fetched.

        Returns:
            SSH command string with the configured SSH key path.

        Raises:
            ValueError: If SSH is not configured for the pod or no SSH key path is set.
            LiumNotFoundError: ``refresh=True`` and the pod is gone.
        """
        if refresh:
            pod = self.refresh_pod(pod)
        if not pod.ssh_cmd or not self.config.ssh_key_path:
            raise ValueError("No SSH configured")

        return shlex.join(self.ssh_argv(pod))

    @staticmethod
    def rsync_options(
        *,
        bwlimit: Optional[int] = None,
        exclude: Optional[Sequence[str]] = None,
        delete: bool = False,
        partial: bool = True,
        progress: bool = False,
    ) -> List[str]:
        """The rsync flags shared by :meth:`rsync` and :meth:`cp`.

        ``partial`` keeps half-copied files so an interrupted transfer resumes
        instead of starting over — multi-GB pulls over a flaky link are the
        normal case, not the exception. It stays ``--partial`` only: ``--inplace``
        would drop rsync's write-then-rename, and a job on the pod could read a
        half-written checkpoint. ``progress`` is plain ``--progress``, which both
        GNU rsync and the openrsync stock macOS ships accept (``--info=progress2``
        needs GNU rsync >= 3.1 and dies before any byte moves on a Mac).
        """
        options = ["-az"]
        if partial:
            options += ["--partial"]
        if progress:
            options += ["--progress"]
        if bwlimit is not None:
            if bwlimit <= 0:
                raise ValueError("bwlimit must be a positive number of KiB/s")
            options += [f"--bwlimit={int(bwlimit)}"]
        for pattern in exclude or ():
            options += [f"--exclude={pattern}"]
        if delete:
            options += ["--delete"]
        return options

    def rsync(
        self,
        pod: PodInfo,
        *,
        local: str,
        remote: str,
        bwlimit: Optional[int] = None,
        exclude: Optional[Sequence[str]] = None,
        delete: bool = False,
        partial: bool = True,
        progress: bool = False,
        download: bool = False,
    ) -> None:
        """Sync files between the local machine and a pod with rsync.

        Args:
            pod: Pod to sync.
            local: Local path (source, or destination when ``download``).
            remote: Path on the pod (destination, or source when ``download``).
            bwlimit: Cap the transfer at this many KiB/s (rsync ``--bwlimit``).
            exclude: Patterns to skip (rsync ``--exclude``), e.g. ``[".git", "*.pt"]``.
            delete: Remove files at the destination that are not in the source.
            partial: Keep partially transferred files so a retry resumes (default on).
            progress: Show rsync's overall progress on the terminal instead of
                capturing its output.
            download: Copy from the pod to the local path instead of to it.

        Raises:
            RuntimeError: If the rsync command fails.
        """
        if not pod.ssh_cmd or not self.config.ssh_key_path:
            raise ValueError("No SSH configured")

        user, host, port = ssh_target(pod.ssh_cmd)
        ssh_cmd = shlex.join(
            ["ssh", "-i", str(self.config.ssh_key_path), "-p", str(port),
             *OPENSSH_NO_FORWARDING_OPTIONS, "-o", "ClearAllForwardings=yes",   # a file transfer forwards nothing
             *openssh_jump_options(pod, self.config.ssh_key_path), *openssh_host_key_options(pod)]
        )
        remote_spec = f"{user}@{host}:{remote}"
        endpoints = [remote_spec, local] if download else [local, remote_spec]
        options = self.rsync_options(bwlimit=bwlimit, exclude=exclude, delete=delete, partial=partial, progress=progress)
        if download:
            options = [*options, *_rsync_download_safety_options()]   # after -a, which turns owner/group/devices back on
        cmd = [
            "rsync",
            *options,
            "-e", ssh_cmd,
            *endpoints,
        ]

        result = subprocess.run(cmd, capture_output=not progress, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"Rsync failed: {(result.stderr or '').strip() or f'exit {result.returncode}'}")

    def cp(
        self,
        src_pod: PodInfo,
        src_path: str,
        dst_pod: PodInfo,
        dst_path: str,
        *,
        bwlimit: Optional[int] = None,
        exclude: Optional[Sequence[str]] = None,
        delete: bool = False,
    ) -> Dict[str, Any]:
        """Copy files from one pod to another over SSH, without passing through this machine.

        Pod-to-pod links are far faster than relaying through the caller. The
        destination pulls: this client makes a one-off ed25519 key, places the
        private half on the destination pod (sent over the exec session's stdin,
        never on a command line) and adds the public half to the source pod's
        ``authorized_keys`` for the duration of the copy; the destination runs
        ``rsync`` from the source, and both halves are removed again whatever
        happened. The source accepts the key only for sending the requested path:
        its line forces ``sh ~/.ssh/<marker>.sh`` (:meth:`transfer_key_script`).
        The key the source authorizes is the one this client generated, and the
        revoke removes exactly that key and its script. The destination verifies the
        source with the host key this client pinned for it (``~/.lium/known_hosts/<pod id>``,
        written by the grant connection), copied next to the transfer key; no pin
        means no copy (``LIUM_SSH_INSECURE=1`` accepts any key, as everywhere).

        Args:
            src_pod, src_path: Where to copy from. A trailing ``/`` on a
                directory copies its contents, as in rsync. Letters, digits and
                ``. / = _ -`` only (not starting with ``-``); any other path is
                refused before anything is placed.
            dst_pod, dst_path: Where to copy to.
            bwlimit, exclude, delete: As in :meth:`rsync`.

        Returns:
            The :meth:`exec` result of the rsync on the destination pod.

        Raises:
            LiumHostKeyError: When nothing is pinned for the source pod.
            LiumError: When the copy fails; the message carries rsync's stderr
                (``rsync: command not found`` means ``apt-get install -y rsync``
                on the pod named).
        """
        if src_pod.id == dst_pod.id:
            result = self.exec(
                src_pod,
                command=f"rsync {shlex.join(self.rsync_options(bwlimit=bwlimit, exclude=exclude, delete=delete))} "
                        f"{shlex.quote(src_path)} {shlex.quote(dst_path)}",
            )
            if not result["success"]:
                raise LiumError(f"Copy on pod {src_pod.name or src_pod.huid} failed: {result['stderr'].strip()}")
            return result

        if not _TRANSFER_PATH.fullmatch(src_path):
            raise LiumError(
                f"A pod-to-pod copy takes a source path of letters, digits and . / = _ - only (not starting with -); "
                f"{src_path!r} is not one. Copy through this machine instead (download, then upload)."
            )
        if not src_pod.ssh_cmd:
            raise ValueError(f"No SSH for source pod {src_pod.name or src_pod.huid}")
        # the hop from the destination pod is told the same user, host and port this client validated
        src_user, src_host, src_port = ssh_target(src_pod.ssh_cmd)
        if ssh_jump(src_pod.ssh_cmd) is not None:
            # shortcut: the hop would need the gateway to accept the one-off transfer key; add once the gateway's auth is settled
            raise LiumError(
                f"Pod {src_pod.name or src_pod.huid} is reached through the Lium gateway; a direct pod-to-pod copy "
                f"from it is not supported yet. Copy through this machine instead (download, then upload)."
            )

        # The key pair is made here, not on a pod: whatever a pod prints is never what the source authorises.
        private_key, public_key = self.transfer_keypair()
        key_path = f"/tmp/lium-cp-{uuid.uuid4().hex[:12]}"
        placed = self.exec(
            dst_pod,
            command=f"umask 077 && printf '%s' \"${self.TRANSFER_KEY_ENV}\" > {key_path}",
            env={self.TRANSFER_KEY_ENV: private_key},
        )
        if not placed["success"]:
            raise LiumError(
                f"Could not place the transfer key on pod {dst_pod.name or dst_pod.huid}: "
                f"{placed['stderr'].strip() or placed['stdout'].strip()}"
            )
        marker = f"lium-cp-{uuid.uuid4().hex[:12]}"

        authorized = False
        try:
            # rsync logs in once, right after the grant: the key only has to outlive that
            grant = self.exec(
                src_pod, command=self.grant_transfer_key_command(public_key, marker, src_path, self.TRANSFER_TIMEOUT + 60)
            )
            if not grant["success"]:
                # `flock -w 30` gives up silently (exit 1) when another cp holds the lock
                detail = grant["stderr"].strip() or f"exit {grant.get('exit_code')} (another copy may hold {self.TRANSFER_KEY_LOCK})"
                raise LiumError(f"Could not authorize the transfer key on pod {src_pod.name or src_pod.huid}: {detail}")
            authorized = True

            # The destination pod must verify the source the way this client does: the grant above went
            # through ssh_connection, which pinned src's host key under ~/.lium/known_hosts/<pod id>, so
            # that pin is copied next to the transfer key and ssh on the destination is told to insist on it.
            # LIUM_SSH_INSECURE=1 keeps the old accept-anything hop, like every other SSH path here.
            if ssh_insecure():
                host_key_opts = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
            else:
                pinned = self._pinned_host_key_lines(src_pod)
                if not pinned:
                    raise LiumHostKeyError(
                        f"No pinned host key for pod {src_pod.name or src_pod.huid} under "
                        f"{known_hosts_path(src_pod)}; the transfer key was not used. Connect to it once "
                        f"(lium ssh {src_pod.huid}) or set {_SSH_INSECURE_ENV}=1 to skip host key checks."
                    )
                pin_copy = self.exec(
                    dst_pod,
                    command=f"printf '%s\\n' {shlex.quote(pinned)} > {key_path}.known_hosts && chmod 600 {key_path}.known_hosts",
                )
                if not pin_copy["success"]:
                    raise LiumError(
                        f"Could not place the source's host key on pod {dst_pod.name or dst_pod.huid}: "
                        f"{pin_copy['stderr'].strip()}"
                    )
                host_key_opts = f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={key_path}.known_hosts"
            no_forwarding = shlex.join([*OPENSSH_NO_FORWARDING_OPTIONS, "-o", "ClearAllForwardings=yes"])
            ssh_opts = f"ssh -i {key_path} -p {src_port} {no_forwarding} {host_key_opts} -o LogLevel=ERROR"
            # the path is quoted, so the shell would not expand a leading ~; the exec starts in the home directory.
            # A relative path gets ./ so rsync never reads a colon in it (run:1/) as a host.
            rel = dst_path[1:].lstrip("/") if dst_path == "~" or dst_path.startswith("~/") else dst_path
            dst_local = rel if rel.startswith("/") else "./" + rel
            rsync_cmd = (
                f"rsync {shlex.join(self.rsync_options(bwlimit=bwlimit, exclude=exclude, delete=delete))} "
                f"--timeout={self.TRANSFER_TIMEOUT} -e {shlex.quote(ssh_opts)} "
                f"{shlex.quote(f'{src_user}@{src_host}:{src_path}')} {shlex.quote(dst_local)}"
            )
            result = self.exec(dst_pod, command=rsync_cmd)
            if not result["success"]:
                detail = result["stderr"].strip() or result["stdout"].strip() or f"exit {result['exit_code']}"
                raise LiumError(
                    f"Copy from {src_pod.name or src_pod.huid}:{src_path} to "
                    f"{dst_pod.name or dst_pod.huid}:{dst_path} failed: {detail}"
                )
            return result
        finally:
            if authorized:
                revoke = self.revoke_transfer_key_command(public_key, marker)
                self._exec_quietly(
                    src_pod,
                    revoke,
                    consequence=(
                        f"the transfer key '{marker}' is still authorized on pod "
                        f"{src_pod.name or src_pod.huid}; revoke it with: "
                        f"lium exec {src_pod.huid} {shlex.quote(revoke)}"
                    ),
                )
            self._exec_quietly(dst_pod, f"rm -f {key_path} {key_path}.known_hosts")

    # The private half of the transfer key travels to the source pod in this variable, over the
    # exec session's stdin (see ``exec(env=...)``): ``ps`` on the pod never shows it.
    TRANSFER_KEY_ENV = "LIUM_CP_PRIVATE_KEY"

    # Seconds without I/O before the source pod's rsync gives up (rsync --timeout).
    TRANSFER_TIMEOUT = 300

    @staticmethod
    def transfer_keypair() -> Tuple[str, str]:
        """A fresh ed25519 key pair for one copy, as OpenSSH text.

        Returns:
            ``(private_key, public_key)``: the private key in OpenSSH PEM form
            (what ``ssh -i`` reads) and the public key as one ``ssh-ed25519
            <base64>`` line with no comment.
        """
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        private_key = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()
        ).decode("ascii")
        public_key = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        ).decode("ascii")
        return private_key, public_key

    @staticmethod
    def _pinned_host_key_lines(pod: PodInfo) -> str:
        """The destination's pinned host key(s) as ``known_hosts`` lines, ``""`` when nothing is pinned.

        ``ssh_connection`` writes the file (``[host]:port key-type key``) on the first connection to the pod;
        the file is per pod, so every line in it is this pod's.
        """
        try:
            text = known_hosts_path(pod).read_text()
        except OSError:
            return ""
        return "\n".join(line for line in text.splitlines() if line.strip() and not line.startswith("#"))

    # Every grant and revoke on a pod runs under this lock: two concurrent ``cp``
    # into the same pod otherwise both filter the same authorized_keys and the
    # later ``cat >`` puts back the key the earlier revoke removed.
    TRANSFER_KEY_LOCK = "~/.ssh/.lium-cp.lock"

    @classmethod
    def _under_transfer_key_lock(cls, command: str) -> str:
        """``command`` run by ``flock`` on the pod's transfer-key lock (30 s wait, then fail)."""
        return f"flock -w 30 {cls.TRANSFER_KEY_LOCK} -c {shlex.quote(command)}"

    @staticmethod
    def transfer_key_script(source_path: str) -> str:
        """The script the source pod's transfer key is forced to run (``sh ~/.ssh/<marker>.sh``).

        It runs the command the key's client asked for only when that is
        ``rsync --server --sender -<flags> [--timeout=N] [--bwlimit=N] . <source_path>``
        made of ``[A-Za-z0-9 ./=_-]`` alone, where ``<flags>`` is what :meth:`cp`'s own
        ``rsync -az`` sends (``logDtprze.`` and rsync's capability letters) and ``--timeout``
        too; anything else exits 1. ``source_path`` must already match ``_TRANSFER_PATH``.
        """
        return (
            "#!/bin/sh\n"
            'c="$SSH_ORIGINAL_COMMAND"\n'
            "case \"$c\" in ''|*[!A-Za-z0-9' './=_-]*) exit 1;; esac\n"
            "set -f\n"
            "set -- $c\n"
            '[ "$#" -ge 6 ] && [ "$1" = rsync ] && [ "$2" = --server ] && [ "$3" = --sender ] || exit 1\n'
            # exactly the flags cp's `rsync -az` sends; after "e." comes rsync's capability string, not options
            'case "$4" in -logDtprze.*) ;; *) exit 1;; esac\n'
            'case "${4#-logDtprze.}" in *[!A-Za-z]*) exit 1;; esac\n'
            "shift 4\n"
            "for o in timeout bwlimit; do\n"
            '  case "$1" in --$o=*) case "${1#--$o=}" in \'\'|*[!0-9]*) exit 1;; esac; shift;; esac\n'
            "done\n"
            f'[ "$#" -eq 2 ] && [ "$1" = . ] && [ "$2" = {shlex.quote(source_path)} ] || exit 1\n'
            "exec $c\n"
        )

    @classmethod
    def grant_transfer_key_command(cls, public_key: str, marker: str, source_path: str, expires_in: int) -> str:
        """The remote line that authorizes ``public_key`` on the pod only for sending ``source_path``.

        It writes :meth:`transfer_key_script` to ``~/.ssh/<marker>.sh`` (mode 700) and appends
        ``command="sh ~/.ssh/<marker>.sh" <public_key> <marker>`` to authorized_keys, with ``restrict``
        and, where the pod's sshd is OpenSSH 9.1 or newer, an ``expiry-time`` ``expires_in`` seconds from
        now on the pod's clock. A failed append removes the script again.
        """
        # sshd parses the line, so its version decides the options: `restrict` needs OpenSSH 7.2 (an older sshd is
        # refused, as it has no `restrict`), an expiry-time
        # ending in Z needs 9.1 (7.7-9.0 refuse the key). An sshd without -V still prints its version in the
        # usage; a non-root session PATH can leave out the sbin directories it is installed in. The expiry is
        # taken from the pod's clock, the one sshd checks it against.
        options = (
            'case "$(PATH="$PATH:/usr/sbin:/usr/local/sbin:/sbin" sshd -V 2>&1)" in '
            "*OpenSSH_[1-6].*|*OpenSSH_7.[01][!0-9]*) "
            "echo 'the source pod runs sshd older than OpenSSH 7.2; copy through this machine instead' >&2; exit 1;; "
            "*OpenSSH_[78].*|*OpenSSH_9.0[!0-9]*) o='restrict,';; "
            f"*OpenSSH_*) now=$(date +%s) && e=$(date -u -d @$((now+{expires_in})) +%Y%m%d%H%M%SZ 2>/dev/null) "
            '&& o="restrict,expiry-time=\\"$e\\"," || o=\'restrict,\';; '
            "*) o='restrict,';; esac; "
        )
        script = f"~/.ssh/{marker}.sh"
        line = f'command="sh {script}" {public_key} {marker}'
        return (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            + cls._under_transfer_key_lock(
                f"{options}umask 077 && printf '%s' {shlex.quote(cls.transfer_key_script(source_path))} > {script} "
                f"&& chmod 700 {script} && "
                # a file whose last key has no newline would get this line glued onto it, and revoke would drop both
                "{ { [ ! -s ~/.ssh/authorized_keys ] || [ -z \"$(tail -c1 ~/.ssh/authorized_keys)\" ] "
                "|| echo >> ~/.ssh/authorized_keys; } && "
                f'echo "$o"{shlex.quote(line)} >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys '
                f"|| {{ rm -f {script}; exit 1; }}; }}"
            )
        )

    @classmethod
    def revoke_transfer_key_command(cls, public_key: str, marker: str) -> str:
        """The remote line that drops every authorized_keys entry carrying ``public_key``, and its script.

        The match is the key itself (``ssh-ed25519 <base64>``, unique to one
        ``cp`` run), not the comment: a line that lost its marker still goes.
        ``~/.ssh/<marker>.sh`` (the key's forced command) is removed with it.
        The scratch file carries the ``marker``, so two ``cp`` runs into the same
        pod never share one, and the result is written back with ``cat >``
        (the way lium-io removes keys), so the file keeps its
        mode and a second run's half-written scratch file can never replace it.
        ``grep`` exits 1 when nothing is left to keep, which is fine; any other
        failure leaves authorized_keys untouched. The whole line runs under the
        transfer-key lock, so a concurrent grant or revoke waits for it.
        """
        scratch = f"~/.ssh/authorized_keys.{marker}"
        return cls._under_transfer_key_lock(
            f"( grep -vF {shlex.quote(public_key)} ~/.ssh/authorized_keys > {scratch} || [ $? -eq 1 ] ) "
            f"&& cat {scratch} > ~/.ssh/authorized_keys; rc=$?; rm -f {scratch} ~/.ssh/{marker}.sh; exit $rc"
        )

    def _exec_quietly(self, pod: PodInfo, command: str, *, consequence: Optional[str] = None) -> None:
        """Cleanup step: report a failure as a warning, never as the error the caller sees.

        ``consequence`` says what a failure leaves behind and how to undo it by hand.
        """
        where = f"pod {pod.name or pod.huid}"
        try:
            result = self.exec(pod, command=command)
        except Exception as exc:  # noqa: BLE001 - cleanup must not raise
            detail = str(exc)
        else:
            if result["success"]:
                return
            detail = result["stderr"].strip() or f"exit {result['exit_code']}"
        message = f"lium: cleanup on {where} failed ({detail})"
        message += f": {consequence}" if consequence else f": {command}"
        warnings.warn(message, stacklevel=3)
    
    def switch_template(self, pod: PodInfo, *, template_id: str) -> PodInfo:
        """Switch the template of a running pod.
        
        Args:
            pod: Pod to update.
            template_id: ID of the template to switch to.
            
        Returns:
            PodInfo object with updated pod information.
        """
        payload = {
            "template_id": template_id
        }
        
        response = self._request("PUT", f"/pods/{pod.id}/switch-template", json=payload).json()
        forget_host_key(pod)  # new container, new host key
        self._release_ssh(pod)
        
        # Parse the response into a PodInfo object
        return PodInfo(
            id=pod.id,  # Keep the original pod ID
            name=response.get("pod_name", pod.name),
            status=response.get("status", "PENDING"),
            huid=pod.huid,  # Keep the original HUID
            ssh_cmd=response.get("ssh_connect_cmd"),
            ports=response.get("ports_mapping", {}),
            created_at=response.get("created_at", ""),
            updated_at=response.get("updated_at", ""),
            executor=ExecutorInfo(
                id=response.get("executor_id", ""),
                huid="",
                machine_name="",
                gpu_type=response.get("gpu_name", ""),
                gpu_count=int(response.get("gpu_count", 0) or 0),
                price_per_hour=0.0,
                price_per_gpu=0.0,
                location={},
                specs={},
                status="",
                docker_in_docker=False
            ) if response.get("executor_id") else None,
            template={"id": response.get("template_id", template_id)},
            removal_scheduled_at=None,
            jupyter_installation_status=None,
            jupyter_url=None,
            enable_volume_encryption=response.get("enable_volume_encryption"),
            volume_encryption_status=response.get("volume_encryption_status"),
            local_volume_path=response.get("local_volume_path"),
        )

    
    def create_template(
        self,
        name: str,
        docker_image: str,
        docker_image_digest: str = "",
        docker_image_tag: str = "latest",
        ports: Optional[List[int]] = None,
        start_command: Optional[str] = None,
        **kwargs
    ) -> Template:
        """Create a new template.

        Args:
            name: Friendly template name.
            docker_image: Image repository (e.g., ``"daturaai/pytorch"``).
            docker_image_digest: Digest string for pinning (defaults to empty string).
            docker_image_tag: Image tag (defaults to ``"latest"``).
            ports: Internal ports to expose (defaults to ``[22, 8000]``).
            start_command: Optional command executed on container start.
            **kwargs: Additional template fields:
                - category (str): Template category (defaults to ``"UBUNTU"``).
                - is_private (bool): Whether template is private (defaults to ``True``).
                - volumes (List[str]): Volume mount paths (defaults to ``["/workspace"]``).
                - description (str): Template description.
                - environment (Dict[str, str]): Environment variables.
                - entrypoint (str): Container entrypoint.
                - one_time_template (bool): Whether to delete template after pod removal
                  (defaults to ``False``).

        Returns:
            Newly created :class:`Template`.
        """
        payload = {
            "name": name,
            "docker_image": docker_image,
            "docker_image_digest": docker_image_digest,
            "docker_image_tag": docker_image_tag,
            "internal_ports": ports or [22, 8000],
            "startup_commands": start_command or "",
            "category": kwargs.get("category", "UBUNTU"),
            "container_start_immediately": kwargs.get("container_start_immediately", True),
            "description": kwargs.get("description", name),
            "entrypoint": kwargs.get("entrypoint", ""),
            "environment": kwargs.get("environment") or {},
            "is_private": kwargs.get("is_private", True),
            "one_time_template": kwargs.get("one_time_template", False),
            # Internal backend clone marker; intentionally omitted from the public SDK docs.
            "is_temporary": kwargs.get("is_temporary", False),
            "readme": kwargs.get("readme", name),
            "volumes": kwargs.get("volumes", ["/workspace"]),
        }

        response = self._request("POST", "/templates", json=payload).json()
        return Template(
            id=response.get("id", ""),
            huid=generate_huid(response.get("id", "")),
            name=response.get("name", ""),
            docker_image=response.get("docker_image", ""),
            docker_image_tag=response.get("docker_image_tag", "latest"),
            category=response.get("category", "general"),
            status=response.get("status", "unknown"),
        )

    def wait_template_ready(self, template_id: str, timeout: int = 300) -> Optional[Template]:
        """Wait for template verification to complete.

        Args:
            template_id: Template identifier.
            timeout: Maximum seconds to wait.

        Returns:
            Template once it is verified (a public one at once: the server does not verify user
            templates), otherwise ``None`` if the timeout expires.

        Raises:
            LiumError: If template verification fails.
        """

        start = time.time()
        while time.time() - start < timeout:
            templates = self.templates(only_my=True)
            current = next((t for t in templates if t.id == template_id), None)

            if current:
                status = current.status.upper()
                # A public template stays CREATED/UPDATED: the server verifies only its own templates.
                if status in ("VERIFY_SUCCESS", "CREATED", "UPDATED"):
                    return current
                elif status == "VERIFY_FAILED":
                    raise LiumError(f"Template verification failed: {current.name}")

            time.sleep(10)
        return None

    def me(self) -> Dict[str, Any]:
        """The account the API key belongs to, as ``GET /users/me`` returns it.

        Useful keys: ``id``, ``email`` (when the server sends it), ``balance``.
        """
        data = self._request("GET", "/users/me").json()
        return data if isinstance(data, dict) else {}

    def get_my_user_id(self) -> str:
        """Get the current user's ID.

        Returns:
            The ID returned by ``/users/me``.
        """
        return self.me()["id"]

    def update_template(
        self,
        template_id: str,
        name: str,
        docker_image: str,
        docker_image_digest: str,
        docker_image_tag: str = "latest",
        ports: Optional[List[int]] = None,
        start_command: Optional[str] = None,
        **kwargs
    ) -> Template:
        """Update an existing template owned by the caller.

        Args:
            template_id: Template identifier.
            name: Friendly name.
            docker_image: Image repository.
            docker_image_digest: Optional digest.
            docker_image_tag: Image tag.
            ports: Internal ports to expose.
            start_command: Startup command.
            **kwargs: Additional override fields.

        Returns:
            Updated :class:`Template`.

        Raises:
            ValueError: If the template is missing or not owned by the caller.
        """
        templates = self._request("GET", "/templates").json()
        current = next((t for t in templates if t["id"] == template_id), None)

        if not current:
            raise ValueError(f"Template with ID {template_id} not found")

        if current.get("user_id") != self.get_my_user_id():
            raise ValueError(f"Cannot update template {template_id}: not owned by current user")

        payload = current.copy()
        payload.update({
                "name": name,
                "docker_image": docker_image,
                "docker_image_digest": docker_image_digest,
                "docker_image_tag": docker_image_tag,
                "internal_ports": ports or [22, 8000],
                "startup_commands": start_command or "",
                "category": kwargs.get("category", payload.get("category", "UBUNTU")),
                "container_start_immediately": kwargs.get("container_start_immediately", payload.get("container_start_immediately", True)),
                "description": kwargs.get("description", payload.get("description", name)),
                "entrypoint": kwargs.get("entrypoint", payload.get("entrypoint", "")),
                "environment": kwargs.get("environment", payload.get("environment", {})),
                "is_private": kwargs.get("is_private", payload.get("is_private", False)),
                "readme": kwargs.get("readme", payload.get("readme", name)),
                "volumes": kwargs.get("volumes", payload.get("volumes", [])),
        })

        resp = self._request("PUT", f"/templates/{template_id}", json=payload).json()
        return Template(
            id=template_id,
            huid=generate_huid(template_id),
            name=payload['name'],
            docker_image=payload['docker_image'],
            docker_image_tag=payload['docker_image_tag'],
            category=payload['category'],
            status=resp.get("status", "unknown"),
        )


    def wallets(self) -> List[Dict[str, Any]]:
        """Get the caller's configured funding wallets.

        Returns:
            Raw wallet records returned by the pay API.
        """
        customer_id = self._request("GET", "/users/me").json()["stripe_customer_id"]
        # No Stripe customer yet means no wallets; the backend refuses an empty id with a 400.
        if not customer_id:
            return []
        resp = self._request("GET", f"/tao/pay/wallet/available-wallets/{customer_id}")
        return resp.json()

    def _create_transfer_app_credentials(self) -> tuple[str, str]:
        """Read ``(app_id, customer_id)`` from the ``/tao/create-transfer`` redirect.

        Like every pay call here it goes to the main Lium API with the caller's own
        key; the pay API's calls go through the backend's ``/tao/pay`` proxy, which
        holds the pay API's key.
        """
        create_transfer_response = self._request(
            "POST", "/tao/create-transfer", json={"amount": 10}
        )
        redirect_url = create_transfer_response.json()["url"]
        params = parse_qs(urlparse(redirect_url).query)
        return params["app_id"][0], params["customer_id"][0]

    def add_wallet(
        self, bt_wallet: Any, *, credentials: tuple[str, str] | None = None
    ) -> tuple[str, str]:
        """Link your wallet to the user account.

        Args:
            bt_wallet: Wallet object exposing ``coldkey``/``coldkeypub`` for signing.
            credentials: App and customer IDs already resolved for this payment.

        Returns:
            ``(app_id, customer_id)`` parsed from the ``/tao/create-transfer``
            redirect.

        Raises:
            LiumError: If verification or wallet polling fails.
        """
        # readable: the coldkey signs text naming the Lium account it joins, not only the opaque key
        token = self._request("GET", "/tao/pay/token/generate", params={"readable": "true"}).json()
        access_key = token["access_key"]
        challenge = _challenge_bytes(token.get("message", access_key))
        sig = bt_wallet.coldkey.sign(challenge).hex()
        app_id, stripe_customer_id = (
            credentials or self._create_transfer_app_credentials()
        )

        verify_response = self._request(
            "POST",
            "/tao/pay/token/verify",
            json={
                "coldkey_address": bt_wallet.coldkeypub.ss58_address,
                "access_key": access_key,
                "signature": sig,
                "stripe_customer_id": stripe_customer_id,
                "application_id": app_id,
            },
        )
        if verify_response.json()["status"].lower() != "ok":
            raise LiumError(f"Failed to add wallet: {verify_response.text}")

        for i in range(5):
            wallets = [w.get('wallet_hash', '') for w in self.wallets()]
            if bt_wallet.coldkeypub.ss58_address in wallets:
                return app_id, stripe_customer_id
            time.sleep(2)
        raise LiumError("Failed to add wallet. Wallet not found after 5 attempts.")

    def alpha_subnets(self) -> AlphaSubnets:
        """The subnets whose alpha Lium accepts as payment (``GET /tao/pay/balance/alpha/subnets``).

        Hard-fails (no fallback): the pay API answers 503 while it has no accepted set,
        which ``_request`` raises as ``LiumServerError``.
        """
        resp = self._request(
            "GET",
            "/tao/pay/balance/alpha/subnets",
        ).json()
        return AlphaSubnets(
            subnets=tuple(
                AlphaSubnet(
                    netuid=int(s["netuid"]),
                    name=str(s.get("name") or ""),
                    symbol=str(s.get("symbol") or ""),
                )
                for s in resp["subnets"]
            ),
            primary=int(resp["primary"]),
        )

    def convert_alpha(self, usd: Any, netuid: Optional[int] = None) -> AlphaQuote:
        """Quote ``usd`` (USD) -> alpha via ``GET /tao/pay/balance/convert/alpha``.

        The response carries the alpha amount to transfer (``converted``) and the
        subnet ``netuid`` the transfer goes to. ``netuid`` picks one of the accepted
        subnets (:meth:`alpha_subnets`); without it the pay API quotes on its primary
        subnet. A pay-API error raises: ``_request`` maps 503 -> ``LiumServerError``
        and a subnet that is not accepted (400) to a ``LiumError``, so the funding
        stops before any transfer is sent.
        """
        params = {"amount": str(usd)}
        if netuid is not None:
            params["netuid"] = str(netuid)
        resp = self._request(
            "GET",
            "/tao/pay/balance/convert/alpha",
            params=params,
        ).json()
        return AlphaQuote(
            usd=Decimal(str(resp["original"])),
            alpha_amount=Decimal(str(resp["converted"])),
            rate=Decimal(str(resp["rate"])),
            netuid=int(resp["netuid"]),
        )

    def company_wallet(self, app_id: str) -> str:
        """Resolve the Lium deposit address via ``GET /tao/pay/wallet/company/``.

        Returns the company ``wallet_hash``, the SS58 address Lium credits deposits
        to. A 404 (app has no wallet) raises ``LiumNotFoundError`` (a ``LiumError``)
        before any transfer is sent.
        """
        resp = self._request(
            "GET",
            "/tao/pay/wallet/company/",
            params={"app_id": app_id},
        ).json()
        return resp["wallet_hash"]

    def link_gamma_hotkey(self, hotkey: str, sign: Callable[[bytes], str]) -> dict:
        """Link ``hotkey`` so SN51 gamma it pays Lium with becomes this account's USD credit.

        ``sign(message_bytes) -> str`` signs the UTF-8 challenge with the hotkey's key
        (0x-hex sr25519). Linking an already-linked hotkey is a no-op. Returns
        ``{"hotkey", "netuid", "spender"}``; a ``mint_gamma`` must name ``spender``.
        Servers that accept gamma spent at a service (subtensor runtime 493, which
        removes deposit spenders) also return ``service``: the hotkey then spends its
        gamma with ``spend_gamma(service, netuid, amount)``.
        """
        message = self._request(
            "GET", "/gamma/hotkeys/challenge", params={"hotkey": hotkey}
        ).json().get("message")
        signature = sign(_challenge_bytes(message))
        return self._request(
            "POST",
            "/gamma/hotkeys",
            json={"hotkey": hotkey, "message": message, "signature": signature},
        ).json()

    def backup_create(
        self,
        pod: PodInfo,
        *,
        path: str,
        frequency_hours: int = 6,
        retention_days: int = 7,
    ) -> BackupConfig:
        """Create or replace a backup configuration for a pod.

        Args:
            pod: Pod to configure.
            path: Explicit filesystem path inside the pod volume to back up.
            frequency_hours: Backup interval in hours.
            retention_days: Retention period in days.

        Returns:
            Created :class:`BackupConfig`.
        """
        if self.source != "cli" and path.rstrip("/") == pod.volume_path.rstrip("/"):
            warnings.warn(
                "Backing up the entire volume is less reliable when files are actively changing; "
                "prefer a stable subdirectory when possible.",
                UserWarning,
                stacklevel=2,
            )
        payload = {
            "pod_id": pod.id,
            "backup_frequency_hours": frequency_hours,
            "retention_days": retention_days,
            "backup_path": path
        }
        
        response = self._request("POST", "/backup-configs", json=payload).json()
        
        return self._dict_to_backup_config(response)

    def backup_update(
        self,
        config_id: str,
        *,
        path: str,
        frequency_hours: int,
        retention_days: int,
    ) -> BackupConfig:
        """Replace the schedule of an existing backup configuration in place.

        A refused update leaves the old configuration as it was.

        Args:
            config_id: Backup configuration identifier.
            path: Explicit filesystem path inside the pod volume to back up.
            frequency_hours: Backup interval in hours.
            retention_days: Retention period in days.

        Returns:
            Updated :class:`BackupConfig`.
        """
        payload = {
            "backup_frequency_hours": frequency_hours,
            "retention_days": retention_days,
            "backup_path": path,
        }
        response = self._request("PUT", f"/backup-configs/{quote(str(config_id), safe='')}", json=payload).json()
        return self._dict_to_backup_config(response)

    def backup_now(
        self,
        pod: PodInfo,
        *,
        name: str,
        description: str = "",
    ) -> Dict[str, Any]:
        """Trigger an immediate backup for a pod.

        Args:
            pod: Pod to back up.
            name: Backup name.
            description: Optional description.

        Returns:
            API response payload from the run-now endpoint.
        """
        payload = {
            "name": name,
            "description": description
        }
        
        return self._request("POST", f"/pods/{pod.id}/backup", json=payload).json()

    def backup_config(self, pod: PodInfo) -> Optional[BackupConfig]:
        """Return the backup configuration for a pod if one exists.

        Args:
            pod: Pod to inspect.

        Returns:
            :class:`BackupConfig` if present, otherwise ``None``.
        """
        try:
            response = self._request("GET", f"/backup-configs/pod/{pod.id}").json()
            return self._dict_to_backup_config(response) if response else None
        except LiumNotFoundError:
            # No backup config exists for this pod
            return None
    
    def backup_list(self) -> List[BackupConfig]:
        """List all backup configurations across all pods.

        Returns:
            List of :class:`BackupConfig`.
        """
        configs = self._request("GET", "/backup-configs").json()
        return [self._dict_to_backup_config(c) for c in configs]

    def backup_logs(self, pod: PodInfo) -> List[BackupLog]:
        """Get recent backup logs for a pod.

        Args:
            pod: Pod to inspect.

        Returns:
            List of :class:`BackupLog` entries (possibly empty).
        """
        try:
            return [self._dict_to_backup_log(log) for log in self._all_pages(f"/backup-logs/pod/{pod.id}")]
        except LiumNotFoundError:
            # No backup logs exist for this pod, return empty list
            return []

    def _all_pages(self, endpoint: str) -> List[Dict[str, Any]]:
        """Every item of a paginated GET (the server's default page is 20 rows)."""
        items: List[Dict[str, Any]] = []
        page = 1
        while True:
            response = self._request("GET", endpoint, params={"page": page, "limit": 100}).json()
            if isinstance(response, list):  # an unpaginated answer
                return response
            if not isinstance(response, dict):
                return items
            items.extend(response.get("items", []))
            if not response.get("has_next"):
                return items
            page += 1

    def backup_logs_all(self) -> List[BackupLog]:
        """Get all backup logs available to the current user."""
        logs: List[BackupLog] = []
        page = 1
        while True:
            response = self._request(
                "GET", "/backup-logs/", params={"page": page, "limit": 100}
            ).json()
            if not isinstance(response, dict):
                return logs
            logs.extend(self._dict_to_backup_log(log) for log in response.get("items", []))
            if not response.get("has_next"):
                return logs
            page += 1

    def backup_log(self, backup_id: str) -> BackupLog:
        """Get one backup log owned by the authenticated user."""
        response = self._request("GET", f"/backup-logs/{backup_id}").json()
        return self._dict_to_backup_log(response)

    def resolve_backup_id(self, backup_id: str) -> str:
        """Resolve an eight-character backup ID shown by the CLI."""
        if not re.fullmatch(r"[0-9a-fA-F]{8}", backup_id):
            return backup_id
        normalized_backup_id = backup_id.lower()
        matches = {
            log.id
            for log in self.backup_logs_all()
            if log.id.startswith(normalized_backup_id)
        }
        return self._resolve_short_id(backup_id, matches, "backup")

    def backup_delete(self, config_id: str) -> Dict[str, Any]:
        """Delete a backup configuration by ID.

        Args:
            config_id: Backup configuration identifier.

        Returns:
            API response payload.
        """
        return self._request("DELETE", f"/backup-configs/{config_id}").json()

    def backup_cancel(self, backup_id: str) -> Dict[str, Any]:
        """Request cancellation of an active backup while retaining its history."""
        # Idempotent payload: a repeat after the first cancel took is answered with an error, never a
        # second action, so a 5xx or a lost response is retried.
        return self._request("POST", f"/backup-logs/{quote(str(backup_id), safe='')}/cancel", retry=True).json()

    def backup_log_delete(self, backup_id: str) -> Dict[str, Any]:
        """Delete the stored data for a completed backup and retain its audit row."""
        return self._request("DELETE", f"/backup-logs/{backup_id}").json()
    
    def restore(
        self,
        pod: PodInfo,
        *,
        backup_id: str,
        restore_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Restore a backup to a pod.
        
        Args:
            pod: Pod to restore to.
            backup_id: ID of the backup to restore.
            restore_path: New or empty subdirectory where the backup is restored.
                Defaults to ``<pod volume>/restored``.
            
        Returns:
            Response from the restore API.
        """
        target_path = restore_path or pod.default_restore_path
        payload = {
            "backup_id": backup_id,
            "restore_path": target_path,
        }
        
        return self._request("POST", f"/pods/{pod.id}/restore", json=payload).json()

    def restore_logs(self, pod: PodInfo) -> List[RestoreLog]:
        """Get recent restore logs for a pod.

        Args:
            pod: Pod to inspect.

        Returns:
            List of :class:`RestoreLog` entries (possibly empty).
        """
        try:
            return [self._dict_to_restore_log(log) for log in self._all_pages(f"/pods/{pod.id}/restore-logs")]
        except LiumNotFoundError:
            return []

    def resolve_restore_id(self, restore_id: str) -> str:
        """Resolve an eight-character restore ID shown by the CLI."""
        if not re.fullmatch(r"[0-9a-fA-F]{8}", restore_id):
            return restore_id
        normalized_restore_id = restore_id.lower()
        matches = {
            log.id
            for pod in self.ps()
            for log in self.restore_logs(pod)
            if log.id.startswith(normalized_restore_id)
        }
        return self._resolve_short_id(restore_id, matches, "restore")

    @staticmethod
    def _resolve_short_id(short_id: str, matches: set[str], resource_name: str) -> str:
        if not matches:
            raise LiumNotFoundError(f"No {resource_name} matches ID '{short_id}'")
        if len(matches) > 1:
            raise LiumError(f"{resource_name.capitalize()} ID '{short_id}' is ambiguous")
        return matches.pop()

    def restore_cancel(self, restore_id: str) -> Dict[str, Any]:
        """Request cancellation of an active restore."""
        # Idempotent payload: a repeat after the first cancel took is answered with an error, never a
        # second action, so a 5xx or a lost response is retried.
        return self._request("POST", f"/restore-logs/{quote(str(restore_id), safe='')}/cancel", retry=True).json()

    def get_deployment_estimate(self, executor_id: str, template_id: str) -> dict:
        """Estimate deployment time for a template on a node.

        Args:
            executor_id: Node UUID.
            template_id: Template UUID.

        Returns:
            Dict with ``estimated_seconds``, ``is_slow_machine``, ``warning_message``, ``is_cached_template``,
            and ``docker_image_size`` (image size in bytes, or ``None`` if unknown).
        """
        resp = self._request(
            "GET",
            "/executors/deployment-estimate",
            params={"executor_id": executor_id.removesuffix(SPOT_OFFER_SUFFIX), "template_id": template_id},
        )
        return resp.json()

    def balance(self) -> float:
        """Get current account balance.

        Pods are billed per second at their hourly price; the balance is
        debited every 5 minutes, and every minute once less than 10 minutes
        of balance is left.

        Returns:
            Floating-point balance value reported by ``/users/me``.
        """
        return float(self._request("GET", "/users/me").json().get("balance") or 0)

    def balance_or_none(self) -> Optional[float]:
        """The balance from ``/users/me``, or ``None`` when the answer has no ``balance`` field — where
        :meth:`balance` would say 0, which a caller comparing balances would misread."""
        body = self._request("GET", "/users/me").json()
        value = body.get("balance") if isinstance(body, dict) else None
        return None if value is None else float(value)

    def events(
        self,
        *,
        since: Optional[datetime] = None,
        pod_id: Optional[str] = None,
        api_key_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """The account's event log, newest first (``GET /users/me/events``).

        Each entry is one recorded action — a rent request, creation, reboot, deletion with its
        reason, an API/SSH key or template change — with ``actor`` naming the session or API key
        (``api_key_id``, ``api_key_name``) that made the request; ``null`` when the platform acted
        by itself. ``pod_id`` also answers for a pod that has since been deleted.
        """
        params: Dict[str, Any] = {"limit": limit}
        if since is not None:
            params["since"] = since.isoformat()
        if pod_id:
            params["pod_id"] = pod_id
        if api_key_id:
            params["api_key_id"] = api_key_id
        data = self._request("GET", "/users/me/events", params=params).json()
        return data if isinstance(data, list) else []

    def audit_log(
        self,
        *,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        action: Optional[str] = None,
        source: Optional[str] = None,
        api_key_id: Optional[str] = None,
        resource_id: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """One page of the account audit log, newest first (``GET /account/audit``).

        One entry per request that changed something on the account — a pod created, restarted or
        deleted, a key created or revoked, a login, a top-up requested, a setting or a workspace member
        changed — with ``action`` (``pod.delete``, ``key.create``, ``login``, …), ``actor`` (``auth``
        ``session`` or ``api_key``, ``user_id``, ``api_key_id``, ``api_key_name``), ``source`` (``portal``,
        ``cli``, ``sdk``, ``mcp``, ``admin``, ``api``), ``ip`` (filled on the caller's own entries only),
        ``user_agent``, ``request_id``, ``method``, ``route``, ``status_code``, ``resource_type``,
        ``resource_id``, ``summary``. ``action`` filters by prefix (``pod.`` is every pod action).
        Returns ``{"items": [...], "next_cursor": ...}``; pass ``next_cursor`` back as ``cursor`` for the
        next (older) page, ``None`` when this page was the last. ``limit`` is 1–500. A key needs the
        ``read`` scope; a server without the route answers 404 (``LiumNotFoundError``).
        """
        params: Dict[str, Any] = {"limit": limit}
        if since is not None:
            params["since"] = since.isoformat()
        if until is not None:
            params["until"] = until.isoformat()
        for name, value in (
            ("action", action),
            ("source", source),
            ("api_key_id", api_key_id),
            ("resource_id", resource_id),
            ("cursor", cursor),
        ):
            if value:
                params[name] = value
        data = self._request("GET", "/account/audit", params=params).json()
        if not isinstance(data, dict):
            return {"items": [], "next_cursor": None}
        items = data.get("items")
        return {"items": items if isinstance(items, list) else [], "next_cursor": data.get("next_cursor")}

    def topup_currencies(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """List stablecoin currencies/networks supported for self-serve top-ups.

        Args:
            refresh: Bypass the server-side cache and re-fetch from the provider.

        Returns:
            List of ``{"code", "network", "decimals", "display_decimals"}`` dicts.
        """
        params = {"refresh": "true"} if refresh else None
        data = self._request("GET", "/tmc-pay/currencies", params=params).json()
        return data.get("currencies", [])

    def topup_create_invoice(
        self, amount: float, crypto_currency: str, crypto_network: str
    ) -> Dict[str, Any]:
        """Create a stablecoin top-up invoice for the current account.

        The returned ``deposit_address`` is where the exact ``crypto_amount`` of
        ``crypto_currency`` (on ``crypto_network``) must be sent. Once the provider
        confirms the transfer, the account balance is credited automatically.

        Args:
            amount: Top-up amount in USD.
            crypto_currency: Stablecoin code (e.g. ``"USDT"``), see :meth:`topup_currencies`.
            crypto_network: Network the stablecoin is sent on (e.g. ``"tron"``).

        Returns:
            Invoice dict including ``invoice_id``, ``deposit_address``, ``crypto_amount``,
            ``crypto_currency``, ``crypto_network``, ``exchange_rate`` and ``expires_at``.
        """
        payload = {
            "amount": amount,
            "crypto_currency": crypto_currency,
            "crypto_network": crypto_network,
        }
        return self._request("POST", "/tmc-pay/create-invoice", json=payload).json()

    def topup_card(
        self,
        amount_usd: float,
        payment_method_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Top up the balance from a saved card, with no browser (``POST /payments/topup``).

        The card is charged ``amount_usd`` plus a 3 % fee. A person saves it first with Add card
        on the Billing page; a one-time card payment does not save it. The charge
        is made off-session; the balance is credited by the same Stripe webhook that
        credits a Checkout top-up, usually within seconds, so :meth:`balance` may lag this call briefly. The key must hold the ``billing``
        scope (or be a browser session); today's ``read`` / ``rent`` / ``manage`` keys are
        refused with :class:`LiumPermissionError`.

        Every call carries an idempotency key — yours, or a fresh ``uuid4`` when you pass
        none — so the request is posted once and a repeat with the same key returns the
        first charge, and the card is charged once. The key used is in the result (and on
        :class:`LiumChargeOutcomeUnknownError`) as ``idempotency_key``.

        Args:
            amount_usd: At least $10, the card form's minimum; at most $999,999.99.
            payment_method_id: A saved card's ``pm_…`` id; omitted, the default card (or the
                only saved one).
            idempotency_key: Repeat the call with the same key and amount within 24 h and
                the first charge (or its status, while it is still ``processing``) is returned
                and the card is charged once. Omitted: the SDK makes one.

        Returns:
            ``{"status": "succeeded", "payment_intent_id", "transaction_id", "idempotency_key",
            "amount_usd", "card": {"brand", "last4"}}``. ``status`` is ``"processing"`` (HTTP 202)
            when Stripe has not finished confirming. A 202 that includes a ``payment_intent_id``
            is a taken charge (the CLI treats it as success, exit 0). A 202 with
            ``payment_intent_id`` ``None`` is unknown — the platform's own call to Stripe timed
            out after the charge; the charge may never have happened. Treat that case as
            unknown, not as success: the balance settles by webhook when the charge is real;
            a repeat with the same key returns the same transaction and its current status,
            never a second charge. Do not repeat the call without the key.

        Raises:
            LiumCardTopUpError: the bank wants a confirmation (``CARD_AUTHENTICATION_REQUIRED``),
                declined the card (``CARD_DECLINED``), or no card is saved / none is the default.
                Nothing was charged. ``idempotency_key`` on the error is the key sent. With
                ``next_action_url`` (``is_step_up``) the payment is still open: the cardholder
                confirms there and the balance is credited; repeat only with that same key
                (``transaction_id`` names the row), never a new one, which opens a second payment.
            LiumChargeOutcomeUnknownError: the answer was lost (timeout, dropped connection,
                5xx) after the charge was posted — it may have gone through. Check the balance
                before trying again; ``idempotency_key`` on the error repeats it safely.
                A 5xx whose code is ``STRIPE_UNAVAILABLE`` or ``STRIPE_REFUSED`` is a
                :class:`LiumServerError` instead: nothing was charged.
        """
        if not math.isfinite(amount_usd):
            raise LiumError("amount_usd must be a finite number of dollars (at least 10).")
        key = idempotency_key or uuid.uuid4().hex
        payload: Dict[str, Any] = {"amount_usd": amount_usd, "idempotency_key": key}
        if payment_method_id:
            payload["payment_method_id"] = payment_method_id
        try:
            body = self._request("POST", "/payments/topup", json=payload).json()
        except LiumCardTopUpError as exc:
            # the 402 body does not echo the key; a step-up must be followed with this one, not a new one
            exc.idempotency_key = exc.idempotency_key or key
            raise
        except LiumServerError as exc:
            # retrieve/list 502s, or a Stripe refusal before processing: the card was not touched
            if exc.code in CARD_TOPUP_NOT_CHARGED_CODES:
                raise
            raise LiumChargeOutcomeUnknownError(
                "The charge may have gone through: the API did not answer after the top-up was posted. "
                "Check the balance before trying again; a repeat with the same idempotency_key and "
                "the same amount returns the same charge instead of making a second one.",
                idempotency_key=key,
                code="charge_outcome_unknown",
                request_id=getattr(exc, "request_id", None),
            ) from exc
        except requests.RequestException as exc:
            # Stripe charges before it answers: a lost answer after the POST is not "nothing happened"
            raise LiumChargeOutcomeUnknownError(
                "The charge may have gone through: the API did not answer after the top-up was posted. "
                "Check the balance before trying again; a repeat with the same idempotency_key and "
                "the same amount returns the same charge instead of making a second one.",
                idempotency_key=key,
                code="charge_outcome_unknown",
                request_id=getattr(exc, "request_id", None),
            ) from exc
        # the key the charge was made under, whether or not the server echoes it back
        body.setdefault("idempotency_key", key)
        return body

    def transfer_credits(
        self,
        to: str,
        amount: float,
        description: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Move credit from this account's balance to another account (``POST /users/me/transfer-credits``).

        The key must hold the ``billing`` scope (:class:`LiumScopeError` otherwise). The request is sent
        once with an ``Idempotency-Key`` header — yours, or a fresh ``uuid4``. The platform keeps a transfer's
        recorded answer for 24 h: within that time an identical request with the same key gets that answer
        back; later the key is forgotten and a repeat transfers again. After a lost answer do not repeat it:
        check the Billing page and contact support.

        Args:
            to: The recipient's e-mail (anything with an ``@``) or account id.
            amount: USD, at least $0.01.
            description: A note the recipient sees.
            idempotency_key: Sent as ``Idempotency-Key``; within 24 h an identical repeat of an answered transfer
                gets its answer back, later it transfers again. Omitted: the SDK makes one.

        Returns:
            ``{"sender_balance", "transfer_id", "idempotency_key"}``.

        Raises:
            LiumError: ``code`` ``self_transfer`` (400), ``insufficient_balance`` (402) or
                ``recipient_unavailable`` (409: no account with that e-mail or id, or a deleted or blocked one).
                ``code`` ``transfer_outcome_unknown`` (with ``idempotency_key`` and ``hint``): timeout, dropped
                connection, 5xx after the POST, or, on a repeat, a 409 ``idempotency_outcome_unknown`` /
                ``idempotency_in_progress`` or a 422 ``idempotency_key_reused`` (the key reused with a changed
                body, such as a different amount).
            LiumTransferInterruptedError: Ctrl-C while waiting for the answer; a ``KeyboardInterrupt`` with the
                same ``code``, ``idempotency_key`` and ``hint``. — the transfer may have happened; check transfer
                history on the Billing page of the account owning the key and, if it is not there, contact support
                with ``idempotency_key`` from the error. Do not repeat it, with that key or a new one.
        """
        if not math.isfinite(amount) or amount <= 0:
            raise LiumError("amount must be a positive, finite number of dollars.", code="invalid_arguments")
        key = idempotency_key or str(uuid.uuid4())
        payload: Dict[str, Any] = {"receiver_email" if "@" in to else "receiver_id": to.strip(), "amount": amount}
        if description:
            payload["description"] = description
        try:
            body = self._request(
                "POST", "/users/me/transfer-credits", json=payload, headers={**self.headers, "Idempotency-Key": key}
            ).json()
        except KeyboardInterrupt as exc:
            # still a KeyboardInterrupt, so the abort propagates, but it carries the key the caller may not have chosen
            raise LiumTransferInterruptedError(
                "Interrupted after the transfer was posted: it may or may not have happened.",
                idempotency_key=key,
                hint=TRANSFER_OUTCOME_UNKNOWN_HINT,
            ) from exc
        except (LiumServerError, requests.RequestException) as exc:
            # the debit may have committed before the answer was lost: never "nothing happened"
            raise _transfer_outcome_unknown(key, exc) from exc
        except LiumError as exc:
            # the server's own "a transfer under this key may have happened": its rent-worded hint must not show
            # in progress: the first call may still commit, and a backend that frees its key on a raised 500 would
            # run a retry again, so it is just as unresolved. key_reused (422, a changed body under the key) cannot
            # tell a pending first call from a done one: unresolved too
            if exc.code not in ("idempotency_outcome_unknown", "idempotency_in_progress", "idempotency_key_reused"):
                raise
            raise _transfer_outcome_unknown(key, exc) from exc
        body.setdefault("idempotency_key", key)
        return body

    def topup_checkout_link(
        self,
        amount_usd: float,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Open a Stripe Checkout page that tops up this account by card (``POST /stripe/create-checkout-session``).

        Nothing is charged by this call: whoever opens ``url`` enters a card (and passes the bank's
        3-D Secure check, if it asks) and the balance is credited by Stripe's webhook once the payment
        succeeds. This is how an agent with no card of its own asks a person to pay. The card is not
        saved for :meth:`topup_card`. The key must hold the ``billing`` scope (or be a browser
        session); a ``read`` / ``rent`` / ``manage`` key is refused with :class:`LiumPermissionError`.

        Args:
            amount_usd: At least $10, the platform's top-up minimum.
            success_url: Where Checkout sends the payer after paying; default the Billing page of the
                site the client talks to.
            cancel_url: Where Checkout sends the payer on cancel; same default.

        Returns:
            ``{"url", "session_id", "amount_usd", "expires_at"}``; ``expires_at`` is a Unix time, or
            ``None`` when the server does not send it.
        """
        if not math.isfinite(amount_usd):
            raise LiumError("amount_usd must be a finite number of dollars (at least 10).")
        parsed = urlparse(self.config.base_url)
        site = f"{parsed.scheme}://{parsed.netloc}"
        success_url = success_url or site + CHECKOUT_SUCCESS_PATH
        cancel_url = cancel_url or site + CHECKOUT_CANCEL_PATH
        body = self._request(
            "POST",
            "/stripe/create-checkout-session",
            json={"amount": amount_usd, "success_url": success_url, "cancel_url": cancel_url, "mode": "payment"},
        ).json()
        if not isinstance(body, dict) or not body.get("url"):
            raise LiumServerError("The server answered the checkout request without a payment page URL.")
        return {
            "url": body["url"],
            "session_id": body.get("id"),
            "amount_usd": amount_usd,
            "expires_at": body.get("expires_at"),
        }

    def wait_for_credit(
        self,
        baseline: float,
        timeout: float = 600,
        interval: float = 2.0,
        *,
        _clock: Callable[[], float] = time.monotonic,
        _sleep: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll the balance until it rises above ``baseline`` (a top-up landed) or ``timeout`` seconds pass.

        Card and crypto top-ups are credited by the payment provider's webhook, so the call that starts
        a payment returns before the money is on the balance. Read :meth:`balance` before starting the
        payment and pass it as ``baseline``. A balance read that fails is retried on the next tick; the
        pods' own billing can lower the balance meanwhile, so a top-up smaller than what the account's
        running pods burn in ``interval`` seconds may be missed, and any other credit landing meanwhile
        (a second invoice, a transfer) also ends the wait: compare ``balance`` with what you paid.

        Returns:
            ``{"credited": bool, "balance": float | None, "seconds": float}``: ``credited`` is ``False``
            when the time ran out; ``balance`` is the last one read (``None`` if none could be read).
        """
        start = _clock()
        balance: Optional[float] = None
        while True:
            try:
                read = self.balance_or_none()
            except Exception:
                # a payment may already be made: an odd answer is one missed tick, never a crash
                read = None
            if read is not None:
                balance = read
            elapsed = _clock() - start
            if balance is not None and balance > baseline + CREDIT_EPSILON_USD:
                return {"credited": True, "balance": balance, "seconds": round(elapsed, 1)}
            if elapsed >= timeout:
                return {"credited": False, "balance": balance, "seconds": round(elapsed, 1)}
            # the last sleep fits the time left, so the final read happens at the deadline
            _sleep(min(interval, timeout - elapsed))

    def volumes(self) -> List[VolumeInfo]:
        """List all volumes for the current user.

        Returns:
            List of :class:`VolumeInfo`.
        """
        data = self._request("GET", "/volumes").json()
        return [self._dict_to_volume_info(v) for v in data]

    def volume(self, volume_id: str) -> VolumeInfo:
        """Get a specific volume by ID.

        Args:
            volume_id: Volume identifier.

        Returns:
            :class:`VolumeInfo` for the requested volume.
        """
        response = self._request("GET", f"/volumes/{volume_id}").json()
        return self._dict_to_volume_info(response)

    def volume_create(self, name: str, *, description: str = "") -> VolumeInfo:
        """Create a new volume.

        Args:
            name: Volume name.
            description: Optional description.

        Returns:
            Created :class:`VolumeInfo`.
        """
        payload = {"name": name, "description": description}
        response = self._request("POST", "/volumes", json=payload).json()
        return self._dict_to_volume_info(response)

    def volume_update(self, volume_id: str, *, name: Optional[str] = None, description: Optional[str] = None) -> VolumeInfo:
        """Update a volume's metadata.

        Args:
            volume_id: Volume identifier.
            name: Optional new name.
            description: Optional description.

        Returns:
            Updated :class:`VolumeInfo`.

        Raises:
            ValueError: If neither ``name`` nor ``description`` is provided.
        """
        payload = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if not payload:
            raise ValueError("At least one of name or description must be provided")
        response = self._request("PUT", f"/volumes/{volume_id}", json=payload).json()
        return self._dict_to_volume_info(response)

    def volume_delete(self, volume_id: str) -> Dict[str, Any]:
        """Delete a volume.

        Args:
            volume_id: Volume identifier.

        Returns:
            API response payload from the delete request.
        """
        return self._request("DELETE", f"/volumes/{volume_id}").json()

    def schedule_termination(self, pod: Union[str, PodInfo, Dict], *, termination_time: str) -> Dict[str, Any]:
        """Schedule a pod for automatic termination at a future date and time.

        The pod does not have to be running: the dict :meth:`up` returns, or its ``id``,
        is enough, so the schedule can be set before :meth:`wait_ready` — a pod that never
        becomes ready is billed all the same and is removed at ``termination_time``.

        Args:
            pod: Pod identifier, PodInfo (or any object with an ``id`` attribute), or dict with an ``id`` field.
            termination_time: ISO 8601 formatted datetime string (e.g., "2025-10-17T15:30:00Z")

        Returns:
            Response from the schedule termination API
        """
        pod_id = pod["id"] if isinstance(pod, dict) else getattr(pod, "id", pod)
        payload = {"removal_scheduled_at": termination_time}
        # Idempotent payload: the same removal time twice is one schedule, so a 5xx or a lost response
        # is retried — one blip after `lium up --ttl` must not leave the pod without its auto-stop.
        return self._request("POST", f"/pods/{quote(str(pod_id), safe='')}/schedule-removal", json=payload, retry=True).json()

    def cap_spend(self, pod: PodInfo, *, budget_usd: float) -> datetime:
        """Schedule the pod's removal for the moment it will have spent ``budget_usd``.

        The API caps a rental by time only. This computes the time at which the
        pod, billed at its hourly price since ``created_at``, reaches the budget
        (:func:`lium.sdk.utils.spend_cap_deadline`) and schedules removal then —
        unless a removal is already scheduled earlier (a ``--ttl``), which stays,
        as ``lium up --budget --ttl`` keeps the earlier of the two. Client-side:
        the pod keeps running if the schedule is canceled or the price changes.

        Args:
            pod: A running pod with ``created_at`` and an executor price.
            budget_usd: Total spend allowed for the pod's lifetime.

        Returns:
            The scheduled removal time (UTC): the budget deadline, or the earlier
            removal that was already scheduled.

        Raises:
            ValueError: Budget not positive, price or creation time unknown,
                the budget is already spent (the deadline is in the past), or the
                pod's scheduled removal has already passed.
        """
        started_at = parse_api_timestamp(pod.created_at)
        if started_at is None:
            raise ValueError(f"Pod {pod.huid} has no usable created_at; cannot cap spend")
        price = pod.executor.price_per_hour if pod.executor else None
        deadline = spend_cap_deadline(started_at, price or 0.0, budget_usd)
        now = datetime.now(timezone.utc)
        if deadline <= now:
            raise ValueError(
                f"Pod {pod.huid} has already spent ${budget_usd:.2f} at ${price:.2f}/h since {pod.created_at}"
            )
        existing = parse_api_timestamp(pod.removal_scheduled_at)
        if existing is not None:
            if existing <= now:
                raise ValueError(f"Pod {pod.huid} is already scheduled for removal at {pod.removal_scheduled_at}")
            deadline = min(deadline, existing.astimezone(timezone.utc))
        self.schedule_termination(pod, termination_time=deadline.isoformat().replace("+00:00", "Z"))
        return deadline

    def cancel_scheduled_termination(self, pod: PodInfo) -> Dict[str, Any]:
        """Cancel a scheduled termination for a pod.

        Args:
            pod: Pod to cancel the schedule for

        Returns:
            Response from the cancel scheduled termination API
        """
        return self._request("DELETE", f"/pods/{pod.id}/schedule-removal").json()

    def install_jupyter(self, pod: PodInfo, *, jupyter_internal_port: int) -> Dict[str, Any]:
        """Install Jupyter Notebook on a pod.

        Args:
            pod: Pod to install Jupyter on
            jupyter_internal_port: Internal port for Jupyter Notebook

        Returns:
            Response from the install Jupyter API
        """
        payload = {"jupyter_internal_port": jupyter_internal_port}
        return self._request("POST", f"/pods/{pod.id}/install-jupyter", json=payload).json()
