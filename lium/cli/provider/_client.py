"""Helper to build a ``ProviderClient`` from a Click context (M2)."""

from __future__ import annotations

from functools import partial

import click

from lium.cli.init.auth import SECOND_STEP_PROMPT, confirm_in_browser
from lium.cli.interactive import is_interactive
from lium.cli.second_factor import code_reader
from lium.provider.client import ProviderClient
from lium.provider.errors import ARG_INVALID, PORTAL_AUTH_TOTP_REQUIRED, ProviderAuthError, ProviderError


def build_client(
    ctx: click.Context, totp_code_stdin: bool = False, *, browser: bool = False, no_browser: bool = False
) -> ProviderClient:
    """Construct ``ProviderClient`` from the resolved opts in ``ctx.obj``; ``totp_code_stdin`` reads a code the portal
    asks for from stdin instead of a terminal."""
    opts = (ctx.obj or {}).get("provider_opts") or {}
    client = ProviderClient(
        coldkey=opts.get("coldkey"),
        hotkey=opts.get("hotkey"),
        portal_url=opts.get("portal_url"),
        account=opts.get("account"),
        api_token=opts.get("token"),
    )
    return attach_totp_code(client, totp_code_stdin, browser=browser, no_browser=no_browser)


def attach_totp_code(
    client: ProviderClient, from_stdin: bool = False, *, browser: bool = False, no_browser: bool = False
) -> ProviderClient:
    """An account with an authenticator app signs in with a code, read by the shared reader (DAH-8327): a hidden
    terminal prompt, or one stdin line per code with ``--totp-code-stdin``; never a command-line value.

    A command that needs two codes (`config set-email`: the sign-in, then the address) reads two, and the portal
    accepts each code once; a script whose stdin holds no further code gets the portal's refusal.

    ``browser`` (`portal login`, DAH-7580): the sign-in's second step can also be confirmed in a browser page —
    Enter at the prompt, no terminal and no code, or a passkey-only account. Other commands never wait on a page.
    ``no_browser``: that page is opened on another device with a match code instead of handing back to this machine.
    """
    if from_stdin or is_interactive():
        ask = code_reader(from_stdin)

        def step_up(*, sign_in: bool = False) -> str:
            prompt = SECOND_STEP_PROMPT if sign_in else "Authenticator code (or a recovery code)"
            try:
                code = ask(prompt, required=not sign_in)
            except click.UsageError as e:
                raise ProviderError(e.message, code=ARG_INVALID) from e
            if sign_in:
                return code or ""
            if not code:
                raise ProviderAuthError(
                    "this step needs another authenticator code: run it in a terminal to be asked, "
                    "or send it as the next stdin line with --totp-code-stdin",
                    code=PORTAL_AUTH_TOTP_REQUIRED,
                )
            return code

        client.totp_code = step_up
        if browser:
            client.sign_in_code = partial(step_up, sign_in=True)
    if browser:
        client.confirm_in_browser = partial(confirm_in_browser, no_browser=no_browser)
    return client


__all__ = ["attach_totp_code", "build_client"]
