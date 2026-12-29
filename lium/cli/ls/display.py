"""Display formatting logic for ls command."""

import math
from collections import Counter
from typing import Any, Callable, Dict, List, Optional

from rich.table import Table

from lium.sdk import ExecutorInfo
from lium.cli.utils import console, calculate_pareto_frontier


def _mid_ellipsize(s: str, width: int = 28) -> str:
    """Truncate string with middle ellipsis if too long."""
    if not s:
        return "—"
    if len(s) <= width:
        return s
    keep = width - 1
    left = keep // 2
    right = keep - left
    return f"{s[:left]}…{s[-right:]}"


def _cfg(exe: ExecutorInfo) -> str:
    """Format GPU configuration string."""
    return f"{exe.gpu_count}×{exe.gpu_type}"


def _table_cfg(exe: ExecutorInfo) -> str:
    """The table's Config: free/total on a partly rented node (2/8×H200), so `up <row> -c 8` is not tried there."""
    free = getattr(exe, "available_gpu_count", None)
    if free is not None and free < exe.gpu_count:
        return f"{free}/{_cfg(exe)}"
    return _cfg(exe)


def _country_name(loc: Optional[Dict]) -> str:
    """Extract country name from location dict."""
    if not loc:
        return "—"
    country = (loc.get("country") or "").strip()
    if country:
        return country
    code = (loc.get("country_code") or loc.get("iso_code") or "").strip()
    return code.upper() if code else "—"


def _money(v: Optional[float]) -> str:
    """Format money value with fixed width."""
    return f"{v:>6.2f}" if v is not None else "—"


def _tier_display(exe: ExecutorInfo) -> str:
    """Render tier with a risk-signalling colour: spot (reclaimable, no fee withheld)
    in warning, flex (may move to other GPUs of the same model and count) in info, secure in success,
    unknown as a dash."""
    tier = (exe.tier or "").strip().lower()
    if tier == "spot":
        return console.get_styled("spot", "warning")
    if tier == "flex":
        return console.get_styled("flex", "info")
    if tier == "secure":
        return console.get_styled("secure", "success")
    return "—"


def _intish(x: Any) -> Optional[int]:
    """Convert to int safely."""
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


def _maybe_int(x: Any) -> str:
    """Convert to int string or dash."""
    v = _intish(x)
    return str(v) if v is not None else "—"


def _maybe_gi_from_capacity(capacity: Any) -> str:
    """Round VRAM up to a whole GiB, as --min-vram does."""
    v = _intish(capacity)
    return str(math.ceil(v / 1024)) if v else "—"


def _maybe_gi_from_big_number(n: Any) -> str:
    """Convert KiB to GiB."""
    v = _intish(n)
    if v is None:
        return "—"
    if v < 8192:  # Already GiB
        return str(v)
    return str(round(v / (1024 * 1024)))


# The Id cell's mark for a node whose GPU power limit sits under the card's default (the backend's
# `gpu_power_limited`, the portal's "Reduced power limit" badge). On the Id cell, after `(DinD)`:
# Config is already full at `8×RTXPRO6000D` and a marker there would be cut off. Two one-cell glyphs
# (`↓` U+2193, `W`), like `★` and `~`: `⚡` (U+26A1) is East-Asian-Width W, so Rich pads it to two
# cells while a text-presentation font draws one and every later column of the row shifts.
POWER_LIMITED_MARK = "↓W"
# The legend, printed under the table with the other tips — only when a row carries the mark.
POWER_LIMITED_FOOTNOTE = (
    f"{POWER_LIMITED_MARK} = reduced GPU power limit: set below the card's default, so expect somewhat "
    "lower peak performance (--format json: gpu_power_limited, gpu_power_limit_w)"
)


# DAH-7294: the Id cell's mark for a node with an intro price; the tip lists each marked row's intro price and hours.
INTRO_MARK = "%"


def intro_line(index: int, exe: ExecutorInfo) -> Optional[str]:
    """The tip line for a node with an intro price, else None."""
    price, hours = getattr(exe, "intro_price_per_gpu", None), getattr(exe, "intro_hours", None)
    if not isinstance(price, (int, float)) or not isinstance(hours, int) or hours <= 0:
        return None
    return (f"{INTRO_MARK} {index}: ${price:.2f}/GPU·h for the first {hours} h, then ${exe.price_per_gpu:.2f}, "
            "on your first rental of this node")


def power_limited(exe: ExecutorInfo) -> bool:
    """Only the backend's explicit ``True`` marks a node: ``False`` is stock power, ``None`` unknown."""
    return getattr(exe, "gpu_power_limited", None) is True


def _link_display(exe: ExecutorInfo) -> str:
    """Interconnect cell: NV# in success, PCIe/<class> in warning, dash when the node has not reported it."""
    link = exe.link
    if link is None:
        return "—"
    return console.get_styled(link, "success" if exe.nvlink else "warning")


def _float(x: Any) -> Optional[float]:
    """A positive number, else None: a zero, a missing key and a non-numeric value all read as "no figure"."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if x > 0 else None


# Where a speed figure comes from: MEASURED = a figure the platform checked or averaged (a VerifyX
# download, or an average of the node's speed tests over the validator's cycles); REPORTED = a single
# speed-test sample from the node (`specs.network.*_speed`), nothing checked or averaged yet.
MEASURED = "measured"
REPORTED = "reported"
# The table's `~` legend, printed under the table with the other tips.
REPORTED_FOOTNOTE = "~ = a single speed-test sample from the node; no averaged or VerifyX-checked figure yet"


def network_speed(executor: ExecutorInfo, direction: str) -> tuple[Optional[float], Optional[str]]:
    """The Mbps figure `lium ls` shows for ``direction`` (``"download"`` / ``"upload"``) and its source.

    The backend's ``effective_*_speed_mbps`` is the first figure it trusts: a VerifyX average, then a
    speed-test average, then a single VerifyX download, then the node's latest speed-test sample
    (``specs.network.*_speed``). The listing carries the effective figure and that sample, not the
    intermediates, so the source is read off the two: an effective figure that equals the sample is the
    chain falling through to it (or an average with one sample so far); one that differs was checked or
    averaged. No effective figure (an API that predates it) falls back to the sample, marked REPORTED.
    Returns ``(None, None)`` when there is no figure at all.
    """
    effective = _float(getattr(executor, f"effective_{direction}_speed_mbps", None))
    raw = _float(((executor.specs or {}).get("network") or {}).get(f"{direction}_speed"))
    if effective is None:
        return (raw, REPORTED) if raw is not None else (None, None)
    return effective, (REPORTED if raw is not None and raw == effective else MEASURED)


def _speed_cell(value: Optional[float], source: Optional[str]) -> str:
    """``~300`` when the figure is a single sample from the node, ``300`` when checked or averaged, ``—`` when unknown."""
    if value is None:
        return "—"
    figure = str(int(value))
    return f"~{figure}" if source == REPORTED else figure


def _first_gpu_detail(specs: Optional[Dict]) -> Dict:
    """Get first GPU detail from specs."""
    if not specs:
        return {}
    gpu = specs.get("gpu", {})
    details = gpu.get("details", [])
    return details[0] if details else {}


def _specs_row(executor: ExecutorInfo) -> Dict[str, str]:
    """Extract display fields from an executor."""
    specs = executor.specs
    download, download_source = network_speed(executor, "download")
    upload, upload_source = network_speed(executor, "upload")
    if not specs:
        row = {k: "—" for k in ["VRAM", "RAM", "CPUs", "Disk", "DiskTotal", "Country", "Ports"]}
        row.update(Upload=_speed_cell(upload, upload_source), Download=_speed_cell(download, download_source))
        return row

    d = _first_gpu_detail(specs)
    ram = specs.get("ram", {})
    disk = specs.get("hard_disk", {})

    return {
        "VRAM": _maybe_gi_from_capacity(d.get("capacity")),
        "RAM": _maybe_gi_from_big_number(ram.get("total")),
        "CPUs": _maybe_int((specs.get("cpu") or {}).get("count")),
        # free, not total: a pod gets a share of the host's FREE disk (≈ (free − 20 GB) × its GPU share,
        # 2/3 as the /root volume + 1/3 as /workspace), so the total is the one number a renter never sees
        "Disk": _maybe_gi_from_big_number(disk.get("free")),
        "DiskTotal": _maybe_gi_from_big_number(disk.get("total")),
        "Country": _country_name(specs.get("location")),
        "Upload": _speed_cell(upload, upload_source),
        "Download": _speed_cell(download, download_source),
        "Ports": _maybe_int(specs.get("available_port_count")),
    }


_SORT_KEY_FUNCS: Dict[str, Callable[[ExecutorInfo], Any]] = {
    # The SDK stores a missing price as 0; sorted as 0 it would be row 1 and `lium up 1` would
    # rent an unpriced node as "the cheapest". Unknown prices go last.
    "price_gpu": lambda e: (not e.price_per_gpu, e.price_per_gpu or 0.0),
    "price_total": lambda e: (not e.price_per_hour, e.price_per_hour or 0.0),
    "loc": lambda e: _country_name(e.location),
    "id": lambda e: e.huid,
    "gpu": lambda e: (e.gpu_type, e.gpu_count),
    # the figure the column shows (effective, else the node's own), fastest first; no figure last
    "download": lambda e: -(network_speed(e, "download")[0] or 0),
    "upload": lambda e: -(network_speed(e, "upload")[0] or 0),
}

# Aliases let a caller sort by the field name `--format json` emits.
SORT_KEY_ALIASES = {
    "price_per_gpu_hour": "price_gpu",
    "price_per_hour": "price_total",
}

# Cheapest $/GPU·h first: what a renter or an agent scans for (owner, 7 Sep 2026; DAH-3079).
DEFAULT_SORT_KEY = "price_gpu"
SORT_KEYS = list(_SORT_KEY_FUNCS)


def _sort_key_factory(name: str) -> Callable[[ExecutorInfo], Any]:
    """Get sort key function by name."""
    name = SORT_KEY_ALIASES.get(name, name)
    return _SORT_KEY_FUNCS.get(name, _SORT_KEY_FUNCS[DEFAULT_SORT_KEY])


# (header, nominal width, priority, column options) in display order. Priority
# None = shown at any width: the index, the Id to rent, the GPU config, the price
# and the country. The rest is kept in priority order (1 first) while the terminal
# has room, and dropped from the end when it has not — Rich would otherwise squeeze
# every column evenly, which at 80 columns hides Id and prints the price as "0…".
# Nominal widths: Id fits "★ golden-matrix-ff (DinD)", Location most country names, Config
# "2/8×H200"; all three grow with the terminal, so a wide one shows "1/8×RTXPRO6000" whole.
# `ratio` is the nominal width plus the 2-char padding, so Rich splits the slack in the
# proportion fit_columns reserved; with a smaller ratio a no-slack fit gave Location 12 chars and "United States" folded onto a second line.
_COLUMNS = [
    ("", 3, None, dict(justify="right", width=3, no_wrap=True, style="dim")),
    ("Id", 25, None, dict(justify="left", ratio=27, min_width=25, overflow="fold")),
    ("Config", 12, None, dict(justify="left", ratio=14, min_width=12, no_wrap=True)),
    ("Link", 9, 4, dict(justify="left", width=9, no_wrap=True)),
    ("Tier", 8, 1, dict(justify="left", width=8, no_wrap=True)),
    ("Max CUDA", 10, 5, dict(justify="right", width=10, no_wrap=True)),
    ("$/GPU·h", 8, None, dict(justify="right", width=8, no_wrap=True)),
    ("Location", 13, None, dict(justify="left", ratio=15, min_width=13, overflow="fold")),
    ("VRAM (Gb)", 11, 3, dict(justify="right", width=11, no_wrap=True)),
    ("RAM (Gb)", 10, 7, dict(justify="right", width=10, no_wrap=True)),
    ("CPUs", 5, 8, dict(justify="right", width=5, no_wrap=True)),
    ("Disk free (Gb)", 14, 9, dict(justify="right", width=14, no_wrap=True)),
    ("Upload (Mbps)", 14, 6, dict(justify="right", width=14, no_wrap=True)),
    ("Download (Mbps)", 16, 2, dict(justify="right", width=16, no_wrap=True)),
    ("Ports", 5, 10, dict(justify="left", ratio=7, min_width=5, overflow="fold")),
]
_COLUMN_GAP = 2  # padding=(0, 1) on both sides of a cell, pad_edge=False


def fit_columns(width: Optional[int]) -> tuple[List[str], List[str]]:
    """Split the table headers into (shown, hidden) for a terminal ``width`` wide.

    ``None`` shows everything. Otherwise the always-on columns are placed first,
    then optional columns in priority order until the next one no longer fits.
    """
    if width is None:
        return [h for h, *_ in _COLUMNS], []
    shown = [c for c in _COLUMNS if c[2] is None]
    used = sum(c[1] for c in shown) + _COLUMN_GAP * (len(shown) - 1)
    for column in sorted((c for c in _COLUMNS if c[2] is not None), key=lambda c: c[2]):
        if used + _COLUMN_GAP + column[1] > width:
            break
        shown.append(column)
        used += _COLUMN_GAP + column[1]
    headers = [c[0] for c in _COLUMNS if c in shown]
    return headers, [c[0] for c in _COLUMNS if c not in shown]


def format_hidden_columns(hidden: List[str]) -> str:
    """Footer saying how many columns a narrow terminal dropped."""
    return (
        f"{len(hidden)} more column{'s' if len(hidden) != 1 else ''} hidden "
        f"— widen the terminal or use {console.get_styled('--format json', 'success')}"
    )


def _add_table_columns(t: Table, headers: List[str]) -> None:
    """Add the chosen columns to the table, in display order."""
    for header, _, _, options in _COLUMNS:
        if header in headers:
            t.add_column(header, **options)


def format_header(executor_count: int, pareto_count: int, show_pareto: bool) -> str:
    """Format header text for executors list."""
    if show_pareto and pareto_count > 0:
        return f"Nodes  ({executor_count} shown, ★ {pareto_count} optimal)"
    else:
        return f"Nodes  ({executor_count} shown)"


def format_tip(power_limited_rows: bool = False, intro_lines: Optional[List[str]] = None) -> str:
    """Format tip message; the ``↓W`` legend and the intro price lines only when a row carries the mark."""
    tip = (
        f"Tip: {console.get_styled('lium up <index>', 'success')} {console.get_styled('# e.g. lium up 1', 'dim')}\n"
        f"{console.get_styled('default order: cheapest $/GPU·h first; --sort picks another key', 'dim')}\n"
        f"{console.get_styled('★ = no other node beats it: a 10% faster download wins outright, else better on price and specs (VRAM, RAM, disk, upload, US location)', 'dim')}\n"
        f"{console.get_styled(REPORTED_FOOTNOTE, 'dim')}"
    )
    if power_limited_rows:
        tip += f"\n{console.get_styled(POWER_LIMITED_FOOTNOTE, 'dim')}"
    for line in intro_lines or ():
        tip += f"\n{console.get_styled(line, 'dim')}"
    return tip


def compact_executor(exe: ExecutorInfo, is_pareto: bool, index: int) -> Dict[str, Any]:
    """Slim, table-equivalent JSON view of an executor."""
    s = _specs_row(exe)
    download, download_source = network_speed(exe, "download")
    upload, upload_source = network_speed(exe, "upload")
    return {
        "index": index,
        "id": exe.id,
        "huid": exe.huid,
        "config": _cfg(exe),
        "gpu_type": exe.gpu_type,
        "gpu_count": exe.gpu_count,
        # GPUs free right now; on a partly rented node `up -c <gpu_count>` is refused
        "available_gpu_count": getattr(exe, "available_gpu_count", None),
        # the fewest GPUs one rent may take (with Jupyter / SSH-only), and whether the node rents whole only;
        # null = the API did not say, which is not the same as whole only
        "min_gpu_count": getattr(exe, "min_gpu_count", None),
        "min_gpu_count_ssh_only": getattr(exe, "min_gpu_count_ssh_only", None),
        "whole_host_only": getattr(exe, "whole_host_only", None),
        "whole_host_only_ssh_only": getattr(exe, "whole_host_only_ssh_only", None),
        "price_per_gpu_hour": exe.price_per_gpu,
        "price_per_hour": exe.price_per_hour,
        "country": _country_name(exe.location),
        "country_code": ((exe.location or {}).get("country_code") or (exe.location or {}).get("iso_code") or None),
        "city": (exe.location or {}).get("city") or None,
        "vram_gb": _intish(s["VRAM"]),
        "ram_gb": _intish(s["RAM"]),
        "cpu_count": _intish(s["CPUs"]),
        "disk_gb": _intish(s["Disk"]),
        "disk_total_gb": _intish(s["DiskTotal"]),
        "upload_mbps": _intish(upload),
        "download_mbps": _intish(download),
        # MEASURED (a validator check) / REPORTED (the node's own scrape only) / None — what the
        # table's `~` marks, as a field
        "upload_source": upload_source,
        "download_source": download_source,
        "available_ports": _intish(s["Ports"]),
        "docker_in_docker": exe.docker_in_docker,
        "is_pareto": is_pareto,
        "max_cuda_version": exe.max_cuda_version,
        "tier": exe.tier,
        "link": exe.link,
        "nvlink": exe.nvlink,
        "p2p": exe.p2p,
        "interconnect": exe.interconnect,
        "machine_name": getattr(exe, "machine_name", None),
        # the ↓W mark as a field: true / false / null (unknown), and the watts behind it
        "gpu_power_limited": getattr(exe, "gpu_power_limited", None),
        "gpu_power_limit_w": getattr(exe, "gpu_power_limit_w", None),
        "gpu_power_limit_default_w": getattr(exe, "gpu_power_limit_default_w", None),
        # DAH-5995: the provider's notes from a fixed list, e.g. "May reboot occasionally"; null = the API sent none
        "provider_notes": getattr(exe, "provider_notes", None),
        # DAH-7294: the % mark as fields: a renter's first rental of the node pays this per GPU-hour for these hours
        "intro_price_per_gpu": getattr(exe, "intro_price_per_gpu", None),
        "intro_hours": getattr(exe, "intro_hours", None),
    }


def sort_executors(
    executors: List[ExecutorInfo],
    sort_by: Optional[str] = None,
    limit: Optional[int] = None,
    show_pareto: bool = True,
) -> tuple[List[ExecutorInfo], List[bool]]:
    """Sort and limit. Returns (sorted_executors, pareto_flags).

    The default is cheapest $/GPU·h first; the ★ marks the Pareto-optimal nodes
    wherever they land instead of pulling them above cheaper ones (DAH-3079).
    """
    if not executors:
        return [], []

    pareto_flags = calculate_pareto_frontier(executors) if show_pareto else [False] * len(executors)
    pairs = list(zip(executors, pareto_flags))
    sort_key = _sort_key_factory(sort_by or DEFAULT_SORT_KEY)
    pairs.sort(key=lambda x: sort_key(x[0]))

    if isinstance(limit, int) and limit > 0:
        pairs = pairs[:limit]

    return [e for e, _ in pairs], [p for _, p in pairs]


def split_rent_lines(executors: List[ExecutorInfo], count: int, sort_by: Optional[str], limit: Optional[int]) -> str:
    """One `lium up <id> -c <count>` line per larger node that rents `count` of its free GPUs. The full id: two nodes
    can share a HUID, and a command pasted later must not rent the other one."""
    shown, _ = sort_executors(executors, sort_by=sort_by, limit=limit or 10, show_pareto=False)
    lines = [f"No match with exactly {count} GPU{'s' if count != 1 else ''} free. These larger nodes rent {count}:"]
    lines += [
        f"  lium up {exe.id} -c {count}  # {exe.huid}, {_table_cfg(exe)}, ${(exe.price_per_gpu or 0) * count:.2f}/h, "
        f"{exe.tier or '—'}, {_country_name(exe.location)}"
        for exe in shown
    ]
    if len(shown) < len(executors):
        lines.append(f"  {len(executors) - len(shown)} more: --limit {len(executors)}")
    lines.append(f"Keep -c {count}: without it the rent takes every free GPU of the node.")
    return "\n".join(lines)


def build_executors_table(
    executors: List[ExecutorInfo],
    sort_by: Optional[str] = None,
    limit: Optional[int] = None,
    show_pareto: bool = True,
    width: Optional[int] = None,
) -> tuple[Table, List[ExecutorInfo], str, str]:
    """Build executors table, returns (table, sorted_executors, header, tip).

    ``width`` is the terminal width the table has to fit (see ``fit_columns``);
    ``None`` keeps every column.
    """

    if not executors:
        return None, [], "", ""

    headers, _ = fit_columns(width)

    sorted_executors, pareto_flags = sort_executors(
        executors, sort_by=sort_by, limit=limit, show_pareto=show_pareto
    )

    # Count Pareto-optimal in shown results
    pareto_count = sum(pareto_flags)

    # Build table
    table = Table(
        show_header=True,
        header_style="dim",
        box=None,
        pad_edge=False,
        expand=True,
        padding=(0, 1),
    )
    _add_table_columns(table, headers)

    # Add rows
    intro_lines: List[str] = []
    for idx, (exe, is_pareto) in enumerate(zip(sorted_executors, pareto_flags), 1):
        s = _specs_row(exe)

        # Format HUID with Pareto star
        huid = _mid_ellipsize(exe.huid)
        huid += " (DinD)" if exe.docker_in_docker else ""
        huid_display = f"{console.get_styled('★', 'success')} {console.get_styled(huid, 'id')}" if is_pareto else f"  {console.get_styled(huid, 'id')}"
        if power_limited(exe):
            huid_display += f" {console.get_styled(POWER_LIMITED_MARK, 'warning')}"
        intro = intro_line(idx, exe)
        if intro:
            huid_display += f" {console.get_styled(INTRO_MARK, 'success')}"
            intro_lines.append(intro)

        # Style download speed in yellow when below 100 Mbps (the slow-node line the backend draws)
        dl_val, _ = network_speed(exe, "download")
        dl_display = (
            console.get_styled(s["Download"], "warning")
            if dl_val is not None and dl_val < 100
            else s["Download"]
        )

        cuda_display = f"{exe.max_cuda_version:.1f}" if exe.max_cuda_version is not None else "-"

        cells = {
            "": str(idx),
            "Id": huid_display,
            "Config": _table_cfg(exe),
            "Link": _link_display(exe),
            "Tier": _tier_display(exe),
            "Max CUDA": cuda_display,
            "$/GPU·h": console.get_styled(_money(exe.price_per_gpu), 'success'),
            "Location": _country_name(exe.location),
            "VRAM (Gb)": s["VRAM"],
            "RAM (Gb)": s["RAM"],
            "CPUs": s["CPUs"],
            "Disk free (Gb)": s["Disk"],
            "Upload (Mbps)": s["Upload"],
            "Download (Mbps)": dl_display,
            "Ports": s["Ports"],
        }
        table.add_row(*(cells[h] for h in headers))

    header = format_header(len(sorted_executors), pareto_count, show_pareto)
    tip = format_tip(power_limited_rows=any(power_limited(exe) for exe in sorted_executors), intro_lines=intro_lines)

    return table, sorted_executors, header, tip


def build_gpu_types_table(executors: List[ExecutorInfo]) -> tuple[Table, List[ExecutorInfo], str, str]:
    """One row per GPU type, cheapest first. Returns (table, all nodes in order, header, tip).

    A row's # is its cheapest node's place among all nodes, the `index` of --format json, so a JSON listing
    in between never changes what `lium up <index>` rents."""
    ordered, _ = sort_executors(executors, show_pareto=False)
    nodes = Counter(exe.gpu_type for exe in ordered)
    cheapest: Dict[str, tuple[int, ExecutorInfo]] = {}
    for idx, exe in enumerate(ordered, 1):
        cheapest.setdefault(exe.gpu_type, (idx, exe))

    table = Table(show_header=True, header_style="dim", box=None, pad_edge=False, padding=(0, 1))
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    for name, justify in (("GPU", "left"), ("VRAM (Gb)", "right"), ("Nodes", "right"), ("From $/GPU·h", "right"),
                          ("Cheapest node", "left"), ("Tier", "left")):
        table.add_column(name, justify=justify, no_wrap=True)
    for idx, exe in cheapest.values():
        table.add_row(
            str(idx), console.get_styled(exe.gpu_type, "id"), _specs_row(exe)["VRAM"], str(nodes[exe.gpu_type]),
            console.get_styled(_money(exe.price_per_gpu), "success"), _table_cfg(exe), _tier_display(exe),
        )

    first = next(iter(cheapest))
    tip = "\n".join(
        f"{console.get_styled(command, 'success')}  {console.get_styled('# ' + what, 'dim')}"
        for command, what in (
            (f"lium ls --gpu {first}", f"every {first} node"),
            ("lium up <index>", f"rent that row's cheapest node, e.g. lium up {list(cheapest.values())[-1][0]}"),
            ("lium ls --sort price_gpu", "every node of every type"),
        )
    )
    return table, ordered, f"GPU types  ({len(cheapest)}, {len(ordered)} nodes)", tip
