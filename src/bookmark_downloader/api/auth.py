"""OAuth 2.0 (PKCE) sign-in for the X API.

X only returns bookmarks to a *user* access token. An app-only bearer token is
refused, so the app needs a one-off interactive sign-in (``login``). After that
the refresh token keeps access alive without anyone present.
"""

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from bookmark_downloader.api.onepassword import OnePasswordError, is_reference, read_secret
from bookmark_downloader.config import Config
from bookmark_downloader.utils.logger import get_logger

logger = get_logger(__name__)

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
SCOPES = ["tweet.read", "users.read", "bookmark.read", "offline.access"]
# Only asked for with "login --allow-removal"
REMOVAL_SCOPE = "bookmark.write"
# Renew this many seconds before the access token really expires
EXPIRY_MARGIN = 120


class AuthError(Exception):
    """Signing in is needed, or X refused the credentials."""


class TokenStore:
    """Keeps the tokens in a JSON file only the owner can read."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Optional[Dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, OSError) as e:
            raise AuthError(f"Cannot read the saved sign-in at {self.path}: {e}") from e

    def save(self, data: Dict[str, Any]) -> None:
        """Replace the file atomically: X invalidates the old refresh token on
        use, so a half-written file would mean signing in again."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


class XAuth:
    """Supplies a valid user access token, refreshing it when needed."""

    def __init__(self, config: Config, http: Optional[httpx.Client] = None) -> None:
        twitter = config["twitter"]
        self._client_id = str(twitter.get("client_id") or "")
        self._client_secret = str(twitter.get("client_secret") or "")
        self._state_dir = config.get_logs_dir()
        self._resolved: Dict[str, str] = {}
        self._redirect_uri = twitter["redirect_uri"]
        self._token_url = twitter["api_base_url"].rstrip("/") + "/2/oauth2/token"
        self._http = http or httpx.Client(timeout=twitter["request_timeout"])
        self.store = TokenStore(config.get_token_path())
        if not self._client_id:
            raise AuthError(
                "TWITTER_CLIENT_ID is not set. Copy the OAuth 2.0 Client ID from your app "
                "in the X developer console."
            )

    def client_credentials(self) -> Tuple[str, str]:
        """The client ID and secret, fetched from 1Password if they are references.

        Called only when X needs them, so a 1Password outage does not stop a run
        that still has a valid access token.
        """
        values = []
        for value in (self._client_id, self._client_secret):
            if is_reference(value):
                if value not in self._resolved:
                    try:
                        self._resolved[value] = read_secret(value, self._state_dir)
                    except OnePasswordError as e:
                        raise AuthError(str(e)) from e
                value = self._resolved[value]
            values.append(value)
        return values[0], values[1]

    # -- sign-in ---------------------------------------------------------

    def start_login(self, allow_removal: bool = False) -> Dict[str, str]:
        """Return the URL to open, plus the state and verifier to finish with."""
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        state = secrets.token_urlsafe(24)
        query = urlencode({
            "response_type": "code",
            "client_id": self.client_credentials()[0],
            "redirect_uri": self._redirect_uri,
            "scope": " ".join(SCOPES + ([REMOVAL_SCOPE] if allow_removal else [])),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return {"url": f"{AUTHORIZE_URL}?{query}", "state": state, "verifier": verifier}

    def finish_login(self, redirected_url: str, state: str, verifier: str) -> None:
        """Exchange the address the browser was sent to for tokens."""
        params = parse_qs(urlparse(redirected_url.strip()).query)
        if "error" in params:
            raise AuthError(f"X refused the sign-in: {params['error'][0]}")
        if "code" not in params:
            raise AuthError("That address has no sign-in code in it. Paste the whole address.")
        if params.get("state", [""])[0] != state:
            raise AuthError("That address belongs to a different sign-in attempt. Start again.")
        self._request_token({
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "redirect_uri": self._redirect_uri,
            "code_verifier": verifier,
        })

    # -- tokens ----------------------------------------------------------

    def get_access_token(self, force_refresh: bool = False) -> str:
        data = self.store.load()
        if not data or not data.get("access_token"):
            raise AuthError("Not signed in to X yet. Run the 'login' command first.")
        if force_refresh or time.time() > data.get("expires_at", 0) - EXPIRY_MARGIN:
            if not data.get("refresh_token"):
                raise AuthError("The X sign-in has expired. Run the 'login' command again.")
            logger.info("Refreshing X access token")
            data = self._request_token({
                "grant_type": "refresh_token",
                "refresh_token": data["refresh_token"],
            })
        return data["access_token"]

    def get_saved_user(self) -> Optional[Dict[str, str]]:
        return (self.store.load() or {}).get("user")

    def save_user(self, user: Dict[str, str]) -> None:
        data = self.store.load() or {}
        data["user"] = {"id": user["id"], "username": user.get("username", "")}
        self.store.save(data)

    def _request_token(self, form: Dict[str, str]) -> Dict[str, Any]:
        client_id, client_secret = self.client_credentials()
        if client_secret:
            response = self._http.post(
                self._token_url, data=form, auth=(client_id, client_secret)
            )
        else:
            response = self._http.post(
                self._token_url, data={**form, "client_id": client_id}
            )
        if response.status_code >= 500 or response.status_code == 429:
            # Temporary: the saved refresh token is still good
            raise httpx.HTTPStatusError(
                f"X sign-in service returned {response.status_code}",
                request=response.request, response=response,
            )
        if response.status_code >= 400:
            try:
                body = response.json()
                detail = body.get("error_description") or body.get("error") or ""
            except ValueError:
                detail = ""
            raise AuthError(
                f"X refused the sign-in (HTTP {response.status_code}) {detail}. "
                "Check the client ID and secret, then run the 'login' command again."
            )
        body = response.json()
        # A new sign-in may be a different account, so only a refresh keeps the user
        refreshing = form["grant_type"] == "refresh_token"
        data = (self.store.load() or {}) if refreshing else {}
        data.update({
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or data.get("refresh_token"),
            "expires_at": int(time.time()) + int(body.get("expires_in", 7200)),
        })
        self.store.save(data)
        return data
