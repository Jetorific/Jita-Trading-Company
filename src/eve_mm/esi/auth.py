"""EVE SSO OAuth2 flow.

Evolved from the old legacy/eve_oauth.py: same browser-callback + refresh-token
approach, but config-driven and packaged as a reusable token provider.

Flow:
  1. If a valid (unexpired) access token is cached, use it.
  2. Else if a refresh token is cached, refresh it.
  3. Else run the full browser login (authorize -> localhost callback -> exchange).

Tokens are stored in data/auth_tokens.json (gitignored). NEVER commit them.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional
from urllib.parse import urlencode, urlparse, parse_qs

import requests

from ..config import AuthConfig

AUTH_URL = "https://login.eveonline.com/v2/oauth/authorize"
TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"


class AuthError(Exception):
    pass


class _CallbackState:
    def __init__(self, expected_state: str):
        self.expected_state = expected_state
        self.code: Optional[str] = None
        self.done = False


class _CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence request logging
        pass

    def do_GET(self):
        params = parse_qs(urlparse(self.path).query)
        code_list = params.get("code", [])
        state_list = params.get("state", [])
        state: _CallbackState = self.server.callback_state  # type: ignore[attr-defined]

        if not code_list or not state_list or state_list[0] != state.expected_state:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Invalid or missing code/state.")
            return

        state.code = code_list[0]
        state.done = True
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Authorization complete. You can close this window.")


class AuthManager:
    def __init__(self, cfg: AuthConfig):
        self.cfg = cfg

    # ---- token persistence ------------------------------------------------
    def _load_tokens(self) -> Optional[dict]:
        if os.path.exists(self.cfg.tokens_file):
            try:
                with open(self.cfg.tokens_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                return None
        return None

    def _save_tokens(self, tokens: dict) -> None:
        tokens["date_issued"] = datetime.now().isoformat()
        os.makedirs(os.path.dirname(self.cfg.tokens_file) or ".", exist_ok=True)
        with open(self.cfg.tokens_file, "w", encoding="utf-8") as f:
            json.dump(tokens, f, indent=2)

    def _is_expired(self, tokens: dict, buffer_seconds: int = 60) -> bool:
        try:
            issued = datetime.fromisoformat(tokens["date_issued"])
        except (KeyError, ValueError):
            return True
        expires_in = int(tokens.get("expires_in", 0))
        return datetime.now() >= issued + timedelta(seconds=expires_in - buffer_seconds)

    # ---- oauth endpoints --------------------------------------------------
    def _basic_auth_header(self) -> str:
        creds = f"{self.cfg.client_id}:{self.cfg.client_secret}".encode("utf-8")
        return "Basic " + base64.b64encode(creds).decode("utf-8")

    def build_auth_url(self, state: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.cfg.client_id,
            "redirect_uri": self.cfg.redirect_uri,
            "scope": " ".join(self.cfg.scopes),
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def _exchange_code(self, code: str) -> dict:
        resp = requests.post(
            TOKEN_URL,
            headers={
                "Authorization": self._basic_auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "authorization_code", "code": code},
            timeout=30,
        )
        if not resp.ok:
            raise AuthError(f"token exchange failed: {resp.status_code} {resp.text[:200]}")
        return resp.json()

    def _refresh(self, refresh_token: str) -> dict:
        resp = requests.post(
            TOKEN_URL,
            headers={
                "Authorization": self._basic_auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            timeout=30,
        )
        if not resp.ok:
            raise AuthError(f"token refresh failed: {resp.status_code} {resp.text[:200]}")
        return resp.json()

    def _browser_login(self) -> dict:
        if not self.cfg.client_id or not self.cfg.client_secret:
            raise AuthError(
                "client_id/client_secret not set. Copy config/config.example.json to "
                "config/config.json and fill in your ESI application credentials "
                "(see agents.md §5)."
            )
        state = _CallbackState(secrets.token_urlsafe(16))
        webbrowser.open(self.build_auth_url(state.expected_state))

        port = int(urlparse(self.cfg.redirect_uri).port or 8080)
        server = HTTPServer(("localhost", port), _CallbackHandler)
        server.callback_state = state  # type: ignore[attr-defined]
        print(f"Waiting for SSO callback on {self.cfg.redirect_uri} ...")
        while not state.done:
            server.handle_request()
        if not state.code:
            raise AuthError("no authorization code received")
        return self._exchange_code(state.code)

    # ---- public API -------------------------------------------------------
    def get_access_token(self) -> str:
        """Return a valid access token, refreshing or re-authenticating as needed.
        Suitable to pass as ESIClient's token_provider."""
        tokens = self._load_tokens()
        if tokens and not self._is_expired(tokens):
            return tokens["access_token"]
        if tokens and tokens.get("refresh_token"):
            try:
                tokens = self._refresh(tokens["refresh_token"])
                self._save_tokens(tokens)
                return tokens["access_token"]
            except AuthError:
                pass  # fall through to full login
        tokens = self._browser_login()
        self._save_tokens(tokens)
        return tokens["access_token"]

    def character_id(self) -> Optional[int]:
        """Resolve the authenticated character's id from the token (if known)."""
        if self.cfg.character_id:
            return self.cfg.character_id
        tokens = self._load_tokens()
        if tokens:
            # SSO access tokens are JWTs; the sub claim contains "CHARACTER:EVE:xxxx"
            try:
                payload = tokens["access_token"].split(".")[1]
                payload += "=" * (-len(payload) % 4)
                import base64 as _b64
                claims = json.loads(_b64.urlsafe_b64decode(payload))
                sub = claims.get("sub", "")
                if ":" in sub:
                    return int(sub.rsplit(":", 1)[-1])
            except (KeyError, IndexError, ValueError, json.JSONDecodeError):
                return None
        return None