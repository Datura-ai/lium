"""Two-factor and recovery codes (DAH-8327): every command reads them here, never as a command-line value.

A code comes from a hidden terminal prompt, or with ``--totp-code-stdin`` from stdin, one line per code, in the order
the server asks (after the password line when ``--password-stdin`` reads one first). A code is accepted once, so a
command that needs two (a sign-in, then a key or a new address) reads two.
"""

import sys
from collections.abc import Callable

import click

from lium.cli.interactive import is_interactive, stdin_is_terminal

CODE_PROMPT = "Two-factor code (authenticator app or recovery code)"

totp_code_stdin_option = click.option(
    "--totp-code-stdin", "totp_code_stdin", is_flag=True,
    help="Read each two-factor code the server asks for (authenticator or recovery code) as one line of stdin "
         "instead of a hidden terminal prompt; stdin is read only when a code is asked for",
)


def code_reader(from_stdin: bool) -> Callable[..., str | None]:
    """``ask(prompt)``: the next code, stripped: a line of stdin with ``from_stdin`` ('' at its end), else a hidden
    terminal prompt ('' on Enter); ``None`` when there is neither, so the caller says how to give one."""

    def ask(prompt: str = CODE_PROMPT) -> str | None:
        if from_stdin:
            if stdin_is_terminal():
                raise click.UsageError("Redirect input for --totp-code-stdin or omit the flag to use the hidden prompt.")
            return sys.stdin.readline().strip() if sys.stdin else ""
        if not is_interactive():
            return None
        return click.prompt(prompt, default="", show_default=False, hide_input=True, err=True).strip()

    return ask


__all__ = ["CODE_PROMPT", "code_reader", "totp_code_stdin_option"]
