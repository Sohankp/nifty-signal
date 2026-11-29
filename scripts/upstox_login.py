#!/usr/bin/env python
"""Generate today's Upstox access token (OAuth code flow) and save it for the app.

    .venv/bin/python scripts/upstox_login.py            # opens the login page, then paste the redirected URL
    .venv/bin/python scripts/upstox_login.py --listen   # catch the redirect on a local port (localhost redirect URIs)
    .venv/bin/python scripts/upstox_login.py --write-env  # also write UPSTOX_ACCESS_TOKEN=... into .env

Needs UPSTOX_API_KEY, UPSTOX_API_SECRET and UPSTOX_REDIRECT_URI in .env (from account.upstox.com/developer/apps).
Saves to UPSTOX_TOKEN_FILE (default var/upstox_token.json, mode 0600). The token is never printed or logged.
Tokens expire at ~03:30 IST the next day, so run this once each trading morning.
"""
from __future__ import annotations

import argparse
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import PROJECT_DIR, Settings  # noqa: E402
from app.providers.upstox_auth import authorize_url, exchange_code, new_state, save_token, write_env_token  # noqa: E402
from app.providers.upstox_client import UpstoxError  # noqa: E402


def wait_for_redirect(redirect_uri: str, timeout: int = 300) -> dict:
    u = urlparse(redirect_uri)
    if u.hostname not in ("127.0.0.1", "localhost") or u.scheme != "http":
        raise SystemExit("--listen only works with an http://127.0.0.1:<port>/... or http://localhost:<port>/... redirect URI")
    got: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h3>Upstox code received. You can close this tab and return to the terminal.</h3>")

        def log_message(self, *a):  # keep the code out of the console log
            pass

    srv = HTTPServer((u.hostname, u.port or 80), H)
    srv.timeout = timeout
    print(f"Listening on {u.hostname}:{u.port} for the redirect (stop the app server first if it uses this port)...")
    import time
    deadline = time.time() + timeout
    while "code" not in got and "error" not in got:
        if time.time() > deadline:
            srv.server_close()
            raise SystemExit("timed out waiting for the redirect")
        srv.timeout = max(1, deadline - time.time())
        srv.handle_request()          # ignores requests without a code (e.g. /favicon.ico)
    srv.server_close()
    return got


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--code", help="authorization code (if you already have it)")
    ap.add_argument("--listen", action="store_true", help="catch the redirect on the local redirect URI port")
    ap.add_argument("--no-browser", action="store_true", help="only print the login URL")
    ap.add_argument("--write-env", action="store_true", help="also set UPSTOX_ACCESS_TOKEN in .env")
    a = ap.parse_args()
    s = Settings()
    state = new_state()
    code = a.code
    try:
        if not code:
            url = authorize_url(s, state)
            print("1) Log in to Upstox here:\n   " + url)
            if not a.no_browser:
                webbrowser.open(url)
            if a.listen:
                q = wait_for_redirect(s.UPSTOX_REDIRECT_URI)
            else:
                pasted = input("2) After login you land on your redirect URI. Paste that full URL (or just the code): ").strip()
                q = {k: v[0] for k, v in parse_qs(urlparse(pasted).query).items()} if "code=" in pasted else {"code": pasted}
            if q.get("error"):
                print(f"Login failed: {q.get('error')}")
                return 1
            if q.get("state") and q["state"] != state:
                print("State mismatch: the redirect does not belong to this login attempt. Start again.")
                return 1
            code = q.get("code")
        if not code:
            print("No authorization code found.")
            return 1
        token = exchange_code(s, code)
    except UpstoxError as exc:
        print(f"Error: {exc}")
        return 1
    exp = save_token(s.UPSTOX_TOKEN_FILE, token)
    print(f"Token saved to {s.UPSTOX_TOKEN_FILE} (valid until {exp:%d %b %Y %H:%M} IST).")
    if a.write_env:
        write_env_token(PROJECT_DIR / ".env", token)
        print("Also wrote UPSTOX_ACCESS_TOKEN into .env (restart the server to pick up .env changes).")
    elif s.UPSTOX_ACCESS_TOKEN:
        print("Note: UPSTOX_ACCESS_TOKEN is set in .env and takes precedence over the token file; clear it to use the new token.")
    print("Verify with: .venv/bin/python scripts/upstox_check.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
