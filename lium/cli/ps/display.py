"""Display formatting logic for ps command."""

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from rich.table import Table

from lium.sdk import PodInfo, pod_ssh_command
from lium.cli.utils import console, pod_gpu_count


def _parse_timestamp(timestamp: str) -> Optional[datetime]:
    """Parse ISO format timestamp."""
    try:
        if timestamp.endswith('Z'):
            return datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        elif '+' not in timestamp and '-' not in timestamp[10:]:
            return datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
        else:
            return datetime.fromisoformat(timestamp)
    except (ValueError, AttributeError):
        return None


def _format_uptime(created_at: str) -> str:
    """Format uptime from created_at timestamp."""
    if not created_at:
        return "—"

    dt_created = _parse_timestamp(created_at)
    if not dt_created:
        return "—"

    return format_duration((datetime.now(timezone.utc) - dt_created).total_seconds())


def format_duration(seconds: float) -> str:
    """``32m`` / ``1.5h`` / ``1.2d`` — the uptime spelling every command shares (ps, describe, rm)."""
    hours = seconds / 3600
    if hours < 1:
        return f"{seconds / 60:.0f}m"
    if hours < 24:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


NOT_BILLED_YET = "not_billed_yet"
STATEMENT_UNAVAILABLE = "statement_unavailable"


def billed_totals(lium, pods: List[PodInfo]) -> Optional[Dict[str, Optional[float]]]:
    """``{pod_id: total}`` the ledger debited: one ``GET /billing/statement`` for every pod listed, else each pod's
    own ``GET /pods/{id}/statement``. A pod absent from the map has no charge yet; None (the map, or one pod's
    value) means its charges could not be read.

    Uptime x price is not spend: hours a pod is billed at 0 (its node unavailable) cost nothing.
    """
    if not pods:
        return {}
    days = [dt for dt in (_parse_timestamp(p.created_at) for p in pods if p.created_at) if dt]
    try:
        statement = lium.billing_statement(
            start_day=min(days).astimezone(timezone.utc).strftime("%Y-%m-%d") if days else None,
            end_day=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        )
    except Exception:  # noqa: BLE001 - a key without account-wide `read` (a team read key: 403) can read each pod
        return _individual_totals(lium, pods)
    return {
        str(row["pod_id"]): float(row["total"])
        for row in statement.get("pods") or []
        if isinstance(row, dict) and row.get("pod_id") is not None and row.get("total") is not None
    }


def _individual_totals(lium, pods: List[PodInfo]) -> Dict[str, Optional[float]]:
    totals: Dict[str, Optional[float]] = {}
    for pod in pods:
        try:
            statement = lium.pod_statement(pod.id)
            total = float(statement["total"])
        except Exception:  # noqa: BLE001 - this pod's charges are unreadable: its estimate says so
            totals[pod.id] = None
            continue
        # The account statement omits unbilled pods. The per-pod endpoint sums an empty ledger to zero.
        # A real ledger row can also cost zero, for example while the node is unavailable.
        if total == 0 and statement.get("days") == []:
            continue
        totals[pod.id] = total
    return totals


def estimate_reason(pod: PodInfo, billed: Optional[Dict[str, Optional[float]]]) -> Optional[str]:
    """None when Spent is the billed total; else why it is the uptime estimate."""
    if billed is None or (pod.id in billed and billed[pod.id] is None):
        return STATEMENT_UNAVAILABLE
    return None if pod.id in billed else NOT_BILLED_YET


def pod_spent(pod: PodInfo, billed: Optional[Dict[str, Optional[float]]]) -> Tuple[Optional[float], bool]:
    """``(usd, estimated)``: the statement's total for the pod, else uptime x price flagged as an estimate."""
    if estimate_reason(pod, billed) is None:
        return round(billed[pod.id], 2), False
    return _spent_usd(pod.created_at, pod.executor.price_per_hour if pod.executor else None), True


def _format_cost(spent: Optional[float], estimated: bool) -> str:
    """``$3.20`` billed, ``~$3.20`` an uptime estimate."""
    if spent is None:
        return "—"
    return f"{'~' if estimated else ''}${spent:.2f}"


def _spend_cap_usd(created_at: str, removal_scheduled_at: Optional[str], price_per_hour: Optional[float]) -> Optional[float]:
    """What the pod will have cost when its scheduled removal fires; None without a schedule."""
    if not created_at or not removal_scheduled_at or price_per_hour is None:
        return None
    dt_created = _parse_timestamp(created_at)
    dt_removal = _parse_timestamp(removal_scheduled_at)
    if not dt_created or not dt_removal or dt_removal <= dt_created:
        return None
    return round((dt_removal - dt_created).total_seconds() / 3600 * price_per_hour, 2)


def _format_spent(pod: PodInfo, billed: Optional[Dict[str, float]]) -> str:
    """'$3.20' — or '$3.20/$12.50' when a removal is scheduled, spent against the cap; '~' marks an estimate."""
    spent = _format_cost(*pod_spent(pod, billed))
    cap = _spend_cap_usd(pod.created_at, pod.removal_scheduled_at, pod.executor.price_per_hour if pod.executor else None)
    return f"{spent}/${cap:.2f}" if cap is not None and spent != "—" else spent


def _format_template_name(template: dict) -> str:
    """Format template name for display."""
    if not template:
        return "—"

    name = template.get("name") or template.get("template_name") or "—"
    return name


def _format_ports(ports: dict) -> str:
    """The SSH mapping and how many others (``22:20301 +10``): a pod maps many ports, and listing
    them all made every row wrap. `ps --format json` and `describe` carry the full map."""
    if not ports:
        return "—"

    first = "22" if "22" in ports else next(iter(ports))
    rest = len(ports) - 1
    return f"{first}:{ports[first]}" + (f" +{rest}" if rest else "")


def _gpu_config(pod: PodInfo) -> Optional[str]:
    """``2×H100`` for a multi-GPU pod, ``H100`` for one; None without an executor.

    The count is the pod's own (``PodInfo.gpu_count``), not the host's: a GPU-split
    rental of 1 GPU on a 3×RTX 3090 node reads ``RTX3090``.
    """
    if not pod.executor:
        return None
    count = pod_gpu_count(pod)
    return f"{count}×{pod.executor.gpu_type}" if count and count > 1 else pod.executor.gpu_type


def _is_pending(pod: PodInfo) -> bool:
    return (pod.status or "").upper() == "PENDING"


def pending_eta_lines(pods: List[PodInfo]) -> List[str]:
    """``<huid> PENDING · est. ready in ~18 s (phase: pulling image)`` for each PENDING pod the
    backend sent an estimate or phase for — the wording of `lium up`'s wait lines."""
    lines = []
    for pod in pods:
        hint = pod.eta_hint() if _is_pending(pod) else None
        if hint:
            lines.append(f"{pod.huid} PENDING · {hint}")
    return lines


def compact_pod(pod: PodInfo, index: Optional[int] = None, billed: Optional[Dict[str, float]] = None) -> dict:
    """Slim, table-equivalent JSON view of a pod.

    ``index`` is the 1-based row number in this listing — the number `lium rm 1`
    refers to, sorted or filtered as shown; None for a single-pod lookup
    (`ps <pod>`), which defines no rows. ``billed`` is :func:`billed_totals`.
    """
    executor = pod.executor
    spent, estimated = pod_spent(pod, billed)
    view = {
        "index": index,
        "id": pod.id,
        "huid": pod.huid,
        "name": pod.name,
        "status": pod.status.upper() if pod.status else None,
        "billing_paused": getattr(pod, "billing_paused", False),  # charged $0 right now, whatever the status says
        "node_offline": getattr(pod, "node_offline", False),  # the machine is down: `lium move`
        "node_runtime_down": getattr(pod, "node_runtime_down", False),  # its container runtime is: `lium move` too
        "gpu_type": executor.gpu_type if executor else None,
        "gpu_count": pod_gpu_count(pod),
        "config": _gpu_config(pod),
        "template": _format_template_name(pod.template) if pod.template else None,
        "price_per_hour": executor.price_per_hour if executor else None,
        "spent_usd": spent,
        "spent_estimated": estimated,  # true: uptime x price, not the billed total
        "spent_estimate_reason": estimate_reason(pod, billed),  # not_billed_yet | statement_unavailable | null
        "spend_cap_usd": _spend_cap_usd(
            pod.created_at, pod.removal_scheduled_at, executor.price_per_hour if executor else None
        ),
        "uptime": _format_uptime(pod.created_at),
        "created_at": pod.created_at,
        "ip": executor.ip if executor else None,
        "ports": pod.ports or {},
        "ssh_cmd": pod.ssh_cmd,
        "ssh_command": pod_ssh_command(pod),
        "removal_scheduled_at": pod.removal_scheduled_at,
        "jupyter_url": pod.jupyter_url,
    }
    if _is_pending(pod):
        # PENDING rows only: null when the backend sent neither an estimate nor a phase
        view["eta_hint"] = pod.eta_hint()
    workspace_id = getattr(pod, "workspace_id", None)  # a pod-shaped stub without the field is a pod outside any workspace
    if workspace_id is not None:
        # only when the server has workspaces: a server without them keeps today's JSON exactly
        view["workspace_id"] = workspace_id
    api_key_id = getattr(pod, "api_key_id", None)
    if api_key_id is not None:
        # the key that rented the pod (per-key budgets); absent, not null, from a server without the field
        view["api_key_id"] = api_key_id
        view["api_key_name"] = getattr(pod, "api_key_name", None)
    return view


def _spent_usd(created_at: str, price_per_hour: Optional[float]) -> Optional[float]:
    """Uptime x price, the estimate shown when the billing statement has no row; None when unknown."""
    if not created_at or price_per_hour is None:
        return None
    dt_created = _parse_timestamp(created_at)
    if not dt_created:
        return None
    hours = (datetime.now(timezone.utc) - dt_created).total_seconds() / 3600
    return round(hours * price_per_hour, 2)


def format_header(pod_count: int) -> str:
    """Format header text for pods list."""
    return f"Pods  ({pod_count} active)"


def build_pods_table(
    pods: List[PodInfo], short: bool = False, show_index: bool = True, billed: Optional[Dict[str, float]] = None
) -> tuple[Table | None, str]:
    """Build pods table, returns (table, header).

    ``show_index`` adds the ``#`` column: the row number other commands accept
    as a pod index. It is off for a single-pod lookup (`ps <pod>`), which
    defines no rows. ``billed`` is :func:`billed_totals`.
    """

    if not pods:
        return None, ""

    table = Table(
        show_header=True,
        header_style="dim",
        box=None,
        pad_edge=False,
        expand=True,
        padding=(0, 1, 0, 0),  # one space between columns: an 80-column terminal needs every one
    )

    # an 80-column terminal cannot hold every cell on one line, so the huid, $/h, Spent ("$200.00/$480.00",
    # DAH-2565) and Uptime keep floors at their longest cell (Rich crops even a no_wrap column below its
    # floor) and the descriptive columns wrap instead
    def floor(cells):
        return max(map(len, cells), default=1)

    prices = [f"${pod.executor.price_per_hour:.2f}" if pod.executor else "—" for pod in pods]
    spent = [_format_spent(pod, billed) for pod in pods]
    uptimes = [_format_uptime(pod.created_at) for pod in pods]

    # Add columns
    if show_index:
        table.add_column("#", justify="right", width=3, no_wrap=True)
    table.add_column("Pod", justify="left", no_wrap=True, min_width=floor(pod.huid for pod in pods))
    table.add_column("Status", justify="left", min_width=7, max_width=10 if short else None, overflow="fold")
    table.add_column("Config", justify="left", min_width=6, max_width=10 if short else None, overflow="fold")
    table.add_column("Template", justify="left", ratio=2, min_width=4, overflow="ellipsis")
    table.add_column("$/h", justify="right", no_wrap=True, min_width=floor(prices))
    table.add_column("Spent", justify="right", no_wrap=True, min_width=floor(spent))
    table.add_column("Uptime", justify="right", no_wrap=True, min_width=floor(uptimes))
    if not short:
        table.add_column("Ports", justify="left", min_width=12, overflow="fold")
    table.add_column("Name", justify="left", ratio=2, min_width=6, overflow="fold")

    # Add rows
    for position, pod in enumerate(pods, start=1):
        executor = pod.executor
        if executor:
            config = _gpu_config(pod)
            price_str = f"${executor.price_per_hour:.2f}"
        else:
            config = "—"
            price_str = "—"

        status_color = console.pod_status_color(pod.status)
        status_text = f"[{status_color}]{pod.status.upper()}[/]"
        if getattr(pod, "billing_paused", False):
            status_text += "\nbilling paused"

        template_name = _format_template_name(pod.template)
        ports_display = f"{executor.ip if executor else ''}\n" + _format_ports(pod.ports)

        row = []
        if show_index:
            row.append(console.get_styled(str(position), 'dim'))
        row += [
            console.get_styled(pod.huid, 'pod_id'),
            status_text,
            config,
            console.get_styled(template_name, 'info'),
            price_str,
            spent[position - 1],
            uptimes[position - 1],
        ]

        if not short:
            row.append(console.get_styled(ports_display, 'info'))

        row.append(console.get_styled(pod.name or "—", 'info'))

        table.add_row(*row)

    header = format_header(len(pods))
    return table, header
