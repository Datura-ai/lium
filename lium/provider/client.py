"""Top-level façade for the provider SDK.

``ProviderClient`` is the single class consumed by ``lium/cli/provider/*`` (M2+)
and by external agents. It composes ``PortalHTTP``, ``TokenStore``, and a
``Signer`` (defaulting to ``LocalKeypairSigner``).

M1 ships:

- constructor + lazy authentication
- ``login()``  -- hotkey-signature -> JWT exchange (A2 wire format)
- ``logout()`` -- clears the local token cache
- ``whoami()`` -- ``GET /auth/me`` for session liveness
- ``status()`` -- aggregated portal/metagraph snapshot

M3 will add the executor lifecycle; M4 the SSH node-install; M5 the AC9 demo.
"""

from __future__ import annotations

import logging
import platform
import re as _re
import time
from typing import Any, Callable

from lium.provider._routes import (
    CLI_LOGIN,
    CLI_LOGIN_POLL,
    CLI_LOGIN_TOKEN,
    DISCORD_OAUTH_URL,
    ESTIMATED_REWARDS,
    EXECUTOR_BY_ID,
    EXECUTOR_MACHINE_ADDED,
    EXECUTOR_MACHINE_REQUESTS,
    EXECUTOR_MIN_GPU_FOR_RENTAL,
    EXECUTOR_NOTICE_PERIOD,
    EXECUTOR_PODS,
    EXECUTOR_VERIFICATION,
    EXECUTORS,
    INTRO_PRICE,
    LOGIN_EMAIL,
    LOGIN_FLEXIBLE,
    LOGIN_TOTP,
    MACHINE_REQUEST_BY_ID,
    MACHINE_REQUESTS,
    MACHINES,
    ME,
    MINER_OPT_IN,
    MINERS_OVERVIEW,
    PROVIDER_LEDGER_DAILY,
    SET_EMAIL,
    SET_MACHINE_REQUEST_SUBSCRIPTION,
    SET_PASSWORD,
    SYNC_EXECUTOR_CENTRAL_MINER,
    SYNC_EXECUTOR_MINER_PORTAL,
    UPDATE_ADDRESS,
    UPDATE_GPU,
    UPDATE_PRICE,
    UPDATE_TIER,
)
from lium.provider.auth import LocalKeypairSigner, Signer, build_login_payload
from lium.provider.chain_stack import missing_chain_stack_message
from lium.provider.errors import (
    ARG_INVALID,
    HOTKEY_NOT_REGISTERED,
    PORTAL_AUTH_EXPIRED,
    PORTAL_AUTH_INVALID,
    PORTAL_AUTH_TOTP_INVALID,
    PORTAL_AUTH_PASSKEY_ONLY,
    PORTAL_AUTH_TOTP_REQUIRED,
    PORTAL_FORBIDDEN,
    PORTAL_REQUEST_REJECTED,
    ProviderAuthError,
    ProviderConfigError,
    ProviderError,
)
from lium.provider.models import (
    AddExecutorPayload,
    LoginResponse,
    NoticePeriodPayload,
    NotifyMachineAddedPayload,
    OptInStatusResponse,
    ProviderStatus,
    SafeProviderResponse,
    SetEmailPayload,
    SetIntroPricePayload,
    SetMachineRequestSubscriptionPayload,
    SetMinGpuCountForRentalPayload,
    SetOptInRequest,
    SetPasswordPayload,
    UpdateAddressPayload,
    UpdateGpuPayload,
    UpdatePricePayload,
    UpdateTierPayload,
    ValidatorWeight,
)
from lium.provider.portal_http import DEFAULT_PORTAL_URL, PortalHTTP
from lium.provider.token_store import (
    CachedToken,
    TokenStore,
    portal_origin,
    with_refresh_retry,
)

logger = logging.getLogger("lium.provider.client")


class ProviderClient:
    """Browserless mining onboarding client for SN51.

    Args:
        coldkey: bittensor coldkey name (used to load the wallet for hotkey
            signing). Only required when ``signer`` is None.
        hotkey: bittensor hotkey name. Required if ``signer`` is None.
        portal_url: portal origin; defaults to production.
        token_store: optional custom :class:`TokenStore`; tests inject one.
        http: optional custom :class:`PortalHTTP`; tests inject one.
        signer: optional custom :class:`Signer`. v1 default is
            ``LocalKeypairSigner`` constructed lazily from the wallet at
            ``~/.bittensor/wallets/<coldkey>/hotkeys/<hotkey>``.
        account: the ``miner_hotkey`` of an account made with e-mail or Google (an opaque account id, no key
            to sign with): the session cached by :meth:`login_email` is used and the account id stands in for
            the hotkey. Ignored when ``hotkey`` or ``signer`` is given.
        api_token: a provider API token (``lpk_…``, minted in the portal) sent as the bearer; the account id
            comes from ``GET /auth/me``. Works for any account, Google-only included. Ignored like ``account``.
    """

    def __init__(
        self,
        coldkey: str | None = None,
        hotkey: str | None = None,
        *,
        portal_url: str | None = None,
        token_store: TokenStore | None = None,
        http: PortalHTTP | None = None,
        signer: Signer | None = None,
        account: str | None = None,
        api_token: str | None = None,
    ) -> None:
        if signer is None and hotkey is None and account is None and api_token is None:
            raise ValueError("ProviderClient requires signer=, hotkey=, account= or api_token=")
        self.coldkey = coldkey
        self.hotkey = hotkey
        keyless = signer is None and hotkey is None
        self.api_token = api_token if keyless else None
        # with a token, the account id is read from /auth/me on first use (_safe_hotkey)
        self.account = account if keyless and not self.api_token else None
        self.portal_url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/")
        self.portal_origin = portal_origin(self.portal_url)
        self._signer: Signer | None = signer
        self._token_store = token_store or TokenStore()
        self._cached_token: CachedToken | None = None
        # Asked for the authenticator code (or a recovery code) when the portal
        # answers a sign-in with ``mfa_required``; None refuses that sign-in.
        self.totp_code: Callable[[], str] | None = None
        # Asked instead of ``totp_code`` for a sign-in only: an empty answer means "confirm in the browser".
        self.sign_in_code: Callable[[], str] | None = None
        # Runs the browser second step (DAH-7580): gets a start function (taking the loopback fields), a poll
        # function and a redeem function, returns the sign-in answer or None when it expired. None keeps the
        # code-only sign-in.
        self.confirm_in_browser: Callable[..., dict | None] | None = None
        # True once a sign-in of this client needed a code: only such an account is asked again
        # for a step-up (`set_email`), so an account without an authenticator is never prompted.
        self._totp_in_use = False
        # ``http`` is built lazily so tests can inject a session and so we
        # don't open a connection pool until first request.
        self._http = http or PortalHTTP(
            base_url=self.portal_url,
            token_provider=self._current_token,
        )

    # ------------------------------------------------------------------
    # Public API

    @property
    def hotkey_ss58(self) -> str:
        """Return the hotkey ss58 address resolved via the active signer."""
        return self.signer.ss58_address

    @property
    def signer(self) -> Signer:
        """Lazily materialise the default :class:`Signer`."""
        if self._signer is None:
            self._signer = self._default_signer()
        return self._signer

    def login(self, *, force: bool = False) -> LoginResponse:
        """Exchange a hotkey signature for a JWT.

        If a non-expired token is cached for this hotkey and ``force`` is
        False, it is checked with ``GET /auth/me`` and returned when the
        portal still accepts it. A 401 means the portal ended the session
        before its expiry (sign-out everywhere, a password or e-mail change,
        an admin revoke): the entry is dropped and the hotkey signs in again.
        """
        signer = self.signer
        if not force:
            cached = with_refresh_retry(
                lambda: self._token_store.load(signer.ss58_address, origin=self.portal_origin)
            )
            if cached is not None and not self._session_ended(cached):
                self._cached_token = cached
                # We still need the SafeProviderResponse for callers; fetch
                # /auth/me lazily via ``whoami``. For the cached path we
                # synthesise a minimal LoginResponse with a hotkey-only provider
                # body so the contract is non-None.
                provider_body = SafeProviderResponse(
                    id=cached.provider_id or "",
                    miner_hotkey=signer.ss58_address,
                    provider_coldkey="",
                    created_at="",
                    updated_at="",
                )
                return LoginResponse(provider=provider_body, token=cached.token)
            if cached is not None:
                with_refresh_retry(lambda: self._token_store.clear(signer.ss58_address, origin=self.portal_origin))

        payload = build_login_payload(signer)
        response = _login_response(self._signature_login(payload))
        self._totp_in_use = response.mfa_required
        if response.mfa_required:
            response = self._finish_totp_sign_in(response)
        if not response.token:
            raise ProviderAuthError(
                "portal sign-in returned no session token",
                code=PORTAL_AUTH_INVALID,
                context={"provider_id": response.provider.id},
            )

        self._cached_token = with_refresh_retry(
            lambda: self._token_store.save(
                signer.ss58_address, response.token, provider_id=response.provider.id, origin=self.portal_origin
            )
        )
        return response

    def _signature_login(self, payload: dict) -> Any:
        """``POST /auth/login-flexible`` with a signature. The portal answers a hotkey that has no account and is not
        registered on the subnet with a 401 whose detail names ``miner``; every other 401 there names ``signature``.
        That 401 is no token problem, so it is raised as HOTKEY_NOT_REGISTERED, not "re-login"."""
        try:
            return self._http.post(LOGIN_FLEXIBLE, json_body=payload, auth=False)
        except ProviderAuthError as e:
            body = (e.context or {}).get("body")
            detail = body.get("detail") if isinstance(body, dict) else None
            if e.code != PORTAL_AUTH_INVALID or not isinstance(detail, dict) or "miner" not in detail:
                raise
            raise ProviderAuthError(str(detail["miner"]), code=HOTKEY_NOT_REGISTERED, context=e.context) from e

    def _finish_totp_sign_in(self, response: LoginResponse) -> LoginResponse:
        """Finish a sign-in the portal answered with ``mfa_required``: the authenticator code, or the browser step."""
        ask = self.sign_in_code or self.totp_code
        if ask is None and self.confirm_in_browser is None:
            raise ProviderAuthError(
                "this account has an authenticator app: pass --totp-code-stdin and send the code on stdin, or run "
                "`lium provider portal login` in a terminal to be asked for it",
                code=PORTAL_AUTH_TOTP_REQUIRED,
            )
        if not response.mfa_token:
            raise ProviderAuthError(
                "portal asked for an authenticator code without a challenge",
                code=PORTAL_AUTH_INVALID,
                context={"provider_id": response.provider.id},
            )
        code = ask().strip() if ask else ""
        if not code:
            return self._browser_sign_in(response.mfa_token)
        totp_payload = {"mfa_token": response.mfa_token, "code": code}
        try:
            return _login_response(
                self._http.post(LOGIN_TOTP, json_body=totp_payload, auth=False)
            )
        except ProviderAuthError as e:
            # the portal answers a wrong code with 403, which elsewhere means a refused action
            if e.code != PORTAL_FORBIDDEN:
                raise
            if not _is_passkey_only(e):
                raise ProviderAuthError(
                    "wrong or expired authenticator code", code=PORTAL_AUTH_TOTP_INVALID, context=e.context
                ) from e
            if self.confirm_in_browser is None:
                raise ProviderAuthError(
                    "this account signs in with passkeys only: run `lium provider portal login` to confirm the "
                    "sign-in in a browser, or use `lium provider portal login --token` and a portal API token",
                    code=PORTAL_AUTH_PASSKEY_ONLY,
                    context=e.context,
                ) from e
            return self._browser_sign_in(response.mfa_token)

    def _browser_sign_in(self, mfa_token: str) -> LoginResponse:
        """The second step in a browser page: ``/auth/cli-login``, then poll until approved (DAH-7580)."""
        if self.confirm_in_browser is None:
            raise ProviderAuthError("an empty authenticator code", code=PORTAL_AUTH_TOTP_INVALID)
        def redeem(code: str, code_verifier: str) -> dict:
            try:
                return self._http.post(
                    CLI_LOGIN_TOKEN, json_body={"code": code, "code_verifier": code_verifier}, auth=False
                )
            except ProviderError as e:
                # 400: the code expired, was used, or the verifier does not match
                if e.code != PORTAL_REQUEST_REJECTED:
                    raise
                raise ProviderAuthError(
                    "the browser sign-in expired or was already used: run the login again", code=PORTAL_AUTH_EXPIRED
                ) from e

        answer = self.confirm_in_browser(
            lambda loopback: self._http.post(
                CLI_LOGIN,
                json_body={"mfa_token": mfa_token, "device_name": platform.node() or None, **loopback},
                auth=False,
            ),
            lambda session_id: self._http.get(CLI_LOGIN_POLL.format(session_id=session_id), auth=False),
            redeem,
        )
        if answer is None:
            raise ProviderAuthError(
                "the browser sign-in expired or was already used: run the login again", code=PORTAL_AUTH_EXPIRED
            )
        return _login_response(answer)

    def login_email(self, email: str, password: str) -> LoginResponse:
        """``POST /auth/login-email``: sign in to an account made with e-mail (no key of its own).

        The session is cached under the account id (``miner_hotkey``), which then stands in for the hotkey.
        """
        response = _login_response(
            self._http.post(LOGIN_EMAIL, json_body={"email": email, "password": password}, auth=False)
        )
        self._totp_in_use = response.mfa_required
        if response.mfa_required:
            response = self._finish_totp_sign_in(response)
        if not response.token:
            raise ProviderAuthError(
                "portal sign-in returned no session token",
                code=PORTAL_AUTH_INVALID,
                context={"provider_id": response.provider.id},
            )
        self.account = response.provider.miner_hotkey
        self._cached_token = with_refresh_retry(
            lambda: self._token_store.save(self.account, response.token, provider_id=response.provider.id, origin=self.portal_origin)
        )
        return response

    def _session_ended(self, cached: CachedToken) -> bool:
        """True when the portal answers 401 to ``cached``; any other failure (offline, 5xx) keeps it, as before."""
        self._cached_token = cached
        try:
            self.whoami()
        except ProviderAuthError as e:
            if e.code in (PORTAL_AUTH_INVALID, PORTAL_AUTH_EXPIRED):
                self._cached_token = None
                return True
        except ProviderError as e:
            if e.code == ARG_INVALID:
                raise
            logger.debug("cached session not checked: %s", e)
        return False

    def logout(self) -> None:
        """Clear the local token cache for this hotkey.

        This is a client-side operation only; the portal does not expose a
        token-revocation endpoint as of the snapshot SHA. The cached entry
        is removed so the next call triggers a fresh login.
        """
        self._cached_token = None
        signer_addr: str | None
        try:
            signer_addr = self.account or self.signer.ss58_address
        except Exception:  # pragma: no cover - defensive
            signer_addr = None
        if signer_addr:
            with_refresh_retry(lambda: self._token_store.clear(signer_addr, origin=self.portal_origin))

    def whoami(self) -> dict[str, Any]:
        """Call ``GET /auth/me`` and return the raw JSON body.

        Used by ``portal whoami`` (M2) and as a session liveness check by
        ``status``. Returns a dict so callers can introspect new fields
        without forcing a model bump.
        """
        return self._http.get(ME)

    def status(
        self,
        *,
        netuid: int = 51,
        metagraph_factory: object | None = None,
    ) -> ProviderStatus:
        """Aggregate registration / portal / executor / weights snapshot.

        ``status`` degrades gracefully: any individual source that raises is
        appended to ``warnings`` and other sources continue. AC8 is the only
        ``status`` consumer that currently requires the metagraph branch;
        portal-only flows can call ``status()`` and ignore weights.

        Args:
            netuid: subnet to inspect.
            metagraph_factory: optional callable returning a metagraph-like
                object with ``hotkeys`` (list[str]) and ``weights`` (dict or
                2D iterable). Used by tests to stub bittensor.
        """
        warnings: list[str] = []
        out = ProviderStatus(
            hotkey=self._safe_hotkey(),
            coldkey=self.coldkey,
            netuid=netuid,
        )

        # Portal / auth liveness.
        provider_id: str | None = None
        try:
            me_body = self.whoami()
            out.portal_session_active = True
            out.discord_connected = discord_connected_from_profile(me_body)
            if out.discord_connected is not None:
                out.extra_incentive_eligible = out.discord_connected
                if not out.discord_connected:
                    warnings.append(
                        "discord: not connected; extra incentives are disabled"
                    )
            # /auth/me returns a flat dict: {provider_id, miner_hotkey, ...}.
            # Older / alternate shapes (nested {provider: {id: ...}}) are also
            # accepted so unit fixtures and any future portal rev land cleanly.
            if isinstance(me_body, dict):
                provider_id = (
                    me_body.get("provider_id")
                    or me_body.get("miner_id")
                    or me_body.get("id")
                )
                if not provider_id:
                    nested = me_body.get("provider")
                    if isinstance(nested, dict):
                        provider_id = nested.get("id") or nested.get("provider_id")
        except ProviderAuthError as e:
            out.portal_session_active = False
            warnings.append(f"whoami: {e.code}")
        except ProviderError as e:
            if e.code == ARG_INVALID:
                raise  # a bad portal URL is the caller's input error, not a portal that is down
            out.portal_session_active = False
            warnings.append(f"whoami: {e.code}")
        out.provider_id = provider_id

        # Node list (skip silently if portal not authed). Scoped to this
        # hotkey: the portal's ``GET /executors`` is a global listing and
        # would otherwise report other providers' nodes as ours.
        if out.portal_session_active and not out.hotkey:
            # Without the ss58 the only listing available is the portal's global one, which
            # would count every provider's nodes as ours (the same refusal `node list` makes with ARG_INVALID).
            warnings.append(
                f"nodes: the ss58 address of hotkey {self.hotkey!r} is not resolvable (no local wallet), "
                "so the node count is skipped; `lium provider node list --miner-hotkey <ss58>` lists them"
            )
        elif out.portal_session_active:
            try:
                from lium.provider._routes import EXECUTORS
                from lium.provider.models import ExecutorInfo

                params = {"miner_hotkey": out.hotkey}
                body = self._http.get(EXECUTORS, params=params)
                rows = body.get("data") if isinstance(body, dict) else body
                if not isinstance(rows, list):
                    rows = []
                nodes = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        nodes.append(ExecutorInfo.model_validate(row))
                    except Exception:  # pragma: no cover - defensive
                        continue
                out.nodes = nodes
                out.node_count = len(nodes)
            except ProviderError as e:
                warnings.append(f"nodes: {e.code}")

        # Subnet registration + validator weights via metagraph.
        try:
            registered, weights = _read_metagraph(
                hotkey_ss58=out.hotkey,
                netuid=netuid,
                factory=metagraph_factory,
            )
            out.registered_on_subnet = registered
            out.validator_weights = weights
        except ProviderError as e:
            warnings.append(f"metagraph: {e}")
        except Exception as e:  # pragma: no cover - bittensor path
            warnings.append(f"metagraph: {type(e).__name__}")

        out.warnings = warnings
        return out

    def _token_account(self) -> str | None:
        if self.api_token and not self.account:
            try:
                self.account = self.whoami().get("miner_hotkey") or None
            except ProviderError:
                return None
        return self.account or None

    def _safe_hotkey(self) -> str | None:
        if self.api_token and not self.account and self._token_account() is None:
            return None
        if self.account:
            return self.account
        try:
            return self.signer.ss58_address
        except Exception:  # pragma: no cover - defensive
            return None

    def _own_hotkey_or_fail(self) -> str:
        """The scope for a default listing. When the signer cannot be materialised, refuse
        with the wallet's own error (or ARG_INVALID with no wallet named) instead of silently falling back
        to the portal's global view — that fallback is the very confusion DAH-2935
        removes (a zero-node account reading 1,538 rows as its own)."""
        account = self._token_account()
        if account:
            return account
        try:
            return self.signer.ss58_address
        except ProviderError:
            raise  # the wallet's own error names the cause: missing file, wrong password, newer file format
        except Exception:
            raise ProviderError(
                f"cannot resolve the ss58 address of hotkey {self.hotkey!r} (no local wallet)",
                code=ARG_INVALID,
                hint="Pass --miner-hotkey <ss58> for one provider, or --all for the portal's global listing.",
            ) from None

    # ------------------------------------------------------------------
    # Profile / configuration
    #
    # Path-segment validators below: every public method that interpolates a
    # caller-supplied string into a portal URL runs that string through
    # ``_safe_id`` / ``_safe_hotkey_segment``. Catches poisoned env vars or
    # stray ``..`` segments before they hit the wire.

    def set_email(self, email: str) -> dict[str, Any]:
        """``POST /auth/set-email`` -- update the provider's contact email.

        The portal takes a new address only from a session signed in within
        the last few minutes, so this signs in with the hotkey first. A new
        address ends every earlier session and the answer carries the
        caller's new ``token``: it is stored in place of the old one and
        left out of the returned profile, which callers may print.

        An account with an authenticator app spends one code on that sign-in
        and needs a second for the address itself, so the code source is
        asked twice; each code is accepted once. An account without one is
        asked nothing: the sign-in above says which it is.
        """
        payload = _build_payload(SetEmailPayload, email=email)
        self.login(force=True)
        if self._totp_in_use and self.totp_code:
            payload = _build_payload(
                SetEmailPayload, email=email, totp_code=self.totp_code().strip()
            )
        try:
            body = self._http.post(SET_EMAIL, json_body=payload)
        except ProviderAuthError as e:
            # the portal refuses a wrong step-up code with the same 403 it uses for a forbidden action
            if not (self._totp_in_use and e.code == PORTAL_FORBIDDEN):
                raise
            raise ProviderAuthError(
                "wrong or expired authenticator code", code=PORTAL_AUTH_TOTP_INVALID, context=e.context
            ) from e
        token = body.pop("token", None) if isinstance(body, dict) else None
        if isinstance(token, str) and token:
            ss58 = self.signer.ss58_address
            provider_id = self._cached_token.provider_id if self._cached_token else None
            self._cached_token = with_refresh_retry(
                lambda: self._token_store.save(ss58, token, provider_id=provider_id, origin=self.portal_origin)
            )
        return body

    def set_password(
        self, new_password: str, *, wait_for_fresh_timestamp: bool = True
    ) -> dict[str, Any]:
        """``POST /auth/set-password`` using fresh hotkey signature auth.

        The backend replay guard keys nonces by ``(hotkey, timestamp)``.
        Waiting for a new second avoids flakiness when automation calls
        ``portal login`` and ``config set-password`` back-to-back.
        """
        if wait_for_fresh_timestamp:
            _wait_until_next_timestamp_second()
        payload = {
            **build_login_payload(self.signer),
            "new_password": new_password,
        }
        return self._http.post(
            SET_PASSWORD,
            json_body=_build_payload(SetPasswordPayload, **payload),
            auth=False,
        )

    def create_discord_oauth_authorization_url(self) -> str:
        """``GET /auth/me/discord/oauth-url`` and return the OAuth URL."""
        body = self._http.get(DISCORD_OAUTH_URL)
        authorization_url = (
            body.get("authorization_url") if isinstance(body, dict) else None
        )
        if not isinstance(authorization_url, str) or not authorization_url:
            raise ProviderError(
                "portal returned an unexpected Discord OAuth URL response shape",
                code="PORTAL_CONTRACT_DRIFT",
                context={"body": _summarise_body(body)},
            )
        return authorization_url

    def set_machine_request_subscription(self, gpu_types: list[str]) -> dict[str, Any]:
        """``POST /auth/set-machine-request-subscription``.

        Sets the list of GPU types the provider wants notifications about.
        """
        payload = _build_payload(
            SetMachineRequestSubscriptionPayload,
            machine_request_subscription=list(gpu_types),
        )
        return self._http.post(SET_MACHINE_REQUEST_SUBSCRIPTION, json_body=payload)

    def set_opt_in_status(self, opt_in: bool) -> OptInStatusResponse:
        """``POST /miners/opt-in`` -- toggle the lium.io central miner server.

        ``True`` opts the provider in (use lium.io's central miner), ``False``
        opts back out (provider runs their own central miner).
        """
        payload = _build_payload(SetOptInRequest, opt_in_status=opt_in)
        body = self._http.post(MINER_OPT_IN, json_body=payload)
        try:
            return OptInStatusResponse.model_validate(body)
        except Exception as e:
            raise ProviderError(
                "portal returned an unexpected opt-in response shape",
                code="PORTAL_CONTRACT_DRIFT",
                cause=e,
                context={"body": _summarise_body(body)},
            ) from e

    # ------------------------------------------------------------------
    # Node (executor) lifecycle
    #
    # User-facing terminology is "node". The HTTP route paths the portal
    # exposes still use ``/executors/...`` -- those route constants and
    # backend-DTO mirror models keep their original names since they
    # literally mirror the on-the-wire protocol.

    def list_nodes(
        self,
        *,
        miner_hotkey: str | None = None,
        page: int | None = None,
        limit: int | None = None,
        all_miners: bool = False,
    ) -> dict[str, Any]:
        """``GET /executors`` -- paginated node list.

        The portal endpoint is a global listing (its frontend exposes an
        "All miners" mode), so without a ``miner_hotkey`` filter it returns
        every provider's nodes. Default to the caller's own hotkey so the
        result describes *this* provider's fleet; pass ``all_miners=True``
        for the unfiltered view, or ``miner_hotkey`` for another provider.

        Returns the raw envelope (``{data: [...], total, page, limit}``) so
        list callers can read pagination metadata.
        """
        params: dict[str, Any] = {}
        if miner_hotkey is None and not all_miners:
            miner_hotkey = self._own_hotkey_or_fail()
        if miner_hotkey is not None:
            params["miner_hotkey"] = _safe_hotkey_segment(miner_hotkey)
        if page is not None:
            params["page"] = page
        if limit is not None:
            params["limit"] = limit
        return self._http.get(EXECUTORS, params=params or None)

    def get_node(self, node_id: str) -> dict[str, Any]:
        """``GET /executors/{id}`` -- fetch one node's full record."""
        return self._http.get(
            EXECUTOR_BY_ID.format(id=_safe_id(node_id, label="node_id"))
        )

    def provider_overview(self) -> dict[str, Any]:
        """``GET /miners/overview`` -- the signed-in provider's Overview page in one call.

        Returns the unwrapped object; ``node_rows[].idle_pay_reasons`` carries the
        validator's reasons an idle node earned nothing in its last cycle.
        """
        body = self._http.get(MINERS_OVERVIEW)
        if isinstance(body, dict) and isinstance(body.get("data"), dict):
            return body["data"]
        return body if isinstance(body, dict) else {}

    def get_node_verification(self, node_id: str) -> dict[str, Any]:
        """``GET /executors/{id}/verification`` -- which validator step the
        node is on, elapsed and estimated time left while a check runs; the
        last run's per-step timeline otherwise (portal DAH-3019)."""
        return self._http.get(
            EXECUTOR_VERIFICATION.format(id=_safe_id(node_id, label="node_id"))
        )

    def add_node(
        self,
        *,
        gpu_type: str,
        ip_address: str,
        port: int,
        price_per_gpu: float,
        gpu_count: int,
        tier: str | None = None,
    ) -> dict[str, Any]:
        """``POST /executors`` -- queue an add-node request to the miner.

        The portal returns a queued message; the actual add happens via the
        miner WebSocket consumer. Callers typically poll ``list_nodes``
        afterwards.
        """
        payload = _build_payload(
            AddExecutorPayload,
            gpu_type=gpu_type,
            ip_address=ip_address,
            port=port,
            price_per_gpu=price_per_gpu,
            gpu_count=gpu_count,
            tier=tier,
        )
        if tier is None:
            del payload["tier"]  # not sent, the portal picks: Spot, or the tier a node re-added within 7 days had
        return self._http.post(EXECUTORS, json_body=payload)

    def delete_node(self, node_id: str) -> dict[str, Any]:
        """``DELETE /executors/{id}`` -- remove a node."""
        return self._http.delete(
            EXECUTOR_BY_ID.format(id=_safe_id(node_id, label="node_id"))
        )

    def update_node_price(self, node_id: str, price_per_gpu: float) -> dict[str, Any]:
        """``POST /executors/{id}/update-price``."""
        payload = _build_payload(UpdatePricePayload, price_per_gpu=price_per_gpu)
        return self._http.post(
            UPDATE_PRICE.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    def set_node_intro_price(
        self, node_id: str, intro_price_per_gpu: float | None, intro_hours: int | None
    ) -> dict[str, Any]:
        """``PUT /executors/{id}/intro-price`` -- both None removes the intro price."""
        payload = _build_payload(
            SetIntroPricePayload,
            hint_for=lambda _e: _INTRO_PRICE_HINT,
            intro_price_per_gpu=intro_price_per_gpu,
            intro_hours=intro_hours,
        )
        return self._http.put(
            INTRO_PRICE.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    def update_node_gpu(
        self, node_id: str, *, gpu_type: str, gpu_count: int
    ) -> dict[str, Any]:
        """``POST /executors/{id}/update-gpu``."""
        payload = _build_payload(
            UpdateGpuPayload, gpu_type=gpu_type, gpu_count=gpu_count
        )
        return self._http.post(
            UPDATE_GPU.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    def set_node_tier(self, node_id: str, tier: str) -> dict[str, Any]:
        """``POST /executors/{id}/update-tier`` -- secure, flex or spot; the portal allows one change per 24 hours."""
        payload = _build_payload(UpdateTierPayload, tier=tier)
        return self._http.post(
            UPDATE_TIER.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    def update_node_address(
        self, node_id: str, *, ip_address: str, port: int
    ) -> dict[str, Any]:
        """``POST /executors/{id}/update-address`` -- move a node to a new ip:port, keeping its id."""
        payload = _build_payload(UpdateAddressPayload, ip_address=ip_address, port=port)
        return self._http.post(
            UPDATE_ADDRESS.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    def set_min_gpu_for_rental(self, node_id: str, min_count: int) -> dict[str, Any]:
        """``POST /executors/{id}/min-gpu-count-for-rental``."""
        payload = _build_payload(
            SetMinGpuCountForRentalPayload, min_gpu_count_for_rental=min_count
        )
        return self._http.post(
            EXECUTOR_MIN_GPU_FOR_RENTAL.format(
                id=_safe_id(node_id, label="node_id")
            ),
            json_body=payload,
        )

    def unset_min_gpu_for_rental(self, node_id: str) -> dict[str, Any]:
        """``DELETE /executors/{id}/min-gpu-count-for-rental``."""
        return self._http.delete(
            EXECUTOR_MIN_GPU_FOR_RENTAL.format(
                id=_safe_id(node_id, label="node_id")
            )
        )

    def node_pods(self, node_id: str) -> dict[str, Any]:
        """``GET /executors/{id}/pods`` -- rented pods on a node."""
        return self._http.get(
            EXECUTOR_PODS.format(id=_safe_id(node_id, label="node_id"))
        )

    def node_machine_requests(self, node_id: str) -> dict[str, Any]:
        """``GET /executors/{id}/machine-requests``."""
        return self._http.get(
            EXECUTOR_MACHINE_REQUESTS.format(id=_safe_id(node_id, label="node_id"))
        )

    def create_notice_period(
        self,
        node_id: str,
        *,
        starting_at: str | None = None,
        period_in_minute: int | None = None,
        reason: str | None = None,
        permanent_removal: bool = False,
    ) -> dict[str, Any]:
        """``POST /executors/{id}/notice-period``.

        Pass ``starting_at`` with ``period_in_minute`` for maintenance or
        ``permanent_removal=True`` for a removal; see
        :class:`~lium.provider.models.NoticePeriodPayload`. A call with no
        fields posts an empty body, as it always has.
        """
        if starting_at is None and period_in_minute is None and reason is None and not permanent_removal:
            body: dict[str, Any] = {}
        else:
            body = _build_payload(
                NoticePeriodPayload,
                hint_for=_notice_period_hint,
                starting_at=starting_at,
                period_in_minute=period_in_minute,
                reason=reason,
                permanent_removal=permanent_removal,
            )
        return self._http.post(
            EXECUTOR_NOTICE_PERIOD.format(id=_safe_id(node_id, label="node_id")),
            json_body=body,
        )

    def delete_notice_period(self, node_id: str) -> dict[str, Any]:
        """``DELETE /executors/{id}/notice-period``."""
        return self._http.delete(
            EXECUTOR_NOTICE_PERIOD.format(id=_safe_id(node_id, label="node_id"))
        )

    def notify_machine_added(
        self, node_id: str, machine_request_id: str
    ) -> dict[str, Any]:
        """``POST /executors/{id}/machine-added``."""
        payload = _build_payload(
            NotifyMachineAddedPayload, machine_request_id=machine_request_id
        )
        return self._http.post(
            EXECUTOR_MACHINE_ADDED.format(id=_safe_id(node_id, label="node_id")),
            json_body=payload,
        )

    # ------------------------------------------------------------------
    # Sync (batch) operations
    #
    # SDK method names match the user-facing CLI verbs (``sync from-/to-
    # miner-server``). The HTTP route names retain the legacy "executor"
    # spelling and are intentionally NOT re-exposed in method names; the
    # mapping is:
    #
    #   CLI verb                  | SDK method                   | HTTP route                              | frontend button label
    #   ------------------------- | ---------------------------- | --------------------------------------- | ----------------------
    #   sync from-miner-server    | sync_nodes_from_miner_server | /executors/sync-executor-central-miner  | "Sync From Miner Server"
    #   sync to-miner-server      | sync_nodes_to_miner_server   | /executors/sync-executor-miner-portal   | "Sync Into Miner Server"

    def sync_nodes_from_miner_server(self) -> dict[str, Any]:
        """Pull node state from the central miner server (frontend label 'Sync From Miner Server')."""
        return self._http.post(SYNC_EXECUTOR_CENTRAL_MINER)

    def sync_nodes_to_miner_server(self) -> dict[str, Any]:
        """Push node state to the central miner server (frontend label 'Sync Into Miner Server')."""
        return self._http.post(SYNC_EXECUTOR_MINER_PORTAL)

    # ------------------------------------------------------------------
    # Read-only queries

    def billing_history(self, *, start_day: str | None = None, end_day: str | None = None) -> dict[str, Any]:
        """``GET /provider-ledger/daily``: the signed-in provider's earnings, one row per UTC day and kind.

        The account comes from the session, so there is no hotkey to pass (DAH-4627: the public ``/billing``
        reads that took one are being retired). The portal defaults to the last 30 days; at most 90.
        """
        params = {key: value for key, value in (("from", start_day), ("to", end_day)) if value is not None}
        return self._http.get(PROVIDER_LEDGER_DAILY, params=params or None)

    def list_machine_requests(self) -> dict[str, Any]:
        """``GET /machine-requests`` -- pending tenant capacity asks.

        Two shapes. With at least one validator-verified node the portal returns a JSON array, which
        ``PortalHTTP`` wraps: ``{"data": [<request>, ...]}``. Without one it returns an object, passed through as
        ``{"tier": "aggregate", "open_requests": N, "by_gpu_class": [...], "by_hourly_budget_band": [...]}`` --
        counts only, no request id and no requester. Discriminate on ``body.get("tier")``.
        """
        return self._http.get(MACHINE_REQUESTS)

    def get_machine_request(self, request_id: str) -> dict[str, Any]:
        """``GET /machine-requests/{request_id}``.

        403 (``PORTAL_FORBIDDEN``) until one of the hotkey's nodes is verified by a validator.
        """
        return self._http.get(
            MACHINE_REQUEST_BY_ID.format(
                request_id=_safe_id(request_id, label="request_id")
            )
        )

    def list_machines(self) -> dict[str, Any]:
        """``GET /machines`` -- catalogue of GPU machine types."""
        return self._http.get(MACHINES)

    def estimated_rewards(self, **params: Any) -> dict[str, Any]:
        """``GET /machines/estimated-rewards`` with arbitrary query params."""
        return self._http.get(ESTIMATED_REWARDS, params=params or None)

    # ------------------------------------------------------------------
    # Internals

    def _current_token(self) -> str | None:
        """Token provider for ``PortalHTTP``: returns cached token or None.

        ``PortalHTTP`` invokes this on every request. We only return a
        token when one is cached AND not expired -- expired tokens are
        treated as "no token" so the caller gets a clean 401 path.
        """
        if self.api_token:
            return self.api_token
        if self._cached_token is not None and not self._cached_token.expired():
            return self._cached_token.token
        # Try a cache load without a network round-trip. We need the signer's
        # ss58 to key the cache; materialise it lazily via the property so a
        # fresh ``ProviderClient`` (e.g. for ``whoami``) can pick up a cached
        # token from a previous ``login`` invocation.
        try:
            ss58 = self.account or self.signer.ss58_address
        except ProviderError:
            # the wallet did not load (missing, unreadable format, wrong password): say that. Sending the request
            # without a token made the portal's 401 read "token rejected, re-login" though the login had worked
            raise
        except Exception:
            return None
        try:
            cached = with_refresh_retry(lambda: self._token_store.load(ss58, origin=self.portal_origin))
        except Exception:
            return None
        if cached is None:
            return None
        self._cached_token = cached
        return cached.token

    def _default_signer(self) -> Signer:
        """Build ``LocalKeypairSigner`` from ``coldkey`` + ``hotkey``."""
        if self.coldkey is None or self.hotkey is None:
            raise ValueError(
                "ProviderClient(coldkey, hotkey) is required when signer= is not provided"
            )
        # Lazy import to avoid pulling bittensor at import time.
        from lium.provider.wallet import load_hotkey_keypair

        keypair = load_hotkey_keypair(self.coldkey, self.hotkey)
        return LocalKeypairSigner(keypair)


# Path-segment validators. The goal is defense-in-depth against URL-path
# injection (poisoned env var, agent feeding stray ``/`` or ``..``) -- NOT
# semantic validation of the value's format. The portal remains the
# authority on what's a valid hotkey / executor UUID.
#
# Rejects: ``/``, ``?``, ``#``, ``%``, whitespace, anything outside the
# explicit allow-list. Also rejects strings made entirely of dots
# (``.``, ``..``, ...) since those are path-traversal segments.

_SAFE_ID = _re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _reject_dot_only(value: str) -> bool:
    return bool(value) and all(ch == "." for ch in value)


def _safe_id(value: str, *, label: str) -> str:
    """Validate a path segment (UUID, request id, hotkey, etc.).

    Permits alphanumerics plus ``.-_`` up to 128 chars. Rejects the
    all-dots strings (``.``, ``..``) that the regex would otherwise accept.
    """
    if (
        not isinstance(value, str)
        or not _SAFE_ID.match(value)
        or _reject_dot_only(value)
    ):
        raise ProviderError(
            f"invalid {label}: {value!r}",
            code=ARG_INVALID,
            hint="Path segments must be alphanumeric (or .-_), <=128 chars.",
        )
    return value


def _safe_hotkey_segment(value: str, *, label: str = "miner_hotkey") -> str:
    """Validate a hotkey going into a URL path (same constraints as ``_safe_id``)."""
    return _safe_id(value, label=label)


def _build_payload(model_class, /, hint_for=None, **kwargs) -> dict[str, Any]:
    """Construct a Pydantic payload model and serialise it.

    Converts a ``pydantic.ValidationError`` into ``ProviderError(ARG_INVALID)``
    with a flattened, human-readable hint so a CLI/agent caller sees a clean
    structured error instead of a Pydantic traceback.
    """
    try:
        return model_class(**kwargs).model_dump()
    except Exception as e:
        # Avoid importing pydantic here; ValidationError exposes ``.errors()``
        # but we only need the human-readable str() form.
        hint = hint_for(e) if hint_for is not None else None
        raise ProviderError(
            f"invalid payload for {model_class.__name__}: {e}",
            code=ARG_INVALID,
            cause=e,
            hint=hint or "Check field constraints: gpu_count >= 1, port 1-65535, valid email, etc.",
        ) from e


_NOTICE_PERIOD_FIELD_HINTS = {
    "starting_at": "starting_at: ISO 8601 with a UTC offset, e.g. 2026-10-01T09:00:00+00:00",
    "period_in_minute": "period_in_minute: 1-60 for maintenance, omitted for a permanent removal",
    "reason": "reason: at most 500 characters",
    "permanent_removal": "permanent_removal: True for a removal (no period_in_minute)",
}


_INTRO_PRICE_HINT = (
    "Check intro_price_per_gpu above 0 and intro_hours 24 to 720, given together (both None removes the intro price)"
)


def _notice_period_hint(exc: Exception) -> str | None:
    """Name the notice-period field(s) a validation error is about."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return None
    names: list[str] = []
    for err in errors():
        loc = err.get("loc") or ()
        if loc:
            name = str(loc[0])
            names.append(_NOTICE_PERIOD_FIELD_HINTS.get(name, name))
        else:
            names.append(_NOTICE_PERIOD_FIELD_HINTS["period_in_minute"])
            names.append(_NOTICE_PERIOD_FIELD_HINTS["permanent_removal"])
    return "Check " + "; ".join(dict.fromkeys(names)) if names else None


def _login_response(body: Any) -> LoginResponse:
    try:
        return LoginResponse.model_validate(body)
    except Exception as e:
        raise ProviderAuthError(
            "portal returned an unexpected login response shape",
            code=PORTAL_AUTH_INVALID,
            cause=e,
            context={"body": _summarise_body(body)},
        ) from e


def _summarise_body(body: Any, *, max_chars: int = 240) -> str:
    """Truncate a response body for inclusion in error context."""
    text = repr(body)
    return text if len(text) <= max_chars else text[:max_chars] + "..."


def discord_connected_from_profile(profile: dict[str, Any] | None) -> bool | None:
    """Return Discord connection state from a portal profile body.

    ``None`` means the field was unavailable, which is different from a
    known disconnected provider where ``discord_id`` is present but empty.
    """
    if not isinstance(profile, dict) or "discord_id" not in profile:
        return None
    return bool(profile.get("discord_id"))


def with_discord_eligibility(profile: dict[str, Any]) -> dict[str, Any]:
    """Copy a profile dict and add Discord incentive readiness fields."""
    enriched = dict(profile)
    connected = discord_connected_from_profile(enriched)
    enriched["discord_connected"] = connected
    enriched["extra_incentive_eligible"] = connected if connected is not None else None
    return enriched


def _wait_until_next_timestamp_second() -> None:
    """Wait until ``int(time.time())`` advances at least once."""
    start = int(time.time())
    while int(time.time()) <= start:
        time.sleep(0.05)


def _read_metagraph(
    *,
    hotkey_ss58: str | None,
    netuid: int,
    factory: object | None = None,
) -> tuple[bool | None, list[ValidatorWeight]]:
    """Best-effort read of registration + validator weights from metagraph.

    ``factory`` is a callable returning an object exposing ``hotkeys`` (list)
    and ``W`` (NxN weight matrix) -- the shape ``bittensor.metagraph(netuid)``
    yields. Tests inject a stub; the lazy import below keeps bittensor out of
    the M1/M2 hot path for unit tests that never touch this branch.
    """
    if hotkey_ss58 is None:
        return None, []
    if factory is None:
        try:
            import bittensor  # type: ignore[import-not-found]
        except ImportError as e:
            # Reachable since DAH-2553 made bittensor an extra. Say so, or the
            # caller reports "registered: unknown" with no way to learn why.
            raise ProviderConfigError(
                f"subnet registration needs the chain stack. Reason: "
                f"{missing_chain_stack_message()}",
                hint="",  # the reason names the fix; `lium init` is the renter's setup
                cause=e,
            )
        factory = bittensor.metagraph

    metagraph = factory(netuid=netuid) if callable(factory) else factory
    hotkeys = list(getattr(metagraph, "hotkeys", []) or [])
    if hotkey_ss58 not in hotkeys:
        return False, []
    provider_uid = hotkeys.index(hotkey_ss58)

    weights_attr = (
        getattr(metagraph, "W", None) or getattr(metagraph, "weights", None) or []
    )
    rows: list[ValidatorWeight] = []
    try:
        for v_uid, row in enumerate(weights_attr):
            if v_uid >= len(hotkeys):
                break
            try:
                weight_value = float(row[provider_uid])
            except (TypeError, ValueError, IndexError):
                continue
            if weight_value > 0:
                rows.append(
                    ValidatorWeight(
                        validator_hotkey=hotkeys[v_uid],
                        weight=weight_value,
                    )
                )
    except TypeError:
        # Non-iterable weights attribute -- treat as no data.
        return True, []
    return True, rows


__all__ = [
    "ProviderClient",
    "discord_connected_from_profile",
    "with_discord_eligibility",
]


# the portal's TOTP_APP_OFF_DETAIL: passkeys on, the authenticator app off
PASSKEY_ONLY_DETAIL = "The authenticator app is off for this account. Use a passkey."


def _is_passkey_only(error: ProviderAuthError) -> bool:
    body = (error.context or {}).get("body")
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("totp") == PASSKEY_ONLY_DETAIL

