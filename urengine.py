#!/usr/bin/env python3
"""Model and state management layer for Steinberg UR-C hardware control.

Provides device/offline backends, parameter caching, validation guards,
and unit lookups for both CLI and TUI frontends.
"""

import glob
import json
import os
import re
import threading
import time

import rtmidi

import urbulk
import urproto
import urpanel
from urproto import MODELS, UR22C


HERE = os.path.dirname(os.path.abspath(__file__))
SEED_FILE = os.path.join(HERE, 'data', 'ur22c_params.json')

# layout of the parameter tuples in urproto.py
P_NUM, P_MIN, P_MAX, P_DEF, P_EXPLAIN, P_NOTES = range(6)

# Supported hardware input channels per model.
INPUTS = {
    'ur22c': ('Input 1', 'Input 2'),
    'ur44c': tuple('Input %d' % (i + 1) for i in range(6)),
}
CHANNELS = 6                 # what an unrecognised model gets
BAR_W = 14
COARSE = 10

_LABEL_RE = re.compile(r'(-?\d+)\s*:\s*([^;]+)')


def unit_params(unit):
    """[(name, spec), ...] in declaration order."""
    return [(n, s) for n, s in vars(unit).items()
            if not n.startswith('_') and isinstance(s, tuple)]


def inputs_of(model):
    return INPUTS.get(model, tuple('Input %d' % (i + 1)
                                   for i in range(CHANNELS)))


def slot_unit(label):
    """The unit tab an FX-slot position names, or None for 'No Effect'."""
    key = re.sub(r'[^a-z]', '', (label or '').lower())
    return None if key in ('', 'noeffect') else key


# Parameters derived from physical controls (e.g. MIX crossfader -> Input/DAW display levels).
DERIVED = {
    'ur22c': {
        # param: (source param, source channel, function)
        12: (352, 0, lambda k, high: high if k <= 0 else
             int(round(high * (63 - k) / 63.0))),      # Input, dies towards DAW
        21: (352, 0, lambda k, high: high if k >= 0 else
             int(round(high * (63 + k) / 63.0))),      # DAW, dies towards INPUT
    },
}


# Hardware-only controls that report status but cannot be modified over SysEx.
HARDWARE = {
    'ur22c': {
        40: 'Hardware switch (+48V)',
        352: 'Hardware knob (MIX)',
    },
}


# Input FX slots that reload onboard DSP scene settings upon change.
FX_SLOTS = {
    'ur22c': {
        182: 'Input FX slot 1',
        183: 'Input FX slot 2',
    },
}
# Only the units those two slots can hold.
FX_UNITS = {
    'ur22c': ('chstrip', 'clean', 'crunch', 'lead', 'drive', 'pitchfix'),
}


# Controls gated by another parameter state.
GATED = {
    'pitchfix': {
        'ids': frozenset(range(285, 297)),   # NoteC .. NoteB
        'gate': 283,                         # Scale
        'gates': (282, 283),                 # Key or Scale
        'live': (0,),                        # 0:Custom
        'says': 'Scale = Custom',
        'why': 'derived from Key/Scale; editing a note switches Scale to Custom',
        'refuse': False,
        'regate': 'Note set refreshed',
    },
    'comp': {
        'ids': frozenset((313,)),            # Gain
        'gate': 314,                         # AutoMakeup
        'live': (0,),                        # 0:off
        'says': 'AUTO MAKEUP off',
        'why': 'controlled automatically while AUTO MAKEUP is on',
        'regate': 'GAIN refreshed',
    },
    'mbcomp': {
        'ids': frozenset((328, 329, 330,     # Low  Threshold/Ratio/Gain
                          333, 334, 335,     # Mid
                          338, 339, 340)),   # High
        'gate': 325,                         # OneKnobEnabled
        'live': (0,),                        # 0:off
        'says': '1-Knob off',
        'why': ('1-Knob drives THRESHOLD, RATIO and GAIN across all three '
                'bands; moving AMOUNT overwrites per-band edits'),
        'refuse': False,
        'regate': 'Band values refreshed',
    },
}

STREAMING_FX = {
    'ur22c': {
        'inputs': (
            {'label': 'Input 1', 'strip': 'in1', 'type': 'InputFX3Type',
             'enable': 'InputFX3Enabled', 'selector_channel': 0,
             'instance': 'InputFX3Instance', 'sets': 2,
             'units': {1: 'gate', 2: 'comp'}},
            {'label': 'Input 2', 'strip': 'in2', 'type': 'InputFX3Type',
             'enable': 'InputFX3Enabled', 'selector_channel': 1,
             'instance': 'InputFX3Instance', 'sets': 2,
             'units': {1: 'gate', 2: 'comp'}},
        ),
        'virtual': (
            {'label': 'DAW', 'strip': 'daw', 'type': 'PCFX3Type',
             'enable': 'PCFX3Enabled', 'selector_channel': 0,
             'instance': 'PCFX3Instance', 'sets': 2, 'unit': 'ducker'},
            {'label': 'Music', 'strip': 'mus', 'type': 'PCFX3Type',
             'enable': 'PCFX3Enabled', 'selector_channel': 1,
             'instance': 'PCFX3Instance', 'sets': 2, 'unit': 'ducker'},
            {'label': 'Voice', 'strip': 'voi', 'type': 'PCFX3Type',
             'enable': 'PCFX3Enabled', 'selector_channel': 2,
             'instance': 'PCFX3Instance', 'sets': 2, 'unit': 'ducker'},
        ),
        'main': (
            {'label': 'MAIN', 'strip': 'mainfx', 'type': 'MainMix3FXType',
             'enable': 'MainMix3FXEnabled', 'selector_channel': 0,
             'instance': 'MainMix3FXInstance', 'sets': 1, 'unit': 'mbcomp',
             'unit_channel': 0},
        ),
    },
}

SNAPSHOTS = 9
SWEET_NAME = 'SweetSpot'
SWEET_ID = -1
SWEET_SPEC = (
    SWEET_ID, 0, len(urbulk.presets()) - 1, 0,
    '; '.join('%d:%s' % (i, name)
              for i, (_, name) in enumerate(urbulk.presets())),
    'Sweet Spot Data preset (Morphing snapshot bank)')
SWEET_NOTE = ('Loads all 9 Morphing snapshots and applies them to Ch.Strip. '
              'Press u to restore the previous preset.')
SWEET_BANKS = (
    ('Generic', 0, 6), ('AK', 6, 9), ('MZ', 9, 13),
    ('MR', 13, 16), ('SH', 16, 19), ('OK', 19, 23),
    ('IO', 23, 26), ('TK', 26, 29), ('ZK', 29, 34),
)
REV_UNITS = ('hall', 'room', 'plate', 'delay')
OTHER_UNITS = ('mixer',)
UNIT_LABELS = {
    'chstrip': 'Ch.Strip', 'pitchfix': 'Pitch Fix',
    'mbcomp': 'M.B.Comp', 'morphing': 'Morphing snapshots',
}


def unit_label(name):
    return UNIT_LABELS.get(name, name.replace('_', ' ').title())


def sweet_bank_for(code):
    idx = urbulk.preset_index(code)
    if idx is None:
        return None
    for name, first, last in SWEET_BANKS:
        if first <= idx < last:
            return name
    return None


USB_IDS = ('0499', '172f')


def card_configuration(usb_port=None):
    """Current USB configuration for UR22C: 1, 2, or None if not found.

    Config 1: 2 playback / 4 capture channels (class-compliant default).
    Config 2: 6 playback / 8 capture channels (vendor multi-bus mode).

    Can be overridden via UR22C_USB_CONFIG environment variable (used by tests).
    """
    forced = os.environ.get('UR22C_USB_CONFIG')
    if forced:
        try:
            return int(forced)
        except ValueError:
            return None
    if usb_port:
        try:
            with open('/sys/bus/usb/devices/%s/bConfigurationValue' % usb_port) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            pass
    for d in glob.glob('/sys/bus/usb/devices/*/'):
        try:
            with open(d + 'idVendor') as fh:
                if fh.read().strip() != USB_IDS[0]:
                    continue
            with open(d + 'idProduct') as fh:
                if fh.read().strip() != USB_IDS[1]:
                    continue
            with open(d + 'bConfigurationValue') as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            continue
    return None


# IDs whose write triggers internal recalculation of other parameters in the unit.
RECOMPUTES = {
    'chstrip': {54: 'MORPHING interpolates the nine stored snapshots into the live controls'},
    'mbcomp': {326: '1-Knob updated band values'},
}


def value_labels(explain):
    """Parse 'N:text; M:text' explain strings into {value: label}."""
    out = {}
    for m in _LABEL_RE.finditer(explain or ''):
        try:
            out[int(m.group(1))] = m.group(2).strip()
        except ValueError:
            pass
    return out


def streaming_routes(model):
    """Return the model's STREAMING-only routing topology."""
    topology = STREAMING_FX.get(model, {})
    return (tuple(topology.get('inputs', ())) +
            tuple(topology.get('virtual', ())) +
            tuple(topology.get('main', ())))


def streaming_route(model, strip_key):
    """The slot-3 route drawn in one mixer column, if that column has one."""
    return next((route for route in streaming_routes(model)
                 if route.get('strip') == strip_key), None)


def streaming_state(app, route):
    """Return selector text and active/bypass state without guessing."""
    mixer = app.units.get('mixer')
    if mixer is None:
        return '?', None, None
    type_spec = getattr(mixer, route['type'], None)
    enable_spec = getattr(mixer, route['enable'], None)
    if not isinstance(type_spec, tuple) or not isinstance(enable_spec, tuple):
        return '?', None, None
    channel = route['selector_channel']
    raw_type = app.cache.get((channel, type_spec[P_NUM]))
    raw_enable = app.cache.get((channel, enable_spec[P_NUM]))
    text = value_labels(type_spec[P_EXPLAIN]).get(raw_type, '?')
    active = None if raw_type is None else raw_type != 0
    enabled = None if raw_enable is None else bool(raw_enable)
    return text, active, enabled


def streaming_unit(app, route):
    """Resolve one STREAMING route selector to its (unit_name, wire_channel)."""
    unit = route.get('unit')
    if route.get('units'):
        mixer = app.units.get('mixer')
        spec = getattr(mixer, route['type'], None) if mixer else None
        raw = app.cache.get((route['selector_channel'], spec[P_NUM])) \
              if isinstance(spec, tuple) else None
        unit = route['units'].get(raw)
    return unit, slot_instance(app, route)


def slot_instance(app, route):
    """Return the active parameter-set channel for a STREAMING route, or None."""
    mixer = app.units.get('mixer')
    name = route.get('instance')
    spec = getattr(mixer, name, None) if (mixer and name) else None
    if not isinstance(spec, tuple):
        return route.get('unit_channel')
    if getattr(app.backend, 'kind', None) == 'offline':
        seat = _offline_instance(app, route)
        return route.get('unit_channel') if seat is None else seat
    raw = app.cache.get((route['selector_channel'], spec[P_NUM]))
    if not raw:
        return route.get('unit_channel')
    return (raw - 1) % route.get('sets', 1)


def _offline_instance(app, route):
    """Simulate STREAMING parameter-set allocation in declaration order when offline."""
    family = [r for r in streaming_routes(app.model)
              if r.get('instance') == route.get('instance')]
    held = []
    for r in family:
        spec = getattr(app.units.get('mixer'), r['type'], None)
        if not isinstance(spec, tuple):
            continue
        if app.cache.get((r['selector_channel'], spec[P_NUM])):
            held.append(r['selector_channel'])
    me = route['selector_channel']
    if me not in held:
        return None
    seat = held.index(me)
    return seat if seat < route.get('sets', 1) else None


def streaming_menu_item(app, route):
    """Build one inert STREAMING editor-menu row from the route topology."""
    text, active, enabled = streaming_state(app, route)
    label = '%s · %s' % (route['label'], text)
    if active and enabled is False:
        label += ' · bypassed'
    unit, channel = streaming_unit(app, route)
    disabled = unit is None or unit not in app.units or channel is None
    note = None
    if unit is not None and unit in app.units and channel is None:
        note = 'Slot instance id unread (empty while unloaded).'
    payload = None if disabled else ('open-streaming-unit', unit, channel)
    return urpanel.menu_item(
        (route['type'], route['selector_channel']), label, payload=payload,
        active=active is True, disabled=disabled,
        current=(unit is not None and channel is not None and
                 app.unit_name == unit and app.channel == channel),
        note=note)


def streaming_menu(app):
    """Build the STREAMING hierarchy without making any mixer changes."""
    topology = STREAMING_FX.get(app.model, {})
    groups = (('inputs', 'Inputs'), ('virtual', 'Music / Voice'),
              ('main', 'MAIN'))
    return [urpanel.menu_item(
        'streaming-%s' % key, label,
        child=[streaming_menu_item(app, route)
               for route in topology.get(key, ())])
        for key, label in groups if topology.get(key)]


def streaming_active(app):
    """Whether any known STREAMING route has a non-empty selector."""
    return any(streaming_state(app, route)[1] is True
               for route in streaming_routes(app.model))


class OfflineBackend:
    """In-memory stand-in for the device."""

    kind = 'offline'
    connected = True

    def __init__(self, model):
        self.values = {}
        self.seeded = False
        if model == 'ur22c' and os.path.exists(SEED_FILE):
            try:
                with open(SEED_FILE) as fh:
                    raw = json.load(fh)
            except (OSError, ValueError):
                raw = {}
            for key, val in raw.items():
                ch, _, par = key.partition(',')
                try:
                    self.values[(int(ch), int(par))] = val
                except ValueError:
                    pass
            self.seeded = bool(self.values)

    def seed_defaults(self, defaults):
        """Fill in unseeded parameter defaults."""
        for key, val in defaults.items():
            self.values.setdefault(key, val)

    def read(self, wants):
        return {k: self.values.get(k) for k in wants}

    def write(self, param, channel, value):
        self.values[(channel, param)] = value
        return True

    def keepalive(self):
        pass

    def drain(self):
        return {}

    def close(self):
        pass


class DeviceBackend:
    """Real hardware backend with pipelined reads, hotplug reconnection, and push tracking."""

    kind = 'device'
    connected = True
    card_info = None
    last_refusal = ''
    _NOTHING = object()

    def __init__(self, ur=None, card_selector='', midi_in_name='',
                 midi_out_name='', card_info=None):
        self.ur = ur
        self.card_selector = card_selector
        self.midi_in_name = midi_in_name
        self.midi_out_name = midi_out_name
        self.card_info = card_info
        self.connected = bool(ur and getattr(ur, 'alive', True))
        self.last_refusal = ''
        self._lock = threading.Lock()
        self._probe_in = None
        self._probe_out = None
        self._seen = dict(getattr(ur, 'received_params', {})) if ur is not None else {}

    def _ensure_probes(self):
        if self._probe_in is None:
            self._probe_in = rtmidi.MidiIn()
        if self._probe_out is None:
            self._probe_out = rtmidi.MidiOut()

    def disconnect(self):
        """Close the current UR transport and mark the device disconnected."""
        lock = getattr(self, '_lock', None)
        if lock is not None:
            with lock:
                self.connected = False
                ur = self.ur
                self.ur = None
        else:
            self.connected = False
            ur = self.ur
            self.ur = None
        if ur is not None and hasattr(ur, 'close'):
            ur.close()

    def close(self):
        """Shut down active transport and MIDI probe handles."""
        self.disconnect()
        for probe in (self._probe_in, self._probe_out):
            if probe is not None:
                try:
                    probe.close_port()
                except urproto.MIDI_ERRORS:
                    pass
        self._probe_in = None
        self._probe_out = None

    def check_alive(self):
        """Return True if the active device connection and MIDI port still exist."""
        if not self.connected or self.ur is None:
            return False
        if not getattr(self.ur, 'alive', True):
            self.disconnect()
            return False
        if self.card_info and self.card_info.get('out_port'):
            try:
                self._ensure_probes()
                if self.card_info['out_port'] not in self._probe_out.get_ports():
                    self.disconnect()
                    return False
            except urproto.MIDI_ERRORS:
                pass
        return True

    def check_reconnect(self):
        """Attempt to open the target card if disconnected. Returns True on connect."""
        if self.connected and self.ur is not None:
            return True
        try:
            self._ensure_probes()
            midi_in, midi_out, info = urproto.try_open_card(
                wanted_card=self.card_selector,
                midi_in_name=self.midi_in_name,
                midi_out_name=self.midi_out_name,
                in_probe=self._probe_in,
                out_probe=self._probe_out,
            )
        except urproto.MIDI_ERRORS:
            return False
        if midi_in is None or midi_out is None:
            return False
        ur = UR22C(midi_in, midi_out)
        with self._lock:
            self.ur = ur
            self.card_info = info
            self.connected = True
            self._seen = dict(getattr(ur, 'received_params', {}))
        return True

    def drain(self):
        """Return unprompted parameter changes pushed by the device since last call."""
        ur = self.ur
        if not self.connected or ur is None:
            return {}
        out = {}
        for key, val in list(ur.received_params.items()):
            if self._seen.get(key, self._NOTHING) != val:
                self._seen[key] = val
                out[key] = val
        return out

    def read(self, wants, timeout=2.0):
        wants = list(wants)
        ur = self.ur
        if not self.connected or ur is None:
            return {k: None for k in wants}
        for key in wants:
            ur.received_params.pop(key, None)
        try:
            for channel, param in wants:
                ur.MIDISendQueryParameterValue(param, channel)
        except urproto.MIDI_ERRORS:
            self.disconnect()
            return {k: None for k in wants}
        got = {}
        deadline = time.time() + timeout
        while len(got) < len(wants) and time.time() < deadline:
            if not self.connected or not getattr(ur, 'alive', True):
                break
            for key in wants:
                if key not in got and key in ur.received_params:
                    got[key] = ur.received_params[key]
            if len(got) < len(wants):
                time.sleep(0.004)
        return {k: got.get(k) for k in wants}

    def write(self, param, channel, value):
        """False, not a traceback, when the transport refuses or disconnects."""
        ur = self.ur
        if not self.connected or ur is None:
            self.last_refusal = 'hardware disconnected'
            return False
        try:
            ur.MIDISendChangeParameterValue(param, value, channel)
        except urproto.RefusedWrite as exc:
            self.last_refusal = str(exc)
            return False
        except urproto.MIDI_ERRORS as exc:
            self.last_refusal = str(exc)
            self.disconnect()
            return False
        return True

    def keepalive(self):
        ur = self.ur
        if not self.connected or ur is None:
            return False
        try:
            ur.SendKeepalive()
            return True
        except urproto.MIDI_ERRORS:
            self.disconnect()
            return False


class Look:
    """Parameter value lookup by name, returning held preview values and SweetSpot preset index."""

    def __init__(self, app):
        self.app = app

    @property
    def focus_name(self):
        return self.app.cursor

    @property
    def active_snapshot(self):
        return self.app.snap_idx if self.app.morphing() else None

    def snapshot_values(self, name):
        """Return 9 stored values (snapshots 0..8) for morphing parameter `name`."""
        spec = self.spec(name)
        if spec is None:
            return [None] * SNAPSHOTS
        inp = self.app.input_idx
        pid = spec[P_NUM]
        active = self.active_snapshot
        held = self.app.held
        out = []
        for snap in range(SNAPSHOTS):
            if held is not None and held['name'] == name and snap == active:
                out.append(held['value'])
            else:
                out.append(self.app.cache.get((inp * SNAPSHOTS + snap, pid)))
        return out

    def text_for(self, name):
        """Formatted display string override for non-numeric rows such as SweetSpot."""
        if name != SWEET_NAME:
            return None
        code, pname = self.app.sweet_now.get(self.app.channel, (None, None))
        if code is None and pname is None:
            return None
        return '%s %s' % (code or '----', pname or '?')

    def spec(self, name):
        return self.app.spec_of(name)

    def __call__(self, name):
        held = self.app.held
        if held is not None and held['name'] == name:
            return held['value']
        if name == SWEET_NAME:
            val = self.app.cache.get((self.app.channel, SWEET_ID))
            if val is not None:
                return val
            rec = self.app.sweet_now.get(self.app.channel)
            if rec is not None:
                return urbulk.preset_index(rec[0])
            return None
        spec = self.spec(name)
        if spec is None:
            return None
        val, src = self.app.derived(spec)
        if src is not None:
            return val
        return self.app.cache.get((self.app.channel, spec[P_NUM]))


def default_settings():
    return {
        'pitchfix_cache': False,
        'pitchfix_prompt': 'ask',
        'mixer_wheel_natural': True,
        'fx_wheel_natural': True,
    }


def load_settings(path=None):
    """Load local urfx/urmixer settings; fall back cleanly to defaults."""
    out = default_settings()
    target = urbulk.config_path('settings.json') if path is None else path
    raw = urbulk.read_json_dict(target)
    if isinstance(raw.get('pitchfix_cache'), bool):
        out['pitchfix_cache'] = raw['pitchfix_cache']
    if raw.get('pitchfix_prompt') in ('ask', 'auto'):
        out['pitchfix_prompt'] = raw['pitchfix_prompt']
    if isinstance(raw.get('mixer_wheel_natural'), bool):
        out['mixer_wheel_natural'] = raw['mixer_wheel_natural']
    if isinstance(raw.get('fx_wheel_natural'), bool):
        out['fx_wheel_natural'] = raw['fx_wheel_natural']
    return out


def save_settings(settings, path=None):
    """Persist local urfx/urmixer settings via temp file, fsync, and replace."""
    target = urbulk.config_path('settings.json') if path is None else path
    if not target:
        return
    clean = default_settings()
    if isinstance(settings.get('pitchfix_cache'), bool):
        clean['pitchfix_cache'] = settings['pitchfix_cache']
    if settings.get('pitchfix_prompt') in ('ask', 'auto'):
        clean['pitchfix_prompt'] = settings['pitchfix_prompt']
    if isinstance(settings.get('mixer_wheel_natural'), bool):
        clean['mixer_wheel_natural'] = settings['mixer_wheel_natural']
    if isinstance(settings.get('fx_wheel_natural'), bool):
        clean['fx_wheel_natural'] = settings['fx_wheel_natural']
    urbulk.write_json_file(target, {'version': 1, **clean})


def update_settings(patch, path=None):
    """Merge `patch` into on-disk settings.json and persist atomically."""
    cur = load_settings(path)
    cur.update(patch)
    save_settings(cur, path)
    return cur


def load_pitchfix_cache(unit, path=None):
    """Load cached Pitch Fix parameter dict validated against unit specs."""
    target = urbulk.config_path('pitchfix_cache.json') if path is None else path
    raw = urbulk.read_json_dict(target)
    vals = raw.get('values') if isinstance(raw.get('values'), dict) else {}
    if unit is None:
        return {}
    specs = dict(unit_params(unit))
    out = {}
    for name, val in vals.items():
        spec = specs.get(name)
        if spec is None or not isinstance(val, int) or isinstance(val, bool):
            continue
        out[name] = max(spec[P_MIN], min(spec[P_MAX], val))
    return out


def save_pitchfix_cache(values, path=None):
    """Persist cached Pitch Fix parameter dict via temp file, fsync, and replace."""
    target = urbulk.config_path('pitchfix_cache.json') if path is None else path
    if not target:
        return
    clean = {str(k): int(v) for k, v in sorted(values.items())}
    urbulk.write_json_file(target, {'version': 1, 'values': clean})


class App:

    # Per-band parameters overwritten or reset when MBComp 1-Knob (id 325) is enabled.
    ONEKNOB_COST = frozenset((327, 328, 329, 330,
                              332, 333, 334, 335,
                              337, 338, 339, 340, 344))

    def __init__(self, backend, model, units, config_dir=None):
        self.backend = backend
        self.model = model
        self.units = units
        self.unit_names = sorted(units)
        self.unit_idx = 0
        self.inputs = inputs_of(model)
        self._input = 0
        self.channel = 0
        self.cursor = None
        self.top = 0
        self.status = ''
        self.status_until = 0.0
        self.cache = {}              # (channel, param) -> value or None
        self.dirty = {}              # (channel, param) -> time written
        self.show_notes = True
        self.last_keepalive = 0.0
        self.pending = None          # (spec, value, deadline) awaiting 'y'
        self.pending_guard = None    # (short_warning, full_warning) for modal
        self.confirm = None          # (question, callback, deadline)
        self.fx_written = {}         # fx unit name -> writes made this session
        self.view = 'panel'
        self._blocks = {}
        self._sweet_block = None
        self.repaint = True
        self.cells = []              # urpanel.Cell, from the last panel frame
        self.hits = []               # (y0, y1, x0, x1, parameter name)
        self.held = None             # {'name', 'spec', 'value', 'was'}
        self.opened = {}             # (channel, param) -> value when opened
        self.sweet_now = {}          # channel -> (code, name) as the device has it
        self.sweet_undo = {}         # channel -> the payload from before a write
        self.snapshot = 0
        cfg_dir = config_dir or os.environ.get('UR22C_CONFIG_DIR')
        if cfg_dir:
            self.user_presets_path = os.path.join(
                cfg_dir, 'sweetspot_presets.json')
            self.settings_path = os.path.join(cfg_dir, 'settings.json')
            self.pitchfix_cache_path = os.path.join(
                cfg_dir, 'pitchfix_cache.json')
        elif backend.kind == 'offline':
            self.user_presets_path = None
            self.settings_path = None
            self.pitchfix_cache_path = None
        else:
            self.user_presets_path = urbulk.user_presets_path()
            self.settings_path = urbulk.config_path('settings.json')
            self.pitchfix_cache_path = urbulk.config_path('pitchfix_cache.json')
        self.user_presets = urbulk.load_user_presets(self.user_presets_path) \
            if self.user_presets_path else []
        self.settings = load_settings(self.settings_path) \
            if self.settings_path else default_settings()
        self.pitchfix_cache = load_pitchfix_cache(
            units.get('pitchfix'), self.pitchfix_cache_path) \
            if self.pitchfix_cache_path else {}
        self.pitchfix_declined = False
        self.pitchfix_check_pending = bool(
            self.connected and 'pitchfix' in units)
        self.morph_preset_dirty = set()
        if backend.kind == 'offline':
            for ch in range(len(self.inputs)):
                self.sweet_now[ch] = ('0001', '01 Basic')

    @property
    def connected(self):
        return getattr(self.backend, 'connected', True)

    def close(self):
        if hasattr(self.backend, 'close'):
            self.backend.close()

    # ---- model helpers -------------------------------------------------

    @property
    def unit_name(self):
        return self.unit_names[self.unit_idx]

    @property
    def blocks(self):
        name = self.unit_name
        got = self._blocks.get(name)
        if got is None:
            unit = self.units[name]
            got = self._blocks[name] = urpanel.build(
                name, unit, unit_params(unit))
        if name != 'chstrip':
            return got
        if self._sweet_block is None:
            self._sweet_block = urpanel.Block(
                'sect', 'SWEET SPOT DATA', urpanel.SECT_W, 2,
                [('text', [('PRESET', SWEET_NAME, SWEET_SPEC)])])
        return [self._sweet_block] + got

    def _base_rows(self):
        base = unit_params(self.units[self.unit_name])
        if self.view != 'panel':
            return base
        by = dict(base)
        out = [(n, by[n]) for n in urpanel.order(self.blocks) if n in by]
        seen = {n for n, _ in out}
        out.extend((n, sp) for n, sp in base if n not in seen)
        return out

    @property
    def rows(self):
        """Return unit parameters ordered for the current view, with SweetSpot on chstrip."""
        base = self._base_rows()
        if self.unit_name != 'chstrip':
            return base
        return [(SWEET_NAME, SWEET_SPEC)] + base

    @property
    def names(self):
        return [n for n, _ in self.rows]

    def spec_of(self, name):
        if name == SWEET_NAME:
            return SWEET_SPEC if self.unit_name == 'chstrip' else None
        spec = getattr(self.units[self.unit_name], name, None)
        return spec if isinstance(spec, tuple) else None

    def look(self):
        """Return a name-based parameter lookup for the current unit."""
        return Look(self)

    def key_of(self, spec):
        return (self.channel, spec[P_NUM])

    def name_of(self, spec):
        for n, sp in self.rows:
            if sp is spec:
                return n
        return 'id %d' % spec[P_NUM]

    def value_of(self, spec):
        return self.cache.get(self.key_of(spec))

    def gate(self, spec):
        """Return (condition_label, is_open) for a gated parameter, or None."""
        rule = GATED.get(self.unit_name)
        if rule is None or spec[P_NUM] not in rule['ids']:
            return None
        val = self.cache.get((self.channel, rule['gate']))
        return rule['says'], None if val is None else val in rule['live']

    def gate_closed(self, name):
        """Return True if the named parameter is currently gated shut."""
        spec = getattr(self.units[self.unit_name], name, None)
        if not isinstance(spec, tuple):
            return False
        got = self.gate(spec)
        return got is not None and got[1] is False

    def regate(self, spec):
        """Re-read dependent parameters when a gate/driver control or note changes."""
        rule = GATED.get(self.unit_name)
        if rule is None:
            return
        pid = spec[P_NUM]
        if (self.unit_name == 'pitchfix' and pid in rule['ids']
                and self.cache.get((self.channel, rule['gate'])) not in rule['live']):
            gate_pid = rule['gate']
            if self.backend.kind == 'device':
                self.cache.pop((self.channel, gate_pid), None)
                rows = [(n, sp) for n, sp in self.rows if sp[P_NUM] == gate_pid]
                self.refresh(rows=rows, note=False)
            else:
                self.backend.write(gate_pid, self.channel, 0)
                self.cache[(self.channel, gate_pid)] = 0
            self.say('Scale switched to Custom')
            return
        triggers = rule.get('gates', (rule['gate'],))
        if pid not in triggers:
            return
        if (self.unit_name == 'pitchfix' and pid != rule['gate']
                and self.cache.get((self.channel, rule['gate'])) in rule['live']):
            return
        for gated_pid in rule['ids']:
            self.cache.pop((self.channel, gated_pid), None)
        rows = [(n, sp) for n, sp in self.rows if sp[P_NUM] in rule['ids']]
        self.refresh(rows=rows, note=False)
        self.say(rule.get('regate', 'Note set refreshed'))

    def derived(self, spec):
        """Return (value, source_param) if derived from another parameter, else (None, None)."""
        rule = DERIVED.get(self.model, {}).get(spec[P_NUM])
        if rule is None:
            return None, None
        src, src_ch, fn = rule
        k = self.cache.get((src_ch, src))
        if k is None:
            return None, src
        return fn(k, spec[P_MAX]), src

    def say(self, text, seconds=4.0):
        self.status = text
        self.status_until = time.time() + seconds

    # ---- cursor & holding a cell ---------------------------------------

    def here(self):
        """(name, spec) under the cursor, or (None, None)."""
        if self.cursor is None:
            return None, None
        spec = self.spec_of(self.cursor)
        return (self.cursor, spec) if spec is not None else (None, None)

    def settle_cursor(self):
        """Ensure cursor points to a valid parameter name."""
        names = self.names
        if not names:
            self.cursor = None
        elif self.cursor not in names:
            self.cursor = names[0]

    def cell(self, name):
        for c in self.cells:
            if c.name == name:
                return c
        return None

    def move2d(self, dx, dy):
        """Move cursor to the nearest cell in the given 2D direction."""
        cur = self.cell(self.cursor)
        if cur is None:
            if self.cells:
                self.cursor = self.cells[0].name
            return
        if dx:
            ahead = [c for c in self.cells
                     if (c.x - cur.x) * dx > 0 and c.name != cur.name]
            overlap = [c for c in ahead
                       if c.y < cur.y + cur.h and c.y + c.h > cur.y]
            key = lambda c: (abs(c.x - cur.x), abs(c.y - cur.y))
        else:
            ahead = [c for c in self.cells
                     if (c.y - cur.y) * dy > 0 and c.name != cur.name]
            overlap = [c for c in ahead
                       if c.x < cur.x + cur.w and c.x + c.w > cur.x]
            key = lambda c: (abs(c.y - cur.y), abs(c.x - cur.x))
        pool = overlap or ahead
        if pool:
            self.cursor = min(pool, key=key).name

    def move_list(self, delta):
        """Move cursor vertically in the table view."""
        names = self.names
        if not names:
            return
        i = names.index(self.cursor) if self.cursor in names else 0
        self.cursor = names[max(0, min(len(names) - 1, i + delta))]

    def step(self, dx, dy):
        """Move cursor one step in the active view."""
        if self.view == 'panel':
            self.move2d(dx, dy)
        elif dy:
            self.move_list(dy)

    def special(self, which):
        """Set current or held control to its default, minimum, or maximum."""
        name, spec = self.here()
        if spec is None:
            return
        target = spec[which]
        if target is None:
            self.say('%s has no default in the table' % name)
            return
        if self.held is not None:
            self.turn_to(target)
        else:
            self.write(spec, target)

    def grab(self):
        name, spec = self.here()
        if spec is None:
            return
        why = self.refuses(spec)
        if why is not None:
            self.say(why)
            return
        val = self.value_of(spec)
        if val is None:
            val = spec[P_DEF] if spec[P_DEF] is not None else spec[P_MIN]
        self.held = {'name': name, 'spec': spec, 'value': val, 'was': val}

    def turn(self, delta):
        """Adjust held control by delta and write immediately."""
        if self.held is None:
            return
        spec = self.held['spec']
        nxt = max(spec[P_MIN], min(spec[P_MAX], self.held['value'] + delta))
        if nxt == self.held['value']:
            return
        prev = self.held['value']
        self.held['value'] = nxt
        self.write(spec, nxt)
        if self.pending is not None:
            self.held['value'] = prev

    def turn_to(self, value):
        if self.held is None:
            return
        spec = self.held['spec']
        nxt = max(spec[P_MIN], min(spec[P_MAX], value))
        if nxt == self.held['value']:
            return
        prev = self.held['value']
        self.held['value'] = nxt
        self.write(spec, nxt)
        if self.pending is not None:
            self.held['value'] = prev

    def release(self, send):
        """Release held control; restore initial value if send is False."""
        if self.held is None:
            return
        held, self.held = self.held, None
        if not send and held['value'] != held['was']:
            self.write(held['spec'], held['was'])
            self.say('%s restored to %s' % (held['name'], held['was']))
            return
        if held['value'] == held['was']:
            return
        self.say('%s = %d' % (held['name'], held['value']))

    def refuses(self, spec):
        """Return refusal reason if spec cannot be edited, else None."""
        if spec[P_NUM] == SWEET_ID:
            return (None if self.backend.kind == 'device' else
                    'Unavailable in offline mode')
        _, src = self.derived(spec)
        if src is not None:
            return 'Derived from id %d (read-only)' % src
        why = HARDWARE.get(self.model, {}).get(spec[P_NUM])
        if why is not None:
            return why
        shut = self.gate(spec)
        if shut is not None and shut[1] is False:
            rule = GATED.get(self.unit_name) or {}
            if not rule.get('refuse', True):
                return None
            return 'Locked unless %s (%s)' % (
                shut[0], GATED[self.unit_name]['why'])
        return None

    # ---- device I/O & Sweet Spot Data ----------------------------------

    def ur(self):
        return getattr(self.backend, 'ur', None)

    def refresh(self, rows=None, note=True):
        """Refresh hardware parameters for the current unit and SweetSpot preset state."""
        rows = self.rows if rows is None else rows
        real_rows = [r for r in rows if r[1][P_NUM] >= 0]
        wants = [(self.channel, s[P_NUM]) for _, s in real_rows]
        for _, s in real_rows:
            rule = DERIVED.get(self.model, {}).get(s[P_NUM])
            if rule and (rule[1], rule[0]) not in wants:
                wants.append((rule[1], rule[0]))
        slot_ch = self.input_idx
        for pid in FX_SLOTS.get(self.model, {}):
            if (slot_ch, pid) not in wants:
                wants.append((slot_ch, pid))
        if wants:
            got = self.backend.read(wants)
            self.cache.update(got)
            missing = [k for k, v in got.items() if v is None]
            if note:
                if missing and self.backend.kind == 'device':
                    self.say(f'read {len(got) - len(missing)}/{len(got)}, '
                             f'{len(missing)} timed out')
                else:
                    self.say(f'read {len(got)} values')
        if self.unit_name in ('chstrip', 'morphing'):
            self.sweet_read()

    def write(self, spec, value, confirmed=False):
        """Write parameter value, enforcing refusal, slot, and 1-Knob confirmation guards."""
        if spec[P_NUM] == SWEET_ID:
            self.say('Press enter to pick a preset')
            return
        why = self.refuses(spec)
        if why is not None:
            self.say(why)
            return
        low, high = spec[P_MIN], spec[P_MAX]
        value = max(low, min(high, value))
        key = self.key_of(spec)
        if self.cache.get(key) == value:
            return
        guard = self.oneknob_guard(spec, value) or self.slot_guard(spec)
        if guard is not None and not confirmed:
            self.pending = (spec, value, time.time() + 10.0)
            self.pending_guard = guard
            self.say(f'press y to send {self.name_of(spec)} -> {value}, '
                     f'anything else cancels - {guard[0]}', seconds=10.0)
            return
        self.backend.write(spec[P_NUM], self.channel, value)
        self.cache[key] = value
        self.dirty[key] = time.time()
        if self.morphing():
            self.morph_preset_dirty.add(self.input_idx)
            self._audition_snapshot(self.input_idx, self.snap_idx)
        elif self.unit_name in FX_UNITS.get(self.model, ()):
            self.fx_written[self.unit_name] = \
                self.fx_written.get(self.unit_name, 0) + 1
        elif spec[P_NUM] in FX_SLOTS.get(self.model, {}):
            self.forget_fx()
        if spec[P_NUM] in RECOMPUTES.get(self.unit_name, {}):
            if not (self.unit_name == 'mbcomp' and spec[P_NUM] == 326
                    and self.cache.get((self.channel, 325)) != 1):
                self.recompute_at = time.time()
                self.recompute_why = RECOMPUTES[self.unit_name][spec[P_NUM]]
        self.regate(spec)
        if (self.unit_name == 'pitchfix'
                and self.settings.get('pitchfix_cache')):
            self.snapshot_pitchfix_cache()

    def oneknob_guard(self, spec, value):
        """Return (short_warning, full_warning) if enabling 1-Knob discards band edits."""
        if self.unit_name != 'mbcomp' or spec[P_NUM] != 325 or value != 1:
            return None
        if self.cache.get(self.key_of(spec)) == 1:
            return None
        moved = [pid for pid in sorted(self.ONEKNOB_COST)
                 if (self.channel, pid) in self.opened
                 and self.cache.get((self.channel, pid))
                 != self.opened[(self.channel, pid)]]
        if not moved:
            return None
        return ('1-Knob discards %d band value(s) you have changed'
                % len(moved),
                'Enabling 1-Knob overwrites per-band THRESHOLD, RATIO and '
                'GAIN from AMOUNT; disabling it does not restore them.')

    def sweet_read(self, timeout=1.5):
        """Read the active Sweet Spot preset code and name per input via bulk dump."""
        if self.backend.kind != 'device' or not self.connected:
            return
        try:
            payload = urbulk.request_dump(self.ur(), timeout)
        except (TimeoutError, ValueError, *urproto.MIDI_ERRORS):
            return
        try:
            codes, names = urbulk.morphing_record(payload)
        except ValueError:
            return
        for ch in range(len(self.inputs)):
            self.sweet_now[ch] = (codes[ch], names[ch])
            idx = urbulk.preset_index(codes[ch])
            if idx is None:
                self.cache.pop((ch, SWEET_ID), None)
            else:
                self.cache[(ch, SWEET_ID)] = idx

    def chstrip_inputs(self):
        """Return input indices that currently have Ch.Strip loaded."""
        return [inp for inp in range(len(self.inputs))
                if 'chstrip' in self.loaded_units(inp)]

    def user_preset(self, code):
        """Return saved user preset dict matching `code`, or None."""
        for entry in self.user_presets:
            if entry['code'] == code:
                return entry
        return None

    def sweet_label(self, inp):
        """Return active (code, name) tuple for input `inp`."""
        return self.sweet_now.get(inp, (None, None))

    def read_morph_snapshots(self, inp, timeout=2.0):
        """Populate cache for all 9 snapshots (ids 83..99) on input `inp`."""
        if self.backend.kind == 'device' and self.connected:
            try:
                payload = urbulk.request_dump(self.ur(), timeout)
                codes, names = urbulk.morphing_record(payload)
                for ch in range(len(self.inputs)):
                    self.sweet_now[ch] = (codes[ch], names[ch])
                    idx = urbulk.preset_index(codes[ch])
                    if idx is None:
                        self.cache.pop((ch, SWEET_ID), None)
                    else:
                        self.cache[(ch, SWEET_ID)] = idx
                vals = urbulk.body_values(urbulk.morphing_body(payload, inp))
                for (pid, snap), val in vals.items():
                    self.cache[(inp * SNAPSHOTS + snap, pid)] = val
                return
            except (TimeoutError, ValueError, *urproto.MIDI_ERRORS):
                pass
        wants = [(inp * SNAPSHOTS + snap, pid)
                 for snap in range(SNAPSHOTS)
                 for pid in urbulk.MORPH_IDS]
        if wants:
            self.cache.update(self.backend.read(wants))

    def current_morph_body(self, inp):
        """Return the 216-byte 9-snapshot body currently stored for `inp`."""
        if self.backend.kind == 'device':
            payload = urbulk.request_dump(self.ur(), 4.0)
            return urbulk.morphing_body(payload, inp)
        vals = {}
        for snap in range(SNAPSHOTS):
            ch = inp * SNAPSHOTS + snap
            for pid in urbulk.MORPH_IDS:
                val = self.cache.get((ch, pid))
                if val is None and hasattr(self.backend, 'values'):
                    val = self.backend.values.get((ch, pid))
                vals[(pid, snap)] = val
        return urbulk.pack_body(vals)

    def _audition_snapshot(self, inp, snap):
        """Nudge Ch.Strip Morphing (id 54) onto snapshot `snap` so live DSP updates."""
        if not self.connected or 'chstrip' not in self.loaded_units(inp):
            return
        target = max(0, min(120, int(snap) * 15))
        nudge = 1 if target == 0 else target - 1
        self.backend.write(54, inp, nudge)
        self.backend.write(54, inp, target)
        self.cache[(inp, 54)] = target

    def apply_sweet_preset(self, inp, code, name, body):
        """Write a Sweet Spot preset (factory or user) onto input `inp`."""
        if self.backend.kind == 'device':
            before = urbulk.request_dump(self.ur(), 4.0)
            payload = urbulk.set_morphing_preset(before, inp, code, name, body)
            urbulk.send_table(self.ur(), payload)
            self.ur().MIDISendSweetSpotApply(inp)
            self.sweet_undo[inp] = before
        else:
            prev_code, prev_name = self.sweet_label(inp)
            self.sweet_undo[inp] = (
                prev_code or '0001',
                prev_name or '01 Basic',
                self.current_morph_body(inp),
            )
            vals = urbulk.body_values(body)
            for (pid, snap), val in vals.items():
                self.backend.write(pid, inp * SNAPSHOTS + snap, val)
        self.sweet_now[inp] = (code, name)
        for (pid, snap), val in urbulk.body_values(body).items():
            self.cache[(inp * SNAPSHOTS + snap, pid)] = val
        idx = urbulk.preset_index(code)
        if idx is None:
            self.cache.pop((inp, SWEET_ID), None)
        else:
            self.cache[(inp, SWEET_ID)] = idx
        self.morph_preset_dirty.discard(inp)

    def sweet_load(self, index, input_idx=None):
        """Load a factory Sweet Spot preset onto an input and retain undo."""
        ch = self.input_idx if input_idx is None else input_idx
        why = self.refuses(SWEET_SPEC)
        if why is not None:
            self.say(why)
            return
        code, name = urbulk.presets()[index]
        body = urbulk.preset_body(code)
        if body is None:
            self.say('%s: no snapshot body captured yet' % name)
            return
        cur_code, _ = self.sweet_label(ch)
        if cur_code == code and self.backend.kind == 'device':
            try:
                cur_dump = urbulk.request_dump(self.ur(), 4.0)
                cur_codes, _ = urbulk.morphing_record(cur_dump)
            except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
                self.say('could not read the preset table: %s' % exc)
                return
            if cur_codes[ch] == code:
                self.cache[(ch, SWEET_ID)] = index
                self.say('%s is already loaded on %s'
                         % (name, self.inputs[ch]))
                return
        elif cur_code == code:
            self.say('%s is already loaded on %s' % (name, self.inputs[ch]))
            return
        try:
            self.apply_sweet_preset(ch, code, name, body)
        except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
            self.say('the preset write failed: %s' % exc)
            return
        self.sweet_read()
        self.refresh(note=False)
        self.say('%s loaded on %s - u puts it back'
                 % (name, self.inputs[ch]), 8.0)

    def sweet_load_user(self, code, input_idx=None):
        """Load a saved user Sweet Spot preset onto an input."""
        ch = self.input_idx if input_idx is None else input_idx
        entry = self.user_preset(code)
        if entry is None:
            self.say('user preset %s not found' % code)
            return
        try:
            self.apply_sweet_preset(ch, entry['code'], entry['name'],
                                    entry['body'])
        except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
            self.say('the preset write failed: %s' % exc)
            return
        self.sweet_read()
        self.refresh(note=False)
        self.say('%s %s loaded on %s - u puts it back'
                 % (entry['code'], entry['name'], self.inputs[ch]), 8.0)

    def create_user_preset(self, inp, name, body):
        """Create a new user preset, persist it, and load it onto `inp`."""
        clean, err = urbulk.validate_preset_name(name)
        if err is not None:
            raise ValueError(err)
        code = urbulk.next_user_code(self.user_presets)
        entry = {'code': code, 'name': clean, 'body': body}
        self.user_presets.append(entry)
        self.user_presets.sort(key=lambda e: e['code'])
        if self.user_presets_path:
            urbulk.save_user_presets(self.user_presets, self.user_presets_path)
        self.apply_sweet_preset(inp, code, clean, body)
        self.sweet_read()
        return code, clean

    def save_active_user_preset(self, inp):
        """Overwrite the active user preset's stored body from `inp`."""
        code, _ = self.sweet_label(inp)
        entry = self.user_preset(code)
        if entry is None:
            return None
        body = self.current_morph_body(inp)
        entry['body'] = body
        if self.user_presets_path:
            urbulk.save_user_presets(self.user_presets, self.user_presets_path)
        self.morph_preset_dirty.discard(inp)
        return entry['code'], entry['name']

    def rename_user_preset(self, code, new_name):
        """Rename an existing user preset and update hardware if active."""
        clean, err = urbulk.validate_preset_name(new_name)
        if err is not None:
            raise ValueError(err)
        entry = self.user_preset(code)
        if entry is None:
            raise ValueError('preset %s not found' % code)
        entry['name'] = clean
        if self.user_presets_path:
            urbulk.save_user_presets(self.user_presets, self.user_presets_path)
        for ch in range(len(self.inputs)):
            if self.sweet_label(ch)[0] == code:
                self.apply_sweet_preset(ch, code, clean, entry['body'])
        return clean

    def delete_user_preset(self, code):
        """Remove a saved user preset from disk and memory."""
        before = len(self.user_presets)
        self.user_presets = [e for e in self.user_presets if e['code'] != code]
        if len(self.user_presets) != before and self.user_presets_path:
            urbulk.save_user_presets(self.user_presets, self.user_presets_path)

    def sweet_revert(self):
        """Restore the preset captured before the last preset load on this input."""
        ch = self.input_idx
        before = self.sweet_undo.get(ch)
        if before is None:
            self.say('no preset change to put back on %s'
                     % self.inputs[ch])
            return
        try:
            if self.backend.kind == 'device':
                urbulk.send_table(self.ur(), before)
                self.ur().MIDISendSweetSpotApply(ch)
            else:
                prev_code, prev_name, prev_body = before
                for (pid, snap), val in urbulk.body_values(prev_body).items():
                    self.backend.write(pid, ch * SNAPSHOTS + snap, val)
                    self.cache[(ch * SNAPSHOTS + snap, pid)] = val
                self.sweet_now[ch] = (prev_code, prev_name)
                idx = urbulk.preset_index(prev_code)
                if idx is None:
                    self.cache.pop((ch, SWEET_ID), None)
                else:
                    self.cache[(ch, SWEET_ID)] = idx
        except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
            self.say('could not put the preset back: %s' % exc)
            return
        self.sweet_undo.pop(ch, None)
        self.sweet_read()
        self.refresh(note=False)
        _, name = self.sweet_now.get(ch, ('?', '?'))
        self.say('preset back to %s' % name, 8.0)

    # ---- undo & confirmation -------------------------------------------

    def mark_opened(self):
        """Record current unit parameter values for per-parameter and per-unit undo."""
        self.opened = {}
        for _, spec in unit_params(self.units[self.unit_name]):
            key = (self.channel, spec[P_NUM])
            if self.cache.get(key) is not None:
                self.opened[key] = self.cache[key]

    def changed(self):
        """Names whose value has moved since the unit was opened."""
        out = []
        for name, spec in unit_params(self.units[self.unit_name]):
            key = (self.channel, spec[P_NUM])
            if key in self.opened and self.cache.get(key) != self.opened[key]:
                out.append(name)
        return out

    def revert_one(self):
        name, spec = self.here()
        if spec is None:
            return
        if spec[P_NUM] == SWEET_ID:
            self.sweet_revert()
            return
        was = self.opened.get((self.channel, spec[P_NUM]))
        if was is None:
            self.say('%s was not read when this unit was opened' % name)
            return
        if self.value_of(spec) == was:
            self.say('%s is already what it was' % name)
            return
        self.write(spec, was)
        self.say('%s back to %d' % (name, was))

    def revert_unit(self):
        moved = self.changed()
        if not moved:
            self.say('nothing has moved since this unit was opened')
            return
        self.ask('Revert %d change(s) on %s (%s)? [y/N]'
                 % (len(moved), self.unit_name, ', '.join(moved[:4]) +
                    ('...' if len(moved) > 4 else '')),
                 self._do_revert_unit)

    def _do_revert_unit(self):
        n = 0
        for name, spec in unit_params(self.units[self.unit_name]):
            key = (self.channel, spec[P_NUM])
            was = self.opened.get(key)
            if was is None or self.cache.get(key) == was:
                continue
            if self.refuses(spec) is not None:
                continue
            self.write(spec, was, confirmed=True)
            n += 1
        self.say('put %d value(s) back' % n)

    def ask(self, question, callback, seconds=10.0):
        self.confirm = (question, callback, time.time() + seconds)
        self.say(question, seconds)

    # ---- following the device ------------------------------------------

    def follow(self):
        """Update cache with unprompted parameter changes pushed by the device."""
        got = self.backend.drain()
        if not got:
            return
        news = []
        fx_slot_ids = FX_SLOTS.get(self.model, {})
        slot_moved = False
        for key, val in got.items():
            if key in self.dirty or val is None:
                continue
            if self.cache.get(key) != val:
                self.cache[key] = val
                news.append(key)
                if key[1] in fx_slot_ids:
                    slot_moved = True
        if slot_moved and 'pitchfix' in self.units:
            if self.pitchfix_inputs():
                self.pitchfix_check_pending = True
            else:
                self.pitchfix_declined = False
        if not news:
            return
        mine = [k for k in news if k[0] == self.channel]
        if mine:
            self.say('the device moved %d value(s) here' % len(mine), 2.0)
        else:
            self.say('the device moved %d value(s) on another input'
                     % len(news), 2.0)

    # ---- FX slot reload & menu state -----------------------------------

    def slots(self, input_idx=None):
        """Slot state for one physical input, independent of wire channel."""
        inp = self.input_idx if input_idx is None else input_idx
        out = []
        mixer = self.units.get('mixer')
        want = FX_SLOTS.get(self.model, {})
        if mixer is None or not want:
            return out
        for _, spec in unit_params(mixer):
            if spec[P_NUM] not in want:
                continue
            val = self.cache.get((inp, spec[P_NUM]))
            text = value_labels(spec[P_EXPLAIN]).get(val)
            out.append((want[spec[P_NUM]], text or '?', slot_unit(text)))
        return out

    def unit_slot(self, input_idx=None):
        """Return the FX slot name on this input holding the current unit, or None."""
        for name, _, unit in self.slots(input_idx):
            if unit == self.unit_name:
                return name
        return None

    def loaded_units(self, input_idx=None):
        """Return the set of FX unit names loaded on this input."""
        return {unit for _, _, unit in self.slots(input_idx) if unit}

    def refresh_menu_state(self):
        """Read selectors needed to label the hierarchy; never write."""
        wants = []
        for inp in range(len(self.inputs)):
            wants.extend((inp, pid) for pid in FX_SLOTS.get(self.model, {}))
        mixer = self.units.get('mixer')
        rev = getattr(mixer, 'ReverbType', None) if mixer is not None else None
        if isinstance(rev, tuple):
            wants.append((0, rev[P_NUM]))
        if mixer is not None:
            for route in streaming_routes(self.model):
                for key in ('type', 'enable'):
                    spec = getattr(mixer, route[key], None)
                    if isinstance(spec, tuple):
                        wants.append((route['selector_channel'], spec[P_NUM]))
        if wants:
            self.cache.update(self.backend.read(wants))

    def morphing(self):
        return self.unit_name == 'morphing'

    @property
    def input_idx(self):
        """Which input the unit on screen belongs to, independent of wire channel."""
        if self.morphing():
            return self.channel // SNAPSHOTS
        if self.unit_name == 'pitchfix':
            return self._input
        return self.channel

    @property
    def snap_idx(self):
        """Active Morphing snapshot index (0..8) decoded from wire channel."""
        return self.channel % SNAPSHOTS if self.morphing() else 0

    def open_context(self, unit_name, input_idx=None, snapshot=None):
        """Open one logical location and take exactly one fresh reading."""
        inp = self.input_idx if input_idx is None else input_idx
        snap = self.snapshot if snapshot is None else snapshot
        self.unit_idx = self.unit_names.index(unit_name)
        self._input = inp
        self.snapshot = snap
        if self.morphing():
            self.channel = inp * SNAPSHOTS + snap
        elif unit_name == 'pitchfix':
            # Pitch Fix has a single global DSP instance (instances=1); wire channel is 0.
            self.channel = 0
        else:
            self.channel = inp
        self.held = None
        self.cursor = None
        self.top = 0
        self.repaint = True
        if self.morphing():
            self.read_morph_snapshots(inp)
            self._audition_snapshot(inp, snap)
        self.refresh(note=False)
        self.settle_cursor()
        self.mark_opened()

    def open_unit(self, delta):
        name = self.unit_names[(self.unit_idx + delta) % len(self.unit_names)]
        self.open_context(name, self.input_idx)

    def open_input(self, delta):
        if self.morphing():
            inps = self.chstrip_inputs()
            if not inps:
                self.say('No input has Ch.Strip loaded')
                return
            if len(inps) == 1:
                self.say('Only %s has Ch.Strip loaded' % self.inputs[inps[0]])
                return
            cur = inps.index(self.input_idx) if self.input_idx in inps else 0
            nxt = inps[(cur + delta) % len(inps)]
            self.open_context('morphing', nxt, self.snap_idx)
            return
        self.open_context(self.unit_name,
                          (self.input_idx + delta) % len(self.inputs),
                          self.snapshot)

    def open_snapshot(self, delta):
        if not self.morphing():
            self.say('Snapshots apply to Morphing only')
            return
        self.open_context('morphing', self.input_idx,
                          (self.snap_idx + delta) % SNAPSHOTS)

    def go(self, inp, snap):
        self.open_context(self.unit_name, inp, snap)

    def slot_guard(self, spec):
        """Return (short_warning, full_warning) if changing this FX slot discards edits."""
        slot = FX_SLOTS.get(self.model, {}).get(spec[P_NUM])
        if slot is None or not self.fx_written:
            return None
        units = ', '.join(sorted(self.fx_written))
        return ('discards %s edits' % units,
                'Changing %s discards unsaved %s edits.' % (slot, units))

    def forget_fx(self):
        """Invalidate cached FX parameter values after a slot change."""
        names = FX_UNITS.get(self.model, ())
        ids = set()
        for name in names:
            unit = self.units.get(name)
            if unit is not None:
                ids.update(sp[P_NUM] for _, sp in unit_params(unit))
        for key in [k for k in self.cache if k[1] in ids]:
            self.cache.pop(key, None)
        self.fx_written.clear()
        if self.unit_name in names:
            self.refresh(note=False)
            self.say('FX slot changed; parameters reloaded')
        else:
            self.say('FX slot changed; cache cleared')

    def settle_recompute(self):
        """Re-read the active unit after a recomputing control settles."""
        at = getattr(self, 'recompute_at', 0.0)
        if not at or time.time() - at < 0.45:
            return
        self.recompute_at = 0.0
        for _, spec in self.rows:
            self.cache.pop((self.channel, spec[P_NUM]), None)
        self.refresh(note=False)
        self.say('%s - the unit was re-read'
                 % getattr(self, 'recompute_why', 'the device recomputed'), 3)

    def verify_dirty(self):
        """Re-read recently written parameters to confirm hardware state."""
        now = time.time()
        ripe = [k for k, t in self.dirty.items() if now - t > 0.45]
        if not ripe:
            return
        for k in ripe:
            self.dirty.pop(k, None)
        got = self.backend.read(ripe, timeout=0.6) \
            if self.backend.kind == 'device' else self.backend.read(ripe)
        disagreed = []
        for key, val in got.items():
            if val is None:
                continue
            if self.cache.get(key) != val:
                disagreed.append(key)
            self.cache[key] = val
        if disagreed:
            self.say(f'device disagreed on {len(disagreed)} write(s) - '
                     f'showing what it reports')

    # ---- Pitch Fix cache & settings ------------------------------------

    def save_settings(self):
        if self.settings_path:
            update_settings({
                'pitchfix_cache': self.settings.get('pitchfix_cache', False),
                'pitchfix_prompt': self.settings.get('pitchfix_prompt', 'ask'),
                'fx_wheel_natural': self.settings.get('fx_wheel_natural', True),
            }, self.settings_path)

    def set_pitchfix_cache_enabled(self, enabled):
        self.settings['pitchfix_cache'] = bool(enabled)
        self.save_settings()
        if enabled and self.connected and 'pitchfix' in self.units:
            if self.pitchfix_inputs(ensure=True):
                hw = self.pitchfix_hw_values()
                if hw is not None and not self._is_pitchfix_default(hw):
                    self._store_pitchfix_cache(hw)
                    return 'captured'
        return None

    def toggle_pitchfix_prompt(self):
        cur = self.settings.get('pitchfix_prompt', 'ask')
        self.settings['pitchfix_prompt'] = 'auto' if cur == 'ask' else 'ask'
        self.save_settings()

    def toggle_fx_wheel_natural(self):
        new_val = not bool(self.settings.get('fx_wheel_natural', True))
        self.settings['fx_wheel_natural'] = new_val
        self.save_settings()
        return new_val

    def pitchfix_inputs(self, ensure=False):
        """Return input indices currently holding Pitch Fix in an FX slot."""
        if ensure:
            want_slots = FX_SLOTS.get(self.model, {})
            missing = [
                (inp, pid)
                for inp in range(len(self.inputs))
                for pid in want_slots
                if (inp, pid) not in self.cache
            ]
            if missing:
                self.refresh_menu_state()
        return [inp for inp in range(len(self.inputs))
                if 'pitchfix' in self.loaded_units(inp)]

    def pitchfix_hw_values(self):
        """Read all Pitch Fix hardware parameters on wire channel 0."""
        unit = self.units.get('pitchfix')
        if unit is None or not self.connected:
            return None
        params = unit_params(unit)
        wants = [(0, sp[P_NUM]) for _, sp in params]
        got = self.backend.read(wants)
        self.cache.update(got)
        out = {}
        for name, sp in params:
            val = got.get((0, sp[P_NUM]))
            if val is None:
                return None
            out[name] = val
        return out

    def _is_pitchfix_default(self, vals):
        unit = self.units.get('pitchfix')
        if unit is None or not vals:
            return False
        for name, sp in unit_params(unit):
            if vals.get(name, sp[P_DEF]) != sp[P_DEF]:
                return False
        return True

    def _store_pitchfix_cache(self, vals):
        self.pitchfix_cache = dict(vals)
        if self.pitchfix_cache_path:
            save_pitchfix_cache(self.pitchfix_cache, self.pitchfix_cache_path)

    def snapshot_pitchfix_cache(self):
        """Record current cached/hardware Pitch Fix parameters to local cache."""
        unit = self.units.get('pitchfix')
        if unit is None or not self.settings.get('pitchfix_cache'):
            return False
        params = unit_params(unit)
        missing = [(0, sp[P_NUM]) for _, sp in params
                   if self.cache.get((0, sp[P_NUM])) is None]
        if missing and self.connected:
            self.cache.update(self.backend.read(missing))
        out = {}
        for name, sp in params:
            val = self.cache.get((0, sp[P_NUM]))
            if val is None:
                return False
            out[name] = val
        self._store_pitchfix_cache(out)
        return True

    def pitchfix_diff(self, vals=None):
        """Return cached (name, value) pairs that differ from firmware defaults."""
        unit = self.units.get('pitchfix')
        data = self.pitchfix_cache if vals is None else vals
        if unit is None or not data:
            return []
        out = []
        for name, sp in unit_params(unit):
            if name in data and data[name] != sp[P_DEF]:
                out.append((name, data[name]))
        return out

    def pitchfix_cache_summary(self, limit=4):
        diffs = self.pitchfix_diff()
        if not diffs:
            return 'defaults'
        head = ', '.join('%s=%d' % (n, v) for n, v in diffs[:limit])
        if len(diffs) > limit:
            head += ' (+%d)' % (len(diffs) - limit)
        return head

    def pitchfix_needs_restore(self):
        """True if cache is enabled, active Pitch Fix lost its state, and cache has edits."""
        if not self.settings.get('pitchfix_cache') or not self.connected:
            return False
        if 'pitchfix' not in self.units:
            return False
        if not self.pitchfix_inputs(ensure=True):
            self.pitchfix_declined = False
            return False
        if self.pitchfix_declined:
            return False
        if not self.pitchfix_cache or self._is_pitchfix_default(self.pitchfix_cache):
            return False
        hw = self.pitchfix_hw_values()
        if hw is None:
            return False
        return self._is_pitchfix_default(hw)

    def restore_pitchfix_cache(self):
        """Write cached Pitch Fix parameters back to hardware wire channel 0."""
        unit = self.units.get('pitchfix')
        if unit is None or not self.connected or not self.pitchfix_cache:
            return 0
        gated_ids = (GATED.get('pitchfix') or {}).get('ids', frozenset())
        params = unit_params(unit)
        custom_scale = self.pitchfix_cache.get('Scale') == 0
        written = 0
        for write_gated in (False, True):
            if write_gated and not custom_scale:
                continue
            for name, sp in params:
                is_gated = sp[P_NUM] in gated_ids
                if is_gated != write_gated or name not in self.pitchfix_cache:
                    continue
                val = max(sp[P_MIN], min(sp[P_MAX], int(self.pitchfix_cache[name])))
                self.backend.write(sp[P_NUM], 0, val)
                self.cache[(0, sp[P_NUM])] = val
                written += 1
        if not custom_scale and gated_ids:
            for pid in gated_ids:
                self.cache.pop((0, pid), None)
            rows = [(n, sp) for n, sp in params if sp[P_NUM] in gated_ids]
            self.refresh(rows=rows, note=False)
        self.pitchfix_declined = False
        if self.unit_name == 'pitchfix':
            self.refresh(note=False)
            self.mark_opened()
        return written


def bar(value, low, high, width=BAR_W):
    if value is None or high <= low:
        return ' ' * width
    frac = (value - low) / float(high - low)
    frac = max(0.0, min(1.0, frac))
    fill = int(round(frac * width))
    return '#' * fill + '.' * (width - fill)


def save_snapshot(app, path):
    """Read every unit on every channel and save to a JSON file."""
    seen = {}
    for unit_name in app.unit_names:
        for name, spec in unit_params(app.units[unit_name]):
            seen.setdefault(spec[P_NUM], name)
    out = {}
    for channel in range(CHANNELS):
        wants = [(channel, p) for p in sorted(seen)]
        got = app.backend.read(wants)
        for (ch, par), val in got.items():
            if val is not None:
                out[f'{ch},{par}'] = val
    with open(path, 'w') as fh:
        json.dump(out, fh, indent=1, sort_keys=True)
    return len(out)
