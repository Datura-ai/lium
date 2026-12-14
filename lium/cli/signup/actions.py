"""Signup action: create an account and keep the API key it mints."""

import hashlib
import os
import platform
import secrets
import string
from datetime import datetime, timezone
from urllib.parse import quote

import click
import requests

from lium.cli.actions import ActionResult
from lium.cli.init.auth import SECOND_STEP_PROMPT, confirm_in_browser
from lium.cli.interactive import is_interactive
from lium.cli.settings import config
from lium.sdk.exceptions import LiumError
from lium.sdk.utils import request_same_origin

PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#$%^&*-_"
PASSWORD_LENGTH = 20
REQUEST_TIMEOUT = 30
MINTED_KEY_NAME = "Default"
BILLING_KEY_NAME = "agent-billing"
BILLING_KEY_OPTION = "api.billing_api_key"
# which rent key the saved billing key was minted next to (a hash, never the key): one account
BILLING_KEY_BOUND_OPTION = "api.billing_key_for"
FINGERPRINT_OPTION = "account.fingerprint"
DEFAULT_BASE_URL = "https://lium.io/api"
# DAH-8086: a key on a two-factor account needs a fresh code; the one that signed in is spent
KEY_CODE_PROMPT = "Two-factor code for the new key (authenticator app or recovery code; not the one you signed in with)"


def generate_password() -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))


def base_url() -> str:
    # read at call time so LIUM_BASE_URL can point signup at staging, same as the SDK
    return os.getenv("LIUM_BASE_URL", DEFAULT_BASE_URL)


def _send(method: str, url: str, **kwargs) -> requests.Response:
    # `requests.post` / `requests.get` by name so the module-level functions stay the seam tests replace
    return getattr(requests, method.lower())(url, **kwargs)


def _json_object(response: requests.Response) -> dict:
    # a proxy between us and the backend can answer with valid JSON that is not an object
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _is_expired(expires_at) -> bool:
    # the backend stores naive UTC timestamps, so an offset-aware value is normalised before comparing
    if not isinstance(expires_at, str):
        return False
    try:
        expiry = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    if expiry.tzinfo is not None:
        expiry = expiry.astimezone(timezone.utc).replace(tzinfo=None)
    return expiry <= datetime.now(timezone.utc).replace(tzinfo=None)


def _select_minted_key(api_keys: list) -> str | None:
    # GET /keys lists dead keys too — a restored account can carry several rows named "Default". Since
    # lium-platform#765 a billing key is listed as a prefix plus a mask (key_retrievable false): saving that
    # string would 401 every call, and a key without the rent scope cannot rent anyway, so neither is taken.
    usable = [
        k for k in api_keys
        if isinstance(k, dict)
        and k.get("key")
        and k.get("key_retrievable", True) is not False
        and (not isinstance(k.get("scopes"), list) or "rent" in k["scopes"])
        and k.get("is_active", True)
        and not _is_expired(k.get("expires_at"))
    ]
    if not usable:
        return None

    newest = max(usable, key=lambda k: (k.get("name") == MINTED_KEY_NAME, str(k.get("created_at") or "")))
    return newest.get("key")


def rent_key_tag(rent_key: str | None) -> str | None:
    # a key-derivation function, not a bare digest: the tag sits next to credentials in config.ini
    if not rent_key:
        return None
    return hashlib.pbkdf2_hmac("sha256", rent_key.encode(), b"lium-billing-key-for", 100_000).hex()[:16]


def refuse_if_key_configured() -> ActionResult | None:
    # a second account would be unreachable — nothing here can switch between keys
    for option, what in ((FINGERPRINT_OPTION, "an earlier account's fingerprint (its only login)"),
                         (BILLING_KEY_OPTION, "an earlier account's billing key")):
        if config.get(option):
            return ActionResult(
                ok=False,
                data={},
                error=f"~/.lium/config.ini already holds {what} as {option}. Keep a copy "
                      f"('lium config get {option}' shows it masked; the file has it in full), then "
                      f"'lium config unset {option}' and sign up again.",
            )
    if not config.get("api.api_key"):
        return None
    if os.environ.get("LIUM_API_KEY"):
        return ActionResult(
            ok=False,
            data={},
            error="An API key is already configured through the LIUM_API_KEY environment "
                  "variable. Run 'unset LIUM_API_KEY' first, or use 'lium init' to "
                  "re-authenticate.",
        )
    return ActionResult(
        ok=False,
        data={},
        error="An API key is already configured. Run 'lium config unset api.api_key' first, "
              "or use 'lium init' to re-authenticate.",
    )


def totp_code_source(totp_code: str | None = None):
    """Codes for a sign-in that asks for one (lium#370's rule): ``--totp-code`` answers the first ask,
    a terminal is asked after that (Enter: confirm in a browser instead), and without one nothing is
    asked (``None``, which also goes to the browser page). ``prompt_only`` (the new key's code, DAH-8086) skips
    ``--totp-code``: that code answers the sign-in only, and a key's code never comes from the command line."""
    given = [totp_code] if totp_code else []

    def ask(prompt: str = SECOND_STEP_PROMPT, prompt_only: bool = False) -> str | None:
        if given and not prompt_only:
            return given.pop()
        if not is_interactive():
            return None
        return click.prompt(prompt, default="", show_default=False, err=True, hide_input=True)

    return ask


def _signed_in(body: dict, ask_code) -> tuple[str | None, str | None]:
    """The session token of a login answer, finishing a two-factor challenge (DAH-5906) with a code, or with
    the browser page (passkey or code, DAH-7580) when there is no code or the account has passkeys only."""
    if not body.get("mfa_required"):
        token = body.get("token")
        return (token, None) if token else (None, "login returned no session token")
    if ask_code is None:
        return None, "the account asks for a two-factor code: pass --totp-code <code>, or run it in a terminal"
    code = ask_code()
    if not code:
        return _browser_second_step(body.get("mfa_token"))
    try:
        response = request_same_origin(
            _send, "POST", f"{base_url()}/auth/login-totp",
            json={"mfa_token": body.get("mfa_token"), "code": code}, timeout=REQUEST_TIMEOUT,
        )
    except (requests.RequestException, LiumError) as e:
        return None, f"two-factor request failed: {e}"
    if response.status_code == 401:
        return None, "login refused: wrong or expired two-factor code"
    if response.status_code == 409 and _two_factor_detail(response) == PASSKEY_ONLY_DETAIL:
        return _browser_second_step(body.get("mfa_token"))
    if response.status_code >= 400:
        return None, f"two-factor login failed with HTTP {response.status_code}"
    token = _json_object(response).get("token")
    return (token, None) if token else (None, "login returned no session token")


def _browser_second_step(mfa_token) -> tuple[str | None, str | None]:
    """The same browser page as `lium workspaces login` (``/cli-auth/init``, ``/poll``, ``/token``)."""
    def call(method: str, path: str, **kwargs) -> dict:
        response = request_same_origin(_send, method, f"{base_url()}{path}", timeout=REQUEST_TIMEOUT, **kwargs)
        if response.status_code >= 400:
            raise LiumError(f"HTTP {response.status_code}")
        return _json_object(response)

    def redeem(code: str, verifier: str) -> dict | None:
        try:
            return call("POST", "/cli-auth/token", json={"code": code, "code_verifier": verifier})
        except LiumError as e:
            # 400: the code expired, was used, or the verifier does not match (None names it below)
            if str(e) != "HTTP 400":
                raise
            return None

    try:
        answer = confirm_in_browser(
            lambda loopback: call(
                "POST", "/cli-auth/init", json={"mfa_token": mfa_token, "device_name": platform.node() or None, **loopback}
            ),
            lambda session_id: call("GET", f"/cli-auth/poll/{quote(str(session_id), safe='')}"),
            redeem,
            other_device_hint=None,  # signup has no --no-browser
        )
    except (requests.RequestException, LiumError, KeyError) as e:
        return None, f"browser sign-in failed: {e}"
    if answer is None:
        return None, "the browser sign-in expired or was already used: run the signup again"
    token = answer.get("session_token")
    return (token, None) if token else (None, "login returned no session token")


# the backend's TOTP_APP_OFF_DETAIL: passkeys on, the authenticator app off
PASSKEY_ONLY_DETAIL = "The authenticator app is off for this account. Use a passkey."


def _two_factor_detail(response) -> str | None:
    message = _json_object(response).get("message")
    return message.get("totp") if isinstance(message, dict) else None


def session_token(login_path: str, credentials: dict, ask_code=None) -> tuple[str | None, str | None]:
    """A session token from `POST <login_path>`: ``(token, None)``, or ``(None, why)``."""
    try:
        response = request_same_origin(
            _send, "POST", f"{base_url()}{login_path}", json=credentials, timeout=REQUEST_TIMEOUT
        )
    except (requests.RequestException, LiumError) as e:
        return None, f"login request failed: {e}"
    if response.status_code >= 400:
        return None, f"login failed with HTTP {response.status_code}"
    return _signed_in(_json_object(response), ask_code)


class SignupAction:
    """Register an account and return the API key minted for it.

    The account is created by ``POST /users``; the API key that call mints is
    read back with ``POST /users/login`` + ``GET /keys``. Some backends return
    the key in the signup response itself — when they do, the two extra calls
    are skipped. Newer ones do not: ``POST /users`` answers a taken address the
    same as a new one, so a refused login is how a taken address shows up here.
    """

    def __init__(self, email: str, password: str, display_name: str, ask_code=None):
        self.email = email
        self.password = password
        self.display_name = display_name
        self.ask_code = ask_code
        self._login_refused: bool = False
        self._login_why: str | None = None

    def execute(self, ctx: dict) -> ActionResult:
        refused = refuse_if_key_configured()
        if refused:
            return refused

        creation_result = self._create_account()
        if not creation_result.ok:
            return creation_result

        api_key = creation_result.data.get("api_key") or self._read_minted_key()
        if not api_key and self._login_refused:
            return ActionResult(
                ok=False,
                data={},
                error=f"Could not sign in as {self.email} with this password. If this e-mail already has a "
                      "Lium account, run 'lium init' with its API key, or reset its password at "
                      "https://lium.io/request-password.",
            )
        if not api_key:
            return ActionResult(
                ok=False,
                data={"account_may_exist": True},
                error="Account created, but the API key could not be read back"
                      + (f" ({self._login_why})." if self._login_why else "."),
            )

        config.set("api.api_key", api_key)
        return ActionResult(ok=True, data={
            "api_key": api_key,
            "signup_credit_granted": creation_result.data.get("signup_credit_granted"),
        })

    def _create_account(self) -> ActionResult:
        try:
            # same-origin redirects only (DAH-3543): a 307 elsewhere would carry the e-mail and password there
            response = request_same_origin(
                _send,
                "POST",
                f"{base_url()}/users",
                json={"name": self.display_name, "email": self.email, "password": self.password},
                timeout=REQUEST_TIMEOUT,
            )
        except (requests.RequestException, LiumError) as e:
            # the account is created and its mail sent inside the call, so any transport failure
            # after the request left can still leave an account behind
            return ActionResult(
                ok=False,
                data={"account_may_exist": True},
                error=f"Signup request failed: {e}. The account may have been created.",
            )

        if response.status_code == 429:
            return ActionResult(
                ok=False,
                data={},
                error="Too many signups from this network. Wait and retry, or sign up at https://lium.io.",
            )

        if response.status_code >= 400:
            return ActionResult(ok=False, data={}, error=self._describe_failure(response))

        body = _json_object(response)
        return ActionResult(ok=True, data={
            "api_key": body.get("api_key"),
            "signup_credit_granted": body.get("signup_credit_granted"),
        })

    def _read_minted_key(self) -> str | None:
        try:
            login_response = request_same_origin(
                _send,
                "POST",
                f"{base_url()}/users/login",
                json={"email": self.email, "password": self.password},
                timeout=REQUEST_TIMEOUT,
            )
            self._login_refused = login_response.status_code in (400, 401, 403)
            login_response.raise_for_status()
            token, self._login_why = _signed_in(login_response.json(), self.ask_code)
            if not token:
                return None

            keys_response = request_same_origin(
                _send,
                "GET",
                f"{base_url()}/keys",
                headers={"Authorization": f"Bearer {token}"},
                timeout=REQUEST_TIMEOUT,
            )
            keys_response.raise_for_status()
            api_keys = keys_response.json()
        except (requests.RequestException, LiumError, ValueError):
            return None

        if not isinstance(api_keys, list):
            return None

        return _select_minted_key(api_keys)

    @staticmethod
    def _describe_failure(response: requests.Response) -> str:
        body = _json_object(response)
        error = body.get("error")
        # the server's error body carries the reason in `message` (its old shape: `detail`)
        detail = body.get("detail") or body.get("message") or (error.get("message") if isinstance(error, dict) else None)

        captcha = False
        if isinstance(detail, dict):
            captcha = detail.get("code") == "CAPTCHA_REQUIRED"
            detail = detail.get("message") or "; ".join(f"{k}: {v}" for k, v in detail.items())
        if not detail:
            return f"Signup failed with HTTP {response.status_code}."
        # the CLI cannot show the check, so point at the site that can
        return f"{detail} Or sign up at https://lium.io." if captcha else str(detail)


class FingerprintSignupAction:
    """Register an account with no e-mail and no password (``POST /auth/signup``) and keep its API key.

    The server returns a ``fingerprint``, a random 32-character string that is the account's only login
    (dashboard, ``POST /auth/login``) and is shown once; it is kept as ``[account] fingerprint`` in the
    0600 config file. When the server could not mint a key in the same call (best effort there), one is
    read back or minted through a session.
    """

    def execute(self, ctx: dict) -> ActionResult:
        refused = refuse_if_key_configured()
        if refused:
            return refused
        try:
            response = request_same_origin(_send, "POST", f"{base_url()}/auth/signup", json={}, timeout=REQUEST_TIMEOUT)
        except (requests.RequestException, LiumError) as e:
            return ActionResult(ok=False, data={}, error=f"Signup request failed: {e}. No account was confirmed.")
        if response.status_code == 429:
            return ActionResult(
                ok=False, data={},
                error="Too many e-mail-less signups from this network today. Wait, or use --email.",
            )
        if response.status_code >= 400:
            return ActionResult(ok=False, data={}, error=SignupAction._describe_failure(response))

        body = _json_object(response)
        fingerprint = body.get("fingerprint")
        if not fingerprint:
            return ActionResult(ok=False, data={}, error="Signup answered without the account's fingerprint.")
        # the fingerprint first: it is the only way back into the account, whatever happens next
        config.set(FINGERPRINT_OPTION, fingerprint)

        api_key = body.get("api_key") or self._mint_key(fingerprint)
        data = {
            "fingerprint": fingerprint,
            "user_id": body.get("user_id"),
            "username": body.get("username"),
            "signup_credit_granted": body.get("signup_credit_granted"),
        }
        if not api_key:
            return ActionResult(
                ok=False,
                data={**data, "account_may_exist": True},
                error="Account created, but no API key could be minted. Log in at https://lium.io with the "
                      "fingerprint and create one.",
            )
        config.set("api.api_key", api_key)
        return ActionResult(ok=True, data={**data, "api_key": api_key})

    @staticmethod
    def _mint_key(fingerprint: str) -> str | None:
        token, _ = session_token("/auth/login", {"fingerprint": fingerprint})
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}"}
        try:
            listed = request_same_origin(_send, "GET", f"{base_url()}/keys", headers=headers, timeout=REQUEST_TIMEOUT)
            existing = listed.json() if listed.status_code < 400 else []
            key = _select_minted_key(existing) if isinstance(existing, list) else None
            if key:
                return key
            minted = request_same_origin(
                _send, "POST", f"{base_url()}/keys", headers=headers, json={"name": MINTED_KEY_NAME},
                timeout=REQUEST_TIMEOUT,
            )
        except (requests.RequestException, LiumError, ValueError):
            return None
        body = _json_object(minted) if minted.status_code < 400 else {}
        return body.get("key") or body.get("api_key")


class MintBillingKeyAction:
    """Mint a key holding only the `billing` scope for a new account and keep it as ``[api] billing_api_key``.

    This key holds `billing` alone (a key may also hold it next to read/rent/manage); the server grants `billing`
    only to a signed-in session (``POST /keys``), so this logs in with the credentials the account was just made with (e-mail
    and password, or the fingerprint). The key can open card payment pages and crypto invoices and read
    the balance; it reaches no pods.
    """

    def __init__(self, email: str | None = None, password: str | None = None, fingerprint: str | None = None,
                 ask_code=None):
        self.ask_code = ask_code
        if fingerprint:
            self.login = ("/auth/login", {"fingerprint": fingerprint})
        else:
            self.login = ("/users/login", {"email": email, "password": password})

    def execute(self, ctx: dict) -> ActionResult:
        token, why = session_token(*self.login, self.ask_code)
        if not token:
            return ActionResult(ok=False, data={}, error=why)
        request = {"name": BILLING_KEY_NAME, "scopes": ["billing"]}

        def mint(json_body: dict) -> requests.Response:
            return request_same_origin(
                _send, "POST", f"{base_url()}/keys", headers={"Authorization": f"Bearer {token}"}, json=json_body,
                timeout=REQUEST_TIMEOUT,
            )

        try:
            key_response = mint(request)
            asked = _two_factor_detail(key_response) if key_response.status_code == 400 else None
            if asked:
                # DAH-8086: two-factor on, so the server wants a code before it mints; sent only now, as an older
                # server refuses the field. The sign-in's code is spent: ask_code prompts for the next one.
                code = self.ask_code(KEY_CODE_PROMPT, prompt_only=True) if self.ask_code else None
                if not code:
                    return ActionResult(ok=False, data={}, error=f"{asked} Run it in a terminal to be asked for a code.")
                key_response = mint({**request, "totp_code": code})
        except (requests.RequestException, LiumError) as e:
            return ActionResult(ok=False, data={}, error=f"billing key request failed: {e}")

        body = _json_object(key_response)
        if key_response.status_code >= 400:
            detail = body.get("detail") or body.get("message") or (body.get("error") or {}).get("message")
            return ActionResult(ok=False, data={}, error=str(detail or f"HTTP {key_response.status_code}"))
        if body.get("scopes") != ["billing"]:
            # never keep a key as the money key when the server widened or changed its scopes; take it back
            revoked = self._revoke(token, body.get("id"))
            return ActionResult(
                ok=False,
                data={"billing_api_key_id": body.get("id"), "revoked": revoked},
                error=f"the server minted scopes {body.get('scopes')}, not ['billing']; key {body.get('id')} "
                      + ("was revoked" if revoked else "could not be revoked — revoke it on https://lium.io"),
            )
        key = body.get("key") or body.get("api_key")
        if not key:
            return ActionResult(ok=False, data={}, error="the server returned no key")

        config.set(BILLING_KEY_OPTION, key)
        config.set(BILLING_KEY_BOUND_OPTION, rent_key_tag(config.get("api.api_key")) or "")
        return ActionResult(ok=True, data={"billing_api_key": key, "billing_api_key_id": body.get("id")})

    @staticmethod
    def _revoke(token: str, key_id) -> bool:
        if not key_id:
            return False
        try:
            response = request_same_origin(
                _send, "DELETE", f"{base_url()}/keys/{quote(str(key_id), safe='')}",
                headers={"Authorization": f"Bearer {token}"}, timeout=REQUEST_TIMEOUT,
            )
        except (requests.RequestException, LiumError):
            return False
        return response.status_code < 400
