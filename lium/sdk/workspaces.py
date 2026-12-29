"""Workspaces: teams with roles and a billing owner.

An API key acts in exactly one workspace and the server tells which on ``GET /users/me`` — that field
is also how this client knows the server has workspaces at all. Reads of the workspace the key acts
in work with the key; anything that reshapes a team (create, invite, remove, transfer billing,
delete) and anything on ``/keys`` but a key's own ``GET /keys/{id}/refusals`` is session-only on the
server, so those calls need a browser-session token (``Lium.workspaces.login`` or LIUM_SESSION_TOKEN) and
raise :class:`LiumSessionError` without one.

Workspaces and members come back as :class:`WorkspaceInfo` / :class:`WorkspaceMember`; the write
acknowledgements (``{"message": …}``), the invitation and the API-key rows are returned as the server's
JSON, because the CLI shows the server's own message and prints a key once — nothing reshapes them.
"""

import platform
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import requests

from .config import workspace_section
from .exceptions import LiumAuthError, LiumError, LiumSessionError, LiumTwoFactorRequired
from .models import WorkspaceInfo, WorkspaceMember

if TYPE_CHECKING:  # pragma: no cover
    from .client import Lium

WORKSPACE_HEADER = "X-Lium-Workspace-Id"
NOT_ENABLED = "Workspaces are not enabled on this server"
PASSKEY_ONLY = (
    "This account signs in with passkeys only: finish the sign-in in a browser "
    "(start_browser_second_step, or `lium workspaces login`)"
)
BROWSER_EXPIRED = "The browser sign-in expired or was already used: run `lium workspaces login` again"
NEEDS_SESSION = (
    "This needs a browser session, not an API key: run `lium workspaces login` "
    "(or set LIUM_SESSION_TOKEN)"
)


def _info(d: Dict[str, Any]) -> WorkspaceInfo:
    return WorkspaceInfo(
        id=d.get("id", ""),
        name=d.get("name", ""),
        role=d.get("role", ""),
        billing_owner_user_id=d.get("billing_owner_user_id", ""),
        pending_billing_owner_user_id=d.get("pending_billing_owner_user_id"),
        created_at=d.get("created_at"),
        is_personal=d.get("is_personal"),
    )


def _member(d: Dict[str, Any]) -> WorkspaceMember:
    return WorkspaceMember(
        user_id=d.get("user_id", ""),
        name=d.get("name", ""),
        email=d.get("email"),
        role=d.get("role", ""),
        is_billing_owner=bool(d.get("is_billing_owner")),
        joined_at=d.get("joined_at"),
    )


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


def no_saved_id(workspace: WorkspaceInfo, requested: str) -> str:
    """Why ``up`` / ``rm`` / ``move`` stop when the section of the saved key has no ``id``, and how to add it."""
    return (
        f"no workspace ID is saved for '{requested}'. Its key acts in {workspace.name} ({workspace.id}); if that is the "
        f"workspace you mean, add `id = {workspace.id}` under [{workspace_section(requested)}] in ~/.lium/config.ini"
    )


def has_workspace_key(lium: "Lium") -> bool:
    """Whether this run uses the key saved for a workspace: ``--workspace`` / LIUM_WORKSPACE, or the stored default's."""
    return lium.config.workspace_explicit or "[workspace." in lium.config.api_key_source


class WorkspacesClient:
    def __init__(self, lium: "Lium"):
        self._lium = lium
        self._me: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ capability
    def _me_payload(self) -> Dict[str, Any]:
        if self._me is None:
            # with no API key (a session-only CLI) the session reads its own account
            headers = None if self._lium.config.api_key else self._session_headers()
            self._me = self._lium._request("GET", "/users/me", headers=headers).json()
        return self._me

    def enabled(self) -> bool:
        """Whether the server has workspaces switched on: ``GET /users/me`` carries ``workspace``."""
        return isinstance(self._me_payload().get("workspace"), dict)

    def current(self) -> Optional[WorkspaceInfo]:
        """The workspace this client's API key acts in, or None on a server without workspaces."""
        workspace = self._me_payload().get("workspace")
        return _info(workspace) if isinstance(workspace, dict) else None

    def require_enabled(self) -> WorkspaceInfo:
        current = self.current()
        if current is None:
            raise LiumError(NOT_ENABLED)
        return current

    # ------------------------------------------------------------------ session
    @property
    def session_token(self) -> Optional[str]:
        return self._lium.config.session_token

    def login(self, email: str, password: str) -> str:
        """Sign in with e-mail and password (``POST /users/login``) and keep the token on this client."""
        try:
            response = self._lium._request(
                "POST", "/users/login", headers=self._plain_headers(), json={"email": email, "password": password}
            )
        except LiumAuthError as e:
            # _request maps every 401 to "Invalid API key"; here no key was sent. The server's request_id survives
            # the rename (DAH-3057) so the refusal can be quoted to support; its code and hint describe an API key
            # and stay behind — the CLI's `session_required` code and login hint are the right ones here
            raise LiumSessionError("Login refused: check the e-mail and password", request_id=e.request_id) from e
        body = response.json()
        if body.get("mfa_required"):
            raise LiumTwoFactorRequired(body.get("mfa_token") or "")
        return self._keep_token(body.get("token"))

    def login_two_factor(self, mfa_token: str, code: str) -> str:
        """Finish a sign-in that raised ``LiumTwoFactorRequired`` with an authenticator or recovery code."""
        try:
            response = self._lium._request(
                "POST", "/auth/login-totp", headers=self._plain_headers(), json={"mfa_token": mfa_token, "code": code}
            )
        except LiumAuthError as e:
            raise LiumSessionError(
                "Login refused: wrong or expired two-factor code; sign in again", request_id=e.request_id
            ) from e
        except LiumError as e:
            # 409: the account has passkeys and no authenticator app, so no code can finish this sign-in
            if not str(e).startswith("API error 409"):
                raise
            raise LiumSessionError(PASSKEY_ONLY, request_id=e.request_id) from e
        return self._keep_token(response.json().get("token"))

    def start_browser_second_step(self, mfa_token: str, **loopback: str) -> Dict[str, Any]:
        """``POST /cli-auth/init`` with the challenge: ``session_id``, ``browser_url``, ``match_code``, ``expires_in_seconds``.

        ``loopback`` (``redirect_port``, ``code_challenge``, ``state``) asks for the RFC 8252 loopback flow: no match
        code, and the confirmed page sends a one-use code to ``http://127.0.0.1:<redirect_port>/callback`` for ``redeem_browser_code``.
        """
        try:
            return self._lium._request(
                "POST",
                "/cli-auth/init",
                headers=self._plain_headers(),
                json={"mfa_token": mfa_token, "device_name": platform.node() or None, **loopback},
            ).json()
        except LiumAuthError as e:
            # 401: the challenge is no longer live
            raise LiumSessionError(BROWSER_EXPIRED, request_id=e.request_id) from e

    def poll_browser_second_step(self, session_id: str) -> Dict[str, Any]:
        """``GET /cli-auth/poll/{session_id}``; an ``approved`` answer's session token is kept on this client."""
        body = self._lium._request("GET", f"/cli-auth/poll/{session_id}", headers=self._plain_headers()).json()
        if body.get("status") == "approved":
            self._keep_token(body.get("session_token"))
        return body

    def redeem_browser_code(self, code: str, code_verifier: str) -> Dict[str, Any]:
        """``POST /cli-auth/token``: the loopback code and the PKCE verifier give the session token, once."""
        try:
            body = self._lium._request(
                "POST",
                "/cli-auth/token",
                headers=self._plain_headers(),
                json={"code": code, "code_verifier": code_verifier},
            ).json()
        except LiumError as e:
            # 400: the code expired, was used, or the verifier does not match
            if not str(e).startswith("API error 400"):
                raise
            raise LiumSessionError(BROWSER_EXPIRED, request_id=e.request_id) from e
        self._keep_token(body.get("session_token"))
        return body

    def _keep_token(self, token: Optional[str]) -> str:
        if not token:
            raise LiumSessionError("Login did not return a session token")
        self._lium.config.session_token = token
        return token

    def _plain_headers(self) -> Dict[str, str]:
        return {k: v for k, v in self._lium.headers.items() if k != "X-API-KEY"}

    def _session_headers(self, workspace_id: Optional[str] = None) -> Dict[str, str]:
        if not self.session_token:
            raise LiumSessionError(NEEDS_SESSION)
        headers = {**self._plain_headers(), "Authorization": f"Bearer {self.session_token}"}
        if workspace_id:
            headers[WORKSPACE_HEADER] = workspace_id
        return headers

    def _session_request(
        self, method: str, endpoint: str, workspace_id: Optional[str] = None, **kwargs
    ) -> requests.Response:
        try:
            return self._lium._request(method, endpoint, headers=self._session_headers(workspace_id), **kwargs)
        except LiumAuthError as e:
            if str(e) == NEEDS_SESSION:
                raise
            # the server's request_id survives the rename (DAH-3057); its API-key code and hint do not (see login)
            raise LiumSessionError(
                "The session token was refused (expired?); run `lium workspaces login` again", request_id=e.request_id
            ) from e

    def _read(self, endpoint: str) -> requests.Response:
        # a session lists every workspace of the account; a key lists the one it acts in
        if self.session_token:
            return self._session_request("GET", endpoint)
        return self._lium._request("GET", endpoint)

    # ------------------------------------------------------------------ reads (key or session)
    def list(self) -> List[WorkspaceInfo]:
        return [_info(d) for d in self._read("/workspaces").json()]

    def get(self, workspace_id: str) -> WorkspaceInfo:
        return _info(self._read(f"/workspaces/{workspace_id}").json())

    def members(self, workspace_id: str) -> List[WorkspaceMember]:
        return [_member(d) for d in self._read(f"/workspaces/{workspace_id}/members").json()]

    def resolve(self, name_or_id: str) -> WorkspaceInfo:
        """A workspace by name (case-insensitive) or id among those this client can see.

        Names are not unique on the server: two visible workspaces with that name is an error that
        names both ids. On a server without workspaces this says so (:data:`NOT_ENABLED`) instead of
        reading a route that is not there.
        """
        self.require_enabled()
        found = [workspace for workspace in self.list() if workspace.matches(name_or_id)]
        if len(found) > 1:
            # names are not unique on the server; acting on "the first one" would be a guess
            ids = ", ".join(w.id for w in found)
            raise LiumError(f"{len(found)} workspaces are named '{name_or_id}' ({ids}); use the id")
        if not found:
            raise LiumError(f"No workspace named '{name_or_id}' is visible to this key or session")
        return found[0]

    # ------------------------------------------------------------------ writes (session)
    def create(self, name: str) -> WorkspaceInfo:
        return _info(self._session_request("POST", "/workspaces", json={"name": name}).json())

    def invite(self, workspace_id: str, email: str, role: str = "member") -> Dict[str, Any]:
        """``POST /workspaces/{id}/invitations``: the address gets a link, whether or not it has an account."""
        return self._session_request(
            "POST", f"/workspaces/{workspace_id}/invitations", json={"email": email, "role": role}
        ).json()

    def remove_member(self, workspace_id: str, user_id: str) -> Dict[str, Any]:
        return self._session_request("DELETE", f"/workspaces/{workspace_id}/members/{user_id}").json()

    def transfer_billing(self, workspace_id: str, user_id: str) -> WorkspaceInfo:
        return _info(
            self._session_request(
                "POST", f"/workspaces/{workspace_id}/billing-owner/transfer", json={"user_id": user_id}
            ).json()
        )

    def delete(self, workspace_id: str) -> Dict[str, Any]:
        return self._session_request("DELETE", f"/workspaces/{workspace_id}").json()

    # ------------------------------------------------------------------ API keys (session)
    def list_keys(self, workspace_id: str) -> List[Dict[str, Any]]:
        """The server's key rows for the workspace; :attr:`Lium.api_keys` returns them typed."""
        return [key.raw for key in self._lium.api_keys.list(workspace_id)]

    def create_key(self, name: str, workspace_id: str, *, totp_code: str | None = None) -> Dict[str, Any]:
        """``POST /keys`` in the named workspace: the key is bound to it for good.

        Goes through :meth:`ApiKeysClient.create`, so the key gets ``read``, ``rent`` and ``manage`` —
        never ``billing`` — like every key minted without named scopes; pod visibility is left to the server's default.
        On :class:`LiumSecondFactorRequired`, call again with ``totp_code`` (an authenticator or recovery code).
        """
        return self._lium.api_keys.create(name, workspace_id=workspace_id, totp_code=totp_code).raw


__all__ = ["WorkspacesClient", "WORKSPACE_HEADER", "NOT_ENABLED", "NEEDS_SESSION", "PASSKEY_ONLY", "BROWSER_EXPIRED"]
