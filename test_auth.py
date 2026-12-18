"""Run with: python3 -m unittest test_auth.py"""
import http.client
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from auth import AuthStore, REMEMBER_SECONDS
import server


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'auth.sqlite3'
        self.auth = AuthStore(self.path)
        self.password = 'test-password-☀️'
        self.auth.set_password(self.password)

    def tearDown(self):
        self.temp.cleanup()

    def test_hashes_password_and_checks_exact_value(self):
        self.assertTrue(self.auth.verify_password(self.password))
        self.assertFalse(self.auth.verify_password(self.password.upper()))
        self.assertFalse(self.auth.verify_password(''))
        self.assertFalse(self.auth.verify_password(None))
        self.assertNotIn(self.password.encode(), self.path.read_bytes())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_remembered_session_survives_reopening_store(self):
        token = self.auth.new_session(True)
        reopened = AuthStore(self.path)
        self.assertTrue(reopened.valid_session(token))
        self.assertNotIn(token.encode(), self.path.read_bytes())

    def test_expired_and_revoked_sessions_are_rejected(self):
        expired = self.auth.new_session(True)
        current = self.auth.new_session(True)
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE sessions SET expires = 0 WHERE token_hash = ?', (self.auth.token_hash(expired),))
        self.assertFalse(self.auth.valid_session(expired))
        self.auth.delete_session(current)
        self.assertFalse(self.auth.valid_session(current))

    def test_password_change_revokes_sessions_and_setup_cannot_overwrite(self):
        token = self.auth.new_session(True)
        with self.assertRaises(ValueError):
            self.auth.set_password('replacement', first_time=True)
        self.assertTrue(self.auth.valid_session(token))
        self.auth.set_password('replacement')
        self.assertFalse(self.auth.valid_session(token))
        self.assertFalse(self.auth.verify_password(self.password))
        self.assertTrue(self.auth.verify_password('replacement'))


class HTTPAuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        server.AUTH = AuthStore(Path(cls.temp.name) / 'auth.sqlite3')
        cls.password = 'http-test-password'
        server.AUTH.set_password(cls.password)
        server.ATTEMPTS.clear()
        cls.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        cls.port = cls.http.server_address[1]
        server.INFO = {'port': cls.port}
        server.HOSTS = {'127.0.0.1'}
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def request(self, path, body=None, cookie='', origin=None):
        client = http.client.HTTPConnection('127.0.0.1', self.port)
        headers = {'Cookie': cookie}
        if body is not None:
            headers.update({'Content-Type': 'application/json', 'Origin': origin or f'http://127.0.0.1:{self.port}'})
        client.request('GET' if body is None else 'POST', path, body=None if body is None else json.dumps(body), headers=headers)
        response = client.getresponse()
        result = response.status, dict(response.getheaders()), json.loads(response.read())
        client.close()
        return result

    def test_no_loopback_bypass_or_legacy_code_login(self):
        status, _, session = self.request('/api/session')
        self.assertEqual(status, 200)
        self.assertFalse(session['authenticated'])
        self.assertEqual(self.request('/api/state')[0], 401)
        self.assertEqual(self.request('/api/stats')[0], 401)
        self.assertEqual(self.request('/api/power')[0], 401)
        self.assertEqual(self.request('/api/host-status')[0], 401)
        self.assertEqual(self.request('/api/fans', {'mode': 'max'})[0], 401)
        self.assertEqual(self.request('/api/inputs')[0], 401)
        self.assertEqual(self.request('/api/inputs', {'device': 'keyboard', 'enabled': False})[0], 401)
        self.assertEqual(self.request('/api/session', {'code': 'old-code'})[0], 400)

    def test_incorrect_password_and_cross_origin_rejected(self):
        self.assertEqual(self.request('/api/session', {'password': 'wrong'})[0], 401)
        self.assertEqual(self.request('/api/session', {'password': self.password}, origin='http://untrusted.test')[0], 403)

    def test_host_status_endpoint_returns_authenticated_summary(self):
        from unittest.mock import Mock
        monitor = Mock()
        monitor.snapshot.return_value = {'battery': {'available': False}, 'tailscale': {'state': 'unavailable'}}
        with patch.object(server, 'HOST_STATUS', monitor):
            self.assertEqual(self.request('/api/host-status')[0], 401)
            monitor.snapshot.assert_not_called()
            _, headers, _ = self.request('/api/session', {'password': self.password})
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            code, response_headers, data = self.request('/api/host-status', cookie=cookie)
            self.assertEqual(code, 200)
            self.assertEqual(response_headers['Cache-Control'], 'no-store')
            self.assertEqual(data, monitor.snapshot.return_value)
            monitor.snapshot.assert_called_once_with()

    def test_power_history_ranges_require_auth_and_reject_invalid_windows(self):
        from unittest.mock import Mock
        monitor = Mock()
        monitor.snapshot.return_value = {'watts': 36, 'history': [], 'daily': []}
        with patch.object(server, 'POWER', monitor):
            _, headers, _ = self.request('/api/session', {'password': self.password})
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            for hours in (1, 12, 24):
                code, _, data = self.request(f'/api/power?hours={hours}', cookie=cookie)
                self.assertEqual(code, 200)
                self.assertEqual(data['watts'], 36)
                monitor.snapshot.assert_called_with(hours)
            for invalid in ('0', '2', '-1', 'abc', '1.0'):
                self.assertEqual(self.request(f'/api/power?hours={invalid}', cookie=cookie)[0], 400)

    def test_input_endpoint_requires_boolean_and_reports_missing_helper(self):
        from inputs import InputController
        with patch.object(server, 'INPUTS', InputController('/no-such-input-helper')):
            _, headers, _ = self.request('/api/session', {'password': self.password})
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            code, _, result = self.request('/api/inputs', cookie=cookie)
            self.assertEqual(code, 200)
            self.assertFalse(result['installed'])
            self.assertIsNone(result['keyboard']['enabled'])
            self.assertEqual(self.request('/api/inputs', {'device': 'trackpad', 'enabled': 0}, cookie=cookie)[0], 400)
            self.assertEqual(self.request('/api/inputs', {'device': 'external', 'enabled': False}, cookie=cookie)[0], 400)
            self.assertEqual(self.request('/api/inputs', {'device': 'keyboard', 'enabled': False}, cookie=cookie)[0], 503)
            self.assertEqual(self.request('/api/inputs', {'device': 'keyboard', 'enabled': False}, cookie=cookie, origin='http://untrusted.test')[0], 403)

    def test_persistent_cookie_and_logout_revocation(self):
        status, headers, _ = self.request('/api/session', {'password': self.password, 'remember': True})
        self.assertEqual(status, 200)
        cookie = headers['Set-Cookie']
        self.assertIn(f'Max-Age={REMEMBER_SECONDS}', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        token_cookie = cookie.split(';', 1)[0]
        self.assertTrue(self.request('/api/session', cookie=token_cookie)[2]['authenticated'])
        self.assertEqual(self.request('/api/logout', {}, cookie=token_cookie)[0], 200)
        self.assertFalse(self.request('/api/session', cookie=token_cookie)[2]['authenticated'])

    def test_graphics_changes_require_session_origin_and_valid_mode(self):
        from graphics import GraphicsController
        from unittest.mock import Mock
        controller = GraphicsController(Mock())
        with patch.object(server, 'GRAPHICS', controller):
            self.assertEqual(self.request('/api/graphics', {'mode': 'amd'})[0], 401)
            _, headers, _ = self.request('/api/session', {'password': self.password})
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            self.assertEqual(self.request('/api/graphics', {'mode': 'amd'}, cookie=cookie, origin='http://untrusted.test')[0], 403)
            for mode in (None, [], {}, True, 'shell'):
                self.assertEqual(self.request('/api/graphics', {'mode': mode}, cookie=cookie)[0], 400)
            controller.runner.assert_not_called()
            with patch.object(controller, 'set_mode', return_value={'available': True, 'mode': 'amd'}) as change:
                self.assertEqual(self.request('/api/graphics', {'mode': 'amd'}, cookie=cookie)[2]['mode'], 'amd')
                change.assert_called_once_with('amd')

    def test_display_sleep_is_authenticated_and_accepts_only_zero_or_one(self):
        self.assertEqual(self.request('/api/control', {'control': 'displaySleep', 'value': 1})[0], 401)
        _, headers, _ = self.request('/api/session', {'password': self.password})
        cookie = headers['Set-Cookie'].split(';', 1)[0]
        with patch.object(server, 'hardware', return_value={'displaySleep': True, 'capabilities': {'displaySleep': True}}) as hardware:
            for value in (-1, 2, True, None, '1'):
                self.assertEqual(self.request('/api/control', {'control': 'displaySleep', 'value': value}, cookie=cookie)[0], 400)
            hardware.assert_not_called()
            for value in (0, 1):
                self.assertEqual(self.request('/api/control', {'control': 'displaySleep', 'value': value}, cookie=cookie)[0], 200)
            self.assertEqual(hardware.call_args.args, ('set', 'displaySleep', '1'))

    def test_drive_unlock_password_requires_session_and_same_origin(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        target='11111111-1111-4111-8111-111111111111'
        body={'id':target,'mounted':True,'password':'fixture-only-unlock'}
        manager=SimpleNamespace(set_mounted=Mock(return_value={'drives':[]}))
        with patch.object(server,'DRIVES',manager):
            self.assertEqual(self.request('/api/drives',body)[0],401)
            manager.set_mounted.assert_not_called()
            _,headers,_=self.request('/api/session',{'password':self.password})
            cookie=headers['Set-Cookie'].split(';',1)[0]
            self.assertEqual(self.request('/api/drives',body,cookie=cookie,origin='http://untrusted.test')[0],403)
            manager.set_mounted.assert_not_called()
            self.assertEqual(self.request('/api/drives',body,cookie=cookie)[0],200)
            manager.set_mounted.assert_called_once_with(target,True,password='fixture-only-unlock')

    def test_unremembered_login_uses_browser_session_cookie(self):
        status, headers, _ = self.request('/api/session', {'password': self.password, 'remember': False})
        self.assertEqual(status, 200)
        self.assertNotIn('Max-Age', headers['Set-Cookie'])
        self.assertNotIn('Expires', headers['Set-Cookie'])


class RejectedPostDrainTests(unittest.TestCase):
    """A rejected POST must still deliver its 403 when the client sent a body."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        cls.port = cls.http.server_address[1]
        cls.patches = [patch.object(server, 'AUTH', AuthStore(Path(cls.temp.name) / 'auth.sqlite3')),
                       patch.object(server, 'INFO', {'port': cls.port}),
                       patch.object(server, 'HOSTS', {'127.0.0.1'}),
                       patch.object(server, 'SERVE_CONFIG', None)]
        for active in cls.patches:
            active.start()
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()
        for active in reversed(cls.patches):
            active.stop()
        cls.temp.cleanup()

    def post(self, host=None, origin='http://untrusted.test', split=False):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            body = json.dumps({'password': 'x' * 2000}).encode()
            headers = {'Content-Type': 'application/json', 'Origin': origin, 'Content-Length': str(len(body))}
            if host:
                headers['Host'] = host
            if split:
                # Body arrives after the headers were parsed: the case that lost 403s on Winsock.
                client.putrequest('POST', '/api/session', skip_host=bool(host))
                for name, value in headers.items():
                    client.putheader(name, value)
                client.endheaders()
                time.sleep(0.01)
                client.send(body)
            else:
                client.request('POST', '/api/session', body=body, headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_wrong_origin_posts_with_bodies_always_receive_403(self):
        for attempt in range(50):
            status, body = self.post(split=attempt % 2 == 1)
            self.assertEqual(status, 403, attempt)
            self.assertEqual(body['error'], 'Open the control panel directly to send commands.')

    def test_unknown_host_post_with_body_receives_403(self):
        for attempt in range(10):
            status, body = self.post(host='unknown.test:%d' % self.port, origin='http://unknown.test:%d' % self.port,
                                     split=attempt % 2 == 1)
            self.assertEqual(status, 403, attempt)
            self.assertIn('known host addresses', body['error'])

    def test_drain_waits_at_most_about_two_seconds_for_a_missing_body(self):
        with socket.create_connection(('127.0.0.1', self.port), timeout=10) as connection:
            connection.sendall(('POST /api/session HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n'
                                'Origin: http://untrusted.test\r\nContent-Type: application/json\r\n'
                                'Content-Length: 60000\r\n\r\n{"password":' % self.port).encode())
            started = time.monotonic()
            reply = b''
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                reply += chunk
            elapsed = time.monotonic() - started
        self.assertTrue(reply.startswith(b'HTTP/1.0 403 '), reply[:40])
        self.assertLess(elapsed, 5)


if __name__ == '__main__':
    unittest.main()
