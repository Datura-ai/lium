"""Two-factor and recovery codes (DAH-8327): every command reads them here, never as a command-line value.

A code comes from a hidden terminal prompt, or with ``--totp-code-stdin`` from stdin, one line per code, in the order
the server asks (after the password line when ``--password-stdin`` reads one first). A code is accepted once, so a
command that needs two (a sign-in, then a key or a new address) reads two.
"""

import sys
from collections.abc import Callable

import click

from lium.cli.code_prompt import hidden_code
from lium.cli.interactive import is_interactive, stdin_is_terminal

totp_code_stdin_option = click.option(
    "--totp-code-stdin", "totp_code_stdin", is_flag=True,
    help="Read each two-factor code the server asks for (authenticator or recovery code) as one line of stdin "
         "instead of a hidden terminal prompt; stdin is read only when a code is asked for",
)


def code_reader(from_stdin: bool, *, distinguish_eof: bool = False) -> Callable[..., str | None]:
    """``ask(prompt)``: the next code, stripped: a line of stdin with ``from_stdin`` ('' at EOF by default), else a hidden
    terminal prompt ('' on Enter unless required); ``None`` when there is neither, so the caller says how to give one."""

    def ask(prompt: str, *, required: bool = False) -> str | None:
        if from_stdin:
            if stdin_is_terminal():
                raise click.UsageError("Redirect input for --totp-code-stdin or omit the flag to use the hidden prompt.")
            try:
                line = sys.stdin.readline() if sys.stdin else ""
            except (OSError, ValueError):
                # UnicodeError is a ValueError. Never include the stream's contents in the error.
                raise click.UsageError("Could not read --totp-code-stdin. Redirect readable text input.") from None
            # Signup accepts a blank line as an explicit request for browser confirmation.
            if distinguish_eof and line == "":
                return None
            return line.strip()
        if not is_interactive():
            return None
        return hidden_code(prompt, required=required).strip()

    return ask


__all__ = ["code_reader", "totp_code_stdin_option"]
