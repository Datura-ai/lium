"""`lium request`: ask providers for a GPU type that is sold out."""

import json

import click

from lium.sdk import Lium
from lium.cli import ui
from lium.cli.utils import handle_errors

UTC_TIME = click.DateTime(formats=["%Y-%m-%d", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"])


@click.command("request")
@click.argument("gpu")
@click.option("--count", "-n", type=int, default=None, help="GPUs wanted on one node.")
@click.option(
    "--tier",
    type=click.Choice(["secure", "flex", "spot", "any"]),
    default="any",
    show_default=True,
    help="Only nodes of this tier. With any, --auto-rent takes the cheapest, which can be a Spot node its provider can take back.",
)
@click.option("--auto-rent", is_flag=True, help="Rent a matching node as soon as one lists, cheapest first.")
@click.option("--max-price", type=float, default=None, help="Auto-rent: highest USD per GPU-hour.")
@click.option("--hours", type=click.IntRange(1, 720), default=None, help="Auto-rent: stop the pod after this many hours (default: it runs until you delete it).")
@click.option("--template", "-t", "template", default=None, help="Auto-rent: template ID, HUID or name (default: one that fits the node).")
@click.option("--start-after", type=UTC_TIME, default=None, help="Earliest start, UTC (YYYY-MM-DD[THH:MM]).")
@click.option("--start-before", type=UTC_TIME, default=None, help="Latest start, a future UTC time (YYYY-MM-DD[THH:MM]).")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON")
@handle_errors
def request_command(gpu: str, count, tier, auto_rent, max_price, hours, template, start_after, start_before, json_output):
    """Ask providers for a GPU type that is sold out.

    The providers who list that GPU type may be notified, and the request shows
    on https://lium.io/machine-requests. A short type (B300) asks for every
    model it names.

    With --auto-rent, Lium rents the cheapest node that matches within the
    window at or below --max-price, for --hours, with your configured SSH keys.
    A node where your rental failed to start in the last 24 hours comes last.
    It needs --count, --max-price and a paid top-up. With --hours, your balance
    must cover the whole run. Without it, one hour is enough, and the pod runs
    until you delete it or your balance runs out. Without -t, Lium picks a
    template that fits the node's GPU and driver.

    \b
    Examples:
      lium request B300 -n 8
      lium request H200 --json
      lium request B200 -n 8 --auto-rent --max-price 4.5 --hours 24 -t pytorch --start-before YYYY-MM-DDTHH:MM
      lium request B300 -n 8 --tier secure --auto-rent --max-price 8.5 --hours 24
    """
    if auto_rent:
        missing = [flag for flag, value in (("--count", count), ("--max-price", max_price)) if not value]
        if missing:
            raise click.UsageError(f"--auto-rent needs {', '.join(missing)}")
    answer = Lium().request_machine(
        gpu,
        count,
        tier=None if tier == "any" else tier,
        auto_rent=auto_rent,
        max_price_per_gpu_hour=max_price,
        hours=hours,
        template_id=template,
        start_after=start_after,
        start_before=start_before,
    )
    if json_output:
        click.echo(json.dumps(answer, sort_keys=True))
        return
    ui.success(answer.get("confirmation") or f"Request sent to {answer.get('provider_notified_count') or 0} providers.")
    if auto_rent and not hours:
        ui.info("No --hours given: once it starts, the pod bills until you delete it or your balance runs out.")
