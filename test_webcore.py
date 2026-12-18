"""The shared HTTP core, used by a product other than Mac Control.

A minimal product subclasses webcore.DashboardHandler with its own cookie, Server
header, setup message, static files, route table, site() and services(). This is
how a second dashboard reuses the security implementation.
"""
import collections
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from auth import AuthStore, REMEMBER_SECONDS
import dashboard_api
import webcore
from webcore import Route
from tailscale_serve import ServeConfig

PASSWORD = 'webcore-test-password'
ORIGIN = 'https://product.example.ts.net'
HOST = 'product.example.ts.net'
PROXY = {'Host': HOST, 'X-Forwarded-Host': HOST, 'X-Forwarded-Proto': 'https'}
VIEWER = 'abcdef0123456789abcdef0123456789'
INDEX = (b'<!doctype html><meta name="mac-control-base" content="">'
         b'<link href="/style.css"><script src="/app.js"></script><a href="/">Home</a>')
SCRIPT = b'document.body.insertAdjacentHTML("beforeend", \'<img src="/logo.svg">\');'


def echo(h, req):
    h.json(200, {'method': req.method, 'path': req.path, 'query': req.query, 'body': req.body})


def make_product(directory, state):
    """Build a product handler; `state` holds what site() and services() return."""

    class Product(webcore.DashboardHandler):
        server_version = 'TestDashboard'
        cookie_name = 'test_dashboard'
        setup_error = 'Set the password once on the test host.'
        static_files = {'/': (directory / 'index.html', 'text/html; charset=utf-8'),
                        '/app.js': (directory / 'app.js', 'text/javascript; charset=utf-8')}
        routes = {
            ('GET', '/api/session'): Route(webcore.session_status, False),
            ('POST', '/api/session'): Route(webcore.login, False),
            ('POST', '/api/setup'): Route(webcore.login, False),
            ('POST', '/api/logout'): Route(webcore.logout, True),
            ('GET', '/api/echo'): Route(echo, True),
            ('POST', '/api/echo'): Route(echo, True),
            ('GET', '/api/open'): Route(echo, False),
            ('GET', '/api/host-status'): Route(dashboard_api.host_status, True),
            ('GET', '/api/stats'): Route(dashboard_api.stats, True),
            ('POST', '/api/stats/leave'): Route(dashboard_api.stats_leave, False),
            ('GET', '/api/power'): Route(dashboard_api.power, True),
            ('GET', '/api/state'): Route(dashboard_api.state, True),
            ('POST', '/api/control'): Route(dashboard_api.control, True),
            ('GET', '/api/presets'): Route(dashboard_api.presets_get, True),
            ('POST', '/api/presets'): Route(dashboard_api.presets_apply, True),
            ('GET', '/api/drives'): Route(dashboard_api.drives_get, True),
            ('GET', '/api/docs'): Route(dashboard_api.docs, True),
            ('GET', '/api/product.schema.json'): Route(dashboard_api.contract, True),
        }

        def site(self):
            state.site_calls += 1
            return webcore.Site(state.auth, state.hosts, state.port, state.serve_config, state.attempts, state.lock)

        def services(self):
            return state.services

    return Product


class WebcoreProductTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.directory = Path(cls.temp.name)
        (cls.directory / 'index.html').write_bytes(INDEX)
        (cls.directory / 'app.js').write_bytes(SCRIPT)
        (cls.directory / 'guide.md').write_text('# Guide ☀\n', encoding='utf-8')
        (cls.directory / 'api.md').write_text('# API — ok\n', encoding='utf-8')
        (cls.directory / 'product.schema.json').write_bytes(b'{"type": "object"}\n')
        cls.template = cls.directory / 'template.sqlite3'
        AuthStore(cls.template).set_password(PASSWORD)
        cls.state = SimpleNamespace(site_calls=0)
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), make_product(cls.directory, cls.state))
        cls.http.daemon_threads = True
        cls.port = cls.http.server_address[1]
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def setUp(self):
        path = self.directory / f'{self.id()}.sqlite3'
        shutil.copyfile(self.template, path)
        self.auth = AuthStore(path)
        self.token = self.auth.new_session(False)
        self.cookie = 'test_dashboard=' + self.token
        self.services = SimpleNamespace(
            host_status=Mock(**{'snapshot.return_value': {'battery': {'state': 'no-battery'}}}),
            stats=Mock(**{'snapshot.return_value': {'history': []}}),
            fans=SimpleNamespace(status=lambda: {'installed': False, 'version': 0}),
            power=Mock(**{'snapshot.return_value': {'watts': 80}}),
            hardware=Mock(return_value={'volume': 10, 'capabilities': {'volume': True, 'mute': True}}),
            presets={'work': {'brightness': 70, 'keyboard': 0, 'volume': 20, 'mute': 0}},
            drives=Mock(**{'snapshot.side_effect': RuntimeError('No USB drives service.')}),
            docs={'guide': self.directory / 'guide.md', 'api': self.directory / 'api.md'},
            contracts={'/api/product.schema.json': self.directory / 'product.schema.json'})
        self.state.__dict__.update(auth=self.auth, hosts={'127.0.0.1'}, port=self.port, serve_config=None,
                                   attempts=collections.defaultdict(collections.deque), lock=threading.Lock(),
                                   services=self.services, site_calls=0)
        quiet = patch.object(BaseHTTPRequestHandler, 'log_message')
        quiet.start()
        self.addCleanup(quiet.stop)

    def serve(self, prefix='/wc'):
        self.state.serve_config = ServeConfig(ORIGIN, prefix)

    def request(self, method, path, body=None, cookie=None, headers=None, proxied=False, split=False):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            request_headers = dict(PROXY) if proxied else {}
            if cookie:
                request_headers['Cookie'] = cookie
            data = None if body is None else json.dumps(body).encode()
            if method == 'POST':
                request_headers.update({'Content-Type': 'application/json',
                                        'Origin': ORIGIN if proxied else f'http://127.0.0.1:{self.port}'})
            request_headers.update(headers or {})
            if split:
                client.putrequest(method, path, skip_host='Host' in request_headers)
                request_headers['Content-Length'] = str(len(data))
                for name, value in request_headers.items():
                    client.putheader(name, value)
                client.endheaders()
                time.sleep(0.01)  # The body arrives after the handler has read the headers.
                client.send(data)
            else:
                client.request(method, path, body=data, headers=request_headers)
            response = client.getresponse()
            payload = response.read()
            content_type = response.getheader('Content-Type', '')
            return (response.status, {key.lower(): value for key, value in response.getheaders()},
                    json.loads(payload) if content_type.startswith('application/json') else payload)
        finally:
            client.close()

    def test_drain_wrong_origin_posts_with_bodies_all_get_403(self):
        body = {'password': 'x' * 2000}
        for attempt in range(50):
            status, _, data = self.request('POST', '/api/session', body, headers={'Origin': 'http://evil.test'},
                                           split=attempt % 2 == 1)
            self.assertEqual((status, data), (403, {'error': 'Open the control panel directly to send commands.'}),
                             attempt)

    def test_unknown_post_is_401_before_404(self):
        for path in ('/api/fans', '/api/unknown', '/api/host-status'):
            with self.subTest(path=path):
                self.assertEqual(self.request('POST', path, {})[:3:2],
                                 (401, {'error': 'Sign in with your dashboard password.', 'loginRequired': True}))
                self.assertEqual(self.request('POST', path, {}, cookie=self.cookie)[:3:2], (404, {'error': 'Not found.'}))

    def test_body_is_checked_before_the_session(self):
        status, _, data = self.request('POST', '/api/echo', ['not', 'an', 'object'])
        self.assertEqual((status, data), (400, {'error': 'Send a valid JSON object, up to 4096 bytes.'}))

    def test_static_html_is_rendered_only_when_proxied(self):
        status, headers, body = self.request('GET', '/')
        self.assertEqual((status, body), (200, INDEX))
        self.assertEqual(headers['content-type'], 'text/html; charset=utf-8')
        self.serve('/wc')
        status, _, body = self.request('GET', '/', proxied=True)
        self.assertEqual(status, 200)
        self.assertEqual(body, ServeConfig(ORIGIN, '/wc').render_html(INDEX))
        for expected in (b'name="mac-control-base" content="/wc"', b'href="/wc/style.css"', b'src="/wc/app.js"',
                         b'href="/wc/"'):
            self.assertIn(expected, body)
        self.assertEqual(self.request('GET', '/app.js', proxied=True)[2], SCRIPT)  # Not HTML: never rewritten.
        self.assertEqual(self.request('GET', '/', headers={'Host': f'127.0.0.1:{self.port}'})[2], INDEX)
        self.assertEqual(self.request('GET', '/missing.js')[:3:2], (404, {'error': 'Not found.'}))

    def test_cookie_name_and_scope_come_from_the_product(self):
        status, headers, data = self.request('POST', '/api/session', {'password': PASSWORD})
        self.assertEqual((status, data), (200, {'authenticated': True, 'remembered': False}))
        self.assertRegex(headers['set-cookie'],
                         r'\Atest_dashboard=[A-Za-z0-9_-]{43}; HttpOnly; SameSite=Strict; Path=/\Z')
        self.serve('/wc')
        _, headers, _ = self.request('POST', '/api/session', {'password': PASSWORD, 'remember': True}, proxied=True)
        self.assertRegex(headers['set-cookie'], r'\Atest_dashboard=[A-Za-z0-9_-]{43}; HttpOnly; SameSite=Strict; '
                                                r'Path=/wc/; Secure; Max-Age=' + str(REMEMBER_SECONDS) + r'\Z')
        token = headers['set-cookie'].split(';', 1)[0]
        self.assertTrue(self.request('GET', '/api/session', cookie=token)[2]['authenticated'])
        self.assertFalse(self.request('GET', '/api/session', cookie='mac_control=' + token.split('=', 1)[1])[2]
                         ['authenticated'])
        status, headers, _ = self.request('POST', '/api/logout', {}, cookie=token, proxied=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers['set-cookie'], 'test_dashboard=; HttpOnly; SameSite=Strict; Path=/wc/; Secure; Max-Age=0')
        self.assertFalse(self.request('GET', '/api/session', cookie=token)[2]['authenticated'])

    def test_server_header_and_setup_message_come_from_the_product(self):
        _, headers, _ = self.request('GET', '/api/session')
        self.assertEqual(headers['server'], 'TestDashboard ' + BaseHTTPRequestHandler.sys_version)
        self.state.auth = AuthStore(self.directory / f'{self.id()}-empty.sqlite3')
        self.serve()
        self.assertEqual(self.request('GET', '/api/session', proxied=True)[2],
                         {'authenticated': False, 'setupRequired': True, 'canSetup': False})
        self.assertEqual(self.request('POST', '/api/setup', {'password': 'first'}, proxied=True)[:3:2],
                         (403, {'error': 'Set the password once on the test host.'}))
        self.assertFalse(self.state.auth.configured())
        self.assertEqual(self.request('POST', '/api/setup', {'password': 'first'})[0], 200)
        self.assertTrue(self.state.auth.verify_password('first'))

    def test_rate_limit_uses_the_site_attempts(self):
        for _ in range(8):
            self.assertEqual(self.request('POST', '/api/session', {'password': 'wrong'})[0], 401)
        self.assertEqual(self.request('POST', '/api/session', {'password': PASSWORD})[:3:2],
                         (429, {'error': 'Too many sign-in attempts. Try again in one minute.'}))
        self.assertEqual(len(self.state.attempts['127.0.0.1']), 8)

    def test_route_table_and_request_object(self):
        status, _, data = self.request('GET', '/api/echo?x=1&x=2&blank=', cookie=self.cookie)
        self.assertEqual((status, data), (200, {'method': 'GET', 'path': '/api/echo', 'query': {'x': ['1', '2']},
                                                'body': None}))
        status, _, data = self.request('POST', '/api/echo?y=3', {'a': [1]}, cookie=self.cookie)
        self.assertEqual(data, {'method': 'POST', 'path': '/api/echo', 'query': {'y': ['3']}, 'body': {'a': [1]}})
        self.assertEqual(self.request('GET', '/api/echo')[0], 401)
        self.assertEqual(self.request('GET', '/api/open')[0], 200)  # A route without session=True.
        for path in ('/api/fans', '/api/connection', '/api/openapi.json', '/api/logout'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path, cookie=self.cookie)[:3:2], (404, {'error': 'Not found.'}))

    def test_network_checks_use_the_site(self):
        self.assertEqual(self.request('GET', '/api/session', headers={'Host': f'localhost:{self.port}'})[0], 403)
        self.state.hosts = {'127.0.0.1', 'localhost'}
        self.assertEqual(self.request('GET', '/api/session', headers={'Host': f'localhost:{self.port}'})[0], 200)
        self.state.port = self.port + 1
        self.assertEqual(self.request('GET', '/api/session')[0], 403)

    def test_site_is_read_for_each_request(self):
        self.request('GET', '/api/session')
        first = self.state.site_calls
        self.assertGreater(first, 0)
        self.request('GET', '/api/session')
        self.assertGreater(self.state.site_calls, first)

    def test_shared_handlers_use_product_services(self):
        self.assertEqual(self.request('GET', '/api/host-status', cookie=self.cookie)[2],
                         {'battery': {'state': 'no-battery'}})
        self.assertEqual(self.request('GET', f'/api/stats?viewer={VIEWER}', cookie=self.cookie)[2],
                         {'history': [], 'fanController': {'installed': False, 'version': 0}, 'fanControl': False})
        self.services.stats.snapshot.assert_called_once_with(VIEWER, self.token)
        self.assertEqual(self.request('POST', '/api/stats/leave', {'viewer': VIEWER})[2], {'paused': True})
        self.services.stats.leave.assert_called_once_with(VIEWER, '')
        self.assertEqual(self.request('GET', '/api/power?hours=24', cookie=self.cookie)[2], {'watts': 80})
        self.services.power.snapshot.assert_called_once_with(24)
        self.assertEqual(self.request('GET', '/api/power?hours=2', cookie=self.cookie)[0], 400)
        self.assertEqual(self.request('POST', '/api/control', {'control': 'volume', 'value': 10}, cookie=self.cookie)[0], 200)
        self.services.hardware.assert_called_with('set', 'volume', '10')
        status, _, data = self.request('POST', '/api/presets', {'preset': 'work'}, cookie=self.cookie)
        self.assertEqual((status, data['applied'], data['skipped']), (200, ['volume', 'mute'], ['brightness', 'keyboard']))
        self.assertEqual(self.request('GET', '/api/presets', cookie=self.cookie)[2], {'presets': self.services.presets})
        self.assertEqual(self.request('GET', '/api/drives', cookie=self.cookie)[:3:2],
                         (503, {'error': 'No USB drives service.'}))
        self.services.hardware.side_effect = RuntimeError('Display helper stopped.')
        self.assertEqual(self.request('GET', '/api/state', cookie=self.cookie)[:3:2],
                         (503, {'error': 'Display helper stopped.'}))
        self.assertEqual(self.request('GET', '/api/docs', cookie=self.cookie)[2],
                         {'guide': '# Guide ☀\n', 'api': '# API — ok\n'})
        status, headers, body = self.request('GET', '/api/product.schema.json', cookie=self.cookie)
        self.assertEqual((status, headers['content-type'], body), (200, 'application/json; charset=utf-8',
                                                                   {'type': 'object'}))


class HardwareStateTests(unittest.TestCase):
    def test_coerces_flags_and_names_the_device(self):
        controls = Mock(**{'perform.return_value': {'volume': 5, 'muted': 1, 'capabilities': {'volume': 1, 'media': 0}}})
        state = dashboard_api.hardware_state(controls, 'Test PC', 'set', 'volume', '5', fresh=True)
        controls.perform.assert_called_once_with('set', 'volume', '5', fresh=True)
        self.assertEqual(state, {'volume': 5, 'muted': True, 'capabilities': {'volume': True, 'media': False},
                                 'keyboardAuto': False, 'keyboardSuppressed': False, 'device': 'Test PC'})

    def test_extra_keys_are_added_last(self):
        controls = Mock(**{'perform.return_value': {'capabilities': {}}})
        state = dashboard_api.hardware_state(controls, 'Test PC', extra={'brightnessNote': 'Dimmed in software.'})
        self.assertEqual(list(state)[-2:], ['device', 'brightnessNote'])
        controls.perform.assert_called_once_with(fresh=False)

    def test_os_errors_become_a_fixed_runtime_error(self):
        controls = Mock(**{'perform.side_effect': OSError('disk full')})
        with self.assertRaisesRegex(RuntimeError, r'\ACould not save the control settings\. Check available disk '
                                                  r'space and try again\.\Z'):
            dashboard_api.hardware_state(controls, 'Test PC')


class InterfaceTests(unittest.TestCase):
    def test_constants_and_records(self):
        self.assertEqual((webcore.MAX_BODY, webcore.DRAIN_LIMIT), (4096, 65536))
        self.assertEqual(webcore.Request._fields, ('method', 'path', 'query', 'body'))
        self.assertEqual(webcore.Route._fields, ('handler', 'session'))
        self.assertEqual(webcore.Site._fields, ('auth', 'hosts', 'port', 'serve_config', 'attempts', 'attempts_lock'))

    def test_base_class_defaults(self):
        base = webcore.DashboardHandler
        self.assertEqual((base.server_version, base.cookie_name, base.static_files, base.routes),
                         ('Dashboard', 'dashboard', {}, {}))
        self.assertEqual(base.setup_error, 'Set the password once on the host at localhost:8765.')
        handler = base.__new__(base)
        for hook in (handler.site, handler.services):
            with self.assertRaises(NotImplementedError):
                hook()

    def test_cookie_scope_and_name_without_a_server(self):
        handler = webcore.DashboardHandler.__new__(webcore.DashboardHandler)
        handler.client_address = ('127.0.0.1', 1)
        handler.headers = {'Cookie': 'dashboard=abc; other=1', **PROXY}
        config = ServeConfig(ORIGIN, '/x/y')
        handler.site = lambda: webcore.Site(None, set(), 1, config, {}, threading.Lock())
        self.assertEqual(handler.session_token(), 'abc')
        self.assertEqual(handler.cookie_scope(), 'Path=/x/y/; Secure')
        handler.headers = {'Cookie': 'dashboard=abc'}
        self.assertEqual(handler.cookie_scope(), 'Path=/')


if __name__ == '__main__':
    unittest.main()
