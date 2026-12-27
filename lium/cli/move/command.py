"""Move command implementation."""

import json
import sys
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
    pod_indexes_allowed,
    pod_row,
)
from lium.cli.workspaces.context import show_workspace
from lium.sdk import Lium, LiumMoveInterruptedError, LiumRateLimitError
from lium.sdk.client import MOVE_CHANGED_HINTS
from lium.sdk.utils import generate_huid


@click.command("move")
@click.argument("target")
@click.option(
    "--to", "node", metavar="NODE",
    help="Use only this node (ID or HUID) among the 10 cheapest free nodes with the same GPUs. "
    "By default, Lium tries the cheapest and may switch countries if startup fails.",
)
@click.option("--empty", is_flag=True, help="Allow a move without a backup. Files outside attached volumes are lost.")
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
    backup there and requests deletion of the old pod, before the files are restored. The new
    pod can start before the old machine confirms it has stopped the old one: if it writes to an
    attached volume at startup, check that the old workload has stopped before you move. Works
    only while the pod's machine or its container runtime is down, or after a failed reboot.
    Moving ends any reserved term on this pod and may forfeit its deposit.

    \b
    Examples:
      lium move my-pod
      lium move my-pod --to cosmic-hawk-f2
      lium move my-pod --yes --json
    """
    lium = Lium()
    show_workspace(lium, acting=True, on_stderr=json_output)
    try:
        pods = ui.load("Loading pods", lambda: lium.ps())
    except LiumRateLimitError as e:
        e.hint = MOVE_CHANGED_HINTS["rate_limited"]  # not "retry": with --yes that accepts a price and backup unseen
        raise
    pod = one_pod(target, pods, "move", literal=True)
    # another 'lium ps' in this shell can renumber the rows, so even a pod named like the number may be the wrong one
    if yes and pod_indexes_allowed() and pod_row(target) is not None:
        raise CliFailure(
            "invalid_arguments", f"'{target}' can be a row number, which can change. Nothing was moved.",
            EXIT_CONFIGURATION_ERROR, hint="With --yes, pass the pod's full ID from 'lium ps --json'",
        )
    options = ui.load("Looking for machines", lambda: lium.move_targets(pod))
    machine = lium.pick_move_target(options["targets"], node)
    backup = options["backup_completed_at"]
    move_on_failed_start = node is None

    paused = ", billing paused now" if pod.billing_paused else ""
    old_price = f" (this pod: ${pod.executor.price_per_hour:.2f}/h{paused})" if pod.executor else ""
    place = ", ".join(filter(None, [machine.get("tier"), machine.get("country_code")]))
    ui.info(f"New machine: {generate_huid(machine['executor_id'])}, {machine['gpu_count']}x {machine['machine_name']}"
            + (f", {place}" if place else ""))
    ui.info(
        f"Price: ${machine['hourly_price']:.2f}/h{old_price}. "
        "The move accepts a price increase of up to $0.01 per GPU-hour."
    )
    if move_on_failed_start:
        ui.warning("If the pod fails to start, Lium may try another machine, possibly in another country. "
                   f"To use only this machine, pass --to {machine['executor_id']}")
    if backup:
        ui.info(
            f"Backup completed {format_date(backup)}. Local files outside the backup and later changes are lost."
        )
        ui.warning(
            "Lium requests deletion of the old pod before the files are restored. "
            "If the restore fails, the backup may be the only copy left."
        )
    else:
        ui.warning("Backup: none; the files of this pod are lost, except on an attached volume")
        if yes and not empty:
            raise CliFailure(
                "confirmation_required", f"{pod.huid} has no backup. Nothing was moved.",
                EXIT_CONFIGURATION_ERROR, hint="Re-run with --empty to accept losing files outside attached volumes",
            )

    ui.warning(
        "The old pod can still be running when the new one starts. If the new pod writes to an attached volume at startup, "
        "check that the old workload has stopped before you move. Otherwise, before writing to that volume, "
        f"wait for DELETED (user_initiated) in the output of\nlium describe {pod.id}\n"
        "If it shows undeploy_failed, or you rent the whole server without a container (bare metal), "
        "the stop was not confirmed: ask support before writing"
    )
    ui.warning("Moving ends any reserved term on this pod and may forfeit its deposit")
    if not yes:
        question = f"Move {pod.huid} and delete the old pod?"
        hint = "pass --yes to move without a prompt" if backup else "pass --yes --empty to move without a backup"
        if not ui.confirm(question, hint=hint, stderr=json_output):
            if json_output:
                raise CliFailure("cancelled", "Nothing moved: the question was answered with no", EXIT_GENERAL_ERROR)
            ui.warning("Nothing moved")
            return

    new = None
    try:
        with ui.loading(f"Moving {pod.huid}"):
            new = lium.move(
                pod, machine["executor_id"], allow_empty=empty or not backup,
                expected_price_per_gpu_hour=machine["price_per_gpu"], expected_backup_id=options["backup_id"],
                move_on_failed_start=move_on_failed_start,
            )
        if json_output:
            click.echo(json.dumps(new, sort_keys=True))
            return
        ui.success(f"Moved {pod.huid}: the new pod is {new['huid']}. 'lium ps' shows when it runs")
        if backup:
            ui.info(
                f"For the restore path and progress on the new pod, run\nlium bk restore-logs {new['id']}"
            )
    except (KeyboardInterrupt, OSError) as exc:  # OSError: a closed stdout or a full disk behind it
        if new is not None and isinstance(exc, OSError):
            sys.stdout = sys.stderr  # or Python flushes the old one at exit: another error and exit code after ours
        if isinstance(exc, LiumMoveInterruptedError):
            error = exc
        elif new is not None:  # while stopping the spinner or printing the result
            error = LiumMoveInterruptedError.after_confirmation(pod.id, new["id"], executor_id=machine["executor_id"])
        else:
            raise
        data = {"id": error.pod_id, "request_id": error.request_id} if error.pod_id else None
        raise CliFailure(error.code, str(error), EXIT_API_ERROR, data=data, hint=error.hint) from exc
