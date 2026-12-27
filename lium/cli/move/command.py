"""Move command implementation."""

import json
from typing import Optional

import click

from lium.cli import ui
from lium.cli.utils import (
    CliFailure,
    EXIT_API_ERROR,
    EXIT_CONFIGURATION_ERROR,
    EXIT_GENERAL_ERROR,
    format_date,
    handle_errors,
    json_output_requested,
    narrate_on_stderr_under_json,
    one_pod,
)
from lium.sdk import Lium, LiumMoveInterruptedError
from lium.sdk.utils import generate_huid


@click.command("move")
@click.argument("target")
@click.option(
    "--to", "node", metavar="NODE",
    help="Node to move to (id or name): one of the 10 cheapest free nodes with the same GPUs. "
    "Default: the cheapest one.",
)
@click.option("--empty", is_flag=True, help="Move the pod even if it has no backup; its files are lost.")
@click.option(
    "--yes", "-y", is_flag=True,
    help="Skip the confirmation prompt; required when stdin is not a terminal (scripts, pipes). "
    "Moving ends any reserved term on this pod and may forfeit its deposit.",
)
@click.option(
    "--json", "json_output", is_flag=True, callback=lambda ctx, param, value: value or json_output_requested(),
    help="Print the new pod as JSON. LIUM_OUTPUT=json does the same.",
)
@handle_errors
@narrate_on_stderr_under_json
def move_command(target: str, node: Optional[str], empty: bool, yes: bool, json_output: bool):
    """Move a pod from a dead machine to another one.

    Rents a machine with the same GPUs, template, name and SSH keys, restores the latest
    backup there and deletes the old pod. The old pod is deleted before the files are
    restored. Works only while the pod's machine or its container runtime is down, or after
    a failed reboot. Moving ends any reserved term on this pod and may forfeit its deposit.

    \b
    Examples:
      lium move my-pod
      lium move my-pod --to cosmic-hawk-f2
      lium move my-pod --yes --json
    """
    lium = Lium()
    pod = one_pod(target, ui.load("Loading pods", lambda: lium.ps()), "move")
    options = ui.load("Looking for machines", lambda: lium.move_targets(pod))
    machine = lium.pick_move_target(options["targets"], node)
    backup = options["backup_completed_at"]

    old_price = f" (now ${pod.executor.price_per_hour:.2f}/h)" if pod.executor else ""
    place = ", ".join(filter(None, [machine.get("tier"), machine.get("country_code")]))
    ui.info(f"New machine: {generate_huid(machine['executor_id'])}, {machine['gpu_count']}x {machine['machine_name']}"
            + (f", {place}" if place else ""))
    ui.info(f"Price: ${machine['hourly_price']:.2f}/h{old_price}")
    if backup:
        ui.info(f"Backup: made {format_date(backup)}; files changed after it are lost")
        ui.warning("The old pod is deleted before the files are restored; if that fails, they are only in the backup")
    else:
        ui.warning("Backup: none; the files of this pod are lost, except on an attached volume")
        if yes and not empty:
            raise CliFailure(
                "confirmation_required", f"{pod.huid} has no backup, so a move loses its files; nothing was moved",
                EXIT_CONFIGURATION_ERROR, hint="Re-run with --empty to move it without its files",
            )

    ui.warning("Moving ends any reserved term on this pod and may forfeit its deposit")
    if not yes:
        question = f"Move {pod.huid} there and delete the old pod?"
        hint = "pass --yes to move without a prompt" if backup else "pass --yes --empty to move without its files"
        if not ui.confirm(question, hint=hint, stderr=json_output):
            if json_output:
                raise CliFailure("cancelled", "Nothing moved: the question was answered with no", EXIT_GENERAL_ERROR)
            ui.warning("Nothing moved")
            return

    try:
        new = ui.load(f"Moving {pod.huid}", lambda: lium.move(
            pod, machine["executor_id"], allow_empty=empty or not backup,
            expected_price_per_gpu_hour=machine["price_per_gpu"], expected_backup_id=options["backup_id"],
            move_on_failed_start=node is None,
        ))
    except LiumMoveInterruptedError as e:
        data = {"id": e.pod_id, "request_id": e.request_id} if e.pod_id else None
        raise CliFailure(e.code, str(e), EXIT_API_ERROR, data=data, hint=e.hint) from e
    if json_output:
        click.echo(json.dumps(new, sort_keys=True))
        return
    ui.success(f"Moved {pod.huid}: the new pod is {new['huid']}. 'lium ps' shows when it runs")
    if backup:
        ui.info(f"The backup goes to {pod.default_restore_path}. Progress: lium bk restore-logs {new['huid']}")
