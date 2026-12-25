"""Reset-gpu command implementation."""

import json

import click

from lium.sdk import GpuResetOutcome, Lium, LiumError, LiumGpuOperationError, LiumServerError
from lium.cli import ui
from lium.cli.utils import (
    CliFailure,
    handle_errors,
    narrate_on_stderr_under_json,
    one_pod,
    sdk_error_failure,
)


@click.command("reset-gpu")
@click.argument("target")
@click.option(
    "--gpu", "gpus", multiple=True, type=click.IntRange(min=0), metavar="N",
    help="Pod GPU index as nvidia-smi shows it inside the pod; repeat for more. Default: all of the pod's GPUs.",
)
@click.option(
    "--yes", "-y", is_flag=True,
    help="Skip the confirmation prompt; required when stdin is not a terminal (scripts, pipes).",
)
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON")
@handle_errors
@narrate_on_stderr_under_json
def reset_gpu_command(target: str, gpus: tuple[int, ...], yes: bool, json_output: bool):
    """Reset a pod's hung GPUs without recreating the pod.

    Stops every process in the pod (even when one GPU is named), resets the GPUs and
    starts the pod again. Files are kept.

    \b
    Examples:
      lium reset-gpu my-pod
      lium reset-gpu my-pod --gpu 0 --gpu 2
      lium reset-gpu my-pod --yes --json
    """
    lium = Lium()
    pod = one_pod(target, ui.load("Loading pods", lambda: lium.ps()), "reset-gpu")

    which = f"GPU {', '.join(map(str, gpus))}" if gpus else "all GPUs"
    if not yes:
        question = f"Reset {which} of {pod.huid}? This stops all processes in it; files are kept."
        if not ui.confirm(question, hint="pass --yes to reset without a prompt", stderr=json_output):
            ui.warning("Nothing reset")
            return

    doing = f"Resetting {which} of {pod.huid} (takes 1-2 min)"
    try:
        with ui.loading(doing) as status:
            result = lium.reset_gpu(
                pod, list(gpus) or None,
                on_progress=lambda elapsed: status.update(ui.styled(f"{doing}... {elapsed:.0f}s", "info")),
            )
    except LiumServerError as e:
        if e.code != "gpu_reset_timeout":
            raise
        # the reset was sent and its end is unknown: a "Retry" could start a second reset
        failure = sdk_error_failure(e)
        failure.hint = (f"The reset may still be running. In a minute check the GPUs with "
                        f"'lium exec {pod.huid} nvidia-smi' before you reset again")
        raise failure
    except LiumGpuOperationError as e:
        # the reset ran and a GPU failed: show which, then fail with the API's code and every GPU's outcome
        if not json_output:
            _print_gpu_reset_table(e.gpus)
            if e.container_restarted is False:
                ui.warning(f"The reset did not start the container of {pod.huid} again, "
                           "even if 'lium ps' still shows it running.")
        data = {"container_restarted": e.container_restarted, "gpus": [g.to_dict() for g in e.gpus]}
        raise _refusal(pod, e, data)
    except LiumError as e:
        # a refusal before the stop (no GPU results): still name the node its hint says to avoid
        if e.code not in _AVOID_THIS_NODE:
            raise
        raise _refusal(pod, e)

    if json_output:
        click.echo(json.dumps(result.to_dict(), sort_keys=True))
    else:
        _print_gpu_reset_table(result.gpus)
        ui.success(f"GPU reset done for {pod.huid}")


# codes whose hint sends the renter to another node: on a split host 'lium ls' still lists this one (it shows
# node names, 'lium ps' shows pod names), so the failure names it
_AVOID_THIS_NODE = {"gpu_in_use_outside_pod", "reset_not_supported", "container_not_restarted"}


def _refusal(pod, error: LiumError, data: dict | None = None) -> CliFailure:
    failure = sdk_error_failure(error, {**(data or {}), **_node_data(pod, error)}, note=_node_note(pod, error))
    # the node's words for a hung reset: a retry or a reboot would run beside it
    if "GPU reset still runs" in str(error):
        failure.hint = ("Wait for the GPU reset to finish; do not reset again or reboot the pod while it runs. "
                        "If the pod stays down, contact support with the pod name")
    return failure


def _node_data(pod, error: LiumError) -> dict:
    if error.code not in _AVOID_THIS_NODE or pod.executor is None:
        return {}
    return {"node": {"id": pod.executor.id, "huid": pod.executor.huid}}


def _node_note(pod, error: LiumError) -> str:
    node = _node_data(pod, error).get("node")
    return f" The pod is on node {node['huid']} ({node['id']})." if node else ""


def _print_gpu_reset_table(gpus: list[GpuResetOutcome]) -> None:
    ui.table(["GPU", "UUID", "Result", "Detail"], [[str(g.index), g.uuid, g.result, g.detail or ""] for g in gpus])
