"""The workspace a command acts in, as one line under its output (lium-platform DAH-3030)."""

import shlex
from typing import Optional

import requests
from rich.markup import escape

from lium.cli import ui
from lium.cli.utils import CliFailure, EXIT_CONFIGURATION_ERROR
from lium.sdk import Lium
from lium.sdk.client import _without_repeat_advice
from lium.sdk.exceptions import LiumError
from lium.sdk.models import WorkspaceInfo


def context_line(workspace: WorkspaceInfo) -> str:
    """``Workspace: Research (member)`` — ``· personal`` for the account's own workspace.

    The name is the owner's text: escaped, so ``[EU]`` in a name is not read as console markup.
    """
    line = f"Workspace: {escape(workspace.name)} ({workspace.role})"
    if workspace.is_personal:
        line += " · personal"
    return line


def acts_elsewhere(workspace: WorkspaceInfo, requested: Optional[str], requested_id: Optional[str]) -> bool:
    """Whether the key acts in another workspace than the one ``lium workspaces use`` / ``--workspace`` named.

    Compared by id when ``[workspace.<name>] id`` was saved (a rename on the server changes nothing),
    by name otherwise (a stored default with no saved key).
    """
    if not requested:
        return False
    if requested_id:
        return workspace.id != requested_id
    return not workspace.matches(requested)


def lium_command(lium: Lium) -> str:
    """``lium``, with the ``--workspace`` / LIUM_WORKSPACE of this run: a command we print needs the same key."""
    return f"lium --workspace {shlex.quote(lium.config.workspace)}" if lium.config.workspace_explicit else "lium"


def has_workspace_key(lium: Lium) -> bool:
    """Whether this run uses the key saved for a workspace: ``--workspace`` / LIUM_WORKSPACE, or the stored default's."""
    return lium.config.workspace_explicit or "[workspace." in lium.config.api_key_source


def show_workspace(lium: Lium, acting: bool = False, on_stderr: bool = False) -> None:
    """Print the workspace line (under ``ps`` / ``ls`` output, before ``up`` / ``rm`` / ``move`` act); nothing on a
    server without workspaces. With ``on_stderr=True`` (a command whose stdout is one JSON document)
    the line and the read-failure warning go to stderr, so ``… --format json | jq`` still parses.

    The line is context, not the command: a ``GET /users/me`` that fails is reported as a warning with
    the server's reason and the command goes on with the key it has. When the workspace named by
    ``lium workspaces use`` / ``--workspace`` is not the one the key acts in, the line is a warning that
    says so. With ``acting=True`` (``up`` / ``rm`` / ``move``: a rental or a removal follows) and a key saved for
    a workspace (an explicit ``--workspace`` / LIUM_WORKSPACE, or the stored default), both cases are refusals
    instead (exit 2): a key that acts elsewhere, and a key whose workspace could not be read or is missing from
    the answer — nothing is rented or removed in a workspace the user did not name, and nothing is rented or
    removed unverified.
    """
    error = None
    try:
        workspace = lium.workspaces.current()
    except (LiumError, requests.RequestException) as e:
        workspace, error = None, e
    if workspace is None:
        if acting and has_workspace_key(lium):
            requested = lium.config.workspace
            raise CliFailure(
                "workspace_unverified",
                f"Not acting in '{requested}': GET /users/me failed "
                f"({_without_repeat_advice(str(error)) or type(error).__name__}), so the saved key's workspace "
                "could not be checked; run `lium workspaces` to see the full error"
                if error
                else f"Not acting in '{requested}': GET /users/me names no workspace for the saved key, so it could not "
                f"be checked; run `lium keys create <name> --workspace {shlex.quote(requested)} --save` to get a key that "
                "acts there",
                EXIT_CONFIGURATION_ERROR,
            )
        if error:
            (ui.notice_warning if on_stderr else ui.warning)(
                f"Workspace not shown — GET /users/me failed: {escape(str(error))}. "
                "Run `lium workspaces` to see the full error."
            )
        return
    requested, requested_id = lium.config.workspace, lium.config.workspace_id
    if not acts_elsewhere(workspace, requested, requested_id):
        (ui.notice if on_stderr else ui.dim)(context_line(workspace))
        return
    which_key = f"the key saved for '{requested}'" if requested_id else "the key this command ran with"
    mismatch = (
        f"{which_key} acts in {workspace.name}, not in '{requested}'; "
        f"run `lium keys create <name> --workspace {shlex.quote(requested)} --save` to get one that does"
    )
    if acting and has_workspace_key(lium):
        # handle_errors escapes the message once before rendering
        raise CliFailure("workspace_mismatch", f"Not acting in '{requested}': {mismatch}", EXIT_CONFIGURATION_ERROR)
    (ui.notice_warning if on_stderr else ui.warning)(f"{context_line(workspace)} — {escape(mismatch)}")
