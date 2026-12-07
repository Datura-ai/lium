"""Happy-eyeballs connects for the SDK's HTTP calls (RFC 8305, simplified).

urllib3's ``create_connection`` tries each address ``getaddrinfo`` returns one after another, and each try
waits the full connect timeout. lium.io resolves to several IPv6 and IPv4 addresses with IPv6 first, so on a
machine whose IPv6 route silently drops packets every IPv6 address waits out its 30 s before an IPv4 one is
tried: a call that should take 100 ms takes minutes and never reaches the server. Here the address families
are interleaved and a new attempt starts every ``ATTEMPT_DELAY`` seconds (or as soon as one fails); the first
socket to connect wins and the others are closed.
"""

from __future__ import annotations

import queue
import socket
import threading
import time
from typing import Any, List, Optional, Sequence, Tuple

ATTEMPT_DELAY = 0.25  # RFC 8305's recommended "connection attempt delay"

_installed = False


def _interleave(infos: Sequence[tuple]) -> List[tuple]:
    """Alternate address families, starting with the family ``getaddrinfo`` put first (RFC 8305 §4)."""
    by_family: dict = {}
    for info in infos:
        by_family.setdefault(info[0], []).append(info)
    lists = list(by_family.values())
    out: List[tuple] = []
    while any(lists):
        for lst in lists:
            if lst:
                out.append(lst.pop(0))
    return out


def create_connection(
    address: Tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
    source_address: Optional[Tuple[str, int]] = None,
    socket_options: Optional[Sequence[tuple]] = None,
) -> socket.socket:
    """Drop-in for ``urllib3.util.connection.create_connection`` that races the resolved addresses.

    Same arguments and the same errors (``socket.gaierror``, ``socket.timeout``, the last ``OSError``), so
    urllib3 maps them as before. ``timeout`` still bounds each attempt; the whole connect lasts at most
    ``timeout`` plus ``ATTEMPT_DELAY`` per extra address.
    """
    from urllib3.util.connection import allowed_gai_family

    host, port = address
    if host.startswith("["):
        host = host.strip("[]")
    infos = _interleave(socket.getaddrinfo(host, port, allowed_gai_family(), socket.SOCK_STREAM))
    if not infos:
        raise OSError("getaddrinfo returns an empty list")

    results: "queue.Queue[Tuple[Optional[socket.socket], Optional[OSError]]]" = queue.Queue()
    lock = threading.Lock()
    state = {"done": False}

    def attempt(info: tuple) -> None:
        af, socktype, proto, _, sa = info
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            for opt in socket_options or ():
                sock.setsockopt(*opt)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
        except OSError as exc:
            if sock is not None:
                sock.close()
            results.put((None, exc))
            return
        with lock:
            if not state["done"]:
                state["done"] = True
                results.put((sock, None))
                return
        sock.close()  # another address won, or the caller gave up

    bounded = isinstance(timeout, (int, float))
    deadline = time.monotonic() + timeout + ATTEMPT_DELAY * len(infos) if bounded else None
    started = failed = 0
    last_error: Optional[OSError] = None
    while True:
        if started < len(infos):
            threading.Thread(target=attempt, args=(infos[started],), daemon=True).start()
            started += 1
        if started < len(infos):
            wait: Optional[float] = ATTEMPT_DELAY
        else:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            sock, exc = results.get(timeout=wait)
        except queue.Empty:
            if started < len(infos):
                continue  # this address is slow: start the next one alongside it
            break
        if sock is not None:
            return sock
        failed += 1
        last_error = exc
        if failed == len(infos):
            break
    with lock:
        state["done"] = True
    # a socket that connected between the last wait and the lock is in the queue: use it rather than fail
    try:
        while True:
            sock, exc = results.get_nowait()
            if sock is not None:
                return sock
            last_error = exc
    except queue.Empty:
        pass
    if failed < len(infos):
        raise socket.timeout("timed out")
    assert last_error is not None
    raise last_error


def install() -> None:
    """Route urllib3's connects (so every ``requests`` call in this process) through :func:`create_connection`.

    Called once by the CLI entry point; the process is the CLI's own, so the change is scoped to it.
    """
    global _installed
    if _installed:
        return
    import urllib3.util.connection

    urllib3.util.connection.create_connection = create_connection  # type: ignore[assignment]
    _installed = True
