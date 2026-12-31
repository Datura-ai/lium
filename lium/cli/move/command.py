"""Move command implementation."""

import json
from typing import Optional

import click
import requests

from lium.cli import ui
from lium.cli.utils import (
    CliFailure,
    EXIT_API_ERROR,
    EXIT_CONFIGURATION_ERROR,
    format_date,
    handle_errors,
    narrate_on_stderr_under_json,
    one_pod,
)
from lium.sdk import Lium
from lium.sdk.utils import generate_huid


@click.command("move")
@click.argument("target")
@click.option("--to", "node", metavar="NODE", help="Node ID or HUID, one of the 10 cheapest free ones. Default: the cheapest.")
@click.option("--empty", is_flag=True, help="With --yes: move a pod that has no backup. Its files are lost.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt and accept the machine's price")
@click.option("--json", "json_output", is_flag=True, help="Print the new pod as JSON")
@handle_errors
@narrate_on_stderr_under_json
def move_command(target: str, node: Optional[str], empty: bool, yes: bool, json_output: bool):
    """Move a pod whose machine is down to another machine.

    Works when the machine or its container runtime is down, after a failed reboot, and for a pod
    that was stopped for low balance (top up first).

    Rents a machine with the same GPUs, template, name and SSH keys, restores the pod's latest
    backup there into the folder 'restored' of its volume, and deletes the old pod.

    \b
    Examples:
      lium move my-pod
      lium move my-pod --to cosmic-hawk-f2
      lium move my-pod --yes --json
    """
    lium = Lium(source="cli")
    pod = one_pod(target, ui.load("Loading pods", lambda: lium.ps()), "move")
    options = lium.move_targets(pod)
    if "backup_id" not in options:
        raise CliFailure("lium_error", "The API did not say which backup a move restores. Nothing was moved",
                         EXIT_API_ERROR, hint="Try again later")
    free = sorted(options["targets"], key=lambda t: t["price_per_gpu"])
    machine = next((t for t in free if node in (None, t["executor_id"], generate_huid(t["executor_id"]))), None)
    if machine is None:
        reason = f"'{node}' is not among the cheapest free machines" if free else "No free machine"
        raise CliFailure("no_move_target", f"{reason} with the pod's GPUs. Nothing was moved", EXIT_API_ERROR,
                         hint="Leave --to out for the cheapest one" if free else "Try again later, or rent other GPUs with 'lium up'")

    backup = options["backup_completed_at"]
    ui.info(f"New machine: {generate_huid(machine['executor_id'])}, {machine['gpu_count']}x {machine['machine_name']}, "
            f"${machine['hourly_price']:.2f}/h")
    if backup:
        ui.info(f"Backup of {format_date(backup)} is restored. Files outside it and later changes are lost")
    else:
        ui.warning("This pod has no backup: its files are lost, except on an attached volume")
        if yes and not empty:
            raise CliFailure("confirmation_required", f"{pod.huid} has no backup. Nothing was moved",
                             EXIT_CONFIGURATION_ERROR, hint="Add --empty to lose its files")
    ui.warning("A reserved term on this pod ends with the move and its deposit may be lost")
    hint = "pass --yes to move without a prompt" + ("" if backup else ", with --empty")
    if not yes and not ui.confirm(f"Move {pod.huid} and delete the old pod?", hint=hint, stderr=json_output):
        ui.warning("Nothing moved")
        return

    try:
        with ui.loading(f"Moving {pod.huid}"):
            new = lium.move(pod, machine["executor_id"], backup_id=options["backup_id"],
                            expected_price_per_gpu_hour=machine["price_per_gpu"], allow_empty=not backup)
    except (requests.ConnectionError, requests.Timeout) as e:
        raise CliFailure(
            "api_timeout", f"The API did not confirm the move ({type(e).__name__}); it may have gone through", EXIT_API_ERROR,
            hint="'lium ps' shows the new pod under the same name. Old pod still there: run the same command again, "
                 "a repeated move never rents a second pod",
        ) from e
    huid = generate_huid(new["id"])
    if json_output:
        click.echo(json.dumps({
            "id": new["id"], "huid": huid, "name": new.get("pod_name"), "status": new.get("status"),
            "executor_id": new.get("executor_id"),
        }))
    else:
        ui.success(f"Moved {pod.huid}: the new pod is {huid}. 'lium ps' shows when it runs")
