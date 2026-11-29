"""Upstox OAuth helpers: authorize URL, code -> token exchange, token file storage, expiry checks.

Docs: https://upstox.com/developer/api-documentation/authorize
      https://upstox.com/developer/api-documentation/get-token
- Authorize: GET https://api.upstox.com/v2/login/authorization/dialog
             ?response_type=code&client_id=<API key>&redirect_uri=<exact app redirect URI>&state=<random>
- Token:     POST https://api.upstox.com/v2/login/authorization/token (application/x-www-form-urlencoded)
             code, client_id, client_secret, redirect_uri, grant_type=authorization_code
             The code is single-use; the access_token is valid until 03:30 IST the next day.
We store ONLY the access token and timestamps (not the user's name/email/user_id, not the
extended_token) in UPSTOX_TOKEN_FILE with 0600 permissions. Never log or print the token.
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlencode

import httpx

from ..market_calendar import IST
from .upstox_client import TOKEN_HELP, UpstoxAuthError, UpstoxRequestError, parse_error

TOKEN_EXPIRY_IST = time(3, 30)


def token_expiry(issued: datetime) -> datetime:
    """Next 03:30 IST after `issued` (Upstox: valid until 3:30 AM the following day)."""
    i = issued.astimezone(IST)
    exp = datetime.combine(i.date(), TOKEN_EXPIRY_IST, tzinfo=IST)
    return exp if i < exp else exp + timedelta(days=1)


def new_state() -> str:
    return secrets.token_urlsafe(24)


def authorize_url(settings, state: str) -> str:
    missing = [k for k in ("UPSTOX_API_KEY", "UPSTOX_REDIRECT_URI") if not getattr(settings, k)]
    if missing:
        raise UpstoxAuthError(f"set {', '.join(missing)} in .env first")
    q = urlencode({"response_type": "code", "client_id": settings.UPSTOX_API_KEY,
                   "redirect_uri": settings.UPSTOX_REDIRECT_URI, "state": state})
    return f"{settings.UPSTOX_BASE_URL.rstrip('/')}/v2/login/authorization/dialog?{q}"


def exchange_code(settings, code: str, transport: Optional[httpx.BaseTransport] = None) -> str:
    """Exchange the one-time auth code for an access token. Returns the token (caller stores it)."""
    missing = [k for k in ("UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI") if not getattr(settings, k)]
    if missing:
        raise UpstoxAuthError(f"set {', '.join(missing)} in .env first")
    with httpx.Client(base_url=settings.UPSTOX_BASE_URL, timeout=settings.UPSTOX_TIMEOUT_SECONDS,
                      transport=transport) as c:
        r = c.post("/v2/login/authorization/token",
                   data={"code": code, "client_id": settings.UPSTOX_API_KEY,
                         "client_secret": settings.UPSTOX_API_SECRET,
                         "redirect_uri": settings.UPSTOX_REDIRECT_URI, "grant_type": "authorization_code"},
                   headers={"Accept": "application/json"})
    if r.status_code != 200:
        code_, msg = parse_error(r)
        raise UpstoxRequestError(f"token exchange failed: HTTP {r.status_code} {code_ or ''} {msg}".strip(),
                                 r.status_code, code_)
    tok = (r.json() or {}).get("access_token")
    if not tok:
        raise UpstoxRequestError("token exchange returned no access_token")
    return tok


def save_token(path: Path, token: str, issued: Optional[datetime] = None) -> datetime:
    issued = issued or datetime.now(IST)
    exp = token_expiry(issued)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"access_token": token, "issued_at": issued.isoformat(), "expires_at": exp.isoformat()}, f)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return exp


def write_env_token(env_path: Path, token: str) -> None:
    """Optionally set UPSTOX_ACCESS_TOKEN=... in .env (replacing an existing line)."""
    env_path = Path(env_path)
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    out, done = [], False
    for ln in lines:
        if ln.strip().startswith("UPSTOX_ACCESS_TOKEN="):
            out.append(f"UPSTOX_ACCESS_TOKEN={token}")
            done = True
        else:
            out.append(ln)
    if not done:
        out.append(f"UPSTOX_ACCESS_TOKEN={token}")
    env_path.write_text("\n".join(out) + "\n")
    os.chmod(env_path, 0o600)


def resolve_token(settings, now: Optional[datetime] = None) -> Tuple[str, str, Optional[datetime]]:
    """(token, source, expires_at). UPSTOX_ACCESS_TOKEN wins; else UPSTOX_TOKEN_FILE (re-read each call,
    so a token regenerated while the server runs is picked up on the next refresh)."""
    now = now or datetime.now(IST)
    if settings.UPSTOX_ACCESS_TOKEN:
        return settings.UPSTOX_ACCESS_TOKEN, "env:UPSTOX_ACCESS_TOKEN", None
    p = Path(settings.UPSTOX_TOKEN_FILE)
    if not p.exists():
        raise UpstoxAuthError(f"no Upstox access token: set UPSTOX_ACCESS_TOKEN or {TOKEN_HELP}")
    try:
        d = json.loads(p.read_text())
        tok = d["access_token"]
        exp = datetime.fromisoformat(d["expires_at"]) if d.get("expires_at") else None
    except Exception:
        raise UpstoxAuthError(f"token file {p} is unreadable; {TOKEN_HELP}")
    if exp is not None and now >= exp:
        raise UpstoxAuthError(f"Upstox token expired at {exp.astimezone(IST):%Y-%m-%d %H:%M} IST; {TOKEN_HELP}")
    return tok, f"file:{p.name}", exp
