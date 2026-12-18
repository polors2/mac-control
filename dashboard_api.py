"""Shared dashboard endpoint handlers for webcore route tables.

Each handler takes (h, req): the webcore.DashboardHandler serving the request and
its webcore.Request. Dependencies come from h.services(), a product namespace with:
host_status, stats, fans (anything with status()), power, hardware (callable
(*args, fresh=False); RuntimeError means 503), presets, drives, docs
({'guide': Path, 'api': Path}) and contracts ({'/api/...': Path}).

Handlers keep their own error handling; nothing here catches errors that a
route did not catch before. Standard library only; Python 3.9 compatible.
"""
import math
import re


def hardware_state(controls, device, *args, fresh=False, extra=None):
    """Run a control command and normalize the state for the dashboard."""
    try:
        state = controls.perform(*args, fresh=fresh)
    except OSError:
        raise RuntimeError('Could not save the control settings. Check available disk space and try again.')
    for key in ['muted', 'keyboardAuto', 'keyboardSuppressed']:
        state[key] = bool(state.get(key))
    state['capabilities'] = {key: bool(value) for key, value in state['capabilities'].items()}
    state['device'] = device
    if extra:
        state.update(extra)
    return state


def host_status(h, req):
    h.json(200, h.services().host_status.snapshot())


def power(h, req):
    """/api/power and /api/power/samples."""
    hours = req.query.get('hours', ['1'])[0]
    if hours not in ('1', '12', '24'):
        h.json(400, {'error': 'Power history must be 1, 12, or 24 hours.'})
        return
    monitor = h.services().power
    read = monitor.raw_samples if req.path.endswith('/samples') else monitor.snapshot
    h.json(200, read(int(hours)))


def stats_status(h, req):
    h.json(200, h.services().stats.diagnostics())


def stats(h, req):
    """/api/stats (renews a viewer lease) and /api/stats/history (passive)."""
    services = h.services()
    passive = req.path.endswith('/history')
    viewer = None if passive else req.query.get('viewer', [''])[0]
    if not passive and not re.fullmatch(r'[a-f0-9]{32}', viewer):
        h.json(400, {'error': 'A visible dashboard viewer ID is required.'})
        return
    result = services.stats.snapshot(viewer, h.session_token())
    result['fanController'] = services.fans.status()
    result['fanControl'] = bool(result['fanController'].get('installed'))
    h.json(200, result)


def stats_leave(h, req):
    viewer = req.body.get('viewer')
    if not isinstance(viewer, str) or not re.fullmatch(r'[a-f0-9]{32}', viewer):
        h.json(400, {'error': 'Invalid viewer ID.'})
        return
    # A departing/revoked session can only remove its own viewer lease.
    h.services().stats.leave(viewer, h.session_token())
    h.json(200, {'paused': True})


def presets_get(h, req):
    h.json(200, {'presets': h.services().presets})


def presets_apply(h, req):
    try:
        services = h.services()
        preset_id = req.body.get('preset')
        if not isinstance(preset_id, str) or preset_id not in services.presets:
            h.json(400, {'error': 'Choose work, evening, or quiet.'})
            return
        state = services.hardware(fresh=True)
        applied, skipped = [], []
        for control in ('brightness', 'keyboard', 'volume', 'mute'):
            if not state['capabilities'].get(control):
                skipped.append(control)
                continue
            state = services.hardware('set', control, str(services.presets[preset_id][control]))
            if state.get('error'):
                h.json(409, {'preset': preset_id, 'state': state, 'applied': applied,
                             'skipped': skipped, 'error': state['error']})
                return
            applied.append(control)
        h.json(200, {'preset': preset_id, 'state': state, 'applied': applied, 'skipped': skipped})
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def state(h, req):
    try:
        h.json(200, h.services().hardware())
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def control(h, req):
    try:
        control, value = req.body.get('control'), req.body.get('value')
        if control not in ('brightness', 'keyboard', 'volume', 'mute', 'keyboardAuto', 'displaySleep'):
            h.json(400, {'error': 'Unknown control.'})
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100 or not math.isfinite(value):
            h.json(400, {'error': 'Value must be a number from 0 to 100.'})
            return
        if control in ('mute', 'keyboardAuto', 'displaySleep') and value not in (0, 1):
            h.json(400, {'error': 'Toggle value must be 0 or 1.'})
            return
        state = h.services().hardware('set', control, str(value))
        h.json(409 if state.get('error') else 200, state)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def toggle(h, req):
    try:
        control, enabled = req.body.get('control'), req.body.get('enabled')
        if control not in ('brightness', 'keyboard', 'volume') or not isinstance(enabled, bool):
            h.json(400, {'error': 'Choose brightness, keyboard, or volume and an on/off state.'})
            return
        state = h.services().hardware('toggle', control, '1' if enabled else '0')
        h.json(409 if state.get('error') else 200, state)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def media(h, req):
    try:
        if req.body.get('action') not in ('play', 'next', 'previous'):
            h.json(400, {'error': 'Unknown media command.'})
            return
        state = h.services().hardware('media', req.body['action'])
        h.json(409 if state.get('error') else 200, state)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def drives_get(h, req):
    try:
        h.json(200, h.services().drives.snapshot())
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def drives_set(h, req):
    try:
        body = req.body
        try:
            result = h.services().drives.set_mounted(body.get('id'), body.get('mounted'), password=body.get('password'))
        except ValueError as error:
            h.json(400, {'error': str(error)})
            return
        h.json(409 if result.get('error') else 200, result)
    except RuntimeError as error:
        h.json(503, {'error': str(error)})


def docs(h, req):
    paths = h.services().docs
    h.json(200, {'guide': paths['guide'].read_text(encoding='utf-8'),
                 'api': paths['api'].read_text(encoding='utf-8')})


def contract(h, req):
    """Serve an allow-listed contract file by its route path, byte for byte."""
    h.respond(200, h.services().contracts[req.path].read_bytes(), 'application/json; charset=utf-8')
