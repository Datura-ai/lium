"""Pack a directory as the build context of a custom-Dockerfile pod, the way ``docker build`` reads it.

``.dockerignore`` follows Docker's rules: one pattern per line, ``#`` comments, ``*``/``?``/``[...]``
within a path segment, ``**`` across segments, a leading ``!`` re-includes, the last matching line
wins, and a pattern that matches a directory excludes everything under it.
"""

from __future__ import annotations

import gzip
import io
import os
import posixpath
import re
import tarfile
from pathlib import Path
from typing import List, Optional, Tuple

DEFAULT_IGNORES = (
    "**/.git", "**/.ssh", "**/.aws", "**/.lium", "**/*.pem", "**/*.key", "**/id_rsa*", "**/id_ed25519*", "**/id_ecdsa*", "**/id_dsa*", "**/.netrc", "**/.npmrc",
    "**/.kube", "**/.docker/config.json", "**/.azure", "**/.config/gcloud", "**/.config/gh", "**/.git-credentials", "**/.pypirc",
    "**/.cache/huggingface/token", "**/.cache/huggingface/stored_tokens",
)


def _pattern_regex(pattern: str, *, flags: int = 0) -> re.Pattern:
    out = ""
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
            continue
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
            continue
        if char == "*":
            out += "[^/]*"
        elif char == "?":
            out += "[^/]"
        elif char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out += re.escape(char)
            else:
                body = pattern[i + 1 : end]
                if body.startswith(("!", "^")):
                    body = "^" + body[1:]
                out += f"[{body}]"
                i = end
        elif char == "\\" and i + 1 < len(pattern):
            i += 1
            out += re.escape(pattern[i])
        else:
            out += re.escape(char)
        i += 1
    return re.compile(out, flags)


def read_dockerignore(context_dir: Path, dockerfile: Optional[Path] = None) -> List[Tuple[bool, re.Pattern]]:
    """The ignore patterns of ``context_dir`` as (re-include, regex), in file order.

    As with BuildKit, ``<dockerfile>.dockerignore`` next to the Dockerfile (``Dockerfile.prod.dockerignore``)
    is used when it exists, instead of ``context_dir/.dockerignore``.
    """
    path = context_dir / ".dockerignore"
    if dockerfile is not None:
        specific = Path(f"{dockerfile}.dockerignore")
        if specific.is_file():
            path = specific
    # left out unless the ignore file re-includes them with `!` (the last matching line wins);
    # `.env*` keeps files named exactly `.env.example`, `.env.sample` and `.env.template`
    rules = [(False, re.compile(r"(?s:.*/)?\.env(?!\.(?:example|sample|template)\Z)[^/]*"))]
    rules += [(False, _pattern_regex(pattern, flags=re.DOTALL)) for pattern in DEFAULT_IGNORES]
    for raw in path.read_text(encoding="utf-8").splitlines() if path.is_file() else ():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        include = line.startswith("!")
        if include:
            line = line[1:].strip()
        line = posixpath.normpath(line.replace(os.sep, "/")).lstrip("/")
        if line in ("", "."):
            continue
        rules.append((include, _pattern_regex(line)))
    return rules


def is_ignored(rel_path: str, rules: List[Tuple[bool, re.Pattern]]) -> bool:
    """Whether ``rel_path`` (posix, relative to the context) is left out of the context."""
    parts = rel_path.split("/")
    candidates = ["/".join(parts[: n + 1]) for n in range(len(parts))]
    ignored = False
    for include, regex in rules:
        if any(regex.fullmatch(candidate) for candidate in candidates):
            ignored = not include
    return ignored


def pack(context_dir: Path, max_bytes: Optional[int] = None, dockerfile: Optional[Path] = None) -> bytes:
    """A gzipped tar of ``context_dir`` without what its ignore file leaves out (see :func:`read_dockerignore`).

    Written as plain ustar (no PAX, long-name or hard-link headers), the only form the validator unpacks.
    Raises ValueError for a symlink whose target is absolute or has a ``..`` part, a path past ustar's
    limit (path 255 bytes, 100 for the last part; link target 100 bytes) or a context past ``max_bytes``, counted both as the files' unpacked size
    (so a sparse or zero-filled file cannot unpack to gigabytes on the node) and as the archive. Owners are dropped: the build
    sees root-owned files, as with ``docker build``.
    """
    context_dir = Path(context_dir).resolve()
    rules = read_dockerignore(context_dir, dockerfile)
    # a directory whose contents a later `!` line may re-include is still walked
    has_includes = any(include for include, _ in rules)

    def _reset_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0  # same tree, same bytes and sha256, whatever the files' timestamps
        return info

    too_large = ValueError(
        f"the build context is larger than {max_bytes} bytes; list what the build does not need in .dockerignore"
    )
    unpacked = 0
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz, tarfile.open(
        fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT
    ) as tar:

        def _add(full: str, rel: str) -> None:
            tar.inodes.clear()  # a second name of one inode goes in as a file, never a hard link
            try:
                tar.add(full, arcname=rel, recursive=False, filter=_reset_owner)
            except ValueError as exc:
                raise ValueError(
                    f"{rel}: the path or link target is too long for the build context (path 255 bytes, 100 for the last part; link target 100 bytes)"
                ) from exc

        for root, dirs, files in os.walk(context_dir):
            rel_root = Path(root).relative_to(context_dir).as_posix()
            rel_root = "" if rel_root == "." else rel_root + "/"
            dirs.sort()
            kept_dirs = []
            for name in dirs:
                rel = rel_root + name
                ignored = is_ignored(rel, rules)
                if not ignored:
                    _add(os.path.join(root, name), rel)
                if os.path.islink(os.path.join(root, name)):
                    if not ignored:
                        _check_link(context_dir, root, name, rel)
                    continue
                if not ignored or has_includes:
                    kept_dirs.append(name)
            dirs[:] = kept_dirs
            for name in sorted(files):
                rel = rel_root + name
                full = os.path.join(root, name)
                if is_ignored(rel, rules):
                    continue
                if os.path.islink(full):
                    _check_link(context_dir, root, name, rel)
                elif not os.path.isfile(full):
                    continue  # sockets, fifos and devices are not build inputs
                else:
                    unpacked += os.stat(full).st_size  # before reading it: st_size is what the node unpacks
                    if max_bytes is not None and unpacked > max_bytes:
                        raise too_large
                _add(full, rel)
                if max_bytes is not None and buffer.tell() > max_bytes:
                    raise too_large
    data = buffer.getvalue()
    if max_bytes is not None and len(data) > max_bytes:
        raise too_large
    return data


def _check_link(context_dir: Path, root: str, name: str, rel: str) -> None:
    target = os.readlink(os.path.join(root, name)).replace(os.sep, "/")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
    if os.path.isabs(target) or resolved == ".." or resolved.startswith("../"):
        raise ValueError(f"{rel} is a symlink to {target}, outside the build context")
    # the validator refuses any `..` in a link: a chain of links through `.` could otherwise leave the context
    if ".." in target.split("/"):
        raise ValueError(f"{rel} is a symlink to {target}; point it without `..` or copy the file into place")
