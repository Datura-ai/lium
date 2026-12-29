"""Move command implementation."""

import json
import sys
from contextlib import nullcontext
from typing import Optional

import click
import requests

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
    sdk_error_failure,
)
from lium.cli.workspaces.context import lium_command, show_workspace
from lium.sdk import Lium, LiumError, LiumMoveInterruptedError, LiumRentOutcomeUnknownError
from lium.sdk.client import MOVE_APPROVAL_HINT, _reword_move_refusal
from lium.sdk.utils import generate_huid


def _no_answer(exc: requests.RequestException) -> CliFailure:
    """A look before the move got no answer."""
    return CliFailure("api_timeout", f"The API did not answer ({type(exc).__name__}). Nothing was moved", EXIT_API_ERROR)


@click.command("move")
@click.argument("target")
@click.option(
    "--to", "node", metavar="NODE",
    help="Use only this node (ID or HUID) among the 10 cheapest free nodes with the same GPUs. "
    "By default, Lium picks the cheapest.",
)
@click.option("--empty", is_flag=True, help="Allow a move without a backup. Files outside attached volumes are lost.")
@click.option(
    "--yes", "-y", is_flag=True,
    help="Skip the confirmation prompt; required when stdin is not a terminal (scripts, pipes). Needs the full pod ID. "
    "Moving ends any reserved term on this pod and may forfeit its deposit.",
)
@click.option(
    "--json", "json_output", is_flag=True, callback=lambda ctx, param, value: value or json_output_requested(),
    help="Print the new pod as JSON. LIUM_OUTPUT=json does the same.",
)
@handle_errors
@narrate_on_stderr_under_json
def move_command(target: str, node: Optional[str], empty: bool, yes: bool, json_output: bool):
    """Move a standalone pod to another machine.

    Cluster members: If the pod stopped for low balance, top up and reboot it during the disk grace
    period if the node still has enough free GPUs. Files on its local volume are kept, its other local
    files are gone.
    If a reboot failed but the node and its container runtime are up, use Reboot for the pod.
    Otherwise, use Replace node if available on the portal's cluster bar.

    Use this command when the machine or its container runtime is down, or after a failed reboot.
    If a standalone pod stopped for low balance, top up first. During the disk grace period you
    can then move it even if the machine is online and its GPUs are rented again.

    Rents a machine with the same GPUs, template, name and SSH keys, restores the latest
    backup there and requests deletion of the old pod, before the files are restored. The new
    pod can start before the old machine confirms it has stopped the old one: if it writes to an
    attached volume at startup, check that the old workload has stopped before you move.
    Moving ends any reserved term on this pod and may forfeit its deposit.

    A pod built from a Dockerfile has no template and cannot be moved, even if a machine and a backup
    are shown. Rent a new pod with 'lium up --dockerfile' and restore the saved backup there with
    'lium bk restore'. Keep the old pod until the restore has completed.

    \b
    Examples:
      lium move my-pod
      lium move my-pod --to cosmic-hawk-f2
      lium move 11111111-1111-4111-8111-111111111111 --yes --json
    """
    meta = click.get_current_context().meta
    meta["lium.repeat_hint"] = MOVE_APPROVAL_HINT  # a repeat with --yes would accept a price and backup unseen
    lium = Lium(source="cli")
    run = lium_command(lium)
    meta["lium.hint_command"] = run
    try:
        show_workspace(lium, acting=True, on_stderr=json_output)
        pods = lium.ps()
    except CliFailure as e:  # the saved key's workspace is unknown or another one
        e.hint = MOVE_APPROVAL_HINT
        raise
    except LiumError as e:
        _reword_move_refusal(e)
        raise
    except requests.RequestException as e:
        raise _no_answer(e) from e
    pod = one_pod(target, pods, "move", literal=True)
    # without a question only the ID will do: once a pod is gone, its row number, name or HUID can match another pod
    if yes and target.replace("-", "").lower() != pod.id.replace("-", "").lower():
        raise CliFailure(
            "invalid_arguments", f"With --yes, lium move takes only a full pod ID, not '{target}'. Nothing was moved.",
            EXIT_CONFIGURATION_ERROR, hint="'lium ps --json' shows the ID. Without --yes the question names the pod",
        )
    try:
        options = lium.move_targets(pod)
    except requests.RequestException as e:
        raise _no_answer(e) from e
    machine = lium.pick_move_target(options["targets"], node)
    backup = options["backup_completed_at"]

    paused = ", billing paused now" if pod.billing_paused else ""
    old_price = f" (this pod: ${pod.executor.price_per_hour:.2f}/h{paused})" if pod.executor else ""
    place = ", ".join(filter(None, [machine.get("tier"), machine.get("country_code")]))
    ui.info(f"New machine: {generate_huid(machine['executor_id'])}, {machine['gpu_count']}x {machine['machine_name']}"
            + (f", {place}" if place else ""))
    ui.info(
        f"Price: ${machine['hourly_price']:.2f}/h{old_price}. "
        "The move accepts a price increase of up to $0.01 per GPU-hour."
    )
    approval_hint = MOVE_APPROVAL_HINT
    if backup:
        ui.info(
            f"Backup {options['backup_id']}, completed {format_date(backup)}. Local files outside the backup and later changes are lost."
        )
        ui.warning(
            "Lium requests deletion of the old pod before the files are restored. "
            "If the restore fails, the backup may be the only copy left. Save its ID. "
            "To restore it, use a running pod in the original workspace and an API key with access to both the backup "
            "and the pod. To select another saved workspace key, set --workspace NAME after lium, replacing any already there. "
            "Set POD_ID to the destination pod's full ID and RESTORE_PATH to a new or empty directory "
            "inside the destination pod's local volume."
        )
        click.echo(
            f'{run} bk restore "$POD_ID" --id {options["backup_id"]} --to "$RESTORE_PATH"', err=json_output,
        )
    else:
        ui.warning("Backup: none; the files of this pod are lost, except on an attached volume")
        approval_hint += (
            ", including a move without a backup, before using --empty. "
            "Files outside attached volumes will be lost"
        )
        if yes and not empty:
            raise CliFailure(
                "confirmation_required", f"{pod.huid} has no backup. Nothing was moved.",
                EXIT_CONFIGURATION_ERROR, hint=approval_hint,
            )

    ui.warning(
        "The old pod can still be running when the new one starts. If the new pod writes to an attached volume at startup, "
        "check that the old workload has stopped before you move. Otherwise, before writing to that volume, run"
    )
    click.echo(f"{run} describe {pod.id} --json", err=json_output)  # not ui: Rich wraps long lines
    ui.warning(
        "until last_event.to_status is DELETED and last_event.reason is user_initiated. "
        "If history is unavailable (including pod_not_found), check with an account-wide read key "
        "in the original workspace or ask support before writing. "
        "If the reason is undeploy_failed, or you rent the whole server without a container (bare metal), "
        "the stop was not confirmed: ask support before writing"
    )
    ui.warning("Moving ends any reserved term on this pod and may forfeit its deposit")
    if not yes:
        question = f"Move {pod.huid} and delete the old pod?"
        hint = (
            f"after approval, scripts need the full pod ID ({pod.id}) and --yes" + ("" if backup else " --empty")
        )
        try:
            confirmed = ui.confirm(question, hint=hint, stderr=json_output)
        except CliFailure as exc:
            exc.hint = approval_hint
            raise
        finally:
            if json_output:
                click.echo(err=True)  # keep the next JSON error on its own line
        if not confirmed:
            if json_output:
                raise CliFailure("cancelled", "Nothing moved: the question was answered with no", EXIT_GENERAL_ERROR,
                                 hint=f"Stop here. For any later move: {approval_hint}")
            ui.warning("Nothing moved")
            return

    new = None
    try:
        with ui.loading(f"Moving {pod.huid}") if not json_output and sys.stdout.isatty() else nullcontext():
            new = lium.move(
                pod, machine["executor_id"], allow_empty=empty or not backup,
                expected_price_per_gpu_hour=machine["price_per_gpu"], expected_backup_id=options["backup_id"],
                expected_tier=machine.get("tier"),
            )
        if json_output:
            result = json.dumps(new, sort_keys=True)
        else:
            result = f"Moved {pod.huid}: the new pod is {new['id']} ({new['huid']}). '{run} ps' shows when it runs"
            result += f"\nTo remove the new pod later, run\n{run} rm --id {new['id']}"
            if backup:
                # Lium._request uses the workspace key (billing owner), not the member's session, for both calls.
                result += f"\nFor the restore path and progress on the new pod, run\n{run} bk restore-logs {new['id']}"
        click.echo(result)  # not ui: Rich ends the program without a word when stdout is closed
    except LiumRentOutcomeUnknownError as exc:
        if not exc.candidates:
            raise
        raise sdk_error_failure(exc, {"id": exc.candidates[0]}) from exc
    except (KeyboardInterrupt, OSError) as exc:  # OSError: a closed stdout or a full disk behind it
        if new is not None and isinstance(exc, OSError):
            sys.stdout = sys.stderr  # or Python flushes the old one at exit: another error and exit code after ours
        if isinstance(exc, LiumMoveInterruptedError):
            error = exc
        elif confirmed_move := lium._moves.get(pod.id):
            new_id, request_id = confirmed_move
            error = LiumMoveInterruptedError.after_confirmation(
                pod.id, new_id, executor_id=machine["executor_id"], request_id=request_id,
            )
        elif isinstance(exc, requests.RequestException):
            raise _no_answer(exc) from exc  # move()'s look before it sends the move
        else:
            raise
        data = {k: v for k, v in (("id", error.pod_id), ("request_id", error.request_id)) if v} or None
        raise CliFailure(error.code, str(error), EXIT_API_ERROR, data=data, hint=error.hint) from exc
