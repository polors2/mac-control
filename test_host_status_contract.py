"""Real /api/host-status payloads validate against the shared host-status.schema.json contract."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import claude_usage
import codex_usage
from contract_check import validate
from host_status import HostStatus, battery_status

ROOT = Path(__file__).resolve().parent
CONTRACTS = ROOT / 'packages' / 'contracts'
SCHEMA = json.loads((CONTRACTS / 'host-status.schema.json').read_text(encoding='utf-8'))
DEFINITIONS = ('HostStatus', 'Battery', 'Tailscale', 'ClaudeUsage', 'CodexUsage', 'UsageWindow',
               'ModelUsageWindow', 'CodexUsageWindow')

BATTERY_OUTPUTS = {
    'charging': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t42%; charging; 1:02 remaining present: true",
    'finishing': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t99%; finishing charge; 0:05 remaining present: true",
    'charged': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t100%; charged; 0:00 remaining present: true",
    'discharging': "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t7%; discharging; 0:20 remaining present: true",
    'not charging': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; not charging; present: true",
    'unknown': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; AC attached; not charging present: true",
    'unknown source': " -InternalBattery-0 (id=1)\t0%; discharging; present: true",
    'no battery': "Now drawing from 'AC Power'\n",
    'empty': '',
    'out of range': "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t101%; discharging;",
    'not present': "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t50%; charged; present: false",
}
TAILSCALE_REPLIES = {
    'connected': {'BackendState': 'Running', 'Self': {'Online': True}, 'Peer': {'x': {}}},
    'offline': {'BackendState': 'Running', 'Self': {'Online': False}},
    'stopped': {'BackendState': 'Stopped'},
    'starting': {'BackendState': 'Starting'},
    'no state': {'BackendState': 'NoState'},
    'needs login': {'BackendState': 'NeedsLogin'},
    'other user': {'BackendState': 'InUseOtherUser'},
    'needs approval': {'BackendState': 'NeedsMachineAuth'},
    'new state': {'BackendState': 'SomethingNew'},
    'no self': {'BackendState': 'Running'},
    'not an object': [],
}


class FakeClaudeProbe:
    def __init__(self):
        self.pokes = 0

    def poke(self):
        self.pokes += 1
        return False


class QuietCodexProbe(codex_usage.UsageProbe):
    """The real probe and snapshot logic, without starting a background thread."""

    def poke(self):
        return False

    def drive(self, binary, reply=None, error=None):
        with patch('codex_usage.find_codex', return_value=binary), \
                patch('codex_usage.query_usage', return_value=reply, side_effect=error), \
                patch('codex_usage.sys.stderr'):
            self.run()
        return self


def codex_reply(primary=None, secondary=None, by_id=False):
    limits = {'limitId': 'codex', 'primary': primary, 'secondary': secondary}
    return {'rateLimitsByLimitId': {'codex': limits}} if by_id else {'rateLimits': limits}


class HostStatusContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.tailscale = self.directory / 'tailscale'
        self.tailscale.write_text('')
        os.chmod(self.tailscale, 0o755)
        self.now = int(time.time())
        self.seen = {name: set() for name in ('battery', 'source', 'tailscale', 'claude', 'codex')}

    def snapshot(self, battery=BATTERY_OUTPUTS['charging'], battery_reader=None, tailscale='connected',
                 claude_path=None, codex=None):
        reader = battery_reader or (lambda: battery_status(battery))
        candidates = (str(self.tailscale),) if tailscale != 'missing' else ()
        monitor = HostStatus(claude_path, FakeClaudeProbe(), codex, battery_reader=reader,
                             tailscale_candidates=candidates)

        def run(command):
            self.assertEqual(command, [str(self.tailscale), 'status', '--json', '--peers=false'])
            if tailscale == 'timeout':
                raise subprocess.TimeoutExpired(command, 2)
            if tailscale == 'invalid':
                return 'not json'
            return json.dumps(TAILSCALE_REPLIES[tailscale])

        with patch.object(monitor, 'run', side_effect=run), patch('host_status.shutil.which', return_value=None):
            result = monitor.snapshot()
        self.assertValid(result)
        self.seen['battery'].add(result['battery']['state'])
        self.seen['source'].add(result['battery']['source'])
        self.seen['tailscale'].add(result['tailscale']['state'])
        self.seen['claude'].add(result['claude']['state'])
        self.seen['codex'].add(result['codex']['state'])
        return result

    def assertValid(self, instance):
        self.assertEqual(validate(instance, SCHEMA, CONTRACTS), [], json.dumps(instance))

    def usage_file(self, name, windows=None, models=None, raw=None):
        path = self.directory / name
        if raw is not None:
            path.write_bytes(raw)
        else:
            claude_usage.record(windows or {}, models, path=path)
        return path

    def assertEnumCovered(self, definition, field, seen):
        self.assertEqual(set(SCHEMA['$defs'][definition]['properties'][field]['enum']), seen)

    def test_every_battery_state_validates(self):
        for name, output in BATTERY_OUTPUTS.items():
            with self.subTest(battery=name):
                self.snapshot(battery=output)
        windows_reader = lambda: {'available': True, 'present': False, 'percent': None, 'source': 'ac',
                                  'state': 'no-battery'}
        self.assertEqual(self.snapshot(battery_reader=windows_reader)['battery']['state'], 'no-battery')

        def failing():
            raise OSError('no power status')
        self.assertEqual(self.snapshot(battery_reader=failing)['battery'], battery_status(''))
        self.assertEnumCovered('Battery', 'state', self.seen['battery'])
        self.assertEnumCovered('Battery', 'source', self.seen['source'])

    def test_every_tailscale_state_validates(self):
        for name in (*TAILSCALE_REPLIES, 'missing', 'timeout', 'invalid'):
            with self.subTest(tailscale=name):
                self.snapshot(tailscale=name)
        self.assertEnumCovered('Tailscale', 'state', self.seen['tailscale'])

    def test_every_claude_usage_state_validates(self):
        future, past = self.now + 3600, self.now - 3600
        window = claude_usage.window
        models = [claude_usage.model_window(name, used, resets) for name, used, resets in
                  (('Fable', 12.34, future), ('Opus', 100, future), ('Sonnet', 0, future), ('Old', 50, past))]
        files = {
            'no path': None,
            'missing file': self.directory / 'missing.json',
            'invalid json': self.usage_file('invalid.json', raw=b'{'),
            'wrong version': self.usage_file('version.json', raw=b'{"version": 2, "updatedAt": 1}'),
            'too large': self.usage_file('large.json', raw=b' ' * 5000),
            'both windows and models': self.usage_file('full.json', {'fiveHour': window(33.33, future),
                                                                     'sevenDay': window(80, future + 86400)}, models),
            'expired windows': self.usage_file('expired.json', {'fiveHour': window(10, past),
                                                                'sevenDay': window(20, future)}, models[3:]),
            'only seven day': self.usage_file('seven.json', {'sevenDay': window(5, future)}, []),
            'four models kept': self.usage_file('four.json', {}, models[:3] + [models[0]] * 3),
        }
        relayed = self.directory / 'relay.json'
        claude_usage.relay({'rate_limits': {'five_hour': {'used_percentage': 7.25, 'resets_at': future},
                                            'seven_day': {'used_percentage': 61, 'resets_at': future + 1}}},
                           path=relayed)
        files['status line relay'] = relayed
        for name, path in files.items():
            with self.subTest(claude=name):
                result = self.snapshot(claude_path=path)['claude']
                if name == 'both windows and models':
                    self.assertEqual(result['fiveHour'], {'usedPercent': 33.3, 'resetsAt': future})
                    self.assertEqual([model['name'] for model in result['modelWeekly']], ['Fable', 'Opus', 'Sonnet'])
                if name == 'expired windows':
                    self.assertIsNone(result['fiveHour'])
                    self.assertEqual(result['modelWeekly'], [])
                if name == 'four models kept':
                    self.assertEqual(len(result['modelWeekly']), 4)
        self.assertEnumCovered('ClaudeUsage', 'state', self.seen['claude'])

    def test_every_codex_usage_state_validates(self):
        future, past = self.now + 3600, self.now - 3600
        five_hours = {'usedPercent': 12.56, 'resetsAt': future, 'windowDurationMins': 300}
        weekly = {'usedPercent': 40, 'resetsAt': future + 86400, 'windowDurationMins': 10080}
        expired = {'usedPercent': 90, 'resetsAt': past, 'windowDurationMins': 10080}
        probes = {
            'no probe': None,
            'checking': QuietCodexProbe(),
            'cli missing': QuietCodexProbe().drive(None),
            'read failed': QuietCodexProbe().drive('/fake/codex', error=codex_usage.ProbeError('Codex exited')),
            'no usage in reply': QuietCodexProbe().drive('/fake/codex', reply={'rateLimits': None}),
            'available': QuietCodexProbe().drive('/fake/codex', reply=codex_reply(five_hours, weekly)),
            'available by id': QuietCodexProbe().drive('/fake/codex', reply=codex_reply(five_hours, None, by_id=True)),
            'expired window': QuietCodexProbe().drive('/fake/codex', reply=codex_reply(five_hours, expired)),
            'kept after failure': QuietCodexProbe().drive('/fake/codex', reply=codex_reply(five_hours, weekly))
                                                   .drive('/fake/codex', error=OSError('broken pipe')),
        }
        for name, probe in probes.items():
            with self.subTest(codex=name):
                result = self.snapshot(codex=probe)['codex']
                if name == 'available':
                    self.assertEqual(result['primary'], {'usedPercent': 12.6, 'resetsAt': future, 'windowMinutes': 300})
                    self.assertEqual(result['secondary']['windowMinutes'], 10080)
                if name == 'expired window':
                    self.assertIsNone(result['secondary'])
                if name == 'kept after failure':
                    self.assertEqual(result['state'], 'available')
        self.assertEnumCovered('CodexUsage', 'state', self.seen['codex'])

    def test_schema_rejects_drift(self):
        good = self.snapshot(claude_path=self.usage_file('drift.json', {'fiveHour': claude_usage.window(1, self.now + 60)}),
                             codex=QuietCodexProbe().drive('/fake/codex', reply=codex_reply(
                                 {'usedPercent': 1, 'resetsAt': self.now + 60, 'windowDurationMins': 300})))
        mutations = {
            'battery percent as bool': ('battery', 'percent', True),
            'battery percent over 100': ('battery', 'percent', 101),
            'unknown battery state': ('battery', 'state', 'full'),
            'unknown tailscale state': ('tailscale', 'state', 'online'),
            'claude setup state': ('claude', 'state', 'setup'),
            'claude updatedAt as text': ('claude', 'updatedAt', '2026-12-18'),
            'claude window without reset': ('claude', 'fiveHour', {'usedPercent': 1}),
            'claude too many models': ('claude', 'modelWeekly', [{'name': 'M', 'usedPercent': 1, 'resetsAt': 1}] * 5),
            'claude empty model name': ('claude', 'modelWeekly', [{'name': '', 'usedPercent': 1, 'resetsAt': 1}]),
            'codex window minutes zero': ('codex', 'primary', {'usedPercent': 1, 'resetsAt': 1, 'windowMinutes': 0}),
            'codex used over 100': ('codex', 'primary', {'usedPercent': 100.1, 'resetsAt': 1, 'windowMinutes': 300}),
        }
        for name, (section, key, value) in mutations.items():
            with self.subTest(mutation=name):
                broken = copy.deepcopy(good)
                broken[section][key] = value
                self.assertTrue(validate(broken, SCHEMA, CONTRACTS))
        for section in ('battery', 'tailscale', 'claude', 'codex'):
            with self.subTest(missing=section):
                broken = copy.deepcopy(good)
                del broken[section]
                self.assertTrue(validate(broken, SCHEMA, CONTRACTS))
        broken = copy.deepcopy(good)
        del broken['codex']['secondary']
        self.assertTrue(validate(broken, SCHEMA, CONTRACTS))


class SchemaDocumentTests(unittest.TestCase):
    def test_schema_layout(self):
        self.assertEqual(SCHEMA['$schema'], 'https://json-schema.org/draft/2020-12/schema')
        self.assertEqual(SCHEMA['$ref'], '#/$defs/HostStatus')
        self.assertEqual(set(SCHEMA['$defs']), set(DEFINITIONS))

    def test_every_reference_resolves(self):
        def references(node):
            if isinstance(node, dict):
                if '$ref' in node:
                    yield node['$ref']
                for value in node.values():
                    yield from references(value)
            elif isinstance(node, list):
                for value in node:
                    yield from references(value)
        found = set(references(SCHEMA))
        self.assertEqual(found, {'#/$defs/' + name for name in DEFINITIONS})
        for reference in found:
            # validate() raises ValueError for a reference that does not resolve.
            self.assertTrue(validate(42, {'$defs': SCHEMA['$defs'], '$ref': reference}, CONTRACTS))

    def test_openapi_host_status_component_refers_to_the_shared_schema(self):
        openapi = json.loads((CONTRACTS / 'mac-control.openapi.json').read_text(encoding='utf-8'))
        component = openapi['components']['schemas']['HostStatus']
        self.assertEqual(component, {'$ref': 'host-status.schema.json#/$defs/HostStatus'})
        response = openapi['paths']['/api/host-status']['get']['responses']['200']['content']['application/json']
        self.assertEqual(response['schema'], {'$ref': '#/components/schemas/HostStatus'})
        self.assertIn('/api/host-status.schema.json', openapi['paths'])
        sample = {'battery': battery_status(''), 'tailscale': {'state': 'not-installed'},
                  'claude': claude_usage.usage_status(None),
                  'codex': {'state': 'checking', 'updatedAt': None, 'primary': None, 'secondary': None}}
        self.assertEqual(validate(sample, component, CONTRACTS), [])
        self.assertTrue(validate({**sample, 'battery': {}}, component, CONTRACTS))


class LiveSchemaRouteTests(unittest.TestCase):
    def test_route_serves_the_schema_bytes_after_the_session_check(self):
        from http.server import BaseHTTPRequestHandler
        import http.client
        import threading
        from auth import AuthStore
        import server
        with tempfile.TemporaryDirectory() as directory:
            auth = AuthStore(Path(directory) / 'auth.sqlite3')
            cookie = 'mac_control=' + auth.new_session(False)
            httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.multiple(server, AUTH=auth, INFO={'port': port}, HOSTS={'127.0.0.1'}, SERVE_CONFIG=None), \
                        patch.object(BaseHTTPRequestHandler, 'log_message'):
                    for headers, status in (({}, 401), ({'Cookie': cookie}, 200)):
                        client = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                        client.request('GET', '/api/host-status.schema.json', headers=headers)
                        response = client.getresponse()
                        body = response.read()
                        client.close()
                        self.assertEqual(response.status, status)
                    self.assertEqual(response.getheader('Content-Type'), 'application/json; charset=utf-8')
                    self.assertEqual(body, (CONTRACTS / 'host-status.schema.json').read_bytes())
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join()


if __name__ == '__main__':
    unittest.main()
