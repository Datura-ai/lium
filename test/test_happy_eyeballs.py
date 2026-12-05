"""A dead address family must not stall every call (lium ps --format json taking minutes).

urllib3 tries resolved addresses one after another, each with the full connect timeout, so a machine whose
IPv6 route drops packets waited 30 s per IPv6 address before trying IPv4. ``lium.sdk.net`` races them.
"""

import socket
import struct
import threading
import time

import pytest
import requests

from lium.sdk import Config, Lium, net
from lium.sdk import client as client_module

V6 = socket.AF_INET6
V4 = socket.AF_INET


def _info(family, addr):
    return (family, socket.SOCK_STREAM, 6, "", (addr, 443))


class _FakeSocket:
    """``connect`` hangs until its timeout for addresses starting with "dead", fails at once for "refused"."""

    opened = []

    def __init__(self, family, socktype, proto):
        self.timeout = None
        self.closed = False
        self.addr = None
        _FakeSocket.opened.append(self)

    def setsockopt(self, *args):
        pass

    def settimeout(self, timeout):
        self.timeout = timeout

    def bind(self, addr):
        pass

    def connect(self, sa):
        self.addr = sa[0]
        if self.addr.startswith("dead"):
            time.sleep(self.timeout)
            raise socket.timeout("timed out")
        if self.addr.startswith("refused"):
            raise ConnectionRefusedError(111, "refused")

    def close(self):
        self.closed = True


@pytest.fixture
def fake_net(monkeypatch):
    _FakeSocket.opened = []
    monkeypatch.setattr(net.socket, "socket", _FakeSocket)

    def resolve(infos):
        monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: list(infos))

    return resolve


def test_families_are_interleaved_starting_with_the_first():
    infos = [_info(V6, "a"), _info(V6, "b"), _info(V6, "c"), _info(V4, "x"), _info(V4, "y")]
    assert [i[4][0] for i in net._interleave(infos)] == ["a", "x", "b", "y", "c"]


def test_a_blackholed_ipv6_does_not_wait_out_the_connect_timeout(fake_net):
    fake_net([_info(V6, "dead1"), _info(V6, "dead2"), _info(V6, "dead3"), _info(V4, "live")])

    start = time.monotonic()
    sock = net.create_connection(("lium.io", 443), timeout=5)

    assert sock.addr == "live"
    assert time.monotonic() - start < 2  # sequential tries would take 3 x 5 s


def test_losing_attempts_are_closed(fake_net):
    fake_net([_info(V6, "dead1"), _info(V4, "live")])

    sock = net.create_connection(("lium.io", 443), timeout=0.5)
    time.sleep(0.8)  # let the dead attempt finish

    losers = [s for s in _FakeSocket.opened if s is not sock]
    assert losers and all(s.closed for s in losers)
    assert not sock.closed


def test_all_refused_raises_the_last_error(fake_net):
    fake_net([_info(V6, "refused1"), _info(V4, "refused2")])

    with pytest.raises(ConnectionRefusedError):
        net.create_connection(("lium.io", 443), timeout=5)


def test_all_hanging_raises_a_timeout_soon_after_the_timeout(fake_net):
    fake_net([_info(V6, "dead1"), _info(V4, "dead2")])

    start = time.monotonic()
    with pytest.raises(socket.timeout):
        net.create_connection(("lium.io", 443), timeout=0.3)
    assert time.monotonic() - start < 0.3 + 2 * net.ATTEMPT_DELAY + 0.5


def test_a_real_local_connect_works():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    accepted = threading.Thread(target=lambda: server.accept()[0].close(), daemon=True)
    accepted.start()
    try:
        sock = net.create_connection(("127.0.0.1", server.getsockname()[1]), timeout=5)
        sock.close()
    finally:
        server.close()


def test_install_routes_urllib3_through_the_race(monkeypatch):
    import urllib3.util.connection

    monkeypatch.setattr(urllib3.util.connection, "create_connection", urllib3.util.connection.create_connection)
    monkeypatch.setattr(net, "_installed", False)
    net.install()
    assert urllib3.util.connection.create_connection is net.create_connection


def test_a_retried_get_says_what_it_waited_on(monkeypatch, caplog):
    outcomes = [requests.ConnectTimeout("connect timed out"), requests.ReadTimeout("read timed out")]

    class _Ok:
        ok = True
        status_code = 200

        def json(self):
            return []

    def fake_request(method, url, headers=None, timeout=None, **kwargs):
        if outcomes:
            raise outcomes.pop(0)
        return _Ok()

    monkeypatch.setattr(client_module.requests, "request", fake_request)
    caplog.set_level("WARNING", logger="lium.sdk")

    assert Lium(Config(api_key="test"))._request("GET", "/pods").json() == []

    messages = [r.getMessage() for r in caplog.records if r.name == "lium.sdk"]
    assert len(messages) == 2
    assert "GET /pods" in messages[0] and "connect timeout" in messages[0] and "try 2 of 3" in messages[0]
    assert "read timeout" in messages[1] and "try 3 of 3" in messages[1]


def test_a_retry_warning_never_repeats_an_id_from_the_path_or_the_error(monkeypatch, caplog):
    poll_id = "the-poll-id"
    url = f"https://lium.io/api/auth/cli-login/poll/{poll_id}?state={poll_id}"
    outcomes = [
        requests.ConnectionError(f"Connection reset by peer for url: {url}"),
        requests.ReadTimeout(f"Read timed out. (read timeout=30) url: {url}"),
    ]

    class _Ok:
        ok = True
        status_code = 200

        def json(self):
            return []

    def fake_request(method, url, headers=None, timeout=None, **kwargs):
        if outcomes:
            raise outcomes.pop(0)
        return _Ok()

    monkeypatch.setattr(client_module.requests, "request", fake_request)
    caplog.set_level("WARNING", logger="lium.sdk")

    Lium(Config(api_key="test"))._request("GET", f"/auth/cli-login/poll/{poll_id}?state={poll_id}")

    messages = [r.getMessage() for r in caplog.records if r.name == "lium.sdk"]
    assert len(messages) == 2
    assert all("GET /auth/…" in m for m in messages)
    assert "could not connect" in messages[0] and "read timeout" in messages[1]
    assert not any(poll_id in m for m in messages)


def test_a_wrapped_transport_error_keeps_its_stage_but_not_its_text():
    from lium.sdk.utils import retry_stage

    class _PortalError(Exception):
        pass

    try:
        try:
            raise requests.ReadTimeout("url: /poll/s3cr3t")
        except requests.ReadTimeout as inner:
            raise _PortalError("request failed: url: /poll/s3cr3t") from inner
    except _PortalError as exc:
        stage = retry_stage(exc)
    assert "read timeout" in stage and "s3cr3t" not in stage


def test_a_reset_after_the_request_is_not_called_a_failed_connect():
    from lium.sdk.utils import retry_stage

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def reset_after_request():
        conn, _ = listener.accept()
        conn.recv(4096)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # RST on close
        conn.close()

    threading.Thread(target=reset_after_request, daemon=True).start()
    with pytest.raises(requests.ConnectionError) as reset:
        requests.get(f"http://127.0.0.1:{port}/auth/poll", timeout=5)
    listener.close()

    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    free_port = closed.getsockname()[1]
    closed.close()
    with pytest.raises(requests.ConnectionError) as refused:
        requests.get(f"http://127.0.0.1:{free_port}/auth/poll", timeout=5)

    assert "dropped the connection" in retry_stage(reset.value)
    assert retry_stage(refused.value) == "could not connect to the server"


def _serve_once(behaviour):
    """A local listener whose one connection resets after the request or never answers; returns its port."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.recv(4096)
            if behaviour == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # RST on close
                conn.close()
            # "hang": keep the connection open and send nothing

    threading.Thread(target=serve, daemon=True).start()
    return listener, listener.getsockname()[1]


@pytest.mark.parametrize("fault, category", [
    ("reset", "connected, but the server dropped the connection before answering"),
    ("hang", "connected, but no answer within the read timeout"),
    ("refused", "could not connect to the server"),
])
def test_no_retry_fault_prints_the_poll_id_and_each_names_its_category(fault, category, caplog, capfd):
    from lium.sdk.utils import with_retry

    poll_id = "the-poll-id"
    if fault == "refused":
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port, listener = closed.getsockname()[1], None
        closed.close()
    else:
        listener, port = _serve_once(fault)

    class _Client:
        @with_retry(max_attempts=2, delay=0)
        def _request(self, method, path):
            return requests.request(method, f"http://127.0.0.1:{port}{path}", timeout=(2, 0.5))

    caplog.set_level("WARNING", logger="lium.sdk")
    with pytest.raises(requests.RequestException):
        _Client()._request("GET", f"/cli-auth/poll/{poll_id}?state={poll_id}")
    if listener:
        listener.close()

    messages = [r.getMessage() for r in caplog.records if r.name == "lium.sdk"]
    out, err = capfd.readouterr()
    assert messages == [f"lium: GET /cli-auth/…: {category}; retrying (try 2 of 2)"]
    assert not any(poll_id in text for text in [*messages, out, err])
