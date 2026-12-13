"""Test-only stand-in for oauth2-proxy, used by security-test.sh.

Implements just the contract nginx and the generator rely on:
  GET /oauth2/auth     202 + X-Auth-Request-* headers for a known session
                       cookie, 401 otherwise (or if not in the allowed group)
  GET /oauth2/sign_in  the real sign-in template, status 403, as oauth2-proxy
                       serves it for nginx's error_page
The session cookie's value is simply the user name below: identity comes
only from this service, so the tests exercise nginx's and the generator's
enforcement, not oauth2-proxy's.
"""
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALLOWED_GROUP = "/easyhoster-users"
USERS = {
    "alice":   ("alice@example.com",   [ALLOWED_GROUP, "/finance"]),
    "bob":     ("bob@example.com",     [ALLOWED_GROUP, "/sales"]),
    "carol":   ("carol@example.com",   [ALLOWED_GROUP, "/admins"]),
    "mallory": ("mallory@example.com", ["/other", "/admins", "/finance"]),  # not allowed in
}


class Handler(BaseHTTPRequestHandler):
    def _user(self):
        morsel = SimpleCookie(self.headers.get("Cookie", "")).get("_easyhoster_oidc")
        user = morsel.value if morsel else None
        return user if user in USERS and ALLOWED_GROUP in USERS[user][1] else None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/ping":
            self._send(200, b"OK")
        elif path == "/oauth2/auth":
            user = self._user()
            if user is None:
                self._send(401, b"")
                return
            email, groups = USERS[user]
            self._send(202, b"", {
                "X-Auth-Request-User": user + "-sub",
                "X-Auth-Request-Email": email,
                "X-Auth-Request-Preferred-Username": user,
                "X-Auth-Request-Groups": ",".join(groups),
            })
        elif path == "/oauth2/sign_in":
            with open("/templates/sign_in.html", encoding="utf-8") as f:
                page = f.read()
            page = (page.replace("{{.SignInMessage}}", "EasyHoster")
                        .replace("{{.ProxyPrefix}}", "/oauth2")
                        .replace("{{.Redirect}}", "/"))
            self._send(403, page.encode(), {"Content-Type": "text/html; charset=utf-8"})
        else:
            self._send(404, b"")

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 4180), Handler).serve_forever()
