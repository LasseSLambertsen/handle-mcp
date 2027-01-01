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
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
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


SCHEME = "com.lidlplus.app"


def _callback_home() -> Path:
    """Where the one-shot scheme handler drops the callback. Local only."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "handle-mcp" / "lidl-callback"


def _handler_source(callback_file: Path) -> str:
    # The handler does exactly one thing: write the callback address it was
    # handed to a private local file. No network, no parsing, no shell.
    return (
        "import os, sys\n"
        f"target = {str(callback_file)!r}\n"
        "if len(sys.argv) > 1:\n"
        "    tmp = target + '.tmp'\n"
        "    with open(tmp, 'w', encoding='utf-8') as fh:\n"
        "        fh.write(sys.argv[1])\n"
        "    try:\n"
        "        os.chmod(tmp, 0o600)\n"
        "    except OSError:\n"
        "        pass\n"
        "    os.replace(tmp, target)\n"
    )


def register_scheme_handler(home: Path | None = None) -> Callable[[], None] | None:
    """Claim the app scheme for this login only, so the browser hands the
    callback straight to us instead of asking the human to copy it.

    Lidl's server accepts no other redirect URI (localhost included), so
    the app link itself cannot be avoided — but nobody has to fish the
    code out of it by hand. Linux (.desktop + xdg-mime) and Windows
    (HKCU protocol key) are supported; the previous handler, if any, is
    restored by the returned cleanup. Returns None where claiming is not
    possible (macOS needs an app bundle), and the paste fallback applies.
    Set HANDLE_MCP_LIDL_NO_HANDLER=1 to skip claiming entirely."""
    if os.environ.get("HANDLE_MCP_LIDL_NO_HANDLER"):
        return None
    home = home or _callback_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
        callback_file = home / "callback.txt"
        callback_file.unlink(missing_ok=True)
        handler = home / "handler.py"
        handler.write_text(_handler_source(callback_file), encoding="utf-8")
        if sys.platform.startswith("linux"):
            return _register_linux(home, handler)
        if sys.platform == "win32":
            return _register_windows(handler)
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _register_linux(home: Path, handler: Path) -> Callable[[], None] | None:
    if not shutil.which("xdg-mime"):
        return None
    mime = f"x-scheme-handler/{SCHEME}"
    previous = subprocess.run(
        ["xdg-mime", "query", "default", mime], check=False, capture_output=True, text=True, timeout=10
    ).stdout.strip()
    apps = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    desktop = apps / "handle-mcp-lidl-callback.desktop"
    desktop.write_text(
        "[Desktop Entry]\nType=Application\nName=handle-mcp Lidl login\n"
        f'Exec="{sys.executable}" "{handler}" %u\n'
        f"MimeType=x-scheme-handler/{SCHEME};\nNoDisplay=true\n",
        encoding="utf-8",
    )
    subprocess.run(["xdg-mime", "default", desktop.name, mime], check=True, timeout=10)

    def cleanup() -> None:
        try:
            if previous and previous != desktop.name:
                subprocess.run(
                    ["xdg-mime", "default", previous, mime], check=False, timeout=10, capture_output=True
                )
            desktop.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError):
            pass

    return cleanup


def _register_windows(handler: Path) -> Callable[[], None] | None:
    import winreg

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else Path(sys.executable))
    command = f'"{exe}" "{handler}" "%1"'
    key_path = rf"Software\Classes\{SCHEME}"
    previous: str | None = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path + r"\shell\open\command") as key:
            previous = winreg.QueryValue(key, None)
    except OSError:
        previous = None
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        winreg.SetValue(key, None, winreg.REG_SZ, "URL:Lidl Plus callback")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(
        winreg.HKEY_CURRENT_USER, key_path + r"\shell\open\command"
    ) as key:
        winreg.SetValue(key, None, winreg.REG_SZ, command)

    def cleanup() -> None:
        try:
            if previous:
                with winreg.CreateKey(
                    winreg.HKEY_CURRENT_USER, key_path + r"\shell\open\command"
                ) as key:
                    winreg.SetValue(key, None, winreg.REG_SZ, previous)
            else:
                for sub in (r"\shell\open\command", r"\shell\open", r"\shell", ""):
                    try:
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path + sub)
                    except OSError:
                        pass
        except OSError:
            pass

    return cleanup


def _state_of(url: str) -> str:
    parsed = urlparse(url.strip())
    return (parse_qs(parsed.query).get("state") or [""])[0]


def wait_for_callback(
    state: str, home: Path | None = None, timeout: float = 600.0
) -> str:
    """Wait for the scheme handler to drop the callback, or for the human
    to paste it. A callback whose state does not match this login attempt
    is ignored, so a stray app link cannot inject a foreign code."""
    home = home or _callback_home()
    callback_file = home / "callback.txt"
    pasted: queue.Queue[str] = queue.Queue()

    def read_paste() -> None:
        try:
            line = sys.stdin.readline()
        except (OSError, ValueError):
            line = ""
        if line.strip():
            pasted.put(line.strip())

    threading.Thread(target=read_paste, daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = callback_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            callback_file.unlink(missing_ok=True)
            if _state_of(text) == state:
                return text
            _say("Callback med forkert state ignoreret; venter stadig på login…")
        try:
            return pasted.get_nowait()
        except queue.Empty:
            pass
        time.sleep(0.3)
    raise StoreError("Login tog for lang tid. Kør igen: handle-mcp login lidl --app")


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
        if isinstance(data.get("expires_in"), int | float) and data["expires_in"] > 0:
            session["access_exp"] = str(int(time.time() + data["expires_in"]))
        session["country"] = COUNTRY
        session["store"] = "Aabybro"
        self._session = session

    async def login_app(self) -> str:
        """`handle-mcp login lidl --app`: the human logs in on Lidl's page
        (reCAPTCHA and any SMS code are theirs to solve, never bypassed),
        pastes the callback address back, and only tokens are kept. The
        returned label is not an email: none is collected."""
        verifier = _b64(secrets.token_bytes(64))
        state = secrets.token_urlsafe(16)
        cleanup = register_scheme_handler()
        try:
            _say("Åbn denne adresse i din browser og log ind på Lidl Plus (kodeordet skriver")
            _say("du kun på Lidls egen side, aldrig her eller i en chat):")
            _say(login_url(verifier, state, secrets.token_urlsafe(16)))
            if cleanup is not None:
                _say("Efter login spørger browseren, om den må åbne com.lidlplus.app —")
                _say("sig ja: så afleverer den koden direkte hertil, og du skal ikke kopiere")
                _say("noget. Virker det ikke, kan du stadig indsætte callback-adressen her.")
            else:
                _say("Efter login ender browseren på en com.lidlplus.app://-adresse, den ikke kan")
                _say("åbne. Det er forventet: kopiér adressen (eller kun code=…-delen) hertil.")
            _say("Indsæt callback-adressen eller code=… (eller vent på browseren): ")
            pasted = await asyncio.to_thread(wait_for_callback, state)
        finally:
            if cleanup is not None:
                cleanup()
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

    async def keepalive(self) -> bool | None:
        """Renew before the access token ends, so an unused login does not die
        waiting for a 401. True: renewed. False: not due yet. None: no login.
        Run from a timer (docs/setup.md); refresh tokens rotate, so the new
        one is saved at once by _refresh."""
        if self._session is None:
            self._load_saved()
        if not self._session:
            return None
        try:
            due = float(self._session.get("access_exp", 0)) - time.time() < 35 * 60
        except ValueError:
            due = True
        if not due:
            return False
        await self._refresh()
        return True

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
