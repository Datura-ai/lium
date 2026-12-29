import base64, hashlib, os, secrets, time, requests, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from queue import Empty, SimpleQueue
from threading import Thread
from typing import Callable, Optional
from urllib.parse import parse_qs, urlsplit

import click

from lium.cli import ui

SECOND_STEP_PROMPT = "Authenticator code (or press Enter to confirm in your browser)"
# served before the terminal redeems the code, so it claims no result: the terminal prints that (DAH-7580)
CONFIRMED_PAGE = (
    b"<!doctype html><meta charset=utf-8><title>Confirmed</title>"
    b"<p>Confirmed. Return to your terminal.</p>"
)

class quiet_fds:
    """Redirect stdout/stderr to /dev/null (silences child processes)."""
    def __enter__(self):
        self._null = open(os.devnull, 'w')
        self._stdout, self._stderr = os.dup(1), os.dup(2)
        os.dup2(self._null.fileno(), 1)
        os.dup2(self._null.fileno(), 2)
        return self
    def __exit__(self, *_):
        os.dup2(self._stdout, 1)
        os.dup2(self._stderr, 2)
        os.close(self._stdout); os.close(self._stderr)
        self._null.close()

def init_auth() -> tuple[str, str, float]:
    """Request a new auth session. Returns (browser_url, session_id, expires_in_seconds)."""
    url = "https://lium.io/api/cli-auth/init"
    resp = requests.post(url, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    return data["browser_url"], data["session_id"], data.get("expires_in_seconds", 600)

def poll_auth(session_id: str, max_attempts: float = 6, interval: int = 5,
              deadline: float = float("inf"), earliest_deadline: Optional[float] = None) -> Optional[str]:
    """Return the approved key or None if the session is gone or the wait ends."""
    url = f"https://lium.io/api/cli-auth/poll/{session_id}"
    # The session starts somewhere during the init POST, even if our clock disagrees with expires_at.
    fast_from = (deadline if earliest_deadline is None else earliest_deadline) - 1
    pending = object()

    def poll(timeout):
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == 404:
                return None
            if resp.status_code == 200:
                data = resp.json()
                if data.get("status") == "approved":
                    return data.get("api_key")
                if data.get("status") == "expired":
                    return None
        except KeyboardInterrupt:
            return None
        except Exception:
            pass
        return pending

    last_poll = deadline - 0.1
    active = 0
    replies = SimpleQueue()
    result = pending
    try:
        while max_attempts > 0 and (started := time.monotonic()) < deadline:
            max_attempts -= 1
            wake_at = fast_from
            if deadline == float("inf"):
                result = poll(5)
            else:
                timeout = min(5, deadline - started)
                if started >= fast_from:
                    wake_at = min(started + 0.25, last_poll if started < last_poll else deadline)
                    timeout = 1.5
                Thread(target=lambda timeout=timeout: replies.put(poll(timeout)), daemon=True).start()
                active += 1
                while active and result is pending:
                    until = deadline if active == 2 else wake_at
                    try:
                        result = replies.get(timeout=max(0, until - time.monotonic()))
                    except Empty:
                        break
                    active -= 1
            if result is not pending or active == 2:
                break
            delay = wake_at - time.monotonic()
            if delay > 0:
                time.sleep(min(interval, delay))
        while active and (result is pending or not result):
            result = replies.get(timeout=2)  # a GET stuck in DNS never replies
            active -= 1
        return None if result is pending else result
    except Empty:
        return None
    except KeyboardInterrupt:
        if not active:
            raise
        return None

def browser_auth() -> Optional[str]:
    """Open browser for authentication and poll for approval."""
    try:
        requested_at = time.monotonic()
        browser_url, session_id, expires_in = init_auth()
        deadline = time.monotonic() + expires_in
    except Exception as e:
        ui.error(f"Failed to request auth URL: {e}")
        return None

    with quiet_fds():
        opened = webbrowser.open(browser_url)
    if opened:
        ui.info("Approve this login in your browser. No page there? Press Ctrl-C and run:\n  lium init --force --no-browser")
    else:
        ui.info("Approve this login in your browser:")
        ui.print(browser_url, soft_wrap=True)
    ui.info("Waiting for browser approval. Press Ctrl-C to stop.")
    return poll_auth(session_id, max_attempts=float("inf"), deadline=deadline,
                     earliest_deadline=requested_at + expires_in)


class _HandBack(BaseHTTPRequestHandler):
    """The one request the browser makes once the person confirms: `/callback?code=..&state=..`."""

    timeout = 5  # an idle connection (a browser preconnect) must not block the real hand-back

    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        server = self.server
        ok = (
            urlsplit(self.path).path == "/callback"
            and secrets.compare_digest(query.get("state", [""])[0], server.state)
            and bool(query.get("code", [""])[0])
        )
        if ok:
            server.code = query["code"][0]
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(CONFIRMED_PAGE if ok else b"<p>This is not the sign-in this terminal is waiting for.</p>")

    def log_message(self, *_):
        pass  # no request log on the terminal


def pkce_pair() -> tuple[str, str]:
    """A random PKCE verifier (64 URL-safe characters) and its S256 challenge (RFC 7636)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _wait_for_hand_back(server: HTTPServer, deadline: float) -> Optional[str]:
    while server.code is None and time.monotonic() < deadline:
        server.timeout = max(0.1, min(1.0, deadline - time.monotonic()))
        server.handle_request()
    return server.code


def confirm_in_browser(
    start: Callable[[dict], dict],
    poll: Callable[[str], dict],
    redeem: Callable[[str, str], dict],
    *,
    no_browser: bool = False,
    other_device_hint: Optional[str] = "Browser on another device? Press Ctrl-C and run the login again with --no-browser.",
) -> Optional[dict]:
    """The second sign-in step in a browser (DAH-7580); returns the server's sign-in answer, or None when time is up.

    By default (RFC 8252 loopback + PKCE): listens once on 127.0.0.1 at a random port, starts the request with that
    address, a PKCE challenge and a random state, opens the page, and trades the code the browser hands back for the
    session. With `no_browser`: prints the page and its match code for another device and polls every 2 s.
    `start` takes the extra start fields; messages go to stderr so `--json` output stays clean.
    `other_device_hint`: printed under the page link; None for a command that has no --no-browser.
    """
    if no_browser:
        answer = start({})
        click.echo(f"Open this page on any device: {answer['browser_url']}", err=True)
        click.echo(f"Code: {answer['match_code']}", err=True)
        deadline = time.monotonic() + answer["expires_in_seconds"]
        while True:
            polled = poll(answer["session_id"])
            if polled.get("status") == "approved":
                return polled
            if polled.get("status") == "expired" or time.monotonic() >= deadline:
                return None
            time.sleep(2)

    verifier, challenge = pkce_pair()
    with HTTPServer(("127.0.0.1", 0), _HandBack) as server:
        server.state, server.code = secrets.token_urlsafe(24), None
        answer = start(
            {
                # the port only: a 127.0.0.1 URL in the body trips the server's WAF; it builds the callback URL
                "redirect_port": server.server_port,
                "code_challenge": challenge,
                "state": server.state,
            }
        )
        click.echo(f"Confirm this sign-in in your browser: {answer['browser_url']}", err=True)
        if other_device_hint:
            click.echo(other_device_hint, err=True)
        try:
            with quiet_fds():
                webbrowser.open(answer["browser_url"])
        except Exception:
            pass  # the printed URL is enough (no display)
        code = _wait_for_hand_back(server, time.monotonic() + answer["expires_in_seconds"])
    return redeem(code, verifier) if code else None
