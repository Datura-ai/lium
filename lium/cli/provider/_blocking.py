"""Blocking reasons for ``lium provider node list|get|status`` and ``lium provider status``.

The portal serves ``blocking_reasons`` per node: everything that keeps the node off the listing or
out of idle pay, each with its message, the measured and required value and the exact fix. Until
the portal serves that list, it is rebuilt here from what the portal already returns: the
validator's ``computed_status.last_error``, the listing's ``hidden_reasons`` and the idle-pay
reasons of ``GET /miners/overview``. A node with any reason gets a red BLOCKING panel; ``--json``
carries the same list under each node's ``blocking_reasons``. The portal's ``gating`` says whether an
idle-pay reason gates Secure; an idle-pay entry with ``gating: false`` (a code Secure does not require)
blocks nothing: it prints as "Not eligible for idle pay: …" with its "No action: …" line. A reachability
or last-error reason (``kind`` other than ``idle_pay``) blocks renting whatever its ``gating``. Only an
entry the portal sends without ``gating`` (a portal from before the field) is decided here, from the
code: the legacy fallback. A ``kind: advisory`` entry (e.g. ``SYSBOX_OUTDATED``) gates neither pay nor
listing: it prints as a "Notice: …" line with its measured, required and fix, never in the panel.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from rich.console import Group
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.text import Text

from lium.cli.utils import console
from lium.provider.errors import ProviderError

# Legacy fallback, for a portal that sends no ``gating``: the validator's idle-pay codes
# (``ZeroIncentiveReason``) the portal gated Secure listing on before it served the field. Not listed on
# purpose: the two ``NOT_GATED`` codes below, ``spot_tier`` and ``new_rentals_paused``.
LEGACY_GATING_CODES = frozenset(
    {
        "nvidia_driver_below_minimum",
        "sysbox_not_enabled",
        "insufficient_disk_for_vram",
        "flagship_without_ncu_or_split",
        "cannot_apply_gpu_power_cap",
        "outdated_executor_image",
        "provider_discord_not_connected",
        "price_above_market_p90_soft_limit",
        "banned_network_abuse",
        "miner_default_job",
        "port_limited_remainder",
    }
)

# Idle-pay codes Secure does not require: shown as "Not eligible for idle pay: …" with a "No action: …" line,
# never in the BLOCKING panel and never counted as blocked (``gating: false``). The CLI prints its own words for the model code; the size code keeps the portal's `fix` (GPU Splitting).
NOT_GATED: dict[str, tuple[str, str]] = {
    "gpu_model_not_eligible_for_unrented_incentive": (
        "This GPU model is not in the idle-pay program",
        "No action: this model earns from rentals only.",
    ),
    "no_unrented_capacity_for_gpu_count": (
        "No idle pay for this node size",
        "If GPU Splitting says Not supported, complete Docker Storage Setup first. Then turn on GPU Splitting with a "
        "minimum of 1 GPU: its free GPUs are paid at the 1-GPU size. Rentals still pay.",
    ),
}
# The one not-gated code with something to do (GPU Splitting): the portal's served fix is printed as is.
SPLIT_TO_EARN_CODE = "no_unrented_capacity_for_gpu_count"
# A port-limited remainder with 3+ free ports, fewer than its free splits, still pays that many splits
# (lium-io validator ``_port_limited_remainder``): partial idle pay, whatever the portal's ``gating``
# (it serves ``gating: true``). Below 3 ports, or at/above the required count, no split pays.
PARTIAL_PAY_CODE = "port_limited_remainder"
# A portal entry that never gates pay or listing (e.g. SYSBOX_OUTDATED): a notice, not a block.
ADVISORY_KIND = "advisory"
MIN_PORT_COUNT = 3
_ALIASES = {
    "price_above_p90": "price_above_market_p90_soft_limit",
    "gpu_model_not_eligible": "gpu_model_not_eligible_for_unrented_incentive",
    "no_unrented_capacity": "no_unrented_capacity_for_gpu_count",
}

# The validators' network minimum: only for a driver reason without ``required_nvidia_driver_version`` (older validators).
MIN_NVIDIA_DRIVER = "580.65.06"

# What the fix of each idle-pay code needs from whoever runs it, the values the portal's catalog serves
# as ``requires``. A driver change, a reboot or a Docker restart stops every pod on the host: ``no_rentals``.
_HOST_DOWNTIME = ("sudo", "reboot", "no_rentals")
_DOCKER_RESTART = ("sudo", "no_rentals")
FALLBACK_REQUIRES: dict[str, tuple[str, ...]] = {
    "nvidia_driver_below_minimum": _HOST_DOWNTIME,
    "sysbox_not_enabled": _DOCKER_RESTART,
    "insufficient_disk_for_vram": _DOCKER_RESTART,
    "flagship_without_ncu_or_split": _HOST_DOWNTIME,
    "cannot_apply_gpu_power_cap": (),   # _DOCKER_RESTART when the node container runs under sysbox
    "outdated_executor_image": (),
    "provider_discord_not_connected": (),
    "price_above_market_p90_soft_limit": (),
    "banned_network_abuse": (),
    "miner_default_job": (),
    "port_limited_remainder": ("sudo",),
    "gpu_model_not_eligible_for_unrented_incentive": (),
    "no_unrented_capacity_for_gpu_count": (),
}
# /dev/nvidiactl owned by the user namespace's nobody: the node container runs under sysbox.
_SYSBOX_NAMESPACE_UID = "65534"
# The portal catalog's first step for a ``no_rentals`` fix, word for word, and the step after it.
DRAIN_FIRST = (
    "First click Pause New Rentals on the node in the provider portal and wait until "
    "no rental runs on the host (on a partly rented node, until its rented GPUs are "
    "free): this stops every pod on the host, and a pod killed under a rental costs "
    "you a penalty."
)
RESUME_AFTER = "Once the fix is done, resume new rentals on the node."


def _under_sysbox(context: Mapping[str, Any]) -> bool:
    return str(context.get("nvidiactl_owner_uid") or "") == _SYSBOX_NAMESPACE_UID


def _with_requires(entry: dict[str, Any], context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``entry`` with the ``requires`` of its code. A code the catalog does not know gets ``requires: []``
    and ``requires_unknown: true``: nobody has said what its fix needs, so an agent hands it to a person."""
    code = entry["code"]
    if code not in FALLBACK_REQUIRES:
        return {**entry, "requires": [], "requires_unknown": True}
    if code == "cannot_apply_gpu_power_cap" and _under_sysbox(context or {}):
        requires = list(_DOCKER_RESTART)
    else:
        requires = list(FALLBACK_REQUIRES[code])
    fix = str(entry.get("fix") or "")
    if "no_rentals" in requires and "Pause New Rentals" not in fix:
        fix = f"{DRAIN_FIRST} Then {fix[:1].lower()}{fix[1:]} {RESUME_AFTER}"
    return {**entry, "fix": fix, "requires": requires}


def _requires_unknown(entry: Mapping[str, Any]) -> bool:
    """Whether nobody has said what the reason's fix needs. The portal's catalog fills ``requires`` only
    for idle-pay reasons: a reachability or last-error reason sent with an empty one is unknown too, and so
    is any entry without the key (a portal from before it)."""
    if "requires_unknown" in entry:
        return bool(entry["requires_unknown"])
    if "requires" not in entry:
        return True
    return str(entry.get("kind") or "idle_pay") != "idle_pay" and not entry.get("requires")

# Listing states the provider chose; the node is hidden on purpose, not blocked.
# Hidden reasons that stop nothing: the provider's own choice (a pause, a reclaim) or the shape of a
# healthy partial rental (the free GPUs cannot be offered alone). Every other one stops the node renting.
_NOT_BLOCKING_HIDDEN = frozenset({"NEW_RENTALS_PAUSED", "RECLAIMING", "WHOLE_HOST_ONLY", "SPLIT_MINIMUM_NOT_MET"})
_HEALTHY_STATUSES = frozenset({"AVAILABLE", "RENTED"})

_HIDDEN_FIXES: dict[str, str] = {
    "NOT_RESPONDING": "Start the executor (`docker compose up -d` in neurons/executor) and open its port to the internet.",
    "NOT_ACTIVE": "Wait for the validator's next check, or fix the error it reported (`lium provider node status <id>`).",
    "NOT_VERIFIED": "Wait for the validator's next check, or fix the error it reported (`lium provider node status <id>`).",
    "DISK_TOO_FULL": "Free disk on the node until it is at most 90% used.",
    "DISK_FREE_TOO_LOW": "Free disk on the node or add a larger disk.",
    "DISK_NOT_REPORTED": "Update and restart the executor so it reports its disk.",
    "NETWORK_TOO_SLOW": "Move the node to a faster uplink.",
    "GPU_COUNT_UNKNOWN": "Restart the executor so the validator reads its GPUs on the next check.",
}


def _num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _idle_pay_entry(code: str, context: Mapping[str, Any], message: str | None, node_id: str) -> dict[str, Any]:
    """One validator idle-pay reason as ``{title, measured, required, fix}``."""
    ctx = context or {}
    node = node_id or "<id>"
    title, measured, required, fix = message or code, None, None, message or code
    if code == "nvidia_driver_below_minimum":
        # the version the validator held the node to (its branch's floor); a reason from an older validator has none
        minimum = ctx.get("required_nvidia_driver_version") or MIN_NVIDIA_DRIVER
        title = "NVIDIA driver below the minimum for its branch"
        measured = ctx.get("nvidia_driver_version")
        required = f"{minimum} or newer"
        fix = (
            f"Upgrade the NVIDIA driver on this node to {minimum} or newer, reboot, "
            "then restart the executor (`docker compose up -d` in neurons/executor)."
        )
    elif code == "insufficient_disk_for_vram":
        title = "Not enough disk for the GPUs' VRAM"
        if ctx.get("total_disk_gb") is not None:
            measured = f"{_num(ctx['total_disk_gb'])} GB disk"
        if ctx.get("required_disk_gb") is not None:
            required = f"{_num(ctx['required_disk_gb'])} GB disk"
            fix = f"Give this node at least {_num(ctx['required_disk_gb'])} GB of total disk."
        else:
            fix = "Give this node more total disk than its GPUs' VRAM requires."
    elif code == "price_above_market_p90_soft_limit":
        title = "Price above the market's soft limit"
        if ctx.get("price_per_gpu") is not None:
            measured = f"${_num(ctx['price_per_gpu'])}/GPU·h"
        limit = ctx.get("soft_limit_threshold")
        if limit is not None:
            required = f"${_num(limit)}/GPU·h or less"
            fix = f"`lium provider node update-price {node} --price {_num(limit)}`"
        else:
            fix = f"Lower the price: `lium provider node update-price {node} --price <price>`"
    elif code == "sysbox_not_enabled":
        title = "sysbox runtime not enabled"
        measured = ctx.get("sysbox_runtime") or "not enabled"
        required = "sysbox runtime"
        fix = "Install and enable sysbox on the host, then restart the executor (`docker compose up -d` in neurons/executor)."
    elif code == "flagship_without_ncu_or_split":
        title = "Idle 8× H200 / B200 / B300 / GB300 node offers no NCU profiling, GPU splitting or confidential computing"
        required = "NCU profiling, GPU splitting or confidential computing"
        fix = (
            f"Open the profiling counters: {DRAIN_FIRST[0].lower()}{DRAIN_FIRST[1:]} Then set "
            "NVreg_RestrictProfilingToAdminUsers=0 and reboot the host. Or set a minimum GPU count below "
            f"the full node (`lium provider node min-gpu set {node} <n>`), or run the executor in a "
            f"confidential VM. {RESUME_AFTER}"
        )
    elif code == "cannot_apply_gpu_power_cap":
        title = "Executor cannot set a GPU power limit"
        required = "nvidia-smi -pl works in the executor container"
        fix = (
            "Run `docker compose pull && docker compose up -d` in neurons/executor; a custom compose "
            "needs `privileged: true` on the executor container."
        )
        if _under_sysbox(ctx):
            fix = (
                f"/dev/nvidiactl owned by uid {_SYSBOX_NAMESPACE_UID} means the node container runs under "
                "sysbox, which it must not (pods need it, the node container does not). Keep sysbox-runc "
                'as a named runtime but remove any "default-runtime": "sysbox-runc" line from '
                "/etc/docker/daemon.json (`grep -n default-runtime /etc/docker/daemon.json` shows it), and "
                "drop `runtime: sysbox-runc` from your own compose if it sets one. Restarting Docker to apply "
                f"it: {DRAIN_FIRST[0].lower()}{DRAIN_FIRST[1:]} Then `sudo systemctl restart docker`. "
                f"{RESUME_AFTER}"
            )
    elif code == "outdated_executor_image":
        title = "Executor image is outdated"
        measured = ctx.get("observed_digest")
        required = ctx.get("expected_ref") or ctx.get("expected_digest")
        fix = message or "Run `docker compose pull && docker compose up -d` in neurons/executor."
    elif code == "provider_discord_not_connected":
        title = "Provider Discord not connected"
        measured, required = "not connected", "connected"
        fix = "`lium provider config connect-discord`"
    elif code == "banned_network_abuse":
        title = "Blocked by the Lium security team"
        fix = "Contact Lium support; a blocked node neither lists nor earns."
    elif code == "miner_default_job":
        title = "Node runs your own default job"
        required = "a Lium job"
        fix = "Stop your own default job on this node so it runs Lium jobs."
    elif code == "port_limited_remainder":
        title = "Too few free ports for the free GPUs"
        if ctx.get("available_port_count") is not None:
            measured = f"{_num(ctx['available_port_count'])} free ports"
        if ctx.get("required_port_count") is not None:
            required = f"{_num(ctx['required_port_count'])} free ports"
        fix = "Open more ports on the node, or wait for the rental to end."
    entry = {
        "code": code,
        "title": title,
        "measured": measured,
        "required": required,
        "fix": fix,
        "secure": code in LEGACY_GATING_CODES,
        "gating": True,
        "source": "idle_pay",
    }
    return _with_requires(entry, ctx)


def _not_gated_entry(code: str) -> dict[str, Any]:
    title, fix = NOT_GATED[code]
    entry = {
        "code": code,
        "title": title,
        "measured": None,
        "required": None,
        "fix": fix,
        "secure": False,
        "gating": False,
        "source": "idle_pay",
    }
    return _with_requires(entry)


def fallback_reasons(row: Mapping[str, Any], idle_pay_reasons: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """The node's blocking reasons from ``last_error``, ``hidden_reasons`` and the idle-pay reasons."""
    node_id = str(row.get("id") or row.get("executor_id") or "")
    reasons: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = str(entry.get("code") or entry.get("title"))
        if key in seen:
            return
        seen.add(key)
        reasons.append(entry)

    computed = row.get("computed_status")
    if isinstance(computed, Mapping) and str(computed.get("status") or "") not in _HEALTHY_STATUSES:
        err = computed.get("last_error")
        if isinstance(err, Mapping):
            _add(
                _with_requires(
                    {
                        "code": err.get("reason_code") or "LAST_ERROR",
                        "kind": "last_error",
                        "title": err.get("title") or err.get("message") or "Validator check failed",
                        "measured": None,
                        "required": None,
                        "fix": err.get("remediation") or err.get("message") or "",
                        "secure": False,
                        "gating": True,
                        "source": "last_error",
                    }
                )
            )

    for hidden in row.get("hidden_reasons") or []:
        if not isinstance(hidden, Mapping):
            continue
        code = str(hidden.get("code") or "")
        if not code or code in _NOT_BLOCKING_HIDDEN:
            continue
        message = str(hidden.get("message") or code)
        _add(
            _with_requires(
                {
                    "code": code,
                    "title": message,
                    "measured": None,
                    "required": None,
                    "fix": _HIDDEN_FIXES.get(code, message).replace("<id>", node_id or "<id>"),
                    "secure": False,
                    "gating": True,
                    "source": "hidden_reason",
                }
            )
        )

    for idle in idle_pay_reasons or []:
        if not isinstance(idle, Mapping):
            continue
        code = str(idle.get("code") or idle.get("reason") or "")
        code = _ALIASES.get(code, code)
        if code in NOT_GATED:
            _add(_not_gated_entry(code))
            continue
        if code not in LEGACY_GATING_CODES:
            continue
        context = idle.get("context") if isinstance(idle.get("context"), Mapping) else {}
        message = idle.get("message") or idle.get("message_for_miner")
        _add(_idle_pay_entry(code, context, str(message) if message else None, node_id))
    return reasons


def _first(entry: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = entry.get(key)
        if value not in (None, ""):
            return value
    return None


def _legacy_gating(code: str) -> bool:
    """Legacy fallback for an entry without ``gating``: every code blocks except the ``NOT_GATED`` two."""
    return code not in NOT_GATED


def _port_count(value: Any) -> int | None:
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def _partial_pay(code: str, measured: Any, required: Any) -> bool:
    """A port-limited remainder whose served port counts show some free splits still paid."""
    if code != PARTIAL_PAY_CODE:
        return False
    have, need = _port_count(measured), _port_count(required)
    return have is not None and need is not None and MIN_PORT_COUNT <= have < need


def normalise(entry: Mapping[str, Any]) -> dict[str, Any]:
    """One portal ``blocking_reasons`` entry as the fields the renderer prints.

    ``gating`` is the portal's and only about the Secure idle-pay gate. ``blocks`` (the BLOCKING panel,
    the blocked count, ``--fail-on-blocked``) is a gating reason or any reason that is not ``kind:
    idle_pay``: a failed reachability check or the last error keeps the node from renting whatever its
    ``gating``. An entry without ``kind`` (an older portal) counts as idle pay. ``secure`` (listed as an
    unmet Secure requirement) is the portal's ``secure``/``secure_requirement``, else a gating idle-pay
    reason. An entry without ``gating`` takes both from the code (``gating_source: cli_legacy_fallback``).
    Fields not named here are not printed.
    """
    code = str(_first(entry, "code", "reason_code") or "")
    code = _ALIASES.get(code, code)
    secure = _first(entry, "secure", "secure_requirement", "blocks_secure", "gates_secure")
    kind = str(entry.get("kind") or "idle_pay")
    idle_pay = kind == "idle_pay"
    served = None if entry.get("gating_source") == "cli_legacy_fallback" else entry.get("gating")
    if served is not None:
        gating = bool(served)
        if secure is None:
            secure = gating and idle_pay
    else:
        gating = _legacy_gating(code)
        if secure is None:
            secure = code in LEGACY_GATING_CODES
    requires = entry.get("requires")
    measured = _first(entry, "measured", "measured_value")
    required = _first(entry, "required", "required_value")
    partial = _partial_pay(code, measured, required)
    return {
        "code": code,
        "kind": kind,
        "title": _first(entry, "title", "message") or code,
        "message": _first(entry, "message"),
        "measured": measured,
        "required": required,
        "fix": _first(entry, "fix", "exact_fix", "fix_text", "remediation") or "",
        "fix_command": _first(entry, "fix_command"),
        "verify_command": _first(entry, "verify_command"),
        "requires": [str(r) for r in requires] if isinstance(requires, list) else [],
        "requires_unknown": _requires_unknown(entry),
        "docs_url": _first(entry, "docs_url"),
        "secure": bool(secure),
        "gating": gating,
        "blocks": (gating or not idle_pay) and not partial and kind != ADVISORY_KIND,
        "partial": partial,
        "gating_source": "portal" if served is not None else "cli_legacy_fallback",
    }


def _all_reasons(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = row.get("blocking_reasons")
    if not isinstance(raw, list):
        return []
    reasons = [normalise(entry) for entry in raw if isinstance(entry, Mapping)]
    # the gate hides only a node listed as Secure (portal: effective_tier, else tier); Spot is never hidden
    listed_as_secure = str(row.get("effective_tier") or row.get("tier") or "secure").lower() != "spot"
    hides_secure = bool(row.get("secure_listing_requires_idle_pay")) and listed_as_secure
    # the portal's idle_pay_state "not_paid" is the cycle's verdict (e.g. the resume hold, whose pause entry
    # blocking_reasons filters out): nothing is paid, whatever the port counts say
    not_paid = row.get("idle_pay_state") == "not_paid"
    # an advisory excludes nothing from idle pay, so it never cancels partial pay
    others = sum(reason["kind"] != ADVISORY_KIND for reason in reasons)
    for reason in reasons:
        # partial pay only when nothing else on the node excludes idle pay, and never over a served
        # gating entry once SECURE_LISTING_REQUIRES_IDLE_PAY hides the Secure node for it
        if reason["partial"] and (not_paid or others > 1 or (hides_secure and reason["gating"])):
            reason.update(partial=False, blocks=(reason["gating"] or reason["kind"] != "idle_pay") and reason["kind"] != ADVISORY_KIND)
    return reasons


def node_reasons(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What blocks the node (the BLOCKING panel): every reason except a ``gating: false`` idle-pay one."""
    return [reason for reason in _all_reasons(row) if reason["blocks"]]


def not_eligible_reasons(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Why the node earns no idle pay while nothing needs fixing: the ``gating: false`` idle-pay entries."""
    return [reason for reason in _all_reasons(row) if not reason["blocks"] and reason["kind"] != ADVISORY_KIND]


def advisory_reasons(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Notices that gate neither pay nor listing (``kind: advisory``)."""
    return [reason for reason in _all_reasons(row) if reason["kind"] == ADVISORY_KIND]


def needs_fallback(rows: Iterable[Mapping[str, Any]]) -> bool:
    return any(isinstance(row, Mapping) and not isinstance(row.get("blocking_reasons"), list) for row in rows)


def idle_pay_reasons_by_node(overview: Mapping[str, Any] | None) -> dict[str, list[Mapping[str, Any]]]:
    """``GET /miners/overview`` -> ``{executor_id: idle_pay_reasons}``."""
    out: dict[str, list[Mapping[str, Any]]] = {}
    if not isinstance(overview, Mapping):
        return out
    for row in overview.get("node_rows") or []:
        if not isinstance(row, Mapping) or not row.get("executor_id"):
            continue
        reasons = row.get("idle_pay_reasons")
        if isinstance(reasons, list) and reasons:
            out[str(row["executor_id"])] = reasons
    return out


def fetch_idle_pay_reasons(client: Any) -> dict[str, list[Mapping[str, Any]]] | None:
    """The overview's idle-pay reasons; None when the overview fails, so a caller can tell "no idle-pay
    reason" from "unknown" (the other two sources still attach)."""
    try:
        return idle_pay_reasons_by_node(client.provider_overview())
    except ProviderError:
        return None


def attach(rows: Iterable[Any], idle_by_node: Mapping[str, list[Mapping[str, Any]]] | None = None) -> None:
    """Give every node dict without a portal ``blocking_reasons`` the list rebuilt from the fallback sources.

    A portal entry without ``gating`` gets the legacy fallback's ``gating`` and
    ``gating_source: cli_legacy_fallback`` so a ``--json`` reader sees the same verdict the panel prints;
    a reachability or last-error entry with an empty ``requires``, or any entry without one, gets
    ``requires_unknown: true``.
    """
    for row in rows:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("blocking_reasons"), list):
            for entry in row["blocking_reasons"]:
                if isinstance(entry, dict) and entry.get("gating") is None:
                    entry["gating"] = normalise(entry)["gating"]
                    entry["gating_source"] = "cli_legacy_fallback"
                if isinstance(entry, dict) and "requires_unknown" not in entry and _requires_unknown(entry):
                    entry["requires_unknown"] = True
            continue
        node_id = str(row.get("id") or row.get("executor_id") or "")
        row["blocking_reasons"] = fallback_reasons(row, (idle_by_node or {}).get(node_id, ()))
        row["blocking_reasons_source"] = "cli_fallback"


def blocked_count(rows: Iterable[Any]) -> int:
    return sum(1 for row in rows if isinstance(row, Mapping) and node_reasons(row))


def _node_label(row: Mapping[str, Any]) -> str:
    node_id = str(row.get("id") or row.get("executor_id") or "?")
    gpu_count = row.get("gpu_count")
    gpu_type = row.get("gpu_type")
    gpus = f"{gpu_count}×{gpu_type}" if gpu_count and gpu_type else (gpu_type or "")
    ip = row.get("executor_ip_address")
    port = row.get("executor_ip_port")
    where = f"{ip}:{port}" if ip and port else ""
    return " · ".join(part for part in (node_id, str(gpus), where) if part)


def blocking_panel(row: Mapping[str, Any]) -> Panel | None:
    """The red BLOCKING panel for one node, or None when nothing blocks it."""
    reasons = node_reasons(row)
    if not reasons:
        return None
    lines: list[Text | Padding] = []
    for reason in reasons:
        lines.append(Text.from_markup(f"[bold red]✗ {escape(str(reason['title']))}[/]"))
        figures = []
        if reason.get("measured") not in (None, ""):
            figures.append(f"measured {reason['measured']}")
        if reason.get("required") not in (None, ""):
            figures.append(f"required {reason['required']}")
        if figures:
            lines.append(Padding(Text(" · ".join(figures)), (0, 0, 0, 2)))
        if reason.get("requires_unknown"):
            lines.append(Padding(Text.from_markup("[bold red]Requires: unknown — hand this step to a person[/]"), (0, 0, 0, 2)))
        if reason.get("fix"):
            lines.append(Padding(Text.from_markup(f"[bold]Fix:[/] {escape(str(reason['fix']))}"), (0, 0, 0, 2)))
        if reason.get("fix_command"):
            lines.append(Padding(Text(str(reason["fix_command"]), style="bold"), (0, 0, 0, 4)))
        if reason.get("requires"):
            lines.append(Padding(Text.from_markup(f"[bold]Requires:[/] {escape(' · '.join(reason['requires']))}"), (0, 0, 0, 2)))
        if reason.get("verify_command"):
            lines.append(Padding(Text.from_markup("[bold]Verify:[/]"), (0, 0, 0, 2)))
            lines.append(Padding(Text(str(reason["verify_command"]), style="bold"), (0, 0, 0, 4)))
        if reason.get("docs_url"):
            lines.append(Padding(Text(f"Docs: {reason['docs_url']}"), (0, 0, 0, 2)))
    secure = [r for r in reasons if r.get("secure")]
    if secure and str(row.get("tier") or "secure").lower() != "spot":
        noun = "requirement" if len(secure) == 1 else "requirements"
        lines.append(Text(""))
        lines.append(
            Text.from_markup(
                f"[bold red]Secure listing: {len(secure)} unmet {noun}[/] "
                "(Secure lists only nodes that earn idle pay)"
            )
        )
        for reason in secure:
            lines.append(Padding(Text(f"• {reason['title']}"), (0, 0, 0, 2)))
    return Panel(
        Group(*lines),
        title=Text.from_markup(f"[bold red]BLOCKING[/] [red]{escape(_node_label(row))}[/]"),
        title_align="left",
        border_style="red",
        expand=True,
    )


def print_panels(rows: Iterable[Any]) -> int:
    """Print one BLOCKING panel per blocked node; returns how many were printed."""
    printed = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        panel = blocking_panel(row)
        if panel is not None:
            console.print(panel)
            printed += 1
    return printed


def _lower_first(text: str) -> str:
    """``This GPU model…`` -> ``this GPU model…``; a title that opens with an acronym (``GPU model…``) stays."""
    if len(text) > 1 and not text[1].islower():
        return text
    return text[:1].lower() + text[1:]


def _no_action(reason: Mapping[str, Any]) -> str:
    fix = str(reason.get("fix") or "")
    if fix.startswith("No action"):
        return fix
    if reason.get("code") == SPLIT_TO_EARN_CODE:
        return fix or NOT_GATED[SPLIT_TO_EARN_CODE][1]
    if reason.get("code") in NOT_GATED:
        return NOT_GATED[reason["code"]][1]
    return f"No action: {fix}" if fix else ""


def _print_advisories(row: Mapping[str, Any], *, short: bool) -> None:
    node_id = str(row.get("id") or row.get("executor_id") or "?")
    for reason in advisory_reasons(row):
        figures = " · ".join(
            f"{label} {reason[key]}" for label, key in (("measured", "measured"), ("required", "required")) if reason.get(key) not in (None, "")
        )
        if short:
            console.print(Text(f"  ◦ {node_id}: notice: {reason['title']}" + (f" ({figures})" if figures else ""), style="dim"))
            continue
        console.print(Text.from_markup(f"[bold]Notice:[/] {escape(str(reason['title']))}"))
        for line in (reason.get("message"), figures, f"Fix: {reason['fix']}" if reason.get("fix") else None):
            if line:
                console.print(Padding(Text(str(line)), (0, 0, 0, 2)))
        if reason.get("fix_command"):
            console.print(Padding(Text(str(reason["fix_command"]), style="bold"), (0, 0, 0, 4)))
        if reason.get("requires"):
            console.print(Padding(Text.from_markup(f"[bold]Requires:[/] {escape(' · '.join(reason['requires']))}"), (0, 0, 0, 2)))
        if reason.get("verify_command"):
            console.print(Padding(Text.from_markup("[bold]Verify:[/]"), (0, 0, 0, 2)))
            console.print(Padding(Text(str(reason["verify_command"]), style="bold"), (0, 0, 0, 4)))
        if reason.get("docs_url"):
            console.print(Padding(Text(f"Docs: {reason['docs_url']}"), (0, 0, 0, 2)))


def print_not_eligible(rows: Iterable[Any], *, short: bool) -> int:
    """Print the "Not eligible for idle pay" reasons and the advisory notices, never in red; ``short`` is one
    marker line per reason (the tables).

    Returns how many nodes had a not-eligible reason.
    """
    nodes = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        _print_advisories(row, short=short)
        reasons = not_eligible_reasons(row)
        if not reasons:
            continue
        nodes += 1
        partial = [r for r in reasons if r["partial"]]
        reasons = [r for r in reasons if r not in partial]
        if short:
            node_id = str(row.get("id") or row.get("executor_id") or "?")
            for reason in partial:
                console.print(Text(f"  ◦ {node_id}: partial idle pay ({_lower_first(str(reason['title']))}); open more ports", style="dim"))
            if not reasons:
                continue
            words = "; ".join(_lower_first(str(r["title"])) for r in reasons)
            action = (
                "turn on GPU Splitting"
                if any(r.get("code") == SPLIT_TO_EARN_CODE for r in reasons)
                else "no action needed"
            )
            console.print(Text(f"  ◦ {node_id}: not eligible for idle pay ({words}); {action}", style="dim"))
            continue
        for reason in partial:
            console.print(
                Text.from_markup(
                    f"[bold]Partial idle pay:[/] the free GPUs earn only for {escape(str(reason['measured']))};"
                    f" full idle pay needs {escape(str(reason['required']))}"
                )
            )
            if reason["fix"]:
                console.print(Padding(Text(str(reason["fix"])), (0, 0, 0, 2)))
        for reason in reasons:
            console.print(Text.from_markup(f"[bold]Not eligible for idle pay:[/] {escape(_lower_first(str(reason['title'])))}"))
            if _no_action(reason):
                console.print(Padding(Text(_no_action(reason)), (0, 0, 0, 2)))
    return nodes


__all__ = [
    "ADVISORY_KIND",
    "LEGACY_GATING_CODES",
    "MIN_NVIDIA_DRIVER",
    "NOT_GATED",
    "advisory_reasons",
    "attach",
    "blocked_count",
    "blocking_panel",
    "fallback_reasons",
    "fetch_idle_pay_reasons",
    "idle_pay_reasons_by_node",
    "needs_fallback",
    "node_reasons",
    "normalise",
    "not_eligible_reasons",
    "print_not_eligible",
    "print_panels",
]
