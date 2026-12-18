#!/usr/bin/env python3
"""LAN-only Mac controls. Python standard library; native helper runs as this user."""
import argparse
from mac_control_bridge import snapshot as notifier_snapshot
import collections
from http.server import ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from types import SimpleNamespace
from auth import AuthStore
from controls import ControlManager
from metrics import StatsMonitor
from power import PowerMonitor
from host_status import HostStatus
from claude_usage import USAGE_FILE as CLAUDE_USAGE_FILE, UsageProbe
from codex_usage import UsageProbe as CodexUsageProbe
from fans import FanController
from graphics import GraphicsController
from drives import DriveManager
from inputs import InputController
from build_controls_app import build as build_controls_app, APP_NAME, EXECUTABLE_NAME
from brightness import BrightnessKeeper
from persistence import StartupRestore
from tailscale_serve import load_config as load_serve_config
import dashboard_api
import webcore
from webcore import Route, Site

ROOT = Path(__file__).resolve().parent
WEB = ROOT / 'web'
RUNTIME = ROOT / '.runtime'
CONTROLS_APP = RUNTIME / APP_NAME
CONTROLS_BINARY = CONTROLS_APP / 'Contents' / 'MacOS' / EXECUTABLE_NAME
AUTH_LOCK = threading.Lock()
ATTEMPTS = collections.defaultdict(collections.deque)
AUTH = None
CONTROLS = None
STATS = None
POWER = None
HOST_STATUS = HostStatus(CLAUDE_USAGE_FILE, UsageProbe(CLAUDE_USAGE_FILE), CodexUsageProbe())
FANS = None
DRIVES = None
INPUTS = None
GRAPHICS = None
HOSTS = set()
SERVE_CONFIG = None
INFO = {}
PRESETS = json.loads((WEB / 'presets.json').read_text())
CONTRACTS = ROOT / 'packages' / 'contracts'


def prepare():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    RUNTIME.chmod(0o700)
    build_controls_app(ROOT)
    brightness_binary = RUNTIME / 'brightness-keeper'
    brightness_source = ROOT / 'native' / 'brightness.m'
    if not brightness_binary.exists() or brightness_binary.stat().st_mtime < max(brightness_source.stat().st_mtime, (ROOT / 'native' / 'display_power.h').stat().st_mtime):
        temporary = brightness_binary.with_suffix('.build')
        subprocess.run(['clang', '-fobjc-arc', '-O2', '-framework', 'Foundation', '-framework', 'CoreGraphics', '-framework', 'IOKit',
                        str(brightness_source), '-o', str(temporary)], check=True)
        temporary.replace(brightness_binary)
    # Remove the retired code after migrating to password authentication.
    (RUNTIME / 'pairing-code').unlink(missing_ok=True)
    metrics_binary = RUNTIME / 'metrics'
    metrics_source = ROOT / 'native' / 'metrics.m'
    if not metrics_binary.exists() or metrics_binary.stat().st_mtime < max(metrics_source.stat().st_mtime, (ROOT / 'native' / 'smc.h').stat().st_mtime):
        subprocess.run(['clang', '-fobjc-arc', '-O2', '-framework', 'Foundation', '-framework', 'IOKit',
                        str(metrics_source), '-o', str(metrics_binary)], check=True)
    drive_binary = RUNTIME / 'drives'
    drive_source = ROOT / 'native' / 'drives.m'
    if not drive_binary.exists() or drive_binary.stat().st_mtime < drive_source.stat().st_mtime:
        subprocess.run(['clang', '-fobjc-arc', '-O2', '-framework', 'Foundation', '-framework', 'DiskArbitration', '-framework', 'IOKit',
                        str(drive_source), '-o', str(drive_binary)], check=True)


def local_info(port):
    addresses = []
    listing = subprocess.run(['/sbin/ifconfig'], capture_output=True, text=True, check=True).stdout
    for address in re.findall(r'\binet (\d+\.\d+\.\d+\.\d+)', listing):
        ip = ipaddress.ip_address(address)
        if ip.is_private and not ip.is_loopback and address not in addresses:
            addresses.append(address)
    def scutil(key, fallback):
        result = subprocess.run(['/usr/sbin/scutil', '--get', key], capture_output=True, text=True)
        return result.stdout.strip() or fallback
    hostname = scutil('LocalHostName', socket.gethostname().split('.')[0]) + '.local'
    return {'name': scutil('ComputerName', 'My Mac'), 'hostname': hostname,
            'urls': [f'http://{ip}:{port}' for ip in addresses], 'localUrl': f'http://localhost:{port}',
            'port': port, 'addresses': addresses}


def hardware(*args, fresh=False):
    state = dashboard_api.hardware_state(CONTROLS, INFO['name'], *args, fresh=fresh)
    # Read after the control command, as before the shared core existed.
    state['graphics'] = GRAPHICS.status() if GRAPHICS else {'available': False, 'mode': None}
    return state


# Mac-only route handlers. They read this module's globals at request time.

def controller_status(h, req):
    try:
        controller = FANS if req.path == '/api/fans' else GRAPHICS
        h.json(200, controller.status())
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def graphics_set(h, req):
    try:
        try: result = GRAPHICS.set_mode(req.body.get('mode'))
        except ValueError as error:
            h.json(400, {'error': str(error)})
            return
        h.json(200, result)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def fans_set(h, req):
    body = req.body
    try:
        if body.get('mode') not in ('auto', 'max', 'target', 'constant'):
            h.json(400, {'error': 'Choose Apple Auto, Constant, Target, or Max.'})
            return
        try: result = FANS.set_mode(body['mode'], body.get('temperature'), body.get('speeds'))
        except ValueError as error:
            h.json(400, {'error': str(error)})
            return
        result['time'] = time.time()
        h.json(200, result)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def inputs_get(h, req):
    h.json(200, INPUTS.status())


def inputs_set(h, req):
    try:
        try: result = INPUTS.set_enabled(req.body.get('device'), req.body.get('enabled'))
        except ValueError as error:
            h.json(400, {'error': str(error)})
            return
        h.json(409 if result.get('error') else 200, result)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def connection(h, req):
    result = {key: value for key, value in INFO.items() if key != 'addresses'}
    result['local'] = h.local()
    if h.local():
        result['helperPath'] = str(CONTROLS_APP)
    result['fanInstaller'] = str(ROOT / 'install-fan-helper.command')
    h.json(200, result)


def file_activity(h, req):
    h.json(200, notifier_snapshot())


CONTRACT_FILES = {'/api/openapi.json': 'mac-control.openapi.json',
                  '/api/mac-control-bridge.openapi.json': 'mac-control-bridge.openapi.json',
                  '/api/mac-control-activity.schema.json': 'mac-control-activity.schema.json',
                  '/api/host-status.schema.json': 'host-status.schema.json',
                  '/api/ui': 'dashboard-ui.json'}

# Every Mac Control API operation. test_dashboard_api checks these literals against the OpenAPI paths.
ROUTES = {
    ('GET', '/api/session'): Route(webcore.session_status, False),
    ('POST', '/api/session'): Route(webcore.login, False),
    ('POST', '/api/setup'): Route(webcore.login, False),
    ('POST', '/api/logout'): Route(webcore.logout, True),
    ('GET', '/api/state'): Route(dashboard_api.state, True),
    ('POST', '/api/control'): Route(dashboard_api.control, True),
    ('POST', '/api/toggle'): Route(dashboard_api.toggle, True),
    ('POST', '/api/media'): Route(dashboard_api.media, True),
    ('GET', '/api/presets'): Route(dashboard_api.presets_get, True),
    ('POST', '/api/presets'): Route(dashboard_api.presets_apply, True),
    ('GET', '/api/host-status'): Route(dashboard_api.host_status, True),
    ('GET', '/api/power'): Route(dashboard_api.power, True),
    ('GET', '/api/power/samples'): Route(dashboard_api.power, True),
    ('GET', '/api/stats'): Route(dashboard_api.stats, True),
    ('GET', '/api/stats/history'): Route(dashboard_api.stats, True),
    ('GET', '/api/stats/status'): Route(dashboard_api.stats_status, True),
    ('POST', '/api/stats/leave'): Route(dashboard_api.stats_leave, False),
    ('GET', '/api/drives'): Route(dashboard_api.drives_get, True),
    ('POST', '/api/drives'): Route(dashboard_api.drives_set, True),
    ('GET', '/api/docs'): Route(dashboard_api.docs, True),
    ('GET', '/api/openapi.json'): Route(dashboard_api.contract, True),
    ('GET', '/api/mac-control-bridge.openapi.json'): Route(dashboard_api.contract, True),
    ('GET', '/api/mac-control-activity.schema.json'): Route(dashboard_api.contract, True),
    ('GET', '/api/host-status.schema.json'): Route(dashboard_api.contract, True),
    ('GET', '/api/ui'): Route(dashboard_api.contract, True),
    ('GET', '/api/fans'): Route(controller_status, True),
    ('POST', '/api/fans'): Route(fans_set, True),
    ('GET', '/api/graphics'): Route(controller_status, True),
    ('POST', '/api/graphics'): Route(graphics_set, True),
    ('GET', '/api/inputs'): Route(inputs_get, True),
    ('POST', '/api/inputs'): Route(inputs_set, True),
    ('GET', '/api/connection'): Route(connection, True),
    ('GET', '/api/file-activity'): Route(file_activity, True),
}


class Handler(webcore.DashboardHandler):
    server_version = 'MacControl'
    cookie_name = 'mac_control'
    setup_error = 'Set the password once on the host Mac at localhost:8765.'
    static_files = {path: (WEB / name, mime) for path, (name, mime) in {
        '/': ('index.html', 'text/html; charset=utf-8'),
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
        '/notifier-activity.css': ('notifier-activity.css', 'text/css; charset=utf-8')}.items()}
    routes = ROUTES

    def site(self):
        # Built per request from module globals, which tests patch.
        return Site(AUTH, HOSTS, INFO['port'], SERVE_CONFIG, ATTEMPTS, AUTH_LOCK)

    def services(self):
        return SimpleNamespace(host_status=HOST_STATUS, stats=STATS, fans=FANS, power=POWER, hardware=hardware,
                               presets=PRESETS, drives=DRIVES,
                               docs={'guide': ROOT / 'docs' / 'UI.md', 'api': ROOT / 'docs' / 'API.md'},
                               contracts={path: CONTRACTS / name for path, name in CONTRACT_FILES.items()})


def main():
    global AUTH, CONTROLS, STATS, POWER, FANS, DRIVES, INPUTS, GRAPHICS, INFO, HOSTS, SERVE_CONFIG
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--host', default='0.0.0.0', choices=['0.0.0.0', '127.0.0.1'])
    args = parser.parse_args()
    SERVE_CONFIG = load_serve_config(RUNTIME / 'tailscale-serve.json')
    prepare()
    AUTH = AuthStore(RUNTIME / 'auth.sqlite3')
    CONTROLS = ControlManager(CONTROLS_BINARY, RUNTIME / 'control-levels.json',
                              brightness_keeper=BrightnessKeeper(RUNTIME / 'brightness-keeper'),
                              display_keeper=BrightnessKeeper(RUNTIME / 'brightness-keeper', command='hold-sleep'))
    FANS = FanController(memory_path=RUNTIME / 'fan-settings.json')
    DRIVES = DriveManager(RUNTIME / 'drives', RUNTIME / 'drives.json')
    INPUTS = InputController()
    GRAPHICS = GraphicsController()
    INFO = local_info(args.port)
    HOSTS = {'localhost', '127.0.0.1', INFO['hostname'].lower(), socket.gethostname().lower(), *INFO['addresses']}
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    STATS = StatsMonitor(RUNTIME / 'metrics')
    POWER = PowerMonitor(RUNTIME / 'metrics', RUNTIME / 'power.sqlite3')
    server.daemon_threads = True
    server.timeout = 5
    if os.environ.get('MAC_CONTROL_STAY_AWAKE') == '1':
        # Prevent idle and system sleep for exactly this server's lifetime (-w exits with our PID).
        subprocess.Popen(['/usr/bin/caffeinate', '-is', '-w', str(os.getpid())], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    restoration = StartupRestore({'controls': CONTROLS.restore, 'fans': FANS.restore, 'USB drives': DRIVES.restore})
    restoration.start()
    print(f"Mac Control is ready: {INFO['localUrl']}", flush=True)
    for url in INFO['urls']:
        print(f'Intranet: {url}', flush=True)
    print('Sign in with your dashboard password. Select “Remember this device” to stay signed in for 30 days.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        STATS.close()
        POWER.close()
        restoration.close()
        CONTROLS.close()


if __name__ == '__main__':
    main()
