"""Host status parsing and bounded, shared read behavior."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch
from unittest.mock import call

from host_status import HostStatus, battery_status, tailscale_status


class HostStatusTests(unittest.TestCase):
    def test_battery_states_and_sources(self):
        for source, native, expected in [('AC Power', 'charging', 'charging'),
                                         ('AC Power', 'charged', 'charged'),
                                         ('AC Power', 'not charging', 'not-charging'),
                                         ('Battery Power', 'discharging', 'discharging')]:
            with self.subTest(native=native):
                result = battery_status(f"Now drawing from '{source}'\n -InternalBattery-0\t42%; {native}; present: true")
                self.assertEqual(result, {'available': True, 'present': True, 'percent': 42,
                                         'source': 'ac' if source == 'AC Power' else 'battery', 'state': expected})

    def test_battery_unavailable_is_not_empty_or_no_battery(self):
        for output in ['', "Now drawing from 'AC Power'\n -InternalBattery-0\t(bogus)",
                       "Now drawing from 'Battery Power'\n 101%; discharging; present: true"]:
            self.assertFalse(battery_status(output)['available'])
            self.assertIsNone(battery_status(output)['percent'])
        result = battery_status("Now drawing from 'AC Power'\n")
        self.assertTrue(result['available'])
        self.assertFalse(result['present'])

    def test_tailscale_requires_online_self_and_returns_only_summary(self):
        for online, state in [(True, 'connected'), (False, 'disconnected'), (None, 'unavailable')]:
            self.assertEqual(tailscale_status({'BackendState': 'Running', 'Self': {'Online': online},
                                               'Peer': {'private': 'excluded'}}), {'state': state})
        for backend, state in [('Stopped', 'disconnected'), ('NeedsLogin', 'needs-login'),
                               ('NeedsMachineAuth', 'needs-approval'), ('Starting', 'starting'),
                               ('NewState', 'unavailable')]:
            self.assertEqual(tailscale_status({'BackendState': backend}), {'state': state})
        for data in [None, [], {}, {'BackendState': 'Running', 'Self': []}]:
            self.assertEqual(tailscale_status(data), {'state': 'unavailable'})

    @patch('host_status.os.access', return_value=True)
    @patch('host_status.Path.is_file', return_value=True)
    def test_cache_is_shared_and_refreshes_after_ten_seconds(self, *_):
        monitor = HostStatus()
        with patch.object(monitor, 'run', side_effect=["Now drawing from 'AC Power'\n100%; charged;", json.dumps({'BackendState': 'Stopped'})]*2) as run:
            with patch('host_status.time.monotonic', return_value=100):
                first = monitor.snapshot()
                self.assertEqual(monitor.snapshot(), first)
            self.assertEqual(run.call_count, 2)
            with patch('host_status.time.monotonic', return_value=111):
                monitor.snapshot()
            self.assertEqual(run.call_count, 4)

    @patch('host_status.os.access', return_value=True)
    @patch('host_status.Path.is_file', return_value=True)
    def test_command_failures_do_not_return_stale_connected_status(self, *_):
        monitor = HostStatus()
        with patch.object(monitor, 'run', side_effect=subprocess.TimeoutExpired('status', 2)):
            result = monitor.snapshot()
        self.assertFalse(result['battery']['available'])
        self.assertEqual(result['tailscale']['state'], 'unavailable')

    @patch('host_status.Path.is_file', return_value=False)
    def test_missing_tailscale_is_explicit(self, *_):
        monitor = HostStatus()
        with patch.object(monitor, 'run', return_value='') as run:
            self.assertEqual(monitor.snapshot()['tailscale']['state'], 'not-installed')
            self.assertEqual(run.call_count, 1)

    @patch('host_status.Path.is_file', return_value=False)
    def test_codex_probe_is_shared_with_host_cache(self, _missing):
        probe = Mock()
        probe.snapshot.return_value = {'state': 'checking', 'updatedAt': None, 'primary': None, 'secondary': None}
        monitor = HostStatus(codex_probe=probe)
        with patch.object(monitor, 'run', return_value=''), patch('host_status.time.monotonic', return_value=100):
            self.assertEqual(monitor.snapshot()['codex'], probe.snapshot.return_value)
            monitor.snapshot()
        probe.poke.assert_called_once()
        probe.snapshot.assert_called_once()
        probe.snapshot.return_value = {'state': 'available', 'updatedAt': 100, 'primary': None, 'secondary': None}
        with patch.object(monitor, 'run', return_value=''), patch('host_status.time.monotonic', return_value=111):
            self.assertEqual(monitor.snapshot()['codex']['state'], 'available')
        self.assertEqual(probe.poke.call_count, 2)


class HostStatusInjectionTests(unittest.TestCase):
    no_battery = {'available': True, 'present': False, 'percent': None, 'source': 'ac', 'state': 'no-battery'}

    def snapshot(self, monitor, installed=(), which=None, run_result=json.dumps({'BackendState': 'Stopped'})):
        installed = {Path(path) for path in installed}
        with patch('host_status.Path.is_file', autospec=True, side_effect=lambda path: Path(path) in installed), \
                patch('host_status.os.access', return_value=True), \
                patch('host_status.shutil.which', return_value=which), \
                patch.object(monitor, 'run', return_value=run_result) as run:
            return monitor.snapshot(), run

    def test_injected_battery_reader_and_tailscale_candidates(self):
        reader = Mock(return_value=dict(self.no_battery))
        monitor = HostStatus(battery_reader=reader, tailscale_candidates=('/opt/tailscale/tailscale',))
        result, run = self.snapshot(monitor, installed=['/opt/tailscale/tailscale', '/usr/local/bin/tailscale'])
        reader.assert_called_once_with()
        self.assertEqual(result['battery'], self.no_battery)
        self.assertEqual(result['tailscale'], {'state': 'disconnected'})
        run.assert_called_once_with(['/opt/tailscale/tailscale', 'status', '--json', '--peers=false'])

    def test_injected_reader_failure_uses_unavailable_battery(self):
        for error in (OSError('denied'), ValueError('bad'), subprocess.TimeoutExpired('reader', 2)):
            with self.subTest(error=type(error).__name__):
                monitor = HostStatus(battery_reader=Mock(side_effect=error), tailscale_candidates=())
                result, run = self.snapshot(monitor)
                self.assertEqual(result['battery'], battery_status(''))
                self.assertEqual(result['tailscale'], {'state': 'not-installed'})
                run.assert_not_called()

    def test_path_tailscale_is_still_appended_at_snapshot_time(self):
        monitor = HostStatus(battery_reader=Mock(return_value=dict(self.no_battery)), tailscale_candidates=())
        result, run = self.snapshot(monitor, installed=['/found/on/path/tailscale'], which='/found/on/path/tailscale')
        run.assert_called_once_with(['/found/on/path/tailscale', 'status', '--json', '--peers=false'])

    def test_defaults_keep_pmset_and_mac_candidate_order(self):
        monitor = HostStatus()
        self.assertEqual(monitor.tailscale_candidates, (
            '/usr/local/bin/tailscale', '/opt/homebrew/bin/tailscale',
            '/Applications/Tailscale.app/Contents/MacOS/Tailscale'))
        for installed in monitor.tailscale_candidates:
            with self.subTest(installed=installed):
                monitor.cached = None
                _, run = self.snapshot(monitor, installed=[installed], which='/found/on/path/tailscale')
                self.assertEqual(run.call_args_list, [call(['/usr/bin/pmset', '-g', 'batt']),
                                                      call([installed, 'status', '--json', '--peers=false'])])


if __name__ == '__main__':
    unittest.main()
