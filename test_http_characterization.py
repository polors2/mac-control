"""Characterization of the HTTP layer: pins today's status codes, messages, headers and check order.

These tests describe behaviour that the dashboard already has. They exist so that a refactor of the
request handling can be checked for zero behaviour change.
"""
import collections
from contextlib import ExitStack
import http.client
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from auth import AuthStore, REMEMBER_SECONDS
import server
from tailscale_serve import ServeConfig

ROOT = Path(__file__).resolve().parent
WEB = ROOT / 'web'
CONTRACTS = ROOT / 'packages' / 'contracts'
PASSWORD = 'characterization-password'
ORIGIN = 'https://test.example.ts.net'
HOST = 'test.example.ts.net'
PROXY = {'Host': HOST, 'X-Forwarded-Host': HOST, 'X-Forwarded-Proto': 'https'}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
NETWORK_ERROR = 'This service only accepts local network connections and known host addresses.'
ORIGIN_ERROR = 'Open the control panel directly to send commands.'
BODY_ERROR = 'Send a valid JSON object, up to 4096 bytes.'
LOGIN_REQUIRED = {'error': 'Sign in with your dashboard password.', 'loginRequired': True}
NOT_FOUND = {'error': 'Not found.'}
SETUP_ERROR = 'Set the password once on the host Mac at localhost:8765.'
VIEWER = '0123456789abcdef0123456789abcdef'
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8'),
          '/compact.css': ('compact.css', 'text/css; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/chart-inspector.js': ('chart-inspector.js', 'text/javascript; charset=utf-8'),
          '/stats.js': ('stats.js', 'text/javascript; charset=utf-8'),
          '/power.js': ('power.js', 'text/javascript; charset=utf-8'),
          '/host-status.js': ('host-status.js', 'text/javascript; charset=utf-8'),
          '/drives.js': ('drives.js', 'text/javascript; charset=utf-8'),
          '/inputs.js': ('inputs.js', 'text/javascript; charset=utf-8'),
          '/guide.js': ('guide.js', 'text/javascript; charset=utf-8'),
          '/guide.css': ('guide.css', 'text/css; charset=utf-8'),
          '/favicon.svg': ('favicon.svg', 'image/svg+xml'),
          '/notifier-activity.js': ('notifier-activity.js', 'text/javascript; charset=utf-8'),
          '/notifier-activity.css': ('notifier-activity.css', 'text/css; charset=utf-8')}
SESSION_GETS = ('/api/state', '/api/host-status', '/api/power', '/api/power/samples', '/api/stats',
                '/api/stats/history', '/api/stats/status', '/api/fans', '/api/graphics', '/api/presets',
                '/api/docs', '/api/ui', '/api/openapi.json', '/api/mac-control-bridge.openapi.json',
                '/api/mac-control-activity.schema.json', '/api/drives', '/api/inputs', '/api/connection',
                '/api/file-activity')


class QuietServer(server.ThreadingHTTPServer):
    """Records exceptions that escape the handler instead of printing them."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        self.errors.append(sys.exc_info()[1])


class Response:
    def __init__(self, response, data):
        self.status = response.status
        self.headers = response.getheaders()
        self.data = data

    def header(self, name):
        values = [value for key, value in self.headers if key.lower() == name.lower()]
        return values[0] if len(values) == 1 else values or None

    def json(self):
        return json.loads(self.data)


class CharacterizationBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.template = Path(cls.temp.name) / 'template.sqlite3'
        AuthStore(cls.template).set_password(PASSWORD)  # Hash once; each test copies the store.
        cls.http = QuietServer(('127.0.0.1', 0), server.Handler)
        cls.http.errors = []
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
        self.http.errors.clear()
        path = Path(self.temp.name) / f'{self.id()}.sqlite3'
        shutil.copyfile(self.template, path)
        self.auth = AuthStore(path)
        self.token = self.auth.new_session(False)
        self.cookie = 'mac_control=' + self.token
        self.attempts = collections.defaultdict(collections.deque)
        self.info = {'name': 'Test Mac', 'hostname': 'test-mac.local', 'urls': [f'http://192.168.1.2:{self.port}'],
                     'localUrl': f'http://localhost:{self.port}', 'port': self.port, 'addresses': ['192.168.1.2']}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, AUTH=self.auth, INFO=self.info, HOSTS={'127.0.0.1'},
                                                SERVE_CONFIG=None, ATTEMPTS=self.attempts))
        # Keep the request log quiet; HeaderAndMethodTests checks what log_message forwards.
        self.stack.enter_context(patch.object(BaseHTTPRequestHandler, 'log_message'))

    def serve(self, prefix='/wc'):
        config = ServeConfig(ORIGIN, prefix)
        self.stack.enter_context(patch.object(server, 'SERVE_CONFIG', config))
        return config

    def mock(self, name, **attributes):
        value = Mock(**attributes)
        self.stack.enter_context(patch.object(server, name, value))
        return value

    def request(self, method, path, body=None, cookie=None, headers=None, raw=None, proxied=False,
                content_type='application/json', send_body=True):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            request_headers = dict(PROXY) if proxied else {}
            if cookie:
                request_headers['Cookie'] = cookie
            data = raw if raw is not None else None if body is None else json.dumps(body).encode()
            if method == 'POST':
                request_headers['Origin'] = ORIGIN if proxied else f'http://127.0.0.1:{self.port}'
                if content_type is not None:
                    request_headers['Content-Type'] = content_type
            request_headers.update(headers or {})
            if data is not None and not send_body:
                # Declare the body but do not send it, so the server has no unread data either way.
                client.putrequest(method, path, skip_host='Host' in request_headers)
                request_headers.setdefault('Content-Length', str(len(data)))
                for name, value in request_headers.items():
                    client.putheader(name, value)
                client.endheaders()
            else:
                client.request(method, path, body=data, headers=request_headers)
            response = client.getresponse()
            return Response(response, response.read())
        finally:
            client.close()

    def get(self, path, authenticated=False, cookie=None, **options):
        return self.request('GET', path, cookie=cookie or (self.cookie if authenticated else None), **options)

    def post(self, path, body, authenticated=False, cookie=None, **options):
        return self.request('POST', path, body, cookie=cookie or (self.cookie if authenticated else None), **options)

    def assertJSON(self, response, status, body):
        self.assertEqual((response.status, response.json()), (status, body))


class HeaderAndMethodTests(CharacterizationBase):
    def test_server_and_security_headers_on_every_kind_of_response(self):
        responses = {'json': self.get('/api/session'), 'static': self.get('/app.js'),
                     'not found': self.get('/nope'), 'unauthenticated': self.get('/api/state'),
                     'forbidden': self.get('/api/session', headers={'Sec-Fetch-Site': 'cross-site'}),
                     'bad body': self.post('/api/session', None, raw=b'[]')}
        for kind, response in responses.items():
            with self.subTest(kind=kind):
                self.assertEqual(response.header('Server'), 'MacControl ' + BaseHTTPRequestHandler.sys_version)
                self.assertEqual(response.header('Cache-Control'), 'no-store')
                self.assertEqual(response.header('X-Content-Type-Options'), 'nosniff')
                self.assertEqual(response.header('X-Frame-Options'), 'DENY')
                self.assertEqual(response.header('Referrer-Policy'), 'no-referrer')
                self.assertEqual(response.header('Content-Security-Policy'), CSP)
                self.assertEqual(response.header('Content-Length'), str(len(response.data)))
                self.assertIsNone(response.header('Set-Cookie'))
        self.assertEqual(responses['json'].header('Content-Type'), 'application/json; charset=utf-8')

    def test_other_methods_use_the_standard_501_response(self):
        for method in ('PUT', 'DELETE', 'PATCH', 'OPTIONS', 'HEAD'):
            with self.subTest(method=method):
                response = self.request(method, '/api/session')
                self.assertEqual(response.status, 501)
                self.assertTrue(response.header('Server').startswith('MacControl '))

    def test_log_message_skips_200_and_304_only(self):
        handler = server.Handler.__new__(server.Handler)
        with patch.object(BaseHTTPRequestHandler, 'log_message') as logged:
            for code in ('200', '304', 200):
                handler.log_message('"%s" %s %s', 'GET / HTTP/1.1', code, '-')
            logged.assert_not_called()
            handler.log_message('"%s" %s %s', 'GET / HTTP/1.1', '404', '-')
            handler.log_message('code %d, message %s', 400, 'Bad request')
            handler.log_message('one argument %s', 'x')
        self.assertEqual(logged.call_args_list, [call('"%s" %s %s', 'GET / HTTP/1.1', '404', '-'),
                                                 call('code %d, message %s', 400, 'Bad request')])


class NetworkCheckTests(CharacterizationBase):
    def test_rejections_and_their_messages(self):
        port = self.port
        cases = [('GET', {'Host': 'unknown.test:%d' % port}, NETWORK_ERROR),
                 ('GET', {'Host': '127.0.0.1:1'}, NETWORK_ERROR),
                 ('GET', {'Host': '127.0.0.1'}, NETWORK_ERROR),
                 ('GET', {'Host': 'user@127.0.0.1:%d' % port}, NETWORK_ERROR),
                 ('GET', {'Host': '127.0.0.1:notaport'}, NETWORK_ERROR),
                 ('GET', {'X-Forwarded-For': '192.168.1.9'}, NETWORK_ERROR),
                 ('GET', {'Tailscale-Funnel-Request': '?1'}, NETWORK_ERROR),
                 ('GET', {'Sec-Fetch-Site': 'cross-site'}, ORIGIN_ERROR),
                 ('POST', {'Origin': 'http://untrusted.test'}, ORIGIN_ERROR),
                 ('POST', {'Origin': f'http://localhost:{port}'}, ORIGIN_ERROR),
                 ('POST', {'Sec-Fetch-Site': 'cross-site'}, ORIGIN_ERROR)]
        for method, headers, message in cases:
            with self.subTest(method=method, headers=headers):
                body = {'password': PASSWORD} if method == 'POST' else None
                self.assertJSON(self.request(method, '/api/session', body, headers=headers), 403, {'error': message})
        self.assertEqual(self.request('GET', '/api/session', headers={'Sec-Fetch-Site': 'same-origin'}).status, 200)

    def test_missing_origin_on_post_is_rejected(self):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        client.request('POST', '/api/session', body=b'{}', headers={'Content-Type': 'application/json'})
        response = client.getresponse()
        self.assertEqual((response.status, json.loads(response.read())), (403, {'error': ORIGIN_ERROR}))
        client.close()

    def test_proxy_context_rules(self):
        self.serve()
        self.assertEqual(self.get('/api/session', proxied=True).status, 200)
        self.assertJSON(self.post('/api/session', {'password': PASSWORD}, proxied=True,
                                  headers={'Origin': f'http://{HOST}'}), 403, {'error': ORIGIN_ERROR})
        for changes in ({'X-Forwarded-Proto': 'http'}, {'X-Forwarded-Host': 'evil.example'},
                        {'Tailscale-Funnel-Request': '?1'}):
            with self.subTest(changes=changes):
                self.assertJSON(self.get('/api/session', proxied=True, headers=changes), 403, {'error': NETWORK_ERROR})
        # A direct request still works while a Serve configuration exists.
        self.assertEqual(self.get('/api/session').status, 200)


class GetDispatchTests(CharacterizationBase):
    def test_unknown_get_paths_are_404_json_with_or_without_session(self):
        for path in ('/api/unknown', '/api/', '/api', '/index.html', '/web/app.js', '/presets.json', '/nope',
                     '/api/logout', '/api/setup', '/api/control', '/api/toggle', '/api/media',
                     '/api/stats/leave', '/api/../web/app.js', '/API/SESSION', '/app.js/'):
            for authenticated in (False, True):
                with self.subTest(path=path, authenticated=authenticated):
                    self.assertJSON(self.get(path, authenticated), 404, NOT_FOUND)

    def test_static_files_need_no_session_and_keep_their_bytes_and_types(self):
        for path, (name, mime) in STATIC.items():
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.header('Content-Type'), mime)
                self.assertEqual(response.data, (WEB / name).read_bytes())
        self.assertEqual(self.get('/app.js?v=1').data, (WEB / 'app.js').read_bytes())

    def test_index_is_rendered_for_the_configured_prefix_only_when_proxied(self):
        config = self.serve('/wc')
        index = (WEB / 'index.html').read_bytes()
        direct = self.get('/')
        self.assertEqual(direct.data, index)
        proxied = self.get('/', proxied=True)
        self.assertEqual(proxied.data, config.render_html(index))
        self.assertIn(b'src="/wc/app.js"', proxied.data)
        self.assertIn(b'name="mac-control-base" content="/wc"', proxied.data)
        self.assertNotIn(b'src="/app.js"', proxied.data)
        for path, (name, _) in STATIC.items():
            if name != 'index.html':
                with self.subTest(path=path):
                    self.assertEqual(self.get(path, proxied=True).data, (WEB / name).read_bytes())

    def test_private_get_routes_answer_401_before_any_service_is_used(self):
        services = {name: self.mock(name) for name in ('HOST_STATUS', 'POWER', 'STATS', 'FANS', 'GRAPHICS',
                                                        'DRIVES', 'INPUTS', 'hardware', 'notifier_snapshot')}
        for path in SESSION_GETS:
            with self.subTest(path=path):
                self.assertJSON(self.get(path), 401, LOGIN_REQUIRED)
                self.assertJSON(self.get(path, cookie='mac_control=' + 'x' * 43), 401, LOGIN_REQUIRED)
        for name, service in services.items():
            self.assertEqual(service.mock_calls, [], name)

    def test_session_status(self):
        self.assertJSON(self.get('/api/session'), 200,
                        {'authenticated': False, 'setupRequired': False, 'canSetup': True})
        self.assertJSON(self.get('/api/session', True), 200,
                        {'authenticated': True, 'setupRequired': False, 'canSetup': True})
        self.assertEqual(list(self.get('/api/session').json()), ['authenticated', 'setupRequired', 'canSetup'])
        with patch.object(server, 'AUTH', AuthStore(Path(self.temp.name) / f'{self.id()}-empty.sqlite3')):
            self.assertTrue(self.get('/api/session').json()['setupRequired'])
        self.serve()
        self.assertFalse(self.get('/api/session', proxied=True).json()['canSetup'])

    def test_get_routes_that_turn_runtime_errors_into_503(self):
        self.mock('hardware', side_effect=RuntimeError('controls down'))
        self.mock('FANS', **{'status.side_effect': RuntimeError('fans down')})
        self.mock('GRAPHICS', **{'status.side_effect': RuntimeError('graphics down')})
        self.mock('DRIVES', **{'snapshot.side_effect': RuntimeError('drives down')})
        for path, message in (('/api/state', 'controls down'), ('/api/fans', 'fans down'),
                              ('/api/graphics', 'graphics down'), ('/api/drives', 'drives down')):
            with self.subTest(path=path):
                self.assertJSON(self.get(path, True), 503, {'error': message})
        server.hardware.assert_called_once_with()

    def test_get_routes_without_error_handling_send_no_response(self):
        self.mock('INPUTS', **{'status.side_effect': RuntimeError('inputs down')})
        self.mock('HOST_STATUS', **{'snapshot.side_effect': RuntimeError('host down')})
        self.mock('hardware', side_effect=ValueError('not a runtime error'))
        for path in ('/api/inputs', '/api/host-status', '/api/state'):
            with self.subTest(path=path):
                self.http.errors.clear()
                with self.assertRaises((http.client.RemoteDisconnected, ConnectionError)):
                    self.get(path, True)
                self.assertEqual(len(self.http.errors), 1)

    def test_state_is_returned_as_200_even_when_it_reports_an_error(self):
        state = {'error': 'Display unavailable', 'capabilities': {}}
        self.mock('hardware', return_value=state)
        self.assertJSON(self.get('/api/state', True), 200, state)

    def test_power_queries(self):
        power = self.mock('POWER')
        power.snapshot.return_value = {'watts': 3}
        power.raw_samples.return_value = {'samples': []}
        for query, hours in (('', 1), ('?hours=', 1), ('?hours=12&hours=1', 12), ('?hours=24&x=1', 24)):
            with self.subTest(query=query):
                self.assertJSON(self.get('/api/power' + query, True), 200, {'watts': 3})
                power.snapshot.assert_called_with(hours)
        self.assertJSON(self.get('/api/power/samples?hours=12', True), 200, {'samples': []})
        power.raw_samples.assert_called_with(12)
        for value in ('0', '2', '1.0', '%201', 'abc'):
            with self.subTest(value=value):
                self.assertJSON(self.get('/api/power?hours=' + value, True), 400,
                                {'error': 'Power history must be 1, 12, or 24 hours.'})

    def test_stats_viewer_lease_and_fan_metadata(self):
        stats = self.mock('STATS')
        fans = self.mock('FANS')
        stats.snapshot.side_effect = lambda viewer, token: {'history': [], 'viewer': viewer}
        fans.status.return_value = {'installed': 1, 'version': 4}
        for query in ('', '?viewer=', '?viewer=' + VIEWER.upper(), '?viewer=' + VIEWER[:-1]):
            with self.subTest(query=query):
                self.assertJSON(self.get('/api/stats' + query, True), 400,
                                {'error': 'A visible dashboard viewer ID is required.'})
        stats.snapshot.assert_not_called()
        self.assertJSON(self.get('/api/stats?viewer=' + VIEWER, True), 200,
                        {'history': [], 'viewer': VIEWER, 'fanController': {'installed': 1, 'version': 4},
                         'fanControl': True})
        stats.snapshot.assert_called_once_with(VIEWER, self.token)
        fans.status.return_value = {'version': 0}
        self.assertEqual(self.get('/api/stats/history?viewer=ignored', True).json(),
                         {'history': [], 'viewer': None, 'fanController': {'version': 0}, 'fanControl': False})
        stats.diagnostics.return_value = {'sampling': False}
        self.assertJSON(self.get('/api/stats/status', True), 200, {'sampling': False})

    def test_simple_reads(self):
        host = self.mock('HOST_STATUS', **{'snapshot.return_value': {'battery': {}}})
        self.assertJSON(self.get('/api/host-status', True), 200, {'battery': {}})
        host.snapshot.assert_called_once_with()
        self.assertJSON(self.get('/api/presets', True), 200, {'presets': server.PRESETS})
        for path in ('/api/fans', '/api/graphics'):
            controller = self.mock(path.rsplit('/', 1)[1].upper(), **{'status.return_value': {'mode': 'auto'}})
            self.assertJSON(self.get(path, True), 200, {'mode': 'auto'})
            controller.status.assert_called_once_with()
        self.mock('DRIVES', **{'snapshot.return_value': {'drives': []}})
        self.assertJSON(self.get('/api/drives', True), 200, {'drives': []})
        self.mock('INPUTS', **{'status.return_value': {'installed': False}})
        self.assertJSON(self.get('/api/inputs', True), 200, {'installed': False})

    def test_docs_are_utf8_markdown_strings(self):
        response = self.get('/api/docs', True)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json(), {'guide': (ROOT / 'docs' / 'UI.md').read_bytes().decode('utf-8'),
                                           'api': (ROOT / 'docs' / 'API.md').read_bytes().decode('utf-8')})

    def test_contract_routes_serve_exact_bytes(self):
        for path, name in (('/api/openapi.json', 'mac-control.openapi.json'),
                           ('/api/mac-control-bridge.openapi.json', 'mac-control-bridge.openapi.json'),
                           ('/api/mac-control-activity.schema.json', 'mac-control-activity.schema.json'),
                           ('/api/ui', 'dashboard-ui.json')):
            with self.subTest(path=path):
                response = self.get(path, True)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.header('Content-Type'), 'application/json; charset=utf-8')
                self.assertEqual(response.data, (CONTRACTS / name).read_bytes())

    def test_connection_details_depend_on_direct_loopback(self):
        expected = {key: value for key, value in self.info.items() if key != 'addresses'}
        self.assertJSON(self.get('/api/connection', True), 200,
                        {**expected, 'local': True, 'helperPath': str(server.CONTROLS_APP),
                         'fanInstaller': str(server.ROOT / 'install-fan-helper.command')})
        self.serve()
        token = self.auth.new_session(False)
        self.assertJSON(self.get('/api/connection', proxied=True, cookie='mac_control=' + token), 200,
                        {**expected, 'local': False, 'fanInstaller': str(server.ROOT / 'install-fan-helper.command')})


class PostBodyAndDispatchTests(CharacterizationBase):
    def test_body_is_validated_before_the_session_and_the_route(self):
        bad = [dict(raw=b''), dict(raw=b'{}', headers={'Content-Length': '0'}, send_body=False),
               dict(raw=b'x' * 4097, send_body=False), dict(raw=b'{}', headers={'Content-Length': '-1'}, send_body=False),
               dict(raw=b'{}', headers={'Content-Length': 'abc'}, send_body=False),
               dict(raw=b'{}', content_type='text/plain', send_body=False),
               dict(raw=b'{}', content_type='Application/JSON', send_body=False),
               dict(raw=b'{}', content_type='application/json ; charset=utf-8', send_body=False),
               dict(raw=b'{}', content_type=None, send_body=False),
               dict(raw=b'not json'), dict(raw=b'[]'), dict(raw=b'"text"'), dict(raw=b'1'), dict(raw=b'null'),
               dict(raw=b'\xff\xfe')]
        for path in ('/api/control', '/api/logout', '/api/unknown', '/api/session', '/api/setup', '/api/stats/leave'):
            for options in bad:
                with self.subTest(path=path, options=options):
                    self.assertJSON(self.request('POST', path, **options), 400, {'error': BODY_ERROR})

    def test_accepted_bodies_reach_the_session_check(self):
        padded = b'{"pad":"' + b'x' * (4096 - 10) + b'"}'
        self.assertEqual(len(padded), 4096)
        for options in (dict(raw=b'{}'), dict(raw=b'{}', content_type='application/json; charset=utf-8'),
                        dict(raw=padded), dict(raw=b'{"a":1,"a":2}')):
            with self.subTest(options=options):
                self.assertJSON(self.request('POST', '/api/control', **options), 401, LOGIN_REQUIRED)

    def test_unknown_or_get_only_post_paths_are_401_then_404(self):
        for path in ('/api/unknown', '/api/state', '/api/host-status', '/api/docs', '/api/stats', '/api/power',
                     '/api/connection', '/api/file-activity', '/api/openapi.json', '/api/stats/status',
                     '/api/stats/history', '/api/power/samples', '/api/ui', '/', '/app.js', '/api/session/'):
            with self.subTest(path=path):
                self.assertJSON(self.post(path, {}), 401, LOGIN_REQUIRED)
                self.assertJSON(self.post(path, {}, True), 404, NOT_FOUND)

    def test_query_strings_do_not_affect_dispatch(self):
        self.assertEqual(self.get('/api/session?x=1').status, 200)
        response = self.post('/api/session?next=/', {'password': PASSWORD})
        self.assertJSON(response, 200, {'authenticated': True, 'remembered': False})


class PostRouteTests(CharacterizationBase):
    def test_every_session_post_route_requires_a_session_first(self):
        services = {name: self.mock(name) for name in ('FANS', 'GRAPHICS', 'DRIVES', 'INPUTS', 'hardware', 'STATS')}
        for path, body in (('/api/logout', {}), ('/api/control', {'control': 'volume', 'value': 1}),
                           ('/api/toggle', {'control': 'volume', 'enabled': True}), ('/api/media', {'action': 'play'}),
                           ('/api/presets', {'preset': 'work'}), ('/api/graphics', {'mode': 'auto'}),
                           ('/api/fans', {'mode': 'max'}), ('/api/inputs', {'device': 'keyboard', 'enabled': True}),
                           ('/api/drives', {'id': 'x', 'mounted': True})):
            with self.subTest(path=path):
                self.assertJSON(self.post(path, body), 401, LOGIN_REQUIRED)
        for name, service in services.items():
            self.assertEqual(service.mock_calls, [], name)

    def test_runtime_errors_become_503_on_every_post_route_that_catches_them(self):
        failure = RuntimeError('helper down')
        self.mock('hardware', side_effect=failure)
        self.mock('GRAPHICS', **{'set_mode.side_effect': failure})
        self.mock('FANS', **{'set_mode.side_effect': failure})
        self.mock('DRIVES', **{'set_mounted.side_effect': failure})
        self.mock('INPUTS', **{'set_enabled.side_effect': failure})
        for path, body in (('/api/presets', {'preset': 'work'}), ('/api/graphics', {'mode': 'auto'}),
                           ('/api/fans', {'mode': 'max'}), ('/api/drives', {'id': 'x', 'mounted': True}),
                           ('/api/inputs', {'device': 'keyboard', 'enabled': True}),
                           ('/api/toggle', {'control': 'volume', 'enabled': True}),
                           ('/api/control', {'control': 'volume', 'value': 10}), ('/api/media', {'action': 'play'})):
            with self.subTest(path=path):
                self.assertJSON(self.post(path, body, True), 503, {'error': 'helper down'})

    def test_value_errors_become_400_with_their_message(self):
        failure = ValueError('Choose something else.')
        self.mock('GRAPHICS', **{'set_mode.side_effect': failure})
        self.mock('FANS', **{'set_mode.side_effect': failure})
        self.mock('DRIVES', **{'set_mounted.side_effect': failure})
        self.mock('INPUTS', **{'set_enabled.side_effect': failure})
        for path, body in (('/api/graphics', {}), ('/api/fans', {'mode': 'target'}), ('/api/drives', {}),
                           ('/api/inputs', {})):
            with self.subTest(path=path):
                self.assertJSON(self.post(path, body, True), 400, {'error': 'Choose something else.'})
        server.GRAPHICS.set_mode.assert_called_once_with(None)
        server.FANS.set_mode.assert_called_once_with('target', None, None)
        server.DRIVES.set_mounted.assert_called_once_with(None, None, password=None)
        server.INPUTS.set_enabled.assert_called_once_with(None, None)

    def test_hardware_post_routes_validate_then_call_hardware(self):
        hardware = self.mock('hardware', return_value={'volume': 5})
        invalid = [('/api/control', {'control': 'bogus', 'value': 1}, 'Unknown control.'),
                   ('/api/control', {'control': 'Volume', 'value': 1}, 'Unknown control.'),
                   ('/api/control', {'value': 1}, 'Unknown control.')]
        for value in (True, False, None, '5', [], -1, 100.5, 101):
            invalid.append(('/api/control', {'control': 'volume', 'value': value}, 'Value must be a number from 0 to 100.'))
        for value in (0.5, 2, 100):
            invalid.append(('/api/control', {'control': 'mute', 'value': value}, 'Toggle value must be 0 or 1.'))
        for body in ({'control': 'mute', 'enabled': True}, {'control': 'volume', 'enabled': 1}, {'control': 'volume'}):
            invalid.append(('/api/toggle', body, 'Choose brightness, keyboard, or volume and an on/off state.'))
        for body in ({'action': 'stop'}, {}, {'action': ['play']}):
            invalid.append(('/api/media', body, 'Unknown media command.'))
        for path, body, message in invalid:
            with self.subTest(path=path, body=body):
                self.assertJSON(self.post(path, body, True), 400, {'error': message})
        nan = self.request('POST', '/api/control', raw=b'{"control":"volume","value":NaN}', cookie=self.cookie)
        self.assertJSON(nan, 400, {'error': 'Value must be a number from 0 to 100.'})
        hardware.assert_not_called()
        for path, body, args in (('/api/control', {'control': 'brightness', 'value': 50.5}, ('set', 'brightness', '50.5')),
                                 ('/api/control', {'control': 'volume', 'value': 0}, ('set', 'volume', '0')),
                                 ('/api/control', {'control': 'mute', 'value': 1.0}, ('set', 'mute', '1.0')),
                                 ('/api/control', {'control': 'keyboardAuto', 'value': 1}, ('set', 'keyboardAuto', '1')),
                                 ('/api/toggle', {'control': 'keyboard', 'enabled': True}, ('toggle', 'keyboard', '1')),
                                 ('/api/toggle', {'control': 'volume', 'enabled': False}, ('toggle', 'volume', '0')),
                                 ('/api/media', {'action': 'previous'}, ('media', 'previous'))):
            with self.subTest(path=path, body=body):
                self.assertJSON(self.post(path, body, True), 200, {'volume': 5})
                self.assertEqual(hardware.call_args, call(*args))
        hardware.return_value = {'volume': 5, 'error': 'Volume unavailable'}
        for path, body in (('/api/control', {'control': 'volume', 'value': 1}),
                           ('/api/toggle', {'control': 'volume', 'enabled': True}), ('/api/media', {'action': 'play'})):
            with self.subTest(path=path, error=True):
                self.assertJSON(self.post(path, body, True), 409, hardware.return_value)

    def test_helper_post_routes(self):
        graphics = self.mock('GRAPHICS', **{'set_mode.return_value': {'mode': 'amd', 'error': 'kept'}})
        self.assertJSON(self.post('/api/graphics', {'mode': 'amd'}, True), 200, {'mode': 'amd', 'error': 'kept'})
        graphics.set_mode.assert_called_once_with('amd')
        fans = self.mock('FANS', **{'set_mode.return_value': {'mode': 'target'}})
        for mode in ('turbo', None, ['max']):
            self.assertJSON(self.post('/api/fans', {'mode': mode}, True), 400,
                            {'error': 'Choose Apple Auto, Constant, Target, or Max.'})
        fans.set_mode.assert_not_called()
        before = time.time()
        response = self.post('/api/fans', {'mode': 'target', 'temperature': 70, 'speeds': [1]}, True)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json()['mode'], 'target')
        self.assertGreaterEqual(response.json()['time'], before - 1)
        fans.set_mode.assert_called_once_with('target', 70, [1])
        for name, path, method, body in (('DRIVES', '/api/drives', 'set_mounted', {'id': 'a', 'mounted': False, 'password': 'p'}),
                                         ('INPUTS', '/api/inputs', 'set_enabled', {'device': 'keyboard', 'enabled': False})):
            with self.subTest(path=path):
                service = self.mock(name, **{method + '.return_value': {'ok': True}})
                self.assertJSON(self.post(path, body, True), 200, {'ok': True})
                getattr(service, method).return_value = {'error': 'Not confirmed'}
                self.assertJSON(self.post(path, body, True), 409, {'error': 'Not confirmed'})
        server.DRIVES.set_mounted.assert_called_with('a', False, password='p')
        server.INPUTS.set_enabled.assert_called_with('keyboard', False)

    def test_presets(self):
        state = {'capabilities': {'brightness': True, 'keyboard': 0, 'volume': True, 'mute': True}}
        hardware = self.mock('hardware', return_value=state)
        for preset in (None, 'Work', 1, ['work'], 'unknown'):
            self.assertJSON(self.post('/api/presets', {'preset': preset}, True), 400,
                            {'error': 'Choose work, evening, or quiet.'})
        hardware.assert_not_called()
        self.assertJSON(self.post('/api/presets', {'preset': 'evening'}, True), 200,
                        {'preset': 'evening', 'state': state, 'applied': ['brightness', 'volume', 'mute'],
                         'skipped': ['keyboard']})
        evening = server.PRESETS['evening']
        self.assertEqual(hardware.call_args_list, [call(fresh=True)] + [
            call('set', control, str(evening[control])) for control in ('brightness', 'volume', 'mute')])

    def test_stats_leave_needs_no_session_but_a_valid_viewer(self):
        stats = self.mock('STATS')
        for viewer in (None, 1, VIEWER.upper(), VIEWER + '0', [VIEWER]):
            with self.subTest(viewer=viewer):
                self.assertJSON(self.post('/api/stats/leave', {'viewer': viewer}), 400, {'error': 'Invalid viewer ID.'})
        stats.leave.assert_not_called()
        self.assertJSON(self.post('/api/stats/leave', {'viewer': VIEWER}), 200, {'paused': True})
        stats.leave.assert_called_with(VIEWER, '')
        self.assertJSON(self.post('/api/stats/leave', {'viewer': VIEWER}, True), 200, {'paused': True})
        stats.leave.assert_called_with(VIEWER, self.token)
        self.assertEqual(self.post('/api/stats/leave', {'viewer': VIEWER},
                                   headers={'Origin': 'http://untrusted.test'}).status, 403)


class SessionTests(CharacterizationBase):
    def test_direct_login_and_logout_cookies(self):
        for remember in (False, True):
            with self.subTest(remember=remember):
                response = self.post('/api/session', {'password': PASSWORD, 'remember': remember})
                self.assertJSON(response, 200, {'authenticated': True, 'remembered': remember})
                cookie = response.header('Set-Cookie')
                suffix = f'; Max-Age={REMEMBER_SECONDS}' if remember else ''
                self.assertRegex(cookie, r'\Amac_control=[A-Za-z0-9_-]{43}; HttpOnly; SameSite=Strict; Path=/'
                                 + re.escape(suffix) + r'\Z')
                token = cookie.split(';', 1)[0]
                self.assertTrue(self.get('/api/session', cookie=token).json()['authenticated'])
                logout = self.request('POST', '/api/logout', {}, cookie=token)
                self.assertJSON(logout, 200, {'authenticated': False})
                self.assertEqual(logout.header('Set-Cookie'), 'mac_control=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0')
                self.assertFalse(self.get('/api/session', cookie=token).json()['authenticated'])
                self.assertJSON(self.request('POST', '/api/logout', {}, cookie=token), 401, LOGIN_REQUIRED)

    def test_proxied_login_and_logout_cookies_use_the_configured_prefix(self):
        self.serve('/wc')
        for remember in (False, True):
            with self.subTest(remember=remember):
                response = self.post('/api/session', {'password': PASSWORD, 'remember': remember}, proxied=True)
                self.assertEqual(response.status, 200)
                suffix = f'; Max-Age={REMEMBER_SECONDS}' if remember else ''
                self.assertRegex(response.header('Set-Cookie'), r'\Amac_control=[A-Za-z0-9_-]{43}; HttpOnly; '
                                 r'SameSite=Strict; Path=/wc/; Secure' + re.escape(suffix) + r'\Z')
                token = response.header('Set-Cookie').split(';', 1)[0]
                logout = self.request('POST', '/api/logout', {}, cookie=token, proxied=True)
                self.assertEqual(logout.header('Set-Cookie'),
                                 'mac_control=; HttpOnly; SameSite=Strict; Path=/wc/; Secure; Max-Age=0')

    def test_only_the_mac_control_cookie_carries_the_session(self):
        for cookie in ('dashboard=' + self.token, 'mac_control_x=' + self.token, 'Mac_Control=' + self.token):
            with self.subTest(cookie=cookie):
                self.assertFalse(self.get('/api/session', cookie=cookie).json()['authenticated'])
        self.assertTrue(self.get('/api/session', cookie='other=1; mac_control=' + self.token).json()['authenticated'])
        self.assertFalse(self.get('/api/session', cookie='mac_control="unterminated').json()['authenticated'])

    def test_login_input_checks_come_before_rate_limiting_and_are_not_counted(self):
        cases = [({'password': PASSWORD, 'remember': 'yes'}, 'Remember this device must be true or false.'),
                 ({'password': 'wrong', 'remember': 1}, 'Remember this device must be true or false.'),
                 ({}, 'Enter a password between 1 and 1024 characters.'),
                 ({'password': ''}, 'Enter a password between 1 and 1024 characters.'),
                 ({'password': 5}, 'Enter a password between 1 and 1024 characters.'),
                 ({'password': 'x' * 1025}, 'Enter a password between 1 and 1024 characters.')]
        for path in ('/api/session', '/api/setup'):
            for body, message in cases:
                with self.subTest(path=path, body=body):
                    self.assertJSON(self.post(path, body), 400, {'error': message})
        self.assertEqual(sum(len(value) for value in self.attempts.values()), 0)

    def test_eight_failures_per_minute_then_429(self):
        for _ in range(8):
            self.assertJSON(self.post('/api/session', {'password': 'wrong'}), 401,
                            {'error': 'Incorrect password. Try again.'})
        self.assertEqual(len(self.attempts['127.0.0.1']), 8)
        limited = {'error': 'Too many sign-in attempts. Try again in one minute.'}
        self.assertJSON(self.post('/api/session', {'password': PASSWORD}), 429, limited)
        self.assertJSON(self.post('/api/setup', {'password': PASSWORD}), 429, limited)
        self.assertEqual(len(self.attempts['127.0.0.1']), 8)
        expired = time.monotonic() - 61
        self.attempts['127.0.0.1'] = collections.deque([expired] * 8)
        self.assertEqual(self.post('/api/session', {'password': PASSWORD}).status, 200)
        self.assertEqual(len(self.attempts['127.0.0.1']), 0)

    def test_success_clears_earlier_failures(self):
        for _ in range(7):
            self.post('/api/session', {'password': 'wrong'})
        self.assertEqual(self.post('/api/session', {'password': PASSWORD}).status, 200)
        self.assertEqual(len(self.attempts['127.0.0.1']), 0)

    def test_setup_only_over_direct_loopback(self):
        empty = AuthStore(Path(self.temp.name) / f'{self.id()}-setup.sqlite3')
        self.stack.enter_context(patch.object(server, 'AUTH', empty))
        self.serve()
        self.assertJSON(self.post('/api/setup', {'password': 'first-password'}, proxied=True), 403,
                        {'error': SETUP_ERROR})
        self.assertFalse(empty.configured())
        self.assertJSON(self.post('/api/setup', {'password': 'first-password'}, headers={'X-Forwarded-For': '127.0.0.1'}),
                        403, {'error': NETWORK_ERROR})
        self.assertFalse(empty.configured())
        response = self.post('/api/setup', {'password': 'first-password', 'remember': True})
        self.assertJSON(response, 200, {'authenticated': True, 'remembered': True})
        self.assertTrue(response.header('Set-Cookie').endswith(f'; HttpOnly; SameSite=Strict; Path=/; Max-Age={REMEMBER_SECONDS}'))
        self.assertTrue(empty.verify_password('first-password'))
        self.assertJSON(self.post('/api/setup', {'password': 'second-password'}), 409,
                        {'error': 'A password is already set. Sign in with your password.'})
        self.assertJSON(self.post('/api/setup', {'password': 'third'}, proxied=True), 403, {'error': SETUP_ERROR})
        self.assertTrue(empty.verify_password('first-password'))

    def test_wrong_password_on_unconfigured_store_is_401(self):
        empty = AuthStore(Path(self.temp.name) / f'{self.id()}-none.sqlite3')
        self.stack.enter_context(patch.object(server, 'AUTH', empty))
        self.assertJSON(self.post('/api/session', {'password': 'anything'}), 401,
                        {'error': 'Incorrect password. Try again.'})


class HardwareFunctionTests(unittest.TestCase):
    def test_hardware_coerces_flags_and_adds_device_and_graphics_last(self):
        order = Mock()
        order.perform.return_value = {'brightness': 50, 'capabilities': {'volume': 1, 'keyboard': None},
                                      'muted': 0, 'keyboardSuppressed': 'yes'}
        order.status.return_value = {'available': True, 'mode': 'auto'}
        controls = Mock(perform=order.perform)
        graphics = Mock(status=order.status)
        with patch.multiple(server, CONTROLS=controls, GRAPHICS=graphics, INFO={'name': 'Test Mac'}):
            state = server.hardware('set', 'volume', '5', fresh=True)
        self.assertEqual(order.mock_calls, [call.perform('set', 'volume', '5', fresh=True), call.status()])
        self.assertEqual(state, {'brightness': 50, 'capabilities': {'volume': True, 'keyboard': False}, 'muted': False,
                                 'keyboardSuppressed': True, 'keyboardAuto': False, 'device': 'Test Mac',
                                 'graphics': {'available': True, 'mode': 'auto'}})
        self.assertEqual(list(state), ['brightness', 'capabilities', 'muted', 'keyboardSuppressed', 'keyboardAuto',
                                       'device', 'graphics'])

    def test_hardware_defaults_and_errors(self):
        controls = Mock(**{'perform.return_value': {'capabilities': {}}})
        with patch.multiple(server, CONTROLS=controls, GRAPHICS=None, INFO={'name': 'Test Mac'}):
            self.assertEqual(server.hardware()['graphics'], {'available': False, 'mode': None})
            controls.perform.assert_called_once_with(fresh=False)
            graphics = Mock()
            with patch.object(server, 'GRAPHICS', graphics):
                for error in (OSError('disk full'), PermissionError('denied')):
                    controls.perform.side_effect = error
                    with self.assertRaises(RuntimeError) as raised:
                        server.hardware('set', 'volume', '1')
                    self.assertEqual(str(raised.exception),
                                     'Could not save the control settings. Check available disk space and try again.')
                controls.perform.side_effect = RuntimeError('helper')
                with self.assertRaisesRegex(RuntimeError, '^helper$'):
                    server.hardware()
                graphics.status.assert_not_called()


if __name__ == '__main__':
    unittest.main()
