"""List (ls) command implementation."""

import json
from typing import Optional
import click

from lium.sdk import Lium
from lium.cli import ui
from lium.cli.utils import (
    SIGNUP_NUDGE,
    browsing_client,
    CliFailure,
    EXIT_CONFIGURATION_ERROR,
    console,
    handle_errors,
    resolve_output_format,
    store_executor_selection,
)
from lium.cli.completion import get_gpu_completions
from lium.cli.workspaces.context import show_workspace
from . import validation, display, filters as node_filters
from .actions import GetExecutorsAction


@click.command("ls", epilog="Use --format json for machine-readable output.")
@click.option("--gpu", "gpu_type", shell_complete=get_gpu_completions, help="Filter by GPU type, e.g. A100")
@click.option("--count", "gpu_count", type=int, help="Nodes with exactly this many GPUs free (e.g., 1, 8); if there are none, prints the commands that rent this many on a larger node")
@click.option("--min-cuda", "min_cuda_version", type=float, help="Minimum CUDA version, e.g. 12.4 (NVIDIA drivers are backward compatible)")
@click.option("--country", "countries", multiple=True, metavar="CODE|NAME", help="Only nodes in these countries (ISO code or name; repeatable or comma-separated)")
@click.option("--min-vram", "min_vram_gb", type=float, metavar="GB", help="Minimum memory per GPU in GB, e.g. 80")
@click.option("--max-price", "max_price", type=float, metavar="USD", help="Maximum price per GPU-hour, e.g. 2.50")
@click.option("--tier", type=click.Choice(["spot", "flex", "secure"]), help="Only spot (reclaimable), flex (may move to other GPUs of the same model and count) or secure nodes")
@click.option("--min-cpus", "min_cpus", type=int, help="Minimum CPU thread count, e.g. 32 (the CPUs column)")
@click.option(
    "--nvlink",
    is_flag=True,
    default=False,
    help="Only nodes whose GPUs are all joined by NVLink (Link column NV#). Nodes with no topology report yet are excluded.",
)
@click.option(
    "--min-download",
    "--min-ingress",
    "min_download_mbps",
    type=float,
    default=None,
    help="Minimum Download (Mbps) a node must report; nodes with no figure are excluded.",
)
@click.option(
    "--reliable",
    is_flag=True,
    default=False,
    help="Hide nodes whose rents often fail to start (2 or more failed starts in 7 days, at least 30% of the node's rents).",
)
@click.option("--lat", type=float, help="Latitude for distance filtering")
@click.option("--lon", type=float, help="Longitude for distance filtering")
@click.option("--max-distance", "max_distance", type=int, help="Maximum distance in miles from --lat/--lon")
@click.option(
    "--sort",
    "sort_by",
    type=click.Choice(display.SORT_KEYS + list(display.SORT_KEY_ALIASES)),
    default=None,
    help="Sort result by the chosen field (default: cheapest $/GPU·h first).",
)
@click.option("--limit", type=int, default=None, help="Limit number of rows shown.")
@click.option(
    "--format", "output_format",
    type=click.Choice(["table", "json"]),
    default="table",
    help="Output format. 'json' emits machine-readable JSON to stdout (suitable for piping to jq).",
)
@click.option("--json", "json_output", is_flag=True, hidden=True, help="Alias for --format json")
@handle_errors
def ls_command(
    gpu_type: Optional[str],
    gpu_count: Optional[int],
    lat: Optional[float],
    lon: Optional[float],
    max_distance: Optional[int],
    sort_by: Optional[str],
    limit: Optional[int],
    output_format: str,
    json_output: bool,
    min_cuda_version: Optional[float],
    countries: tuple,
    min_vram_gb: Optional[float],
    max_price: Optional[float],
    tier: Optional[str],
    min_cpus: Optional[int],
    nvlink: bool,
    min_download_mbps: Optional[float],
    reliable: bool,
):
    """List available GPU nodes.

    With no filter, sort or limit the table has one row per GPU type, and
    `lium up <index>` rents that type's cheapest node (# is its index among all nodes,
    as in --format json). Any filter, --sort or --limit
    lists the nodes themselves; --format json always does.

    Rows are cheapest $/GPU·h first; nodes without a price come last. ★ marks
    nodes no other node beats: a node more than 10% faster to download wins
    outright; at a similar download speed a node wins by being no worse, and
    better somewhere, on price, VRAM, RAM, disk, upload and US location (at the
    same price, bandwidth and US location count before the hardware specs). Nodes under 100 Mbps download are never ★.
    --sort picks another key.

    Link shows how the GPUs of a node are wired to each other (NV18 = NVLink with
    18 links, PCIe/SYS = PCIe only, worst class shown); it is "—" until Lium's node
    checks report it.

    Download and Upload (Mbps) are the platform's figures for the node: a VerifyX
    download or an average over the validator's cycles when it has one. A "~" in
    front marks a node with no such figure yet: the number is a single speed-test
    sample from the node. --sort download / --sort upload order by the figure shown.

    ↓W after a node's Id means a reduced GPU power limit: it is set below the
    card's default, so expect somewhat lower peak performance than the same GPU at
    full power. --format json carries it as gpu_power_limited (true / false / null
    when the platform cannot say) with gpu_power_limit_w and
    gpu_power_limit_default_w in watts.

    --tier spot also lists Secure nodes that their provider offers as Spot too, at the
    Spot price. Their Id ends in :spot, and `lium up <Id>` rents them as Spot.

    \b
    Examples:
      lium ls
      lium ls --gpu H100 --count 8
      lium ls --gpu H100 --country US,NL --max-price 2.50
      lium ls --min-vram 80 --min-cuda 12.8 --tier secure
      lium ls --gpu H100 --reliable
      lium ls --gpu A100 --format json | jq '.[0].huid'
    """
    output_format = resolve_output_format(output_format, json_output)

    _, error = validation.validate(
        limit, lat, lon, max_distance, min_cuda_version,
        min_vram_gb=min_vram_gb, max_price=max_price, min_cpus=min_cpus, min_download_mbps=min_download_mbps,
        gpu_count=gpu_count,
    )
    if error:
        raise CliFailure("invalid_arguments", error, EXIT_CONFIGURATION_ERROR)
    filters = node_filters.NodeFilters(
        countries=node_filters.parse_countries(countries),
        min_vram_gb=min_vram_gb,
        max_price_per_gpu_hour=max_price,
        tier=tier,
        gpu_count=gpu_count,
    )

    # Load data
    lium, anonymous = browsing_client(Lium)
    ctx = {
        "lium": lium,
        "gpu_type": gpu_type,
        "gpu_count": gpu_count,
        "lat": lat,
        "lon": lon,
        "max_distance": max_distance,
        "min_cuda_version": min_cuda_version,
        "min_cpus": min_cpus,
        "nvlink": nvlink,
        "min_download_mbps": min_download_mbps,
        "reliable": reliable,
    }

    action = GetExecutorsAction()
    if output_format == "json":
        result = action.execute(ctx)
    else:
        result = ui.load("Loading nodes", lambda: action.execute(ctx))

    executors = node_filters.apply(result.data["executors"], filters)

    # Check if empty
    if not executors:
        known = lium.unknown_gpu_type(gpu_type) if gpu_type and not result.data["executors"] else None
        if known is not None:
            raise CliFailure(
                "unknown_gpu_type",
                f"No GPU type matches '{gpu_type}'. Types on the marketplace: {', '.join(known)}",
                EXIT_CONFIGURATION_ERROR,
                data={"known_gpu_types": known},
                hint="Pass one of those types, e.g. lium ls --gpu RTX4090 (or just 4090)",
            )
        if output_format == "json":
            click.echo("[]")
        # Only as commands with -c: a node id or row number alone would rent, and bill, every free GPU
        if gpu_count:
            split = node_filters.apply(action.execute({**ctx, "include_split": True}).data["executors"], filters)
            if split:
                click.echo(display.split_rent_lines(split, gpu_count, sort_by, limit), err=output_format == "json")
                return
        if output_format == "json":
            return
        if filters.active and result.data["executors"]:
            ui.error(f"No nodes match {node_filters.describe(filters)}")
            ui.info(f"Tip: loosen a filter, or {ui.styled('lium ls --gpu ' + gpu_type if gpu_type else 'lium ls', 'success')} to see everything")
            return
        if nvlink or min_download_mbps is not None:
            wanted = [w for w in (
                "NVLink between every GPU pair" if nvlink else None,
                f"Download ≥ {min_download_mbps:g} Mbps" if min_download_mbps is not None else None,
                "rents that rarely fail to start" if reliable else None,
            ) if w]
            ui.error(f"No available node reports {' and '.join(wanted)}")
            # each filter's rule, as the help text states it: --nvlink needs a topology report; --min-download
            # judges the Download (Mbps) column
            rules = [r for r in (
                "--nvlink excludes nodes with no topology report yet" if nvlink else None,
                "--min-download judges the Download (Mbps) column" if min_download_mbps is not None else None,
                "--reliable hides nodes whose rents often fail to start" if reliable else None,
            ) if r]
            if nvlink:
                tail = f"Drop the filter and check on the pod: {ui.styled('nvidia-smi topo -m', 'success')}"
            else:
                tail = "Drop the filter or lower the floor"
            ui.info(f"{'; '.join(rules)}. {tail}")
            return
        server_filters = [flag for flag, on in (
            ("--count", gpu_count), ("--min-cuda", min_cuda_version), ("--min-cpus", min_cpus),
            ("--max-distance", max_distance), ("--reliable", reliable),
        ) if on]
        if server_filters:
            ui.error(f"No available node matches {', '.join(server_filters)}")
            ui.info(f"Tip: loosen a filter, or {ui.styled('lium ls', 'success')} to see everything")
            return
        if gpu_type:
            ui.error(f"All {gpu_type} GPUs are currently rented out")
            ui.info(f"Tip: {ui.styled('lium ls', 'success')}")
        else:
            ui.error("All GPUs are currently rented out")
            ui.info("Check back later or contact support if this persists")
        if anonymous:
            ui.dim(SIGNUP_NUDGE)
        else:
            show_workspace(lium)
        return


    if output_format == "json":
        sorted_executors, pareto_flags = display.sort_executors(
            executors, sort_by=sort_by, limit=limit
        )
        payload = [
            display.compact_executor(exe, is_pareto, idx)
            for idx, (exe, is_pareto) in enumerate(zip(sorted_executors, pareto_flags), 1)
        ]
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        store_executor_selection(sorted_executors)
        return

    # Build table: with no filter, sort or limit the listing opens with one row per GPU type
    options = click.get_current_context().params
    if any(value for name, value in options.items() if name not in ("output_format", "json_output")):
        table, sorted_executors, header, tip = display.build_executors_table(
            executors,
            sort_by=sort_by,
            limit=limit,
            width=console.width,
        )
        _, hidden = display.fit_columns(console.width)
    else:
        table, sorted_executors, header, tip = display.build_gpu_types_table(executors)
        hidden = []

    # Display
    ui.info(header)
    ui.print(table)
    if hidden:
        ui.dim(display.format_hidden_columns(hidden))
    ui.print("")
    ui.info(tip)
    if anonymous:
        ui.dim(SIGNUP_NUDGE)
    else:
        show_workspace(lium)

    # Store selection for index-based access in up command
    store_executor_selection(sorted_executors)
