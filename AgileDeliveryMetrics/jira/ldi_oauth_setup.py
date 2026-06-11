"""
ldi_oauth_setup.py
------------------
One-time OAuth 2.0 (3LO) setup for LDI Jira.

Prerequisite — do this once in the Atlassian Developer Console:
  1. Go to https://developer.atlassian.com/console/myapps/
  2. Create app → OAuth 2.0 integration
  3. Add scopes: read:jira-work  read:jira-user  offline_access
  4. Set callback URL: http://localhost:8080/callback
  5. Copy Client ID + Client Secret into config.ini:
       JIRA_OAUTH_CLIENT_ID_1     = <id>
       JIRA_OAUTH_CLIENT_SECRET_1 = <secret>

Then run:
  python jira/ldi_oauth_setup.py

A browser opens → log in as the account that has access to LDI Jira →
Authorize the app → the refresh token is written back to config.ini
automatically under JIRA_OAUTH_REFRESH_TOKEN_1.
"""

import configparser
import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

CONFIG_PATH   = Path(__file__).parent.parent / "config" / "config.ini"
CALLBACK_PORT = 8080
CALLBACK_PATH = "/callback"
REDIRECT_URI  = f"http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}"

AUTH_URL  = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"
RESOURCES_URL = "https://api.atlassian.com/oauth/token/accessible-resources"

# ── Load config ───────────────────────────────────────────────────────────────

config = configparser.ConfigParser()
config.read(CONFIG_PATH)

client_id     = config.get("ldi", "JIRA_OAUTH_CLIENT_ID_1",     fallback="").strip()
client_secret = config.get("ldi", "JIRA_OAUTH_CLIENT_SECRET_1", fallback="").strip()

if not client_id or not client_secret:
    print("❌ JIRA_OAUTH_CLIENT_ID_1 and JIRA_OAUTH_CLIENT_SECRET_1 must be set in config.ini [ldi]")
    sys.exit(1)

# ── Local callback server ─────────────────────────────────────────────────────

_auth_code: list[str] = []


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path != CALLBACK_PATH:
            self.send_response(404); self.end_headers()
            return
        params = parse_qs(parsed.query)
        code   = params.get("code", [None])[0]
        if code:
            _auth_code.append(code)
            body = b"<h2>Authorization successful! You can close this tab.</h2>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        else:
            error = params.get("error", ["unknown"])[0]
            body  = f"<h2>Authorization failed: {error}</h2>".encode()
            self.send_response(400)
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *_):
        pass   # suppress request logs


def _start_server():
    server = HTTPServer(("localhost", CALLBACK_PORT), _CallbackHandler)
    server.handle_request()   # blocks until one request received
    server.server_close()


# ── Main flow ─────────────────────────────────────────────────────────────────

def main():
    # 1. Start local callback listener in a background thread
    t = threading.Thread(target=_start_server, daemon=True)
    t.start()

    # 2. Build the authorization URL
    params = {
        "audience":      "api.atlassian.com",
        "client_id":     client_id,
        "scope":         "read:jira-work read:jira-user read:jira-software offline_access",
        "redirect_uri":  REDIRECT_URI,
        "response_type": "code",
        "prompt":        "consent",
    }
    auth_url = f"{AUTH_URL}?{urlencode(params)}"

    print("🔐 Opening Chrome for Atlassian authorization …")
    print(f"   If Chrome doesn't open, visit:\n   {auth_url}\n")
    # Try Chrome paths in order: macOS app, linux binary, fallback to open
    chrome_paths = [
        ["open", "-a", "Google Chrome", auth_url],
        ["google-chrome", auth_url],
        ["google-chrome-stable", auth_url],
        ["chromium-browser", auth_url],
        ["open", auth_url],
    ]
    opened = False
    for cmd in chrome_paths:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opened = True
            break
        except (FileNotFoundError, OSError):
            continue
    if not opened:
        print("⚠️  Could not open Chrome automatically — please open the URL above manually.")

    # 3. Wait for callback
    print("⏳ Waiting for authorization callback on http://localhost:8080/callback …")
    deadline = time.time() + 120
    while not _auth_code and time.time() < deadline:
        time.sleep(0.5)

    if not _auth_code:
        print("❌ Timed out waiting for authorization. Re-run and complete login within 2 minutes.")
        sys.exit(1)

    code = _auth_code[0]
    print(f"✅ Authorization code received.")

    # 4. Exchange code for tokens
    resp = requests.post(TOKEN_URL, json={
        "grant_type":    "authorization_code",
        "client_id":     client_id,
        "client_secret": client_secret,
        "code":          code,
        "redirect_uri":  REDIRECT_URI,
    }, timeout=15)

    if not resp.ok:
        print(f"❌ Token exchange failed: {resp.status_code} {resp.text}")
        sys.exit(1)

    tokens        = resp.json()
    access_token  = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")

    if not refresh_token:
        print("❌ No refresh token returned. Make sure 'offline_access' scope is requested.")
        print(f"   Response: {tokens}")
        sys.exit(1)

    print(f"✅ Tokens received (access token expires in {tokens.get('expires_in',3600)}s).")

    # 5. Discover which Jira Cloud sites this account can access
    res = requests.get(RESOURCES_URL,
                       headers={"Authorization": f"Bearer {access_token}",
                                "Accept": "application/json"}, timeout=10)
    if res.ok:
        sites = res.json()
        print(f"\n📋 Accessible Jira Cloud sites ({len(sites)}):")
        for s in sites:
            print(f"   [{s.get('id')}]  {s.get('name')}  —  {s.get('url')}")
    else:
        print(f"⚠️  Could not list accessible sites: {res.status_code}")

    # 6. Write refresh token back to config.ini
    config.set("ldi", "JIRA_OAUTH_REFRESH_TOKEN_1", refresh_token)
    with open(CONFIG_PATH, "w") as f:
        config.write(f)

    print(f"\n✅ Refresh token saved to config.ini [ldi] → JIRA_OAUTH_REFRESH_TOKEN_1")
    print("   You can now run:  python jira/ldi_user_ingestion.py")


if __name__ == "__main__":
    main()
