"""``lium provider`` Click group + global options + persona gate (A4).

Subcommands:

- ``lium provider portal {login,logout,whoami}`` -- portal session management.
- ``lium provider status`` -- aggregated provider snapshot.
- ``lium provider node {list,get,add,rm,update-price,update-gpu,set-tier,
  min-gpu,pods,machine-requests,notice-period,notify-added}``
  -- node lifecycle on the portal.
- ``lium provider config {show,opt-in,opt-out,set-email,set-subscriptions}``
  -- portal-account configuration. ``opt-in/opt-out`` toggles the lium.io
  central miner server.
- ``lium provider sync {from-miner-server,to-miner-server}`` -- batch sync
  between the portal and the central miner.
- ``lium provider {billing,machine-request,machine}``
  -- read-only history queries.

Hotkey registration on SN51 is handled directly by ``btcli subnet register``;
the CLI persists ``--coldkey``/``--hotkey`` via ``lium config set
provider.coldkey ...`` / ``provider.hotkey ...`` so subsequent commands inherit
them without re-prompting.
"""

from __future__ import annotations

import click

from lium.cli.provider.config import config_command
from lium.cli.provider.node import node_command
from lium.cli.provider.portal import portal_command
from lium.cli.provider.queries import (
    billing_command,
    machine_command,
    machine_request_command,
)
from lium.cli.provider.status import status_command
from lium.cli.provider.sync import sync_command
from lium.cli.utils import json_output_requested


@click.group("provider")
@click.option(
    "--coldkey",
    "-w",
    "coldkey",
    envvar="LIUM_PROVIDER_COLDKEY",
    help="Bittensor coldkey (wallet) name. Falls back to LIUM_PROVIDER_COLDKEY "
    "and then `provider.coldkey` in ~/.lium/config.ini.",
)
@click.option(
    "--hotkey",
    "-k",
    "hotkey",
    envvar="LIUM_PROVIDER_HOTKEY",
    help="Bittensor hotkey name on the coldkey. Falls back to LIUM_PROVIDER_HOTKEY "
    "and then `provider.hotkey` in ~/.lium/config.ini, unless the latest `portal login` "
    "was --email or --token: commands then act on that account.",
)
@click.option(
    "--portal-url",
    "portal_url",
    envvar="LIUM_PORTAL_URL",
    help="Override the lium-miner-portal base URL (default: production).",
)
@click.option(
    "--json",
    "json_mode",
    is_flag=True,
    help="Emit machine-readable JSON output (one envelope per command). LIUM_OUTPUT=json does the same.",
)
@click.option(
    "--debug",
    "debug",
    is_flag=True,
    help="Include error context in stderr; verbose logging.",
)
@click.option(
    "--yes",
    "-y",
    "yes_flag",
    is_flag=True,
    help="Auto-confirm the persona gate for spend-affecting subcommands.",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Send no portal write: print what the command would send and exit 0.",
)
@click.pass_context
def provider_command(
    ctx: click.Context,
    coldkey: str | None,
    hotkey: str | None,
    portal_url: str | None,
    json_mode: bool,
    debug: bool,
    yes_flag: bool,
    dry_run: bool,
) -> None:
    """Provider-side commands.

    ``lium mine`` sets up a node on this host; ``lium provider ...`` manages
    the portal account: session, nodes, prices, sync and billing. Hotkey
    registration on SN51 itself is done directly with ``btcli subnet
    register``.
    """
    ctx.ensure_object(dict)
    ctx.obj["provider_opts"] = {
        "coldkey": coldkey,
        "hotkey": hotkey,
        "portal_url": portal_url,
        "json": json_mode or json_output_requested(),
        "debug": debug,
        "yes": yes_flag,
        "dry_run": dry_run,
    }

    # Persona gate is invoked from each spend-affecting subcommand instead of
    # here -- otherwise ``lium provider <subcmd> --help`` would prompt before
    # Click could short-circuit on the help flag.


provider_command.add_command(portal_command, name="portal")
provider_command.add_command(status_command, name="status")
provider_command.add_command(node_command, name="node")
provider_command.add_command(config_command, name="config")
provider_command.add_command(sync_command, name="sync")
provider_command.add_command(billing_command, name="billing")
provider_command.add_command(machine_request_command, name="machine-request")
provider_command.add_command(machine_command, name="machine")


__all__ = ["provider_command"]
