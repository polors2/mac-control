"""Read-only, demand-driven host status and plan usage summaries for the dashboard."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from claude_usage import usage_status


def battery_status(output):
    source = 'ac' if "'AC Power'" in output else 'battery' if "'Battery Power'" in output else 'unknown'
    match = re.search(r'(\d+)%;\s*([^;\n]+)', output)
    if not match:
        if source == 'ac' and 'Battery' not in output:
            return {'available': True, 'present': False, 'percent': None, 'source': source, 'state': 'no-battery'}
        return {'available': False, 'present': None, 'percent': None, 'source': source, 'state': 'unavailable'}
    percent, state = int(match[1]), match[2].strip().lower()
    if not 0 <= percent <= 100 or 'present: false' in output:
        return {'available': False, 'present': None, 'percent': None, 'source': source, 'state': 'unavailable'}
    state = {'charging': 'charging', 'finishing charge': 'charging', 'charged': 'charged',
             'discharging': 'discharging', 'not charging': 'not-charging'}.get(state, 'unknown')
    return {'available': True, 'present': True, 'percent': percent, 'source': source, 'state': state}


def tailscale_status(data):
    if not isinstance(data, dict):
        return {'state': 'unavailable'}
    backend = data.get('BackendState')
    if backend == 'Running':
        own = data.get('Self')
        online = own.get('Online') if isinstance(own, dict) else None
        return {'state': 'connected' if online is True else 'disconnected' if online is False else 'unavailable'}
    return {'state': {'Stopped': 'disconnected', 'NeedsLogin': 'needs-login',
                      'NeedsMachineAuth': 'needs-approval', 'Starting': 'starting',
                      'NoState': 'starting', 'InUseOtherUser': 'needs-login'}.get(backend, 'unavailable')}


TAILSCALE_CANDIDATES = ('/usr/local/bin/tailscale', '/opt/homebrew/bin/tailscale',
                        '/Applications/Tailscale.app/Contents/MacOS/Tailscale')


class HostStatus:
    def __init__(self, claude_usage_path=None, claude_probe=None, codex_probe=None,
                 battery_reader=None, tailscale_candidates=None):
        """battery_reader() returns a battery_status()-shaped dict (default: pmset).
        tailscale_candidates are checked in order before the tailscale found on PATH."""
        self.claude_usage_path = claude_usage_path
        self.claude_probe = claude_probe
        self.codex_probe = codex_probe
        self.battery_reader = battery_reader if battery_reader is not None else self.read_pmset_battery
        self.tailscale_candidates = tuple(TAILSCALE_CANDIDATES if tailscale_candidates is None else tailscale_candidates)
        self.lock = threading.Lock()
        self.cached = None
        self.cached_at = 0

    @staticmethod
    def run(command):
        return subprocess.run(command, capture_output=True, text=True, timeout=2, check=True,
                              env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'},
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout

    def read_pmset_battery(self):
        # self.run is looked up per call, so patching it on an instance still applies.
        return battery_status(self.run(['/usr/bin/pmset', '-g', 'batt']))

    def snapshot(self):
        with self.lock:
            if self.cached is not None and time.monotonic() - self.cached_at < 10:
                return self.cached
            try:
                battery = self.battery_reader()
            except (OSError, subprocess.SubprocessError, ValueError):
                battery = battery_status('')
            binary = next((path for path in (*self.tailscale_candidates, shutil.which('tailscale'))
                           if path and Path(path).is_file() and os.access(path, os.X_OK)), None)
            if binary:
                try:
                    tailscale = tailscale_status(json.loads(self.run([binary, 'status', '--json', '--peers=false'])))
                except (OSError, subprocess.SubprocessError, ValueError):
                    tailscale = {'state': 'unavailable'}
            else:
                tailscale = {'state': 'not-installed'}
            if self.claude_probe is not None:
                self.claude_probe.poke()
            if self.codex_probe is not None:
                self.codex_probe.poke()
            self.cached = {'battery': battery, 'tailscale': tailscale,
                           'claude': usage_status(self.claude_usage_path),
                           'codex': self.codex_probe.snapshot() if self.codex_probe is not None else {
                               'state': 'not-configured', 'updatedAt': None, 'primary': None, 'secondary': None}}
            self.cached_at = time.monotonic()
            return self.cached
