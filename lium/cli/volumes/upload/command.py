"""Volumes upload command."""

from pathlib import Path

import click

from lium.sdk import Lium
from lium.cli import ui
from lium.cli.utils import CliFailure, EXIT_CONFIGURATION_ERROR, handle_errors, ensure_config


@click.command("upload")
@click.argument("volume")
@click.argument("source", type=click.Path(exists=True, path_type=Path))
@click.option("--to", "folder", default="", help="Folder on the volume (default: its root, /mnt in a pod)")
@handle_errors
def volumes_upload_command(volume: str, source: Path, folder: str):
    """Upload the file or folder SOURCE to VOLUME (HUID, id or name), without a pod.

    A file of the same name on the volume is replaced.
    """
    ensure_config()
    lium = Lium()

    # never a row number of `lium volumes`: an upload replaces files
    matches = [v for v in lium.volumes() if volume in (v.id, v.huid, v.name)]
    if not matches:
        error = f"No volume matches {volume!r}. Run 'lium volumes' to list them."
        raise CliFailure("invalid_arguments", error, EXIT_CONFIGURATION_ERROR)
    if len(matches) > 1:
        error = f"{volume!r} matches {len(matches)} volumes. Use the HUID."
        raise CliFailure("invalid_arguments", error, EXIT_CONFIGURATION_ERROR)

    prefix = f"{folder.strip('/')}/" if folder.strip("/") else ""
    if source.is_dir():
        top = f"{prefix}{source.resolve().name}"
        files = [(p, f"{top}/{p.relative_to(source).as_posix()}") for p in sorted(source.rglob("*")) if p.is_file()]
    else:
        top = f"{prefix}{source.name}"
        files = [(source, top)]
    if not files:
        raise CliFailure("invalid_arguments", f"No files in {source}", EXIT_CONFIGURATION_ERROR)

    for number, (file, target) in enumerate(files, start=1):
        message = f"Uploading {target} ({number} of {len(files)})"
        ui.load(message, lambda: lium.volume_upload(matches[0].id, file, target))
    count = f"{len(files)} file{'s' if len(files) > 1 else ''}"
    ui.success(f"Uploaded {count} to {matches[0].huid}. In a pod with this volume: /mnt/{top}")
