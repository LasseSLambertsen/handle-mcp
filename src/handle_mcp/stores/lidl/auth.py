"""Lidl Plus login: OAuth2 authorization code with PKCE, on Lidl's own page.

Prepared for phase 2 (receipts). The human logs in in their browser and pastes
only the callback code back; handle-mcp never sees the password. Only tokens
are saved (docs/adr/0003, docs/adr/0028). Refresh tokens rotate, so a refresh
is never retried and the new token is saved at once. Calls are few and
sequential: a human pace, no polling. The User-Agent stays handle-mcp's own
honest name (docs/adr/0021); the app headers on the tickets API are the
protocol that backend expects.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import sys
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx

from handle_mcp.stores import StoreError, load_login, save_session
from handle_mcp.stores._http import USER_AGENT, request

NAME = "Lidl"
ACCOUNTS = "https://accounts.lidl.com"
TICKETS = "https://tickets.lidlplus.com"
CLIENT_ID = "LidlPlusNativeClient"
# The public client constant every Lidl Plus app install sends, not a user
# secret: the same value community clients document for this OAuth client.
CLIENT_SECRET = "secret"
REDIRECT_URI = "com.lidlplus.app://callback"
COUNTRY = "DK"
LANGUAGE = "da"
APP_VERSION = "17.1.0"  # the tickets API rejects implausible app versions


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _expired() -> StoreError:
    return StoreError("Login til lidl er udløbet. Kør i en terminal: handle-mcp login lidl --app")


def _ask(text: str) -> str:
    sys.stderr.write(text)
    sys.stderr.flush()
    return sys.stdin.readline().strip()


def _say(text: str) -> None:
    sys.stderr.write(text + "\n")


def login_url(verifier: str, state: str, nonce: str) -> str:
    """The login page the human opens. Lidl only accepts the app's own
    redirect URI, so the browser ends on a com.lidlplus.app:// address that
    it cannot open; the code in that address is what comes back here."""
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    query = urlencode(
        {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "openid profile offline_access lpprofile lpapis",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "Country": COUNTRY,
            "language": LANGUAGE,
            "nonce": nonce,
            "state": state,
        },
        quote_via=quote,
    )
    return f"{ACCOUNTS}/connect/authorize?{query}"


def code_from_callback(url: str) -> str:
    """The authorization code from the callback address, a `code=…` part, or
    the code alone. Nothing else in the address is taken."""
    parsed = urlparse(url.strip())
    for part in (parsed.query, parsed.fragment, url.strip()):
        code = (parse_qs(part).get("code") or [""])[0]
        if code:
            return code
    if url.strip() and "=" not in url and "/" not in url:
        return url.strip()
    raise StoreError(
        "Ingen code= i den indsatte adresse. Kopiér hele callback-adressen efter login."
    )


class LidlAuthMixin:
    """Tokens, refresh and the tickets backend. Needs `_client` from the store."""

    name: str
    _client: httpx.AsyncClient
    _session: dict[str, str] | None
    _email: str
    _auth_lock: asyncio.Lock

    def session(self) -> dict[str, str] | None:
        return dict(self._session) if self._session else None

    async def _token_call(self, form: dict[str, str]) -> dict[str, Any]:
        """One token call, never retried: a refresh token may rotate, and
        spending it twice can kill the session."""
        basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        try:
            resp = await self._client.post(
                f"{ACCOUNTS}/connect/token",
                data=form,
                headers={"User-Agent": USER_AGENT, "Authorization": f"Basic {basic}"},
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"Lidl-login svarer ikke ({type(exc).__name__}).") from exc
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
            if form.get("grant_type") == "refresh_token" and resp.status_code in (400, 401):
                raise _expired()
            detail = ""
            if isinstance(data, dict) and data.get("error"):
                detail = f" ({data['error']}"
                if data.get("error_description"):
                    detail += f": {data['error_description']}"
                detail += ")"
            raise StoreError(
                f"Lidl-login svarer {resp.status_code}{detail}. Prøv igen om lidt"
                + (
                    "."
                    if form.get("grant_type") == "refresh_token"
                    else ": handle-mcp login lidl --app"
                )
            )
        return data

    def _keep(self, data: dict[str, Any]) -> None:
        session = dict(self._session or {})
        for key in ("access_token", "refresh_token", "id_token"):
            if isinstance(data.get(key), str) and data[key]:
                session[key] = data[key]
        session["country"] = COUNTRY
        session["store"] = "Aabybro"
        self._session = session

    async def login_app(self) -> str:
        """`handle-mcp login lidl --app`: the human logs in on Lidl's page
        (reCAPTCHA and any SMS code are theirs to solve, never bypassed),
        pastes the callback address back, and only tokens are kept. The
        returned label is not an email: none is collected."""
        verifier = _b64(secrets.token_bytes(64))
        _say("Åbn denne adresse i din browser og log ind på Lidl Plus (kodeordet skriver")
        _say("du kun på Lidls egen side, aldrig her eller i en chat):")
        _say(login_url(verifier, secrets.token_urlsafe(16), secrets.token_urlsafe(16)))
        _say("Efter login ender browseren på en com.lidlplus.app://-adresse, den ikke kan")
        _say("åbne. Det er forventet: kopiér adressen (eller kun code=…-delen) hertil.")
        pasted = _ask("Indsæt callback-adressen eller code=…: ")
        code = code_from_callback(pasted)
        data = await self._token_call(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            }
        )
        self._email = "Lidl Plus"
        self._session = {}
        self._keep(data)
        return self._email

    async def check_login(self) -> None:
        """Read the newest receipt back: the login really works (phase 2)."""
        await self.orders(limit=1)  # type: ignore[attr-defined]

    def _load_saved(self) -> bool:
        """Take the saved login when it holds another refresh token than
        memory: refresh tokens rotate, so a stale one is already spent.
        Env vars never count for Lidl (no password login here)."""
        try:
            login = load_login(self.name, env=False)
        except StoreError:
            return False
        session = login.get("session")
        if not isinstance(session, dict) or not session.get("access_token"):
            return False
        if self._session and session.get("refresh_token") == self._session.get("refresh_token"):
            return False
        self._email = login["email"]
        self._session = {str(k): str(v) for k, v in session.items()}
        return True

    async def _ensure(self) -> dict[str, str]:
        async with self._auth_lock:
            if self._session is None and not self._load_saved():
                raise StoreError(
                    "Lidl-login mangler. Kør i en terminal: handle-mcp login lidl --app"
                )
            assert self._session is not None
            return self._session

    async def _refresh(self, used: str | None = None) -> None:
        """Refresh once, under the lock, and save the rotated token at once."""
        async with self._auth_lock:
            if self._session is None:
                self._load_saved()
            self._load_saved()
            session = self._session
            if not session:
                raise _expired()
            if used is not None and session.get("access_token") != used:
                return
            refresh = session.get("refresh_token")
            if not refresh:
                raise _expired()
            data = await self._token_call({"grant_type": "refresh_token", "refresh_token": refresh})
            self._keep(data)
            save_session(self.name, self._email, self.session() or {}, env=False)

    def _ticket_headers(self) -> dict[str, str]:
        session = self._session or {}
        return {
            "Authorization": f"Bearer {session.get('access_token', '')}",
            "App-Version": APP_VERSION,
            "Operating-System": "iOs",
            "App": "com.lidl.eci.lidl.plus",
            "Accept-Language": "da",
        }

    async def _tickets(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """One read from the tickets backend, refreshing once on a 401."""
        await self._ensure()
        for fresh in (False, True):
            used = (self._session or {}).get("access_token")
            resp = await request(
                self._client,
                "GET",
                f"{TICKETS}/{path}",
                NAME,
                params=params,
                headers=self._ticket_headers(),
            )
            if resp.status_code == 401 and not fresh:
                await self._refresh(used)
                continue
            if resp.status_code != 200:
                raise StoreError(f"Lidl afviste kaldet ({resp.status_code}). Prøv igen senere.")
            try:
                return resp.json()
            except ValueError as exc:
                raise StoreError(
                    "Lidl-kvitteringer har ændret format. handle-mcp skal opdateres."
                ) from exc
        raise _expired()
