"""``lium provider portal {login,logout,whoami}`` -- portal session management."""

from __future__ import annotations

import os

import click

from lium.cli.provider._client import attach_totp_code, build_client
from lium.cli.provider._overrides import with_provider_overrides
from lium.cli.provider._render import (
    discord_incentive_warnings,
    emit_error,
    render,
)
from lium.cli.second_factor import totp_code_stdin_option
from lium.cli.settings import ConfigManager
from lium.provider.client import ProviderClient, discord_connected_from_profile
from lium.provider.errors import ARG_INVALID, PORTAL_AUTH_INVALID, ProviderError


@click.group("portal")
def portal_command() -> None:
    """Manage the lium-miner-portal JWT session for the configured hotkey."""


@portal_command.command("login", short_help="Exchange a hotkey signature for a JWT.")
@click.option(
    "--force",
    is_flag=True,
    help="Bypass the local token cache and re-authenticate.",
)
@totp_code_stdin_option
@click.option(
    "--no-browser",
    is_flag=True,
    help="Confirm that browser page on another device: print its link and a code to compare, "
    "instead of opening a browser on this machine.",
)
@click.option(
    "--email",
    default=None,
    help="Sign in to an account made with e-mail (no key). The password is read from "
    "LIUM_PROVIDER_PASSWORD or asked for.",
)
@click.option(
    "--token",
    "use_token",
    is_flag=True,
    help="Save a portal API token (lpk_..., Account settings > API tokens) for an account without a key, "
    "Google included. Asked for, not passed on the command line.",
)
@with_provider_overrides
@click.pass_context
def login(
    ctx: click.Context, force: bool, totp_code_stdin: bool, no_browser: bool, email: str | None, use_token: bool
) -> None:
    opts = (ctx.obj or {}).get("provider_opts") or {}
    if use_token and totp_code_stdin:
        ctx.exit(
            emit_error(
                ctx,
                ProviderError("Cannot combine --token with --totp-code-stdin.", code=ARG_INVALID),
            )
        )
    if use_token:
        _login_token(ctx, click.prompt("API token", hide_input=True).strip())
        return
    if email:
        _login_email(ctx, email, totp_code_stdin, no_browser)
        return
    if not opts.get("hotkey"):
        # a plain login is a hotkey login, also while an e-mail account or token is the active identity
        opts["hotkey"] = ConfigManager().get("provider.hotkey")
    if not opts.get("hotkey"):
        ctx.exit(
            emit_error(
                ctx,
                ProviderError(
                    "portal login requires --hotkey (or LIUM_PROVIDER_HOTKEY)",
                    code=ARG_INVALID,
                ),
            )
        )

    client = build_client(ctx, totp_code_stdin, browser=True, no_browser=no_browser)
    try:
        response = client.login(force=force)
    except ProviderError as e:
        ctx.exit(emit_error(ctx, e))
        return

    discord_connected: bool | None = None
    try:
        discord_connected = discord_connected_from_profile(client.whoami())
    except ProviderError:
        if response.provider.discord_id is not None:
            discord_connected = bool(response.provider.discord_id)
    ConfigManager().set("provider.active", "hotkey")  # later commands act on this hotkey again

    summary = f"logged in as provider_id={response.provider.id} (hotkey {response.provider.miner_hotkey})"
    render(
        ctx,
        {
            "provider_id": response.provider.id,
            "hotkey": response.provider.miner_hotkey,
            "token_present": bool(response.token),
            "discord_connected": discord_connected,
            "extra_incentive_eligible": discord_connected
            if discord_connected is not None
            else None,
        },
        summary=summary,
        warnings=discord_incentive_warnings(discord_connected),
    )


def _login_email(ctx: click.Context, email: str, totp_code_stdin: bool, no_browser: bool = False) -> None:
    password = os.environ.get("LIUM_PROVIDER_PASSWORD")
    if not password and totp_code_stdin:
        ctx.exit(
            emit_error(
                ctx,
                ProviderError(
                    "Set LIUM_PROVIDER_PASSWORD when using --email with --totp-code-stdin.",
                    code=ARG_INVALID,
                ),
            )
        )
    if not password:
        password = click.prompt("Password", hide_input=True)
    opts = (ctx.obj or {}).get("provider_opts") or {}
    # the account id is only known after sign-in; the e-mail is a placeholder until then
    client = attach_totp_code(
        ProviderClient(portal_url=opts.get("portal_url"), account=email), totp_code_stdin, browser=True,
        no_browser=no_browser,
    )
    try:
        response = client.login_email(email, password)
    except ProviderError as e:
        ctx.exit(emit_error(ctx, e))
        return
    # later provider commands without --hotkey use this account's cached session
    ConfigManager().set("provider.account", response.provider.miner_hotkey)
    # ... also when `provider.hotkey` is set: the account signed in to last is the one commands act on
    ConfigManager().set("provider.active", "account")
    render(
        ctx,
        {"provider_id": response.provider.id, "account": response.provider.miner_hotkey, "token_present": True},
        summary=f"logged in as provider_id={response.provider.id} ({email})",
    )


def _login_token(ctx: click.Context, token: str) -> None:
    opts = (ctx.obj or {}).get("provider_opts") or {}
    client = ProviderClient(portal_url=opts.get("portal_url"), api_token=token)
    try:
        me = client.whoami()  # proves the token before it is saved
    except ProviderError as e:
        ctx.exit(emit_error(ctx, e))
        return
    ConfigManager().set_in_section("provider", "token", token, token_origin=client.portal_origin, active="token")
    render(
        ctx,
        {"provider_id": me.get("provider_id") or me.get("id"), "account": me.get("miner_hotkey"), "token_present": True},
        summary=f"API token saved for account {me.get('miner_hotkey')}",
    )


@portal_command.command("logout", short_help="Drop the cached JWT for this hotkey.")
@with_provider_overrides
@click.pass_context
def logout(ctx: click.Context) -> None:
    opts = (ctx.obj or {}).get("provider_opts") or {}
    if not (opts.get("hotkey") or opts.get("account") or opts.get("token")):
        ctx.exit(
            emit_error(
                ctx,
                ProviderError(
                    "portal logout requires --hotkey (or LIUM_PROVIDER_HOTKEY), LIUM_PROVIDER_TOKEN or `portal login --email`",
                    code=ARG_INVALID,
                ),
            )
        )

    client = build_client(ctx)
    # Resolve ss58 before clearing so logout output matches the format used by
    # `login` (ss58 hotkey address rather than the bittensor wallet name).
    ss58: str | None
    try:
        ss58 = client.account or client.signer.ss58_address
    except Exception:
        ss58 = None
    try:
        client.logout()
    except ProviderError as e:
        ctx.exit(emit_error(ctx, e))
        return
    if client.api_token or client.account:
        cfg = ConfigManager()
        cfg.unset("provider.token" if client.api_token else "provider.account")  # an exported LIUM_PROVIDER_TOKEN stays set
        if client.api_token:
            cfg.unset("provider.token_origin")
        cfg.unset("provider.active")  # back to the configured hotkey, if any
    render(
        ctx,
        {"hotkey": ss58 or opts.get("hotkey")},
        summary="logged out (cache cleared)",
    )


@portal_command.command("whoami", short_help="Call /auth/me with the cached token.")
@with_provider_overrides
@click.pass_context
def whoami(ctx: click.Context) -> None:
    opts = (ctx.obj or {}).get("provider_opts") or {}
    if not (opts.get("hotkey") or opts.get("account") or opts.get("token")):
        ctx.exit(
            emit_error(
                ctx,
                ProviderError(
                    "portal whoami requires --hotkey (or LIUM_PROVIDER_HOTKEY), LIUM_PROVIDER_TOKEN or `portal login --email`",
                    code=ARG_INVALID,
                ),
            )
        )

    client = build_client(ctx)
    try:
        body = client.whoami()
    except ProviderError as e:
        if e.code == PORTAL_AUTH_INVALID and client._current_token() is None:
            # nothing was sent to reject: say so instead of "token rejected"
            e = ProviderError(
                "no portal session for this hotkey",
                code=PORTAL_AUTH_INVALID,
                hint="Log in with `lium provider portal login`.",
            )
        ctx.exit(emit_error(ctx, e))
        return
    # which identity provider commands act on: a hotkey, an API token or a signed-in e-mail account
    active = "hotkey" if client.hotkey else "token" if client.api_token else "account"
    body = {**body, "active_identity": active}
    render(ctx, body, summary=f"portal session active; commands act on {active} {client.hotkey or body.get('miner_hotkey')}")


__all__ = ["portal_command"]
