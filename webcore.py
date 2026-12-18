"""Shared HTTP, security and session core for the dashboard servers.

A product subclasses DashboardHandler, names its cookie, Server header and setup
message, lists its static files and its route table, and supplies site() and
services(). The checks below are the single implementation of the request,
Origin, body and session rules for every product. Standard library only;
Python 3.9 compatible.
"""
from collections import namedtuple
from http import cookies
from http.server import BaseHTTPRequestHandler
import ipaddress
import json
import time
from urllib.parse import urlsplit, parse_qs

from auth import REMEMBER_SECONDS

MAX_BODY = 4096
DRAIN_LIMIT = 65536

# query: parse_qs() dict; body: the JSON object for POST, None for GET.
Request = namedtuple('Request', 'method path query body')
# handler(h, request) -> None; session: whether a valid session is required first.
Route = namedtuple('Route', 'handler session')
# What the security checks read; built per request so tests can patch the product's globals.
Site = namedtuple('Site', 'auth hosts port serve_config attempts attempts_lock')


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = 'Dashboard'
    cookie_name = 'dashboard'
    setup_error = 'Set the password once on the host at localhost:8765.'
    static_files = {}  # '/path' -> (Path, mime); HTML is rendered for the Serve prefix when proxied
    routes = {}  # ('GET' | 'POST', '/api/...') -> Route

    def site(self):
        """Return a Site for the current request."""
        raise NotImplementedError

    def services(self):
        """Return the product namespace used by dashboard_api handlers."""
        raise NotImplementedError

    def log_message(self, format, *args):
        # Do not log passwords, cookies, or request bodies.
        if len(args) > 1 and str(args[1]) not in ('200', '304'):
            super().log_message(format, *args)

    def json(self, code, body, cookie=None):
        self.respond(code, json.dumps(body).encode(), 'application/json; charset=utf-8', cookie)

    def respond(self, code, body, mime, cookie=None):
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The browser navigated away while a request was finishing.

    def valid_host(self):
        if self.proxied():
            return True
        site = self.site()
        host = self.headers.get('Host', '')
        try:
            parsed = urlsplit('http://' + host)
            return parsed.hostname in site.hosts and parsed.port == site.port and not parsed.username and not parsed.password
        except ValueError:
            return False

    def allowed(self, write=False):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            private = ip.is_private or ip.is_loopback or ip.is_link_local
        except ValueError:
            private = False
        if not private or (self.forwarded() and not self.proxied()) or not self.valid_host():
            if write:
                self.discard_body()
            self.json(403, {'error': 'This service only accepts local network connections and known host addresses.'})
            return False
        origin = self.headers.get('Origin')
        expected_origin = self.site().serve_config.origin if self.proxied() else 'http://' + self.headers.get('Host')
        if (write and origin != expected_origin) or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            if write:
                self.discard_body()
            self.json(403, {'error': 'Open the control panel directly to send commands.'})
            return False
        return True

    def discard_body(self, limit=DRAIN_LIMIT, seconds=2):
        """Read and drop up to 64 KiB of a rejected POST body. Closing a socket with unread
        data makes the kernel reset the connection, which can destroy the 403 in flight."""
        try:
            remaining = min(int(self.headers.get('Content-Length', '0')), limit)
        except ValueError:
            return
        deadline = time.monotonic() + seconds
        try:
            previous = self.connection.gettimeout()
            self.connection.settimeout(seconds)
            try:
                while remaining > 0 and time.monotonic() < deadline:
                    chunk = self.rfile.read1(min(remaining, 8192))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            finally:
                self.connection.settimeout(previous)
        except (OSError, ValueError):
            pass

    def proxied(self):
        serve_config = self.site().serve_config
        return serve_config is not None and serve_config.matches(self.client_address[0], self.headers)

    def forwarded(self):
        return any(name in self.headers for name in (
            'X-Forwarded-Host', 'X-Forwarded-Proto', 'X-Forwarded-For', 'Tailscale-Funnel-Request'))

    def local(self):
        # A tailnet visitor is not local merely because Serve connects over loopback.
        return ipaddress.ip_address(self.client_address[0]).is_loopback and not self.forwarded()

    def cookie_scope(self):
        return f'Path={self.site().serve_config.path_prefix}/; Secure' if self.proxied() else 'Path=/'

    def session_token(self):
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get('Cookie', ''))
            return jar[self.cookie_name].value
        except (KeyError, cookies.CookieError):
            return ''

    def session(self):
        return self.site().auth.valid_session(self.session_token())

    def new_session(self, remember):
        token = self.site().auth.new_session(remember)
        cookie = f'{self.cookie_name}={token}; HttpOnly; SameSite=Strict; {self.cookie_scope()}'
        if remember:
            cookie += f'; Max-Age={REMEMBER_SECONDS}'
        self.json(200, {'authenticated': True, 'remembered': remember}, cookie)

    def require_session(self):
        if self.session():
            return True
        self.json(401, {'error': 'Sign in with your dashboard password.', 'loginRequired': True})
        return False

    def do_GET(self):
        if not self.allowed():
            return
        url = urlsplit(self.path)
        path = url.path
        route = self.routes.get(('GET', path))
        if route is not None:
            if route.session and not self.require_session():
                return
            route.handler(self, Request('GET', path, parse_qs(url.query), None))
            return
        if path not in self.static_files:
            self.json(404, {'error': 'Not found.'})
            return
        file, mime = self.static_files[path]
        body = file.read_bytes()
        if mime.startswith('text/html') and self.proxied():
            body = self.site().serve_config.render_html(body)
        self.respond(200, body, mime)

    def do_POST(self):
        if not self.allowed(write=True):
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                raise ValueError('Invalid body size.')
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('Expected JSON.')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('Expected a JSON object.')
        except (ValueError, json.JSONDecodeError):
            self.json(400, {'error': 'Send a valid JSON object, up to 4096 bytes.'})
            return
        url = urlsplit(self.path)
        path = url.path
        route = self.routes.get(('POST', path))
        if route is None:
            # Unknown paths need a session before they are reported as missing.
            if self.require_session():
                self.json(404, {'error': 'Not found.'})
            return
        if route.session and not self.require_session():
            return
        route.handler(self, Request('POST', path, parse_qs(url.query), body))


def session_status(h, req):
    h.json(200, {'authenticated': h.session(), 'setupRequired': not h.site().auth.configured(), 'canSetup': h.local()})


def login(h, req):
    """Sign in (/api/session) or create the first password (/api/setup, direct loopback only)."""
    site = h.site()
    password = req.body.get('password')
    remember = req.body.get('remember', False)
    if not isinstance(remember, bool):
        h.json(400, {'error': 'Remember this device must be true or false.'})
        return
    try:
        site.auth.validate_password(password)
    except ValueError as error:
        h.json(400, {'error': str(error)})
        return
    with site.attempts_lock:
        attempts = site.attempts[h.client_address[0]]
        while attempts and attempts[0] < time.monotonic() - 60:
            attempts.popleft()
        if len(attempts) >= 8:
            h.json(429, {'error': 'Too many sign-in attempts. Try again in one minute.'})
            return
        if req.path == '/api/setup':
            if not h.local():
                h.json(403, {'error': h.setup_error})
                return
            try:
                site.auth.set_password(password, first_time=True)
            except ValueError as error:
                h.json(409, {'error': str(error)})
                return
        elif not site.auth.verify_password(password):
            attempts.append(time.monotonic())
            h.json(401, {'error': 'Incorrect password. Try again.'})
            return
        attempts.clear()
        h.new_session(remember)


def logout(h, req):
    h.site().auth.delete_session(h.session_token())
    h.json(200, {'authenticated': False}, f'{h.cookie_name}=; HttpOnly; SameSite=Strict; {h.cookie_scope()}; Max-Age=0')
