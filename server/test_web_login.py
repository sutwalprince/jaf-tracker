#!/usr/bin/env python3
"""Who the public website lets in, with and without a login proxy (proxyUserHeader in site.json).
Runs with no network and no server files:  python3 -I server/test_web_login.py   (server/deploy.sh runs it first)"""
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import web as W  # noqa: E402

W.Site.log_message = lambda *a: None
server = ThreadingHTTPServer(("127.0.0.1", 0), W.Site)  # any port but 8787, so never the Tailscale side
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


open_url = urllib.request.build_opener(NoRedirect).open


def status(path, headers=None, data=None):
    try:
        with open_url(urllib.request.Request(BASE + path, data=data, headers=headers or {})) as r:
            return r.status, r.headers.get("Location")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location")


USER = {"X-authentik-username": "prince"}

# Without a proxy: the site's own login guards everything, and a made-up header changes nothing.
W.PROXY_USER_HEADER = ""
assert status("/api/read")[0] == 401
assert status("/api/read", USER)[0] == 401
assert status("/login")[0] == 200

# With a proxy: its header is the login; the site's own login page and passkeys are off.
W.PROXY_USER_HEADER = "X-authentik-username"
assert status("/api/read")[0] == 401
assert status("/api/read", {"X-authentik-username": ""})[0] == 401
assert status("/api/read", USER)[0] == 200
assert status("/login") == (303, "/")
assert status("/passkey/challenge", USER, b"{}")[0] == 404
assert status("/api/session", USER, b"{}")[0] == 404  # the extension's login stays Tailscale-only

server.shutdown()
print("web login: ok")
