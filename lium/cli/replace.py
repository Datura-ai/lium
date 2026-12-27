"""`lium replace`: the switch "Replace automatically" on a running pod."""

import json

import click

from lium.sdk import Lium
from lium.cli import ui
from lium.cli.utils import (
    CliFailure,
    EXIT_CONFIGURATION_ERROR,
    format_date,
    handle_errors,
    narrate_on_stderr_under_json,
    one_pod,
)


@click.command("replace")
@click.argument("target")
@click.option("--max-price", type=float, default=None, metavar="USD",
              help="Turn it on: the highest price per GPU-hour another machine may cost.")
@click.option("--off", is_flag=True, help="Turn it off.")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON")
@handle_errors
@narrate_on_stderr_under_json
def replace_command(target: str, max_price: float | None, off: bool, json_output: bool):
    """Start a pod on another machine by itself when its machine is lost.

    With --max-price, Lium rents the same GPUs elsewhere once the pod's machine
    has been silent for an hour, or as soon as its provider takes it back, and
    starts the pod there: same image, start command and SSH keys, with the last
    backup. You pay for the new pod from its start. If the old machine comes
    back, the old pod runs and is billed again for up to 12 hours after the new
    one started.

    Without an option it shows the setting. Deleting the pod, scheduling its end
    or attaching a volume turns it off. It needs a paid top-up and the personal
    workspace, and does not work with an attached volume: two pods could write
    to the same files.

    \b
    Examples:
      lium replace my-pod --max-price 3.50
      lium replace my-pod
      lium replace my-pod --off
    """
    if off and max_price is not None:
        raise CliFailure("invalid_arguments", "Pass --max-price USD or --off, not both", EXIT_CONFIGURATION_ERROR)
    lium = Lium()
    pod = one_pod(target, ui.load("Loading pods", lambda: lium.ps()), "replace")
    if off or max_price is not None:
        state = ui.load(f"Saving the setting of {pod.huid}", lambda: lium.set_automatic_replacement(pod, max_price))
    else:
        state = ui.load(f"Reading the setting of {pod.huid}", lambda: lium.automatic_replacement(pod))

    if json_output:
        click.echo(json.dumps(state, sort_keys=True))
        return
    limit, cost = state["max_price_per_gpu_hour"], state["price_per_gpu_hour"]
    costs = f" It costs ${cost:.2f} per GPU-hour now." if cost else ""
    if limit is None:
        ui.info(f"Replace automatically is off for {pod.huid}.{costs}")
        return
    ui.success(f"Replace automatically is on for {pod.huid}, up to ${limit:.2f} per GPU-hour.{costs}")
    if state["backup_completed_at"]:
        ui.info(f"A new pod gets the last backup ({format_date(state['backup_completed_at'])}) in {state['restore_path']}.")
    else:
        ui.warning(f"This pod has no backup, so a new one starts empty. Set one up: lium bk set {pod.huid} --path PATH")
