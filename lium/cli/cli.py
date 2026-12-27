"""Main CLI entry point for Lium."""

import click
import os
import sys
import warnings
from typing import Optional
from importlib import import_module
from importlib.metadata import version, PackageNotFoundError
from lium.__about__ import __version__ as fallback_version
from .themed_console import ThemedConsole
from .init.command import init_command
from .signup import signup_command
from .ls import ls_command
from .templates import templates_command
from .up import up_command
from .ps import ps_command
from .describe import describe_command
from .commands.exec import exec_command
from .ssh.command import ssh_command
from .rm import rm_command
from .logs import logs_command
from .reboot import reboot_command
from .reset_gpu import reset_gpu_command
from .gpu_clocks import gpu_clocks_command
from .replace import replace_command
from .scp.command import scp_command
from .rsync import rsync_command
from .whoami import whoami_command
from .cp import cp_command
from .spend import spend_command
from .job import job_command
from .record import record_command
from .quote import quote_command
from .completion_command import completion_command
from .theme import theme_command

# from .commands.compose import compose_command  # Disabled for beta.1
from .config import config_command

# from .commands.image import image_command  # Disabled for beta.1
from .balance import balance_command
from .request import request_command
from .audit import audit_command
from .fund import fund_command
from .topup import topup_command
from .transfer import transfer_command
from .gpu_splitting import gpu_splitting_command
from .bk import bk_command
from .mine import mine_command
from .volumes import volumes_command
from .clusters import clusters_command
from .ssh_keys import ssh_keys_command
from .schedules import schedules_command
from .update.command import update_command
from .port_forward import port_forward_command
from .workspaces import workspaces_command
from .keys import keys_command
from .billing import billing_command
from .plugins import load_plugins
from .self_update import maybe_perform_startup_update
from . import telemetry


def get_version():
    """Get version from package metadata."""
    try:
        return version("lium.io")
    except PackageNotFoundError:
        return os.environ.get("LIUM_BUILD_VERSION", fallback_version)


# Command groups imported the first time they are invoked (or listed by --help/completion). The
# provider group and the package behind it — pydantic models, JWT, the portal client — are a fifth of
# the CLI's import time warm (89 of 440 ms on a pod) and 40 % cold (281 of 696 ms on a fresh box);
# `lium ls`/`ps`/`up` never touch it (DAH-3053).
LAZY_COMMANDS = {"provider": "lium.cli.provider:provider_command", "mcp": "lium.cli.mcp:mcp_command"}


class LazyGroup(click.Group):
    def list_commands(self, ctx):
        return sorted(set(super().list_commands(ctx)) | set(LAZY_COMMANDS))

    def get_command(self, ctx, cmd_name):
        if cmd_name in LAZY_COMMANDS and cmd_name not in self.commands:
            module, attr = LAZY_COMMANDS[cmd_name].split(":")
            self.add_command(getattr(import_module(module), attr), cmd_name)
        return super().get_command(ctx, cmd_name)


@click.group(cls=LazyGroup, invoke_without_command=True)
@click.version_option(version=get_version(), prog_name="lium")
@click.option(
    "--workspace", "-w", "workspace", default=None, envvar="LIUM_WORKSPACE", metavar="NAME",
    help="Run in this workspace: uses the API key saved for it (lium keys create --workspace NAME --save).",
)
@click.pass_context
def cli(ctx, workspace):
    """Lium CLI - Unix-style GPU pod management.

    A clean, Unix-style command-line interface for managing GPU pods.
    Run individual commands or use 'lium --help' to see all available commands.
    """
    # Make ThemedConsole available to all commands via context
    ctx.ensure_object(dict)
    ctx.obj["console"] = ThemedConsole()
    if workspace:
        # every command builds its own Lium(); Config.load reads the choice from here
        os.environ["LIUM_WORKSPACE"] = workspace

    # opt-in crash reporting (LIUM_TELEMETRY=1 / telemetry.enabled) — a no-op for everyone else
    telemetry.init(f"lium {ctx.invoked_subcommand}" if ctx.invoked_subcommand else None, get_version())

    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


# Register core commands
cli.add_command(signup_command)
cli.add_command(init_command)
cli.add_command(ls_command)
cli.add_command(templates_command)
cli.add_command(up_command)
cli.add_command(ps_command)
cli.add_command(describe_command)
cli.add_command(exec_command)
cli.add_command(ssh_command)
cli.add_command(rm_command)
cli.add_command(logs_command)
cli.add_command(reboot_command)
cli.add_command(reset_gpu_command)
cli.add_command(gpu_clocks_command)
cli.add_command(replace_command)
cli.add_command(scp_command)
cli.add_command(rsync_command)
cli.add_command(whoami_command)
cli.add_command(cp_command)
cli.add_command(spend_command)
cli.add_command(job_command)
cli.add_command(record_command)
cli.add_command(quote_command)
cli.add_command(completion_command)
cli.add_command(theme_command)
cli.add_command(config_command)
# cli.add_command(image_command)  # Disabled for beta.1
cli.add_command(balance_command)
cli.add_command(request_command)
cli.add_command(audit_command)
cli.add_command(fund_command)
cli.add_command(topup_command)
cli.add_command(transfer_command)
cli.add_command(gpu_splitting_command)
cli.add_command(bk_command, name="bk")
cli.add_command(mine_command)
cli.add_command(volumes_command)
cli.add_command(clusters_command, name="clusters")
cli.add_command(ssh_keys_command, name="ssh-keys")
cli.add_command(schedules_command, name="schedules")
cli.add_command(update_command)
cli.add_command(port_forward_command)
cli.add_command(workspaces_command)
cli.add_command(keys_command)
cli.add_command(billing_command)

# Add compose placeholder (will be overridden if plugin is installed)
# cli.add_command(compose_command)  # Disabled for beta.1

# Load any installed plugins
# Plugins can override existing commands or add new ones
load_plugins(cli)


def invoked_subcommand(argv: list) -> Optional[str]:
    """The subcommand name in argv, past the group's own `-w NAME` / `-wNAME` / `--workspace NAME` / `--workspace=NAME`."""
    args = iter(argv[1:])
    for arg in args:
        if arg in ("-w", "--workspace"):
            next(args, None)
        elif arg.startswith(("--workspace=", "-w")):
            continue
        else:
            return arg
    return None


def quiet_host_key_pin_notices() -> None:
    """Drop the SDK's first-connection pin notices, which reach a CLI user as raw ``UserWarning`` tracebacks.

    A changed key still fails loudly (LiumHostKeyError). Under LIUM_SSH_INSECURE=1 ssh's
    "Permanently added" line is the notice that verification is off, so it stays.
    """
    from lium.sdk.client import ssh_insecure

    warnings.filterwarnings("ignore", message=r"Pinning \S+ host key ", category=UserWarning)
    if not ssh_insecure():
        warnings.filterwarnings("ignore", message=r"(Warning: )?Permanently added ", category=UserWarning)


def main():
    """Main entry point for the CLI."""
    from lium.sdk import net

    net.install()  # race IPv4/IPv6 connects: a dead IPv6 route must not stall every call
    quiet_host_key_pin_notices()
    if not os.environ.get("_LIUM_COMPLETE"):
        maybe_perform_startup_update()
        # `lium completion ...` manages the rc file itself: the silent install must not run first,
        # or `lium completion bash >> ~/.bashrc` on a fresh install would write the line twice.
        if invoked_subcommand(sys.argv) != "completion":
            from .completion import ensure_completion

            ensure_completion()

    cli()


if __name__ == "__main__":
    main()
