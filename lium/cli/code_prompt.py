"""Shared terminal input for authenticator and recovery codes."""

import getpass
import warnings

import click


def hidden_code(prompt: str) -> str:
    """Treat a terminal without hidden input like an unanswered prompt."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return click.prompt(prompt, default="", show_default=False, hide_input=True, err=True)
        except getpass.GetPassWarning:
            return ""
