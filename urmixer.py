#!/usr/bin/env python3
"""Terminal mixing console for Steinberg UR-C audio interfaces.

Provides real-time peak metering, fader and pan controls, mute/solo,
bus routing (MAIN and STREAMING loopback), onboard DSP effect slot assignment,
and host settings (HPF frequency, USB card configuration, PipeWire jack mode).
"""
import argparse
import curses
import locale
import subprocess
import math
import os
import queue
import re
import sys
import textwrap
import threading
from shlex import quote as shlex_quote
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import urpanel
import urproto
from urpanel import (active_first, choose, choose_menu, draw_lock_banner,
                     menu_item, short)
from urproto import MODELS, UR22C
from urengine import (STREAMING_FX, slot_instance, streaming_active,
                      streaming_menu, streaming_menu_item, streaming_route,
                      streaming_routes, streaming_state, streaming_unit)

P_NUM, P_MIN, P_MAX, P_DEF, P_EXPLAIN, P_NOTES = range(6)

SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'data', 'ur22c_params.json')

# Sample-rate gate explanations for parameters that silently ignore writes above 96 kHz.
REFUSED_WHY = {
    270: ('M.B.Comp runs at 44.1/48/88.2/96 kHz only, and the device is '
          'parked above that - change the rate, then pick it again'),
}

# Selector values gated by a maximum sample rate: {param_id: {val: (max_hz, label)}}.
RATE_LIMITED = {270: {1: (96000, 'M.B.Comp')}}


def device_sample_rate(root='/proc/asound', alsa_card=None):
    """Return the active PCM sample rate in Hz for the UR-C, or None when idle."""
    try:
        cards = sorted(os.listdir(root))
    except OSError:
        return None
    if alsa_card is not None:
        preferred = 'card%s' % alsa_card
        if preferred in cards:
            cards = [preferred] + [c for c in cards if c != preferred]
    for card in cards:
        path = os.path.join(root, card, 'stream0')
        try:
            with open(path) as fh:
                text = fh.read()
        except OSError:
            continue
        if 'Steinberg UR' not in text.split('\n')[0]:
            continue
        best = None
        for line in text.split('\n'):
            found = re.search(r'Momentary freq\s*=\s*(\d+)\s*Hz', line)
            if found:
                best = max(best or 0, int(found.group(1)))
        return best
    return None


STRIP_W = 11            # columns per channel strip
GUTTER = 9              # columns of row labels down the left
MIX_W = 13              # cells in the MIX crossfader readout
FADER_MIN_H = 6
MIN_W = GUTTER + 2 * STRIP_W + 5   # 2 strips + gutter + scroll indicator (36)
MIN_H = 16                         # 3 header + 2 names + 1 row + gap + fader(6) + 3 footer
SETTLE = 0.45           # seconds of stillness before a write is verified
REFRESH_EVERY = 4.0     # seconds between background parameter re-reads
# Peak meter limits (dBFS: clipping ceiling at 0.0 dBFS, noise floor at -60.0 dBFS).
METER_TOP, METER_FLOOR = 0.0, -60.0
METER_OVER = -0.2      # At or above this threshold, top cell displays 'OVR'


# ---------------------------------------------------------------- value maps

# Fader step-to-dB piecewise taper:
#   1..13:   2.0 dB/step  (step 1 = -74 dB, step 13 = -50 dB)
#   13..43:  1.0 dB/step  (step 43 = -20 dB)
#   43..63:  0.5 dB/step  (step 63 = -10 dB)
#   63..127: 0.25 dB/step (step 103 = 0 dB, step 127 = +6 dB)
VOL_LEGS = [(1, -74.0), (13, -50.0), (43, -20.0), (63, -10.0), (127, 6.0)]


def vol_db(v):
    """Fader step -> dB, from the measured taper above."""
    if v is None:
        return None
    if v <= 0:
        return float('-inf')
    v = min(v, 127)
    for (v0, d0), (v1, d1) in zip(VOL_LEGS, VOL_LEGS[1:]):
        if v <= v1:
            return d0 + (v - v0) * (d1 - d0) / (v1 - v0)
    return VOL_LEGS[-1][1]


def fmt_db(v):
    d = vol_db(v)
    if d is None:
        return '  ?  '
    if d == float('-inf'):
        return ' -∞  '
    return '%+5.1f' % d


REV_TIME_ANCHORS = [(0, 0.289), (23, 2.51), (69, 29.0)]


def fmt_rev_time(v):
    """Interpolate reverb-time step into seconds along log-time anchors."""
    if v is None:
        return '?'
    for (lo, lo_s), (hi, hi_s) in zip(REV_TIME_ANCHORS, REV_TIME_ANCHORS[1:]):
        if lo <= v <= hi:
            f = (v - lo) / float(hi - lo)
            secs = math.exp(math.log(lo_s) + f * (math.log(hi_s) - math.log(lo_s)))
            return '%.2fs' % secs if secs < 10 else '%.1fs' % secs
    return str(v)


def fmt_pan(v):
    if v is None:
        return ' ? '
    if v == 0:
        return ' C '
    return ('L%d' % -v if v < 0 else 'R%d' % v).rjust(3)


def labels_of(spec):
    '''"0:off; 1:on" -> {0: 'off', 1: 'on'}'''
    out = {}
    if not spec or not spec[P_EXPLAIN]:
        return out
    for part in spec[P_EXPLAIN].split(';'):
        key, _, val = part.partition(':')
        key, val = key.strip(), val.strip()
        # "0:0:No Effect" appears in the table; take the last colon group
        if ':' in val:
            val = val.split(':')[-1].strip()
        try:
            out[int(key)] = val
        except ValueError:
            pass
    return out


# --------------------------------------------------------------- the surface

class Bus:
    """One mix bus (MAIN monitor bus or STREAMING loopback bus)."""

    def __init__(self, key, label, prefix, meter, knob=(), input_pan=True,
                 note=''):
        self.key, self.label, self.prefix, self.meter = key, label, prefix, meter
        self.knob, self.input_pan, self.note = knob, input_pan, note

    def knob_owned(self, strip):
        """Whether this strip's level is governed by the physical MIX crossfader."""
        return strip.stem in self.knob

    def pan_offered(self, strip):
        """Check whether this mix offers pan for this strip.

        On the UR22C, input strips (Input 1 and Input 2) pan only on the STREAMING mix;
        on the MAIN monitor mix they are summed to centre. DAW, Music and Voice pan on both mixes.
        """
        return self.input_pan or not strip.is_input


# Buses: MAIN (monitor bus) and STREAMING (loopback mix).
BUSES = [
    Bus('mon', 'MAIN', 'Monitor', (10, 11), knob=('Input', 'DAW'),
        input_pan=False,
        note='what you hear; INPUT and DAW here are the front-panel MIX knob'),
    Bus('stream', 'STREAMING', 'Streaming', (52, 53),
        note='what goes back to the computer as the UR22C Streaming input'),
]


class Strip:
    """One mixer channel strip representing a physical input or playback route."""

    def __init__(self, key, label, stem, channels, is_input=False, meter=None,
                 fx_only=False):
        self.key, self.label, self.stem = key, label, stem
        self.channels, self.is_input, self.meter = channels, is_input, meter
        self.fx_only = fx_only


# Channel strips: physical inputs, playback buses (DAW, Music, Voice), and REV-X return.
# Meter slots: Input 1/2 (0, 1), DAW (6, 7), Music (54, 55), Voice (56, 57), REV-X (30, 31).
STRIPS = [
    Strip('in1', 'INPUT 1', 'Input', [0], is_input=True, meter=(0,)),
    Strip('in2', 'INPUT 2', 'Input', [1], is_input=True, meter=(1,)),
    Strip('daw', 'DAW', 'DAW', [0], meter=(6, 7)),
    Strip('mus', 'MUSIC', 'Music', [0], meter=(54, 55)),
    Strip('voi', 'VOICE', 'Music', [1], meter=(56, 57)),
    Strip('rev', 'REV-X', 'Reverb', [0], meter=(30, 31)),
]
MAIN_FX_STRIP = Strip('mainfx', 'MASTER', 'MainFX', [0], fx_only=True)
FX_STRIPS = STRIPS + [MAIN_FX_STRIP]


# --------------------------------------------------------------- backends
from urengine import OfflineBackend as _Offline, DeviceBackend as _Device
from urengine import card_configuration


class OfflineBackend(_Offline):
    def meters(self):
        return None

    def request_meters(self):
        pass


class DeviceBackend(_Device):
    def meters(self):
        ur = self.ur
        if not self.connected or ur is None:
            return None
        if not ur.meters or time.time() - ur.meters_at > 1.5:
            return None
        return ur.meters

    def request_meters(self):
        """Enable 50 ms peak meter streaming from the device."""
        ur = self.ur
        if not self.connected or ur is None:
            return
        try:
            ur.MIDISendRequestMeters(period_ms=50, seconds=127)
        except urproto.MIDI_ERRORS:
            self.disconnect()


class Reader(threading.Thread):
    """Background worker thread for non-blocking parameter polling."""

    def __init__(self, backend, wants):
        threading.Thread.__init__(self, daemon=True)
        self.backend, self.wants = backend, wants
        self.trigger = threading.Event()
        self.out = queue.Queue()
        self.stopping = False

    def run(self):
        while not self.stopping:
            self.trigger.wait()
            self.trigger.clear()
            if self.stopping:
                return
            try:
                self.out.put(self.backend.read(self.wants))
            except urproto.MIDI_ERRORS:
                pass


# ------------------------------------------------------------------- model

def _streaming_pool_unavailable(mx, spec, channel):
    """Return {val: why} when a STREAMING slot-3 family has exhausted its DSP instances."""
    if channel is None:
        return {}
    model = getattr(mx, 'model', 'ur22c')
    values = getattr(mx, 'values', {})
    unit = getattr(mx, 'unit', None)
    if unit is None:
        return {}
    routes = streaming_routes(model)
    pid = spec[P_NUM]
    target = None
    for r in routes:
        r_spec = getattr(unit, r['type'], None)
        if (r['selector_channel'] == channel and isinstance(r_spec, tuple)
                and r_spec[P_NUM] == pid):
            target = r
            break
    if target is None or 'sets' not in target or 'instance' not in target:
        return {}
    if values.get((channel, pid)) not in (None, 0):
        return {}
    family = [r for r in routes if r.get('instance') == target['instance']]
    if len(family) <= target['sets']:
        return {}
    used_by = []
    for r in family:
        if r['selector_channel'] == channel:
            continue
        r_spec = getattr(unit, r['type'], None)
        if (isinstance(r_spec, tuple)
                and values.get((r['selector_channel'], r_spec[P_NUM])) not in (None, 0)):
            used_by.append(r['label'])
    if len(used_by) < target['sets']:
        return {}
    why = ('all %d Ducker DSP instances are in use (%s) — turn one off first'
           % (target['sets'], ', '.join(used_by)))
    return {v: why for v in range(spec[P_MIN], spec[P_MAX] + 1) if v != 0}


def _refusal_reason(mx, channel, param):
    """Return a clear explanation when hardware silently rejects a parameter write."""
    why = REFUSED_WHY.get(param)
    if why:
        return why
    unit = getattr(mx, 'unit', None)
    if unit is not None:
        for name in vars(unit):
            spec = getattr(unit, name)
            if (isinstance(spec, tuple) and len(spec) == 6
                    and spec[P_NUM] == param):
                pool_why = _streaming_pool_unavailable(mx, spec, channel)
                if pool_why:
                    return next(iter(pool_why.values()))
                break
    if param == 267:
        return ('Ducker has only 2 hardware DSP instances across DAW / '
                'Music / Voice — turn one off on another strip first')
    if param in (182, 183):
        values = getattr(mx, 'values', {})
        if values.get((INPUT_CHANNELS[0], 0)) == 1:
            return ('only Ch.Strip runs on stereo-linked inputs (unlink to '
                    'use amps or Pitch Fix)')
        return ('DSP effect slot/resource limit reached — free another FX '
                'slot first')
    if param == 264:
        return ('STREAMING slot 3 DSP resource limit reached — free another '
                'effect first')
    return None


class Mixer:
    def __init__(self, backend, model, mixer_unit, demo_meters=False):
        self.backend, self.model, self.unit = backend, model, mixer_unit
        self.bus = 0
        self.sel = 0
        self.col0 = 0
        self.row = 0               # cursor down the grid; see ROWS
        self.adjust = None         # key of the row being dialled, or None
        self.hits = []             # (y0, y1, x0, x1, target) from last draw()
        self.last_click = None
        self.values = {}
        self.pending = {}          # (ch, param) -> (wanted, t_last_write)
        self.msg, self.msg_until = '', 0.0
        self.rate = None
        self.rate_at = 0.0
        self.usb_cfg = None
        self.usb_cfg_at = 0.0
        self._owner = None         # see strip_owner()
        self.refused = set()
        self.demo_meters = demo_meters
        self.tick = 0
        self.last_key = 0.0
        self.wants = self._wants()
        self.reader = Reader(backend, self.wants)
        self.reader.start()
        self.last_read = 0.0
        self._last_probe = 0.0

    @property
    def connected(self):
        return getattr(self.backend, 'connected', True)

    def close(self):
        self.reader.stopping = True
        self.reader.trigger.set()
        if self.reader.is_alive():
            self.reader.join(0.5)
        if hasattr(self.backend, 'close'):
            self.backend.close()

    # -- parameter plumbing -------------------------------------------------

    def spec(self, name):
        return getattr(self.unit, name, None)

    def bus_spec(self, strip, control):
        return self.spec(BUSES[self.bus].prefix + strip.stem + control)

    def strip_owner(self):
        """Return cached {(parameter_id, channel): strip} ownership map."""
        if self._owner is None:
            out = {}
            for bus in BUSES:
                for strip in STRIPS:
                    for control in ('Volume', 'Mute', 'Solo', 'Pan'):
                        spec = self.spec(bus.prefix + strip.stem + control)
                        if not spec:
                            continue
                        for ch in strip.channels:
                            key = (spec[P_NUM], ch)
                            if key in out and out[key] is not strip:
                                raise AssertionError(
                                    'id %d ch %d claimed by %s and %s'
                                    % (spec[P_NUM], ch, out[key].label,
                                       strip.label))
                            out[key] = strip
            self._owner = out
        return self._owner

    def _wants(self):
        want = set()
        for bus in BUSES:
            for strip in STRIPS:
                for control in ('Mute', 'Volume', 'Pan', 'Solo'):
                    spec = self.spec(bus.prefix + strip.stem + control)
                    if spec:
                        for ch in strip.channels:
                            want.add((ch, spec[P_NUM]))
        for name in ('LineInputLevel', 'InputStereo', 'InputInvertPhase',
                     'InputHPF', 'HPFSetting', 'InputReverbSend',
                     'InputFX1Enabled', 'InputFX1Type',
                     'InputFX2Enabled', 'InputFX2Type', 'InputFXRec'):
            spec = self.spec(name)
            if spec:
                want.update(((0, spec[P_NUM]), (1, spec[P_NUM])))
        for route in streaming_routes(self.model):
            for key in ('type', 'enable'):
                spec = self.spec(route[key])
                if spec:
                    want.add((route['selector_channel'], spec[P_NUM]))
            name = route.get('instance')
            spec = self.spec(name) if name else None
            if spec:
                want.add((route['selector_channel'], spec[P_NUM]))
        for name in ('ReverbType', 'ReverbTime', 'ReverbOutput',
                     'MonitorSource', 'MixBalance', 'PhantomPower'):
            spec = self.spec(name)
            if spec:
                want.add((0, spec[P_NUM]))
        return sorted(want)

    def get(self, spec, channel=0):
        if not spec:
            return None
        key = (channel, spec[P_NUM])
        if key in self.pending:
            return self.pending[key][0]
        return self.values.get(key)

    def knob_drawn(self, stem, high=127):
        """Compute virtual MAIN fader level for Input/DAW from MixBalance (-63..63)."""
        k = self.get(self.spec('MixBalance'), 0)
        if k is None or stem not in ('Input', 'DAW'):
            return None
        lo, hi = -63, 63
        if stem == 'Input':
            k = -k
        return int(round(high * (k - lo) / float(hi - lo)))

    def route(self, name):
        """Resolve a bus routing parameter (ReverbOutput / MonitorSource) to (raw_val, Bus)."""
        spec = self.spec(name)
        value = self.get(spec, 0)
        if value is None:
            return None, None
        label = (labels_of(spec).get(value) or '').upper()
        return value, next((b for b in BUSES if b.label.upper() == label), None)

    def route_toggle(self, name):
        """Step a routing id to the next position its own labels name."""
        spec = self.spec(name)
        if spec is None:
            self.say('not available on this model')
            return
        positions = sorted(labels_of(spec))
        if len(positions) < 2:
            self.say('only one position is documented for that on this model')
            return
        cur = self.get(spec, 0)
        i = positions.index(cur) + 1 if cur in positions else 0
        self.put(spec, [0], positions[i % len(positions)])

    def phantom(self):
        """Return rear-panel +48V phantom power switch state (True, False, or None)."""
        spec = self.spec('PhantomPower')
        if spec is None:
            return None
        for ch in (0, 1):
            val = self.get(spec, ch)
            if val is not None:
                return bool(val)
        return None

    def linked(self):
        """True when Input 1 and Input 2 are stereo linked (InputStereo == 1)."""
        spec = self.spec('InputStereo')
        return bool(spec and self.get(spec, INPUT_CHANNELS[0]) == 1)

    def linked_mismatch(self, spec, channels):
        """True when a linked pair is not holding the same value."""
        if not spec or len(channels) < 2:
            return False
        seen = {self.get(spec, ch) for ch in channels}
        return len(seen) > 1

    def put(self, spec, channels, value):
        if not spec:
            self.say('not available on this model')
            return
        why = self.strip_silent(self.silent_check_strip(spec, channels))
        if why:
            self.say(why, 4.0)
            return
        value = max(spec[P_MIN], min(spec[P_MAX], value))
        now = time.time()
        for ch in channels:
            self.backend.write(spec[P_NUM], ch, value)
            self.pending[(ch, spec[P_NUM])] = (value, now)
        self.last_key = now

    def silent_check_strip(self, spec, channels):
        """Return the Strip owning (spec, channels[0]), or None."""
        if not spec or not channels:
            return None
        return self.strip_owner().get((spec[P_NUM], channels[0]))

    def bump(self, spec, channels, delta):
        cur = self.get(spec, channels[0])
        if cur is None:
            cur = spec[P_DEF] if spec and spec[P_DEF] is not None else 0
        self.put(spec, channels, cur + delta)

    # -- background traffic -------------------------------------------------

    def _ingest_pushes(self):
        """Copy unsolicited parameter changes pushed by the device into values."""
        ur = getattr(self.backend, 'ur', None)
        if ur is None:
            return
        for key, val in list(ur.received_params.items()):
            if key not in self.pending:
                self.values[key] = val

    def poll(self):
        now = time.time()
        if self.backend.kind == 'device' and now - self._last_probe > 1.0:
            self._last_probe = now
            if self.connected:
                if hasattr(self.backend, 'check_alive') and not self.backend.check_alive():
                    self.pending.clear()
                    self.say('Hardware disconnected - controls locked', 4.0)
            else:
                if hasattr(self.backend, 'check_reconnect') and self.backend.check_reconnect():
                    self.values.clear()
                    self.pending.clear()
                    self.refused.clear()
                    self.usb_cfg_at = 0.0
                    self.rate_at = 0.0
                    self.last_read = now
                    if hasattr(self.backend, 'request_meters'):
                        self.backend.request_meters()
                    self.reader.trigger.set()
                    info = getattr(self.backend, 'card_info', None) or {}
                    label = info.get('name', self.model.upper())
                    if info.get('index') is not None:
                        label += ' (#%d)' % info['index']
                    self.say('%s connected - reading hardware data' % label, 4.0)

        if not self.connected:
            return

        try:
            while True:
                got = self.reader.out.get_nowait()
                for key, val in got.items():
                    if val is not None:
                        self.values[key] = val
                for key in list(self.pending):
                    wanted, sent = self.pending[key]
                    if now - sent > SETTLE and got.get(key) == wanted:
                        del self.pending[key]
        except queue.Empty:
            pass
        self._ingest_pushes()
        stale = [k for k, (_, sent) in self.pending.items()
                 if now - sent > SETTLE * 6]
        for key in stale:
            del self.pending[key]
        self._report_refused(stale)
        due = now - self.last_read > REFRESH_EVERY
        if self.backend.kind == 'device' and now - self.rate_at > REFRESH_EVERY:
            self.rate_at = now
            info = getattr(self.backend, 'card_info', None) or {}
            self.rate = device_sample_rate(alsa_card=info.get('alsa_card'))
            if self.rate is not None:
                for param, limits in RATE_LIMITED.items():
                    if all(self.rate <= c for c, _ in limits.values()):
                        self.refused.discard(param)
        settling = any(now - sent > SETTLE for _, sent in self.pending.values())
        if (due or settling) and not self.reader.trigger.is_set():
            self.last_read = now
            self.reader.trigger.set()

    def compat_mode(self):
        """Return True when the card is on USB Configuration 1 (compatibility mode)."""
        now = time.time()
        if now - self.usb_cfg_at > 2.0:
            info = getattr(self.backend, 'card_info', None) or {}
            usb_port = info.get('usb_port')
            self.usb_cfg = card_configuration(usb_port) if usb_port else card_configuration()
            self.usb_cfg_at = now
        return self.usb_cfg == 1

    def strip_silent(self, strip):
        """Return a warning if strip has no host audio path in the current USB config."""
        if strip is None or strip.stem != 'Music' or not self.compat_mode():
            return None
        return ('%s is silent in compatibility mode: one output pair, and '
                'it arrives as DAW. Card mode is on S' % strip.label)

    def unavailable(self, spec, channel=None):
        """Return {value: reason} for selector options unavailable on hardware."""
        if not spec or self.backend.kind != 'device':
            return {}
        out = {}
        limits = RATE_LIMITED.get(spec[P_NUM])
        if limits:
            for value, (ceiling, what) in limits.items():
                if self.rate is not None and self.rate > ceiling:
                    out[value] = ('%s needs %g kHz or less; the device is '
                                  'running at %g kHz' % (what, ceiling / 1000.0,
                                                         self.rate / 1000.0))
                elif self.rate is None and spec[P_NUM] in self.refused:
                    out[value] = ('%s was refused - it runs at %g kHz and '
                                  'under, and the rate cannot be read while '
                                  'the device is idle'
                                  % (what, ceiling / 1000.0))
        if spec[P_NUM] in (182, 183):
            values = getattr(self, 'values', {})
            if values.get((INPUT_CHANNELS[0], 0)) == 1:
                why = ('not available while Input 1 + 2 are stereo linked '
                       '(only Ch.Strip runs on a linked pair)')
                for val in LINK_EVICTS:
                    out[val] = why
        out.update(_streaming_pool_unavailable(self, spec, channel))
        return out

    def param_label(self, param):
        """The mixer table's name for a parameter id, for messages."""
        for name in vars(self.unit):
            spec = getattr(self.unit, name)
            if isinstance(spec, tuple) and len(spec) == 6 \
                    and spec[P_NUM] == param:
                return name
        return 'id %d' % param

    def _report_refused(self, stale):
        """Report unconfirmed writes that were ignored by the device."""
        if not stale or self.backend.kind != 'device':
            return
        ch, param = stale[0]
        self.refused.add(param)
        why = _refusal_reason(self, ch, param)
        name = self.param_label(param)
        if why:
            self.say('%s: the device refused it - %s' % (name, why), 8.0)
        else:
            self.say('%s: the device did not take that write' % name, 5.0)

    def meter(self, slot):
        if self.demo_meters:
            phase = self.tick / 9.0 + slot * 1.7
            cur = -34.0 + 32.0 * (math.sin(phase) ** 4)
            return cur, cur + 4.0
        slots = self.backend.meters()
        if not slots or slot >= len(slots) or slots[slot] is None:
            return None
        return slots[slot]

    def hit(self, y0, y1, x0, x1, what):
        self.hits.append((y0, y1, x0, x1, what))

    def say(self, text, seconds=3.0):
        self.msg, self.msg_until = text, time.time() + seconds


# ------------------------------------------------------------------ drawing

def put(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    if x < 0:
        text, x = text[-x:], 0
    try:
        win.addnstr(y, x, text, max(0, w - x - 1), attr)
    except curses.error:
        pass


def meter_color(db):
    if db is None:
        return curses.color_pair(6)
    if db >= -0.5:
        return curses.color_pair(3) | curses.A_BOLD
    if db >= -6.0:
        return curses.color_pair(2)
    return curses.color_pair(1)


def draw_meter(win, top, height, x, reading):
    '''One vertical meter column, filled from the bottom.'''
    if reading is None:
        for r in range(height):
            put(win, top + r, x, '│', curses.color_pair(6))
        return
    cur, peak = reading
    span = METER_TOP - METER_FLOOR
    lit = int(round(max(0.0, min(1.0, (cur - METER_FLOOR) / span)) * height))
    # peak is None on a slot whose peak hold has not filled in yet; draw the
    # bar without a marker rather than putting one at the top of the column
    peak_row = None if peak is None else height - 1 - int(round(
        max(0.0, min(1.0, (peak - METER_FLOOR) / span)) * (height - 1)))
    over = (peak is not None and peak >= METER_OVER) or cur >= METER_OVER
    for r in range(height):
        from_bottom = height - r
        if r == 0 and over:
            # OVR.  The bar alone cannot say this once the ceiling is 0 dBFS:
            # a full column is what -1 dB and +12 dB both look like.
            put(win, top, x, '▲', curses.color_pair(3) | curses.A_BOLD
                | curses.A_REVERSE)
        elif peak_row is not None and r == peak_row and peak > METER_FLOOR:
            put(win, top + r, x, '▀', meter_color(peak) | curses.A_BOLD)
        elif from_bottom <= lit:
            db_here = METER_FLOOR + span * (from_bottom / float(height))
            put(win, top + r, x, '█', meter_color(db_here))
        else:
            put(win, top + r, x, '│', curses.color_pair(6))


def draw_fader(win, top, height, x, value, spec, selected, dim=False):
    """Draw a vertical fader column with unity tick marks and cap."""
    lo, hi = spec[P_MIN], spec[P_MAX]

    def row_of(v):
        frac = (v - lo) / float(hi - lo)
        return top + int(round((1.0 - frac) * (height - 1)))

    unity = row_of(103) if hi >= 103 else None
    cap = row_of(value if value is not None else lo)
    body = (curses.color_pair(6) if dim
            else curses.color_pair(4) | (curses.A_BOLD if selected else 0))
    for r in range(top, top + height):
        if unity is not None and r == unity:
            put(win, r, x - 1, '-', curses.color_pair(6))
            put(win, r, x + 3, '-', curses.color_pair(6))
        if value is None:
            put(win, r, x, ' ? ' if r == cap else ' ┊ ', curses.color_pair(6))
        elif r == cap:
            put(win, r, x, '███', curses.color_pair(6) if dim
                else ((curses.color_pair(5) | curses.A_BOLD) if selected
                      else (curses.color_pair(4) | curses.A_BOLD)))
        elif r > cap:
            put(win, r, x, ' ┃ ', body)
        else:
            put(win, r, x, ' │ ', curses.color_pair(6))


def put_field(win, w, y, x, text, attr=0, gap=3):
    """Write one field of a horizontal row and return the next x offset."""
    if x + len(text) > w - 1:
        return x
    put(win, y, x, text, attr)
    return x + len(text) + gap


FX_SHORT = {'No Effect': '—', 'Pitch Fix': 'PitchFix', 'Ch.Strip': 'Ch.Strip'}

INPUT_CHANNELS = (0, 1)
# Controls that remain independent per input channel while Input 1 + 2 are stereo linked.
SPLIT_LINKED_ROWS = frozenset(('pad', 'phase', 'pan'))


class Row:
    """One control row across the mixer channel strip grid."""

    def __init__(self, key, label, scope='all', shared=False, line='top',
                 hint=''):
        self.key, self.label, self.scope = key, label, scope
        self.shared, self.line, self.hint = shared, line, hint

    def has(self, strip, model='ur22c'):
        if self.key == 'fx3':
            return strip.key in {r['strip'] for r in streaming_routes(model)}
        if strip.fx_only:
            return False
        if self.scope == 'input':
            return strip.is_input
        if self.scope == 'rev':
            return strip.stem == 'Reverb'
        return True

    def channels(self, strip):
        """Return the parameter channel list modified by writes on this row."""
        return list(INPUT_CHANNELS) if self.shared else list(strip.channels)


ROWS = [
    Row('link', 'LINK', scope='input',
        hint='enter: one stereo channel - overwrites input 2'),
    Row('pad', 'PAD', scope='input',
        hint='enter: input level, +4 dBu line or -10 dBV instrument'),
    Row('phase', 'PHASE', scope='input', hint='enter: invert this input'),
    Row('hpf', 'HPF', scope='input',
        hint='enter: high-pass on or off - this switch is per channel'),
    Row('fx1', 'FX 1', scope='input',
        hint='enter: pick a unit for slot 1   space: bypass it'),
    Row('fx2', 'FX 2', scope='input',
        hint='enter: pick a unit for slot 2   space: bypass it'),
    Row('fx3', 'FX 3',
        hint='enter: pick Gate, Comp, Ducker, or M.B.Comp   space: bypass'),
    Row('rec', 'FX REC', scope='input',
        hint='enter: record the insert effect, or hear it and record dry'),
    Row('rev', 'REV', scope='input',
        hint='enter: reverb send   (on REV-X: where the return goes)'),
    Row('pan', 'PAN', hint='enter: pan'),
    Row('level', 'LEVEL', line='level', hint='enter: fader'),
    Row('ms', 'M / S', line='ms', hint='enter: mute   space: solo'),
]

TOP_ROWS = [r for r in ROWS if r.line == 'top']


def visible_top_rows(mx):
    """Rows this mix owns; STREAMING FX 3 does not belong on MAIN."""
    return [row for row in TOP_ROWS
            if row.key != 'fx3' or BUSES[mx.bus].key == 'stream']


def move_row(mx, delta):
    """Move through visible rows without landing on MAIN's hidden FX 3."""
    target = max(0, min(len(ROWS) - 1, mx.row + delta))
    if BUSES[mx.bus].key != 'stream' and ROWS[target].key == 'fx3':
        target = max(0, min(len(ROWS) - 1, target + delta))
    mx.row = target


def row_index(key):
    return next(i for i, r in enumerate(ROWS) if r.key == key)


def pan_spec(mx, strip):
    """Return (pan_spec, None) for strip on the active bus, or (None, reason)."""
    if not BUSES[mx.bus].pan_offered(strip):
        return None, ('%s has no pan on %s - on a UR22C the inputs pan into '
                      'the streaming mix only, the normal mix sums them to '
                      'the centre (UR22C manual, Channel Area)'
                      % (strip.label, BUSES[mx.bus].label))
    spec = mx.bus_spec(strip, 'Pan')
    if spec is None:
        return None, '%s has no pan on this bus' % strip.label
    return spec, None


def cell(mx, strip, row):
    """Return (text, attr) for one cell of the mixer grid."""
    plain = curses.color_pair(0)
    dim = curses.color_pair(6)
    warn = curses.color_pair(3)
    ch = strip.channels[0]

    def pick(name, fallback='—'):
        spec = mx.spec(name)
        val = mx.get(spec, ch)
        lab = labels_of(spec).get(val)
        return val, (lab if lab is not None else fallback)

    if row.key == 'rev' and strip.stem == 'Reverb':
        _, target = mx.route('ReverbOutput')
        return ('→' + (target.label if target else '?'),
                plain if target is BUSES[mx.bus] else warn)

    if row.key == 'pan':
        spec, _ = pan_spec(mx, strip)
        if spec is None:
            return ('—', dim)
        pan = mx.get(spec, ch)
        return (fmt_pan(pan), plain if pan else dim)

    if row.key == 'fx3':
        route = streaming_route(mx.model, strip.key)
        if route is None:
            return ('·', dim)
        channel = route['selector_channel']
        type_spec = mx.spec(route['type'])
        kind = labels_of(type_spec).get(mx.get(type_spec, channel), '?')
        kind = FX_SHORT.get(kind, kind)
        if kind == '—':
            blocked = mx.unavailable(type_spec, channel)
            offered = set(range(type_spec[P_MIN], type_spec[P_MAX] + 1)) - {0}
            if offered and offered <= set(blocked):
                return ('— rate' if type_spec[P_NUM] in RATE_LIMITED
                        else '— full', dim)
            return ('—', dim)
        enabled = mx.get(mx.spec(route['enable']), channel)
        if enabled == 0:
            return (short(kind, STRIP_W - 2) + '·', dim)
        return (short(kind, STRIP_W - 2), plain)

    if not row.has(strip, mx.model):
        return ('·', dim)

    if row.key == 'link':
        val = mx.get(mx.spec('InputStereo'), INPUT_CHANNELS[0])
        if val is None:
            return ('?', dim)
        return ('1 + 2', plain) if val == 1 else ('mono', dim)
    if row.key == 'pad':
        val, lab = pick('LineInputLevel')
        return (lab, plain if val == 0 else dim)
    if row.key == 'phase':
        val, _ = pick('InputInvertPhase')
        return ('Ø INVERT', warn) if val == 1 else ('normal', dim)
    if row.key == 'hpf':
        on = mx.get(mx.spec('InputHPF'), ch)
        return ('on', plain) if on == 1 else ('off', dim)
    if row.key in ('fx1', 'fx2'):
        slot = row.key[-1]
        spec_t = mx.spec('InputFX%sType' % slot)
        kind = labels_of(spec_t).get(mx.get(spec_t, ch), '?')
        kind = FX_SHORT.get(kind, kind)
        on = mx.get(mx.spec('InputFX%sEnabled' % slot), ch)
        if kind == '—':
            return ('—', dim)
        if on == 0:
            return (short(kind, STRIP_W - 2) + '·', dim)
        return (short(kind, 8), plain)
    if row.key == 'rec':
        val = mx.get(mx.spec('InputFXRec'), ch)
        if val is None:
            return ('?', dim)
        return ('on', plain) if val == 1 else ('off', dim)
    if row.key == 'rev':
        send = mx.get(mx.spec('InputReverbSend'), ch)
        return (fmt_db(send).strip(), plain if send else dim)
    return ('·', dim)


def is_merged_pair(mx, row=None):
    """True when Input 1 + 2 act as one merged stereo control on `row`."""
    if not mx.linked():
        return False
    r = ROWS[mx.row] if row is None else row
    return r.key not in SPLIT_LINKED_ROWS


def normalize_sel(mx):
    """Clamp mx.sel to active bus columns and snap merged stereo pair to col 0."""
    limit = len(STRIPS) if BUSES[mx.bus].key == 'stream' else len(STRIPS) - 1
    mx.sel = max(0, min(limit, mx.sel))
    if is_merged_pair(mx) and mx.sel == 1:
        mx.sel = 0


def linked_channels(mx, strip, row_key=None):
    """Return target channel list, syncing both inputs on coupled stereo controls."""
    if mx.linked() and strip.is_input and row_key not in SPLIT_LINKED_ROWS:
        if mx.backend.kind == 'offline':
            return list(INPUT_CHANNELS)
        return [INPUT_CHANNELS[0]]
    return list(strip.channels)


def dialable(mx, strip, row):
    """Return (spec, channels, step) for a continuous control row, or None."""
    if row.key == 'level':
        spec = mx.bus_spec(strip, 'Volume')
        return (spec, linked_channels(mx, strip, row.key), 1) if spec else None
    if row.key == 'pan':
        spec, _ = pan_spec(mx, strip)
        return (spec, list(strip.channels), 1) if spec else None
    if row.key == 'rev' and strip.is_input:
        return (mx.spec('InputReverbSend'), linked_channels(mx, strip, row.key), 2)
    return None


# The five units a linked pair will not hold: the four Guitar Amp Classics
# and Pitch Fix.  Positions in InputFX1Type / InputFX2Type.
LINK_EVICTS = (2, 3, 4, 5, 6)


def units_the_link_evicts(mx):
    """Names of DSP units evicted from FX slots when stereo linking inputs."""
    lost = []
    for slot in ('1', '2'):
        spec = mx.spec('InputFX%sType' % slot)
        if spec is None:
            continue
        for ch in INPUT_CHANNELS:
            if mx.get(spec, ch) in LINK_EVICTS:
                lost.append(labels_of(spec).get(mx.get(spec, ch), '?'))
    return sorted(set(lost))


def link_toggle(mx):
    """Toggle stereo linking of Input 1 and Input 2 (InputStereo, id 0)."""
    spec = mx.spec('InputStereo')
    if spec is None:
        mx.say('not available on this model')
        return
    on = not mx.get(spec, INPUT_CHANNELS[0])
    lost = units_the_link_evicts(mx) if on else []
    mx.put(spec, [INPUT_CHANNELS[0]], 1 if on else 0)
    if on:
        normalize_sel(mx)
    if not on:
        mx.say("unlinked - input 2 keeps the settings it took from input 1",
               4.0)
        return
    if lost:
        mx.say('linked - dropped ' + ', '.join(lost) +
               "; input 2 now carries input 1's settings (unlinking will not give them back)", 4.0)
    else:
        mx.say("linked - input 2 now carries input 1's settings, and "
               'unlinking will not give them back', 4.0)


def act(stdscr, mx, strip, row, alt=False):
    """Execute primary (Enter) or secondary (Space) action on the selected cell."""
    chs = row.channels(strip) if row.shared else linked_channels(mx, strip, row.key)
    ch = chs[0]

    def toggle(name, then=None):
        spec = mx.spec(name)
        if spec is None:
            mx.say('not available on this model')
            return
        mx.put(spec, chs, 0 if mx.get(spec, ch) else 1)
        if then:
            mx.say(then, 3.0)

    if row.key == 'rev' and strip.stem == 'Reverb':
        mx.route_toggle('ReverbOutput')
        _, target = mx.route('ReverbOutput')
        mx.say('REV-X returns to %s' % (target.label if target else '?'), 2.5)
        return
    if row.key == 'pan':
        spec, why = pan_spec(mx, strip)
        if spec is None:
            mx.say(why, 4.0)
            return
        mx.adjust = row.key
        return
    if row.key == 'level':
        if strip.fx_only or mx.bus_spec(strip, 'Volume') is None:
            if strip.fx_only:
                mx.say('MASTER level is the analog front-panel knob')
            else:
                mx.say('%s has no fader on this bus' % strip.label)
            return
        if BUSES[mx.bus].knob_owned(strip):
            mx.say('%s on %s is the MIX crossfader - use , . / to move it'
                   % (strip.label, BUSES[mx.bus].label), 2.5)
            return
        mx.adjust = row.key
        return
    if row.key == 'ms':
        if strip.fx_only:
            mx.say('MASTER has no digital mute or solo - use front-panel knob')
            return
        if alt:
            spec = mx.bus_spec(strip, 'Solo')
            if spec is None:
                mx.say('%s has no solo on this bus' % strip.label)
            else:
                mx.put(spec, chs, 0 if mx.get(spec, ch) else 1)
        else:
            spec = mx.bus_spec(strip, 'Mute')
            cur = mx.get(spec, ch)
            mx.put(spec, chs, 0 if cur else 1)   # 0 mutes
        return

    if row.key == 'fx3':
        route = streaming_route(mx.model, strip.key)
        if route is None:
            mx.say('%s has no STREAMING slot 3' % strip.label)
            return
        channel = route['selector_channel']
        fx3_chs = linked_channels(mx, strip, 'fx3') if strip.is_input else [channel]
        if alt:
            spec = mx.spec(route['enable'])
            mx.put(spec, fx3_chs, 0 if mx.get(spec, channel) else 1)
        else:
            type_spec = mx.spec(route['type'])
            blocked = mx.unavailable(type_spec, channel)
            offered = set(range(type_spec[P_MIN], type_spec[P_MAX] + 1)) - {0}
            if offered and offered <= set(blocked):
                mx.say(blocked[sorted(offered)[0]], 8.0)
                return
            pick_label = ('INPUT 1 + 2'
                          if (mx.linked() and strip.is_input) else route['label'])
            pick_value(stdscr, mx, type_spec, fx3_chs,
                       '%s - STREAMING FX 3' % pick_label,
                       'set the effect type here; space toggles its enabled '
                       'state independently')
        return

    if not row.has(strip, mx.model):
        if strip.fx_only:
            mx.say('MASTER only has insert FX on STREAMING FX 3 (M.B.Comp)')
        else:
            mx.say('%s has no input path - %s is an INPUT 1 and 2 row'
                   % (strip.label, row.label))
        return

    if row.key == 'link':
        link_toggle(mx)
    elif row.key == 'pad':
        toggle('LineInputLevel')
    elif row.key == 'phase':
        toggle('InputInvertPhase')
    elif row.key == 'hpf':
        toggle('InputHPF')
    elif row.key == 'rec':
        toggle('InputFXRec')
    elif row.key in ('fx1', 'fx2'):
        slot = row.key[-1]
        if alt:
            toggle('InputFX%sEnabled' % slot)
        else:
            pick_label = ('INPUT 1 + 2'
                          if (mx.linked() and strip.is_input) else strip.label)
            pick_value(stdscr, mx, mx.spec('InputFX%sType' % slot), chs,
                       '%s - FX SLOT %s' % (pick_label, slot),
                       'loading a slot reloads that unit from the stored '
                       'scene - set the slot first, then dial it in')
    elif row.key == 'rev':
        mx.adjust = row.key


def _hidden_slot_options(mx, spec, channels):
    """Values unavailable or already loaded in the sibling slot on this input."""
    if not spec or not channels:
        return set()
    sibling_name = {182: 'InputFX2Type', 183: 'InputFX1Type'}.get(spec[P_NUM])
    if sibling_name is None:
        return set()
    sibling = mx.spec(sibling_name)
    taken = set()
    if sibling:
        taken.update(mx.get(sibling, ch) for ch in channels)
    if mx.linked() and spec[P_NUM] in (182, 183):
        taken.update(LINK_EVICTS)
    taken.discard(None)
    taken.discard(0)
    taken.discard(mx.get(spec, channels[0]))
    return taken


def pick_options(mx, spec, channels):
    """Build (value, label) options for a selector, hiding sibling-occupied FX."""
    labels = labels_of(spec)
    hidden = _hidden_slot_options(mx, spec, channels)
    return [(v, labels.get(v, str(v)))
            for v in range(spec[P_MIN], spec[P_MAX] + 1)
            if v not in hidden]


def pick_value(stdscr, mx, spec, channels, title, note=None):
    '''Chooser for an enumerated parameter, driven off its label table.'''
    if spec is None:
        mx.say('not available on this model')
        return
    options = pick_options(mx, spec, channels)
    if not options:
        return
    cur = mx.get(spec, channels[0])
    visible = {v for v, _ in options}
    unavail = {k: v for k, v in mx.unavailable(
        spec, channels[0] if channels else None).items() if k in visible}
    got = choose(stdscr, title, options, cur, note, unavail)
    if got is not None and got != cur:
        mx.put(spec, channels, got)


def too_small(h, w):
    """Return True when the terminal is below the minimum usable mixer size."""
    return h < MIN_H or w < MIN_W


def draw_too_small(stdscr, h, w):
    """Render a terminal-too-small notice centered within the current screen."""
    lines = [
        'TERMINAL TOO SMALL',
        'Current: %dx%d   Minimum: %dx%d' % (w, h, MIN_W, MIN_H),
        'Resize terminal to continue (q to quit)',
    ]
    wrapped = []
    max_w = max(8, w - 2)
    for ln in lines:
        wrapped.extend(textwrap.wrap(ln, max_w) or [''])
    top = max(0, (h - len(wrapped)) // 2)
    for idx, ln in enumerate(wrapped):
        if top + idx >= h:
            break
        x = max(0, (w - len(ln)) // 2)
        attr = (curses.color_pair(3) | curses.A_BOLD) if idx == 0 else curses.color_pair(2)
        put(stdscr, top + idx, x, ln[:w], attr)


def _sync_viewport(mx, w):
    """Keep mx.sel inside the horizontal viewport and return (cap, selectable_cols)."""
    cap = max(1, (w - GUTTER) // STRIP_W)
    total = len(STRIPS) + (1 if BUSES[mx.bus].key == 'stream' else 0)
    if mx.sel < mx.col0:
        mx.col0 = mx.sel
    elif mx.sel >= mx.col0 + cap:
        mx.col0 = mx.sel - cap + 1
    mx.col0 = max(0, min(mx.col0, max(0, total - cap)))
    if mx.linked():
        if mx.sel in (0, 1):
            mx.col0 = 0
        elif mx.col0 == 1:
            mx.col0 = 2
    return cap, total


def _draw_linked_inputs(stdscr, mx, bus, top_rows, n_top, cur_row,
                        y_names, y_rule, y_top0, y_fader_top, fader_h,
                        y_db, y_ms):
    """Render Input 1 + 2 as one dspMixFx-style double-width stereo strip."""
    sx = GUTTER
    pair_w = 2 * STRIP_W - 1
    s0, s1 = STRIPS[0], STRIPS[1]
    sel_pair = mx.sel in (0, 1)
    silent = mx.strip_silent(s0) is not None

    name_attr = curses.color_pair(6) | (curses.A_REVERSE if sel_pair else 0) \
        if silent else (curses.A_REVERSE | curses.A_BOLD if sel_pair else curses.A_BOLD)
    put(stdscr, y_names, sx, 'INPUT 1 + 2'.center(pair_w), name_attr)
    mx.hit(y_names, y_names, sx, sx + pair_w - 1, ('sel', 0))
    put(stdscr, y_rule, sx, '─' * pair_w, curses.color_pair(6))

    for r in range(n_top):
        row = top_rows[r]
        ridx = ROWS.index(row)
        if row.key in SPLIT_LINKED_ROWS:
            for col_i, st in enumerate((s0, s1)):
                cx = sx + col_i * STRIP_W
                text, attr = cell(mx, st, row)
                if silent:
                    attr = curses.color_pair(6)
                if mx.sel == col_i and row is cur_row:
                    attr |= curses.A_REVERSE | curses.A_BOLD
                put(stdscr, y_top0 + r, cx, text.center(STRIP_W - 1), attr)
                mx.hit(y_top0 + r, y_top0 + r, cx, cx + STRIP_W - 2,
                       ('cell', col_i, ridx))
        else:
            text, attr = cell(mx, s0, row)
            if silent:
                attr = curses.color_pair(6)
            if sel_pair and row is cur_row:
                attr |= curses.A_REVERSE | curses.A_BOLD
            put(stdscr, y_top0 + r, sx, text.center(pair_w), attr)
            mx.hit(y_top0 + r, y_top0 + r, sx, sx + pair_w - 1,
                   ('cell', 0, ridx))

    vol_spec = mx.bus_spec(s0, 'Volume')
    if bus.knob_owned(s0):
        vol = mx.knob_drawn(s0.stem, vol_spec[P_MAX] if vol_spec else 127)
    else:
        vol = mx.get(vol_spec, s0.channels[0]) if vol_spec else None
    fx = sx + pair_w // 2 - 2
    if vol_spec:
        draw_fader(stdscr, y_fader_top, fader_h, fx, vol, vol_spec,
                   sel_pair and not bus.knob_owned(s0), dim=silent)
        mx.hit(y_fader_top, y_fader_top + fader_h - 1, fx, fx + 2,
               ('fader', 0, y_fader_top, fader_h))
    for k, slot in enumerate((0, 1)):
        draw_meter(stdscr, y_fader_top, fader_h, fx + 4 + k, mx.meter(slot))

    pend = '*' if (vol_spec and (0, vol_spec[P_NUM]) in mx.pending) else ''
    db_attr = curses.color_pair(6) if silent \
        else (curses.A_BOLD if sel_pair else 0)
    if sel_pair and cur_row.key == 'level':
        db_attr |= curses.A_REVERSE
    put(stdscr, y_db, sx, (fmt_db(vol) + pend).center(pair_w), db_attr)
    mx.hit(y_db, y_db, sx, sx + pair_w - 1, ('cell', 0, row_index('level')))

    mute_spec = mx.bus_spec(s0, 'Mute')
    solo_spec = mx.bus_spec(s0, 'Solo')
    muted = mx.get(mute_spec, 0) == 0 if mute_spec else None
    soloed = mx.get(solo_spec, 0) == 1 if solo_spec else None
    ms_x = sx + pair_w // 2 - 3
    on_ms = sel_pair and cur_row.key == 'ms'
    put(stdscr, y_ms, ms_x, '[M]',
        curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE if muted
        else (curses.color_pair(6) | (curses.A_BOLD if on_ms else 0)))
    mx.hit(y_ms, y_ms, sx, sx + pair_w - 1, ('cell', 0, row_index('ms')))
    mx.hit(y_ms, y_ms, ms_x, ms_x + 2, ('mute', 0))
    if solo_spec is None:
        put(stdscr, y_ms, ms_x + 4, ' — ', curses.color_pair(6))
    else:
        put(stdscr, y_ms, ms_x + 4, '[S]',
            curses.color_pair(2) | curses.A_BOLD | curses.A_REVERSE
            if soloed else (curses.color_pair(6)
                            | (curses.A_BOLD if on_ms else 0)))
        mx.hit(y_ms, y_ms, ms_x + 4, ms_x + 6, ('solo', 0))


def draw(stdscr, mx):
    stdscr.erase()
    mx.hits = []
    h, w = stdscr.getmaxyx()
    if too_small(h, w):
        mx.adjust = None
        draw_too_small(stdscr, h, w)
        stdscr.noutrefresh()
        curses.doupdate()
        return
    normalize_sel(mx)
    bus = BUSES[mx.bus]
    cur_row = ROWS[mx.row]
    _, total_cols = _sync_viewport(mx, w)

    # geometry: fader takes whatever the top rows leave
    y_status, y_ms, y_db = h - 1, h - 2, h - 3
    y_fader_bot = h - 4
    y_names, y_rule, y_top0 = 3, 4, 5
    top_rows = visible_top_rows(mx)
    n_top = len(top_rows)
    while n_top > 1 and y_top0 + n_top + FADER_MIN_H > y_fader_bot:
        n_top -= 1
    y_fader_top = y_top0 + n_top + 1
    fader_h = max(1, y_fader_bot - y_fader_top + 1)

    # header
    compact = w < 78
    if mx.backend.kind == 'offline':
        tag = ' ○ OFFLINE ' if compact else ' ○ OFFLINE — nothing is sent to hardware '
        tag_attr = curses.color_pair(6) | curses.A_BOLD
    elif not mx.connected:
        tag = ' ✕ LOCKED ' if compact else ' ✕ DISCONNECTED — waiting for card (LOCKED) '
        tag_attr = curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE
    else:
        info = getattr(mx.backend, 'card_info', None) or {}
        card_tag = (' [#%s]' % info['index']
                    if info.get('index') is not None else '')
        tag = (' ● LIVE%s ' if compact else ' ● LIVE%s — writes go to the device ') % card_tag
        tag_attr = curses.color_pair(3) | curses.A_BOLD
    put(stdscr, 0, 0, ' %s MIXER ' % mx.model.upper(),
        curses.A_BOLD | curses.A_REVERSE)
    if mx.sel == len(STRIPS):
        cur_strip_label = 'MASTER'
    elif mx.linked() and mx.sel in (0, 1):
        cur_strip_label = ('INPUT %d (1+2)' % (mx.sel + 1)
                           if cur_row.key in SPLIT_LINKED_ROWS
                           else 'INPUT 1+2')
    else:
        cur_strip_label = STRIPS[mx.sel].label
    put(stdscr, 0, 14, short('%s  →  %s' % (cur_strip_label, bus.label),
                             max(0, w - len(tag) - 16)), curses.A_BOLD)
    put(stdscr, 0, max(0, w - len(tag) - 1), tag, tag_attr)

    x = 1
    for i, b in enumerate(BUSES):
        mark = ' %s ' % b.label
        put(stdscr, 1, x, mark,
            curses.A_REVERSE | curses.A_BOLD if i == mx.bus
            else curses.color_pair(6))
        mx.hit(1, 1, x, x + len(mark) - 1, ('bus', i))
        x += len(mark) + 2
    put(stdscr, 1, x, '(tab)', curses.color_pair(6))
    x += 8

    p48 = mx.phantom()
    p48_tag = ('+48V ON' if p48 else '+48V off') if p48 is not None \
        else '+48V ?'
    note_max = w - len(p48_tag) - 4 - x
    if bus.note and note_max >= 8:
        put(stdscr, 1, x, short(bus.note, note_max), curses.color_pair(6))
    put(stdscr, 1, max(0, w - len(p48_tag) - 2), p48_tag,
        (curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE) if p48
        else curses.color_pair(6))

    # Row 2: active REV-X routing and MIX balance; highlight targets not on this bus.
    x = 1
    rv_type = labels_of(mx.spec('ReverbType')).get(
        mx.get(mx.spec('ReverbType')), '?')
    x = put_field(stdscr, w, 2, x, 'REV-X %s %s'
                  % (rv_type, fmt_rev_time(mx.get(mx.spec('ReverbTime')))),
                  curses.color_pair(6))
    for name, arrow in (('ReverbOutput', 'rev→'), ('MonitorSource', 'ears→')):
        _, target = mx.route(name)
        x = put_field(stdscr, w, 2, x,
                      arrow + (target.label if target else '?'),
                      (curses.color_pair(4) | curses.A_BOLD) if target is bus
                      else (curses.color_pair(2) | curses.A_BOLD))

    mix_spec = mx.spec('MixBalance')
    if bus.knob and mix_spec:
        mv = mx.get(mix_spec, 0)
        bar = list('-' * MIX_W)
        if mv is not None:
            lo, hi = mix_spec[P_MIN], mix_spec[P_MAX]
            bar[round((mv - lo) * (MIX_W - 1) / (hi - lo))] = '#'
        put_field(stdscr, w, 2, max(x, 46), 'MIX  INPUT %s DAW  %s'
                  % (''.join(bar), '?' if mv is None else '%+d' % mv),
                  curses.color_pair(2) | curses.A_BOLD)

    for r in range(n_top):
        row = top_rows[r]
        attr = curses.color_pair(2) if row.shared else curses.color_pair(6)
        put(stdscr, y_top0 + r, 1, row.label.rjust(GUTTER - 2),
            attr | (curses.A_REVERSE | curses.A_BOLD if row is cur_row else 0))
    for y, key in ((y_db, 'level'), (y_ms, 'ms')):
        row = ROWS[row_index(key)]
        put(stdscr, y, 1, row.label.rjust(GUTTER - 2), curses.color_pair(6)
            | (curses.A_REVERSE | curses.A_BOLD if row is cur_row else 0))

    drawn = 0
    start_i = mx.col0
    if mx.linked() and mx.col0 == 0 and GUTTER + 2 * STRIP_W <= w:
        _draw_linked_inputs(stdscr, mx, bus, top_rows, n_top, cur_row,
                            y_names, y_rule, y_top0, y_fader_top, fader_h,
                            y_db, y_ms)
        drawn = 2
        start_i = 2
    for i in range(start_i, len(STRIPS)):
        strip = STRIPS[i]
        sx = GUTTER + (i - mx.col0) * STRIP_W
        if sx + STRIP_W > w:
            break
        drawn += 1
        sel = i == mx.sel
        name = strip.label.center(STRIP_W - 1)
        off_bus = (strip.stem == 'Reverb'
                   and mx.route('ReverbOutput')[1] not in (None, bus))
        silent = mx.strip_silent(strip) is not None
        name_attr = curses.A_REVERSE | curses.A_BOLD if sel else curses.A_BOLD
        if off_bus or silent:
            name_attr = curses.color_pair(6) | (curses.A_REVERSE if sel else 0)
        put(stdscr, y_names, sx, name, name_attr)
        mx.hit(y_names, y_names, sx, sx + STRIP_W - 2, ('sel', i))
        put(stdscr, y_rule, sx, ('─' * (STRIP_W - 1)), curses.color_pair(6))

        for r in range(n_top):
            text, attr = cell(mx, strip, top_rows[r])
            if silent:
                # Use color_pair(6) rather than A_DIM so muted state stays visible in tests/terminals.
                attr = curses.color_pair(6)
            if sel and top_rows[r] is cur_row:
                attr |= curses.A_REVERSE | curses.A_BOLD
            put(stdscr, y_top0 + r, sx, text.center(STRIP_W - 1), attr)
            mx.hit(y_top0 + r, y_top0 + r, sx, sx + STRIP_W - 2,
                   ('cell', i, ROWS.index(top_rows[r])))

        vol_spec = mx.bus_spec(strip, 'Volume')
        if bus.knob_owned(strip):
            # Decorative.  The id behind this fader measures inert; what
            # the operator sees in dspMixFx is computed from the knob.
            vol = mx.knob_drawn(strip.stem,
                                vol_spec[P_MAX] if vol_spec else 127)
        else:
            vol = mx.get(vol_spec, strip.channels[0]) if vol_spec else None
        fx = sx + (STRIP_W - 1) // 2 - 2
        if vol_spec:
            draw_fader(stdscr, y_fader_top, fader_h, fx, vol, vol_spec,
                       sel and not bus.knob_owned(strip), dim=silent)
            mx.hit(y_fader_top, y_fader_top + fader_h - 1, fx, fx + 2,
                   ('fader', i, y_fader_top, fader_h))
        if strip.meter:
            for k, slot in enumerate(strip.meter):
                draw_meter(stdscr, y_fader_top, fader_h, fx + 4 + k,
                           mx.meter(slot))

        mark = '~' if mx.linked_mismatch(vol_spec, strip.channels) else ''
        pend = ''
        if vol_spec and any((c, vol_spec[P_NUM]) in mx.pending
                            for c in strip.channels):
            pend = '*'
        db_attr = curses.color_pair(6) if silent \
            else (curses.A_BOLD if sel else 0)
        if sel and cur_row.key == 'level':
            db_attr |= curses.A_REVERSE
        put(stdscr, y_db, sx, (fmt_db(vol) + pend + mark).center(STRIP_W - 1),
            db_attr)
        mx.hit(y_db, y_db, sx, sx + STRIP_W - 2,
               ('cell', i, row_index('level')))

        mute_spec = mx.bus_spec(strip, 'Mute')
        solo_spec = mx.bus_spec(strip, 'Solo')
        muted = mx.get(mute_spec, strip.channels[0]) == 0 if mute_spec else None
        soloed = mx.get(solo_spec, strip.channels[0]) == 1 if solo_spec else None
        ms_x = sx + (STRIP_W - 1) // 2 - 3
        on_ms = sel and cur_row.key == 'ms'
        put(stdscr, y_ms, ms_x, '[M]',
            curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE if muted
            else (curses.color_pair(6) | (curses.A_BOLD if on_ms else 0)))
        mx.hit(y_ms, y_ms, sx, sx + STRIP_W - 2, ('cell', i, row_index('ms')))
        mx.hit(y_ms, y_ms, ms_x, ms_x + 2, ('mute', i))
        if solo_spec is None:
            put(stdscr, y_ms, ms_x + 4, ' — ', curses.color_pair(6))
        else:
            put(stdscr, y_ms, ms_x + 4, '[S]',
                curses.color_pair(2) | curses.A_BOLD | curses.A_REVERSE
                if soloed else (curses.color_pair(6)
                                | (curses.A_BOLD if on_ms else 0)))
            mx.hit(y_ms, y_ms, ms_x + 4, ms_x + 6, ('solo', i))

    if mx.col0 > 0:
        put(stdscr, y_names, 1, '«%d' % mx.col0,
            curses.color_pair(2) | curses.A_BOLD)

    # master column: metering and STREAMING bus insert FX (M.B.Comp)
    mx_x = GUTTER + (len(STRIPS) - mx.col0) * STRIP_W
    master_drawn = mx_x >= GUTTER and mx_x + STRIP_W <= w
    if master_drawn:
        master_sel = mx.sel == len(STRIPS)
        # MASTER meters draw on both buses, but interactive strip selection only exists on STREAMING.
        clickable = bus.key == 'stream'
        put(stdscr, y_names, mx_x, 'MASTER'.center(STRIP_W - 1),
            curses.A_REVERSE | curses.A_BOLD if master_sel else curses.A_BOLD)
        if clickable:
            mx.hit(y_names, y_names, mx_x, mx_x + STRIP_W - 2,
                   ('sel', len(STRIPS)))
        put(stdscr, y_rule, mx_x, '─' * (STRIP_W - 1), curses.color_pair(6))

        for r in range(n_top):
            row = top_rows[r]
            if row.key == 'fx3':
                text, attr = cell(mx, MAIN_FX_STRIP, row)
            else:
                text, attr = '·', curses.color_pair(6)
            if master_sel and row is cur_row:
                attr |= curses.A_REVERSE | curses.A_BOLD
            put(stdscr, y_top0 + r, mx_x, text.center(STRIP_W - 1), attr)
            if clickable:
                mx.hit(y_top0 + r, y_top0 + r, mx_x, mx_x + STRIP_W - 2,
                       ('cell', len(STRIPS), ROWS.index(row)))

        for k, slot in enumerate(bus.meter):
            draw_meter(stdscr, y_fader_top, fader_h, mx_x + 3 + k * 2,
                       mx.meter(slot))
        put(stdscr, y_fader_top - 1, mx_x + 3, 'L R', curses.color_pair(6))
        db_attr = (curses.A_REVERSE | curses.A_BOLD) if (master_sel and cur_row.key == 'level') else curses.color_pair(6)
        put(stdscr, y_db, mx_x, 'analog'.center(STRIP_W - 1), db_attr)
        ms_attr = (curses.A_REVERSE | curses.A_BOLD) if (master_sel and cur_row.key == 'ms') else curses.color_pair(6)
        put(stdscr, y_ms, mx_x, 'knob'.center(STRIP_W - 1), ms_attr)

    visible_end = len(STRIPS) + 1 if master_drawn else mx.col0 + drawn
    hidden_right = max(0, total_cols - visible_end)
    if hidden_right > 0:
        put(stdscr, y_names, w - 4, '»%d' % hidden_right,
            curses.color_pair(2) | curses.A_BOLD)

    if time.time() < mx.msg_until:
        put(stdscr, y_status, 1, short(mx.msg, w - 3),
            curses.color_pair(2) | curses.A_BOLD)
    else:
        quiet = mx.strip_silent(STRIPS[mx.sel] if mx.sel < len(STRIPS)
                                else None)
        if quiet:
            put(stdscr, y_status, 1, short(quiet, w - 3),
                curses.color_pair(6) | curses.A_BOLD)
        elif mx.adjust:
            put(stdscr, y_status, 1,
                short('j k  or ↑ ↓ ← →  change the value     '
                      'enter or esc  done', w - 3), curses.color_pair(6))
        else:
            put(stdscr, y_status, 1,
                short('hjkl / arrows move   %s   tab page  ? keys  q quit'
                      % (cur_row.hint or 'enter: act'), w - 3),
                curses.color_pair(6))
    if not mx.connected:
        draw_lock_banner(stdscr, h, w, mx.model.upper())
    stdscr.noutrefresh()
    curses.doupdate()


HELP = [
    ('h j k l / arrows', 'move cursor across the mixer grid'),
    ('enter', 'edit or toggle the cell under the cursor'),
    ('space', 'secondary action on cell (FX bypass / solo)'),
    ('1-6', 'jump to strip 1..6'),
    ('tab', 'switch bus page (MAIN / STREAMING)'),
    ('', ''),
    ('', 'While adjusting a value:'),
    ('j k / arrows', 'step value down / up'),
    ('PgUp / PgDn', 'step by 8'),
    ('Home / End', 'set to 0 dB / minimum'),
    ('enter / esc', 'finish adjusting'),
    ('', ''),
    ('', 'Direct shortcuts:'),
    ('PgUp / PgDn', 'fader up / down by 8 steps'),
    ('Home / End / 0', 'fader to 0 dB / -∞'),
    (',  .  /', 'MIX balance toward INPUT / DAW / centre (MAIN only)'),
    ('m  s  x', 'mute / solo / clear all solos on current bus'),
    ('[  ]  \\', 'pan left / right / centre (STREAMING only)'),
    ('r  R', 'reverb send down / up (input strips)'),
    ('p  P', 'toggle input HPF / open HPF cutoff setting'),
    ('i  g', 'invert phase / toggle +4dBV/-10dBV pad (input strips)'),
    ('e', 'link or unlink Input 1 & 2 as stereo'),
    ('f  F', 'FX slot 1: select effect / toggle bypass (input strips)'),
    ('v  V', 'FX slot 2: select effect / toggle bypass (input strips)'),
    ('FX 3 row', 'select STREAMING insert effect; space toggles bypass'),
    ('t  -  =', 'select REV-X type / adjust reverb time down / up'),
    ('o  O', 'toggle REV-X return bus / toggle monitor source bus'),
    ('S', 'open settings (HPF frequency, USB card mode, PipeWire jacks)'),
    ('', ''),
    ('', 'Mouse:'),
    ('click', 'select strip, cell, or bus tab'),
    ('click again', 'same as enter (right-click: same as space)'),
    ('click fader / [M] [S]', 'set fader level / toggle mute or solo'),
    ('wheel on fader', 'adjust fader by 8 steps (hold Shift to select text)'),
    ('', ''),
    ('?  q', 'show this help / quit'),
]


def show_help(stdscr):
    stdscr.erase()
    put(stdscr, 0, 2, ' KEYS ', curses.A_REVERSE | curses.A_BOLD)
    h, _ = stdscr.getmaxyx()
    room = max(1, h - 4)
    shown = HELP[:room]
    for i, (key, what) in enumerate(shown):
        put(stdscr, 2 + i, 4, key.rjust(14), curses.A_BOLD)
        put(stdscr, 2 + i, 20, what)
    tail = ('Press any key to return' if len(shown) == len(HELP)
            else 'Press any key to return (%d more lines off-screen)'
                 % (len(HELP) - len(shown)))
    put(stdscr, min(h - 1, 3 + len(shown)), 4, tail, curses.color_pair(6))
    stdscr.refresh()
    stdscr.nodelay(False)
    ch = stdscr.getch()
    stdscr.nodelay(True)
    if ch == 3:
        raise KeyboardInterrupt


def input_only(mx, strip):
    if strip.is_input:
        return True
    mx.say('%s has no input path - that key works on INPUT 1 and 2'
           % strip.label)
    return False


# ------------------------------------------------------------- settings

HERE_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_MODE_SH = os.path.join(HERE_DIR, 'pipewire', 'input-mode.sh')
VENDOR_CFG_SH = os.path.join(HERE_DIR, 'udev', 'vendor-config.sh')
from urengine import card_configuration          # noqa: E402
VENDOR_MODE_FILE = '/etc/ur22c/vendor-mode'

PINNED_TO_CONFIG_2 = (
    os.path.expanduser('~/.config/wireplumber/wireplumber.conf.d/'
                       '51-ur22c-split.conf'),
)


PW_CONF_D = os.path.expanduser('~/.config/pipewire/pipewire.conf.d')
WP_CONF_D = os.path.expanduser('~/.config/wireplumber/wireplumber.conf.d')
DISABLED_SUFFIX = '.bak'


def cleanup_legacy_pw_confs():
    """Remove obsolete static UR22C loopback configs from pipewire.conf.d."""
    try:
        names = os.listdir(PW_CONF_D)
    except OSError:
        return
    for n in names:
        if (n.startswith(('51-ur22c-split', '52-ur22c-inputs'))
                and (n.endswith('.conf') or n.endswith(DISABLED_SUFFIX))):
            try:
                os.remove(os.path.join(PW_CONF_D, n))
            except OSError:
                pass


def pinned_to_config_2():
    """Installed WirePlumber configuration files for multi-bus split."""
    found = [os.path.join(WP_CONF_D, '51-ur22c-split.conf')]
    try:
        found += [os.path.join(WP_CONF_D, n) for n in sorted(os.listdir(WP_CONF_D))
                  if n.startswith('52-ur22c-inputs') and n.endswith('.conf')]
    except OSError:
        pass
    return [f for f in found if os.path.exists(f)]


def disabled_config_2_confs():
    """The ones this screen has set aside, as (disabled path, live path)."""
    out = []
    try:
        names = sorted(os.listdir(WP_CONF_D))
    except OSError:
        return out
    for n in names:
        if n.startswith(('51-ur22c', '52-ur22c')) and n.endswith(DISABLED_SUFFIX):
            out.append((os.path.join(WP_CONF_D, n),
                        os.path.join(WP_CONF_D, n[:-len(DISABLED_SUFFIX)])))
    return out


def split_status():
    """'enabled', 'disabled', or 'not installed'."""
    live = os.path.join(WP_CONF_D, '51-ur22c-split.conf')
    bak = live + DISABLED_SUFFIX
    if os.path.exists(live):
        return 'enabled'
    if os.path.exists(bak):
        return 'disabled'
    return 'not installed'


def set_split_enabled(enable: bool):
    """Enable or disable PipeWire multi-bus split configuration files."""
    cleanup_legacy_pw_confs()
    raw_live = os.path.join(WP_CONF_D, '51-ur22c-raw.conf')
    raw_bak = raw_live + DISABLED_SUFFIX
    if os.path.exists(raw_bak) and not os.path.exists(raw_live):
        put_back([(raw_bak, raw_live)])
    if enable:
        put_back(disabled_config_2_confs())
    else:
        set_aside(pinned_to_config_2())


def set_aside(paths):
    """Rename each live config file to .bak and return (bak, live) pairs."""
    moved = []
    for live in paths:
        bak = live + DISABLED_SUFFIX
        try:
            os.replace(live, bak)
        except OSError:
            continue
        moved.append((bak, live))
    return moved


def put_back(pairs):
    """Undo set_aside.  Missing files are skipped, not an error."""
    done = []
    for bak, live in pairs:
        if os.path.exists(bak) and not os.path.exists(live):
            try:
                os.rename(bak, live)
            except OSError:
                continue
            done.append(live)
    return done


def restart_pipewire():
    """Restart PipeWire and WirePlumber user services."""
    try:
        done = subprocess.run(
            ['systemctl', '--user', 'restart', 'pipewire', 'wireplumber'],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    subprocess.run(['systemctl', '--user', 'restart', 'pipewire-pulse'],
                   capture_output=True, timeout=30)
    return done.returncode == 0


def jack_mode():
    """Return 'stereo', 'mono', 'both', 'none', or None if script is missing."""
    if not os.path.exists(INPUT_MODE_SH):
        return None
    try:
        out = subprocess.run(['sh', INPUT_MODE_SH], capture_output=True,
                             text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    word = out.stdout.strip().split()
    return word[-1] if word else None


def run_outside_curses(stdscr, argv, prompt):
    """Suspend curses, run an interactive command, and restore the screen."""
    curses.endwin()
    print('\n%s\n' % prompt)
    try:
        done = subprocess.run(argv, text=True)
        code = done.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        code = 1
        print('could not run it: %s' % exc)
    try:
        input('\n[enter] to go back to urmixer ')
    except EOFError:
        pass
    stdscr.clear()
    stdscr.refresh()
    curses.doupdate()
    return code


def settings_rows(mx):
    """Build the settings rows from current device and host state."""
    spec = getattr(mx.unit, 'HPFSetting', None)
    value = None
    if spec is not None:
        got = mx.backend.read([(0, spec[P_NUM])])
        value = got.get((0, spec[P_NUM]))
    shown = labels_of(spec).get(value, '?') if spec else 'n/a'

    backend = getattr(mx, 'backend', None)
    info = getattr(backend, 'card_info', None)
    usb_port = info.get('usb_port') if isinstance(info, dict) else None
    cfg = card_configuration(usb_port) if usb_port else card_configuration()
    cfg_text = {1: 'compatibility  (2 playback / 4 capture)',
                2: 'vendor  (6 playback / 8 capture)'}.get(
                    cfg, 'no UR22C on the USB bus')
    split = split_status()
    split_text = {'enabled': 'enabled  (Music, Voice, DAW split)',
                  'disabled': 'disabled  (raw multichannel mode for DAW)',
                  'not installed': 'not installed  (see pipewire/README.md)'}.get(
                      split, str(split))
    jacks = jack_mode()
    if split == 'disabled':
        jack_text = 'n/a (split disabled)'
    else:
        jack_text = {'stereo': 'one stereo source',
                     'mono': 'two mono sources, one per jack',
                     'both': 'BOTH files installed - pipewire is offering the '
                             'jacks twice',
                     'none': 'neither file installed',
                     None: 'pipewire split not installed'}.get(jacks, str(jacks))
    return [
        {'key': 'hpf', 'label': 'HPF frequency', 'value': shown,
         'spec': spec, 'raw': value,
         'note': 'shared high-pass cutoff frequency across both inputs'},
        {'key': 'card', 'label': 'Card mode', 'value': cfg_text, 'raw': cfg,
         'host': True,
         'note': 'USB configuration; switching re-enumerates the card '
                 '(requires root)'},
        {'key': 'split', 'label': 'PipeWire split', 'value': split_text,
         'raw': split, 'host': True,
         'note': 'virtual audio devices (Music, Voice, DAW); desktop: on, DAW: off'},
        {'key': 'jacks', 'label': 'Input jacks', 'value': jack_text,
         'raw': jacks, 'host': True,
         'note': 'PipeWire capture layout for Input 1/2 (takes effect after '
                 'PipeWire restart)'},
    ]


def settings_screen(stdscr, mx, row=0):
    """Render and handle the Setup / Settings screen."""
    while True:
        rows = settings_rows(mx)
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        put(stdscr, 0, 2, ' SETTINGS ', curses.A_REVERSE | curses.A_BOLD)
        put(stdscr, 0, 15, '%s   %s' % (mx.model.upper(), mx.backend.kind),
            curses.color_pair(2))
        put(stdscr, 0, 40, ('a * marks a row that changes this machine, not '
                            'the device')[:max(0, w - 42)], curses.A_DIM)
        for i, r in enumerate(rows):
            y = 2 + i * 3
            sel = i == row
            put(stdscr, y, 4, r['label'].ljust(16),
                curses.A_BOLD | (curses.A_REVERSE if sel else 0))
            if r.get('host'):
                put(stdscr, y, 21, '*', curses.color_pair(5) | curses.A_BOLD)
            put(stdscr, y, 22, str(r['value'])[:max(0, w - 24)],
                curses.color_pair(4) | (curses.A_BOLD if sel else 0))
            put(stdscr, y + 1, 22, textwrap.shorten(r['note'], max(20, w - 26)),
                curses.A_DIM)
        y_foot = min(h - 2, 2 + len(rows) * 3 + 1)
        now = time.time()
        msg = (mx.msg if now < getattr(mx, 'msg_until', 0) and getattr(mx, 'msg', '')
               else getattr(mx, 'status', '') if now < getattr(mx, 'status_until', 0)
               else '')
        if msg:
            for i, line in enumerate(textwrap.wrap(msg,
                                                   max(20, w - 8))[:2]):
                if y_foot + i < h - 1:
                    put(stdscr, y_foot + i, 4, line,
                        curses.color_pair(5) | curses.A_BOLD)
            y_foot += 2
        foot = ('arrows move   left/right or enter changes the row   '
                'q or esc goes back      * = this machine, not the device')
        put(stdscr, min(h - 1, y_foot), 4, foot[:w - 5], curses.color_pair(5))
        stdscr.refresh()

        stdscr.nodelay(False)
        ch = stdscr.getch()
        stdscr.nodelay(True)
        if ch == 3:
            raise KeyboardInterrupt
        if ch in (ord('q'), 27):
            return
        if ch in (curses.KEY_UP, ord('k')):
            row = max(0, row - 1)
        elif ch in (curses.KEY_DOWN, ord('j')):
            row = min(len(rows) - 1, row + 1)
        elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT,
                     curses.KEY_RIGHT, ord('h'), ord('l')):
            back = -1 if ch in (curses.KEY_LEFT, ord('h')) else 1
            settings_act(stdscr, mx, rows[row], back)


def ask(stdscr, question, lines):
    """Full-screen yes/no confirmation prompt ('y' confirms)."""
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    put(stdscr, 1, 2, question[:w - 4], curses.A_BOLD | curses.A_REVERSE)
    y = 3
    for line in lines:
        for part in textwrap.wrap(line, max(20, w - 8)) or ['']:
            if y < h - 3:
                put(stdscr, y, 4, part)
                y += 1
        y += 1
    put(stdscr, min(h - 2, y + 1), 4, 'y to go ahead, anything else to leave '
        'it alone', curses.color_pair(5) | curses.A_BOLD)
    stdscr.refresh()
    stdscr.nodelay(False)
    ch = stdscr.getch()
    stdscr.nodelay(True)
    if ch == 3:
        raise KeyboardInterrupt
    return ch in (ord('y'), ord('Y'))


def settings_act(stdscr, mx, row, direction):
    if row['key'] == 'hpf':
        spec = row['spec']
        if spec is None:
            mx.say('this model has no HPF frequency in its table')
            return
        lo, hi = spec[P_MIN], spec[P_MAX]
        cur = row['raw'] if row['raw'] is not None else spec[P_DEF]
        want = max(lo, min(hi, cur + direction))
        if want == cur:
            return
        for channel in (0, 1):
            mx.backend.write(spec[P_NUM], channel, want)
        mx.say('HPF cutoff -> %s'
                % labels_of(spec).get(want, want))
        return

    if row['key'] == 'card':
        cfg = row['raw']
        if cfg is None:
            mx.say('no UR22C on the USB bus')
            return
        if not os.path.exists(VENDOR_CFG_SH):
            mx.say('vendor-config.sh is not beside this tool')
            return
        target = 1 if cfg == 2 else 2
        backend = getattr(mx, 'backend', None)
        info = getattr(backend, 'card_info', None)
        usb_port = info.get('usb_port') if isinstance(info, dict) else None

        if target == 1:
            if not ask(stdscr, ' Switch the card to compatibility mode? ',
                       ['1. Switch USB configuration to 1 (standard 2 playback / 4 capture).',
                        '   Re-enumerates the card on the USB bus and requires sudo.',
                        '2. Active audio streams on the UR22C will be interrupted.']):
                mx.say('left the card alone')
                return
            code = run_outside_curses(
                stdscr, ['sudo', VENDOR_CFG_SH, 'off'],
                'switching the UR22C to configuration 1')
            if hasattr(backend, 'disconnect'):
                backend.disconnect()
            if hasattr(backend, 'check_reconnect'):
                backend.check_reconnect()
            mx.usb_cfg_at = 0.0
            now = card_configuration(usb_port) if usb_port else card_configuration()
            if code != 0 or now != 1:
                mx.say('the card did not switch (reads %r)' % now, 8)
                return
            mx.say('compatibility mode: configuration 1', 8)
            return

        if not ask(stdscr, ' Switch the card back to vendor mode? ',
                   ['1. Switch USB configuration to 2 (vendor 6 playback / 8 capture).',
                    '   Re-enumerates the card on the USB bus and requires sudo.',
                    '2. Active audio streams on the UR22C will be interrupted.',
                    'Requires the patched snd-usb-audio kernel module.']):
            mx.say('left the card alone')
            return
        code = run_outside_curses(
            stdscr, ['sudo', VENDOR_CFG_SH, 'on'],
            'switching the UR22C to configuration 2')
        if hasattr(backend, 'disconnect'):
            backend.disconnect()
        if hasattr(backend, 'check_reconnect'):
            backend.check_reconnect()
        mx.usb_cfg_at = 0.0
        now = card_configuration(usb_port) if usb_port else card_configuration()
        if code != 0 or now != 2:
            mx.say('the card did not switch (reads %r)' % now, 8)
            return
        mx.say('vendor mode: configuration 2', 8)
        return

    if row['key'] == 'split':
        mode = row['raw']
        if mode == 'not installed':
            mx.say('PipeWire split is not installed - see pipewire/README.md')
            return
        want_enable = mode != 'enabled'
        if not want_enable:
            if not ask(stdscr, ' Disable PipeWire multi-bus split? ',
                       ['1. Disable virtual loopback devices (Music, Voice, DAW, Streaming).',
                        '2. The UR22C will appear as a raw ALSA multichannel audio device.',
                        '   Recommended for DAWs (REAPER, Bitwig, Ardour).',
                        '3. WirePlumber will restart (briefly interrupts active audio).']):
                mx.say('left PipeWire split alone')
                return
            set_split_enabled(False)
            restart_pipewire()
            mx.say('PipeWire split disabled (raw multichannel mode)', 8)
            return
        else:
            if not ask(stdscr, ' Enable PipeWire multi-bus split? ',
                       ['1. Enable virtual loopback devices (Music, Voice, DAW, Streaming).',
                        '   Splits multichannel streams for desktop and streaming apps.',
                        '2. Requires UR22C to be in USB Configuration 2.',
                        '3. WirePlumber will restart (briefly interrupts active audio).']):
                mx.say('left PipeWire split alone')
                return
            set_split_enabled(True)
            restart_pipewire()
            mx.say('PipeWire split enabled', 8)
            return

    if row['key'] == 'jacks':
        mode = row['raw']
        if split_status() == 'disabled':
            mx.say('PipeWire split is disabled; enable it first to configure input jacks')
            return
        if mode is None:
            mx.say('the pipewire split is not installed - see '
                    'pipewire/README.md')
            return
        want = 'mono' if mode == 'stereo' else 'stereo'
        if not ask(stdscr, ' Set the jacks to %s on disk? ' % want,
                   ['stereo: single stereo capture source for Input 1/2.',
                    'mono: two separate mono capture sources (Input 1, Input 2).',
                    'Changes take effect after PipeWire restarts.']):
            mx.say('left the jacks alone')
            return
        now = ask(stdscr, ' Restart pipewire now? ',
                  ['Restarting PipeWire applies the %s jack layout now and '
                   'stops active audio streams.' % want,
                   'Press any other key to apply it at next login instead.'])
        argv = ['sh', INPUT_MODE_SH, want] + (['--now'] if now else [])
        if now:
            code = run_outside_curses(stdscr, argv,
                                      'setting the jacks to %s and restarting '
                                      'pipewire' % want)
            mx.say('jacks now %s, pipewire %s'
                    % (jack_mode(), 'restarted' if code == 0 else 'not'), 6)
            return
        try:
            done = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            mx.say('input-mode.sh did not run: %s' % exc, 6)
            return
        if done.returncode != 0:
            mx.say('input-mode.sh failed: %s'
                    % (done.stderr.strip() or done.returncode), 6)
            return
        mx.say('jacks set to %s on disk; live at the next pipewire '
                'restart or login' % want, 6)


UP_KEYS = (curses.KEY_UP, ord('k'))
DOWN_KEYS = (curses.KEY_DOWN, ord('j'))
LEFT_KEYS = (curses.KEY_LEFT, ord('h'))
RIGHT_KEYS = (curses.KEY_RIGHT, ord('l'))


def adjusting(mx, strip, key):
    '''Dial the selected cell value; return False if key is not handled.'''
    row = ROWS[mx.row]
    got = dialable(mx, strip, row)
    if got is None:
        mx.adjust = None
        return False
    spec, chs, step = got
    if key in (10, 13, curses.KEY_ENTER, 27):
        mx.adjust = None
    elif key in UP_KEYS + RIGHT_KEYS:
        mx.bump(spec, chs, step)
    elif key in DOWN_KEYS + LEFT_KEYS:
        mx.bump(spec, chs, -step)
    elif key == curses.KEY_PPAGE:
        mx.bump(spec, chs, step * 8)
    elif key == curses.KEY_NPAGE:
        mx.bump(spec, chs, -step * 8)
    elif key in (curses.KEY_HOME, ord('0')):
        mx.put(spec, chs, 103 if row.key == 'level' else 0)
    elif key == curses.KEY_END:
        mx.put(spec, chs, spec[P_MIN])
    else:
        mx.adjust = None
        return False
    return True


def knob_refusal(mx, strip):
    """Reason why this strip's fader cannot be moved, or None."""
    if BUSES[mx.bus].knob_owned(strip):
        return ('%s on %s is the MIX crossfader - use , . / to move it'
                % (strip.label, BUSES[mx.bus].label))
    return None


def hit_at(mx, y, x):
    """What was drawn at this cell last frame, innermost first."""
    for y0, y1, x0, x1, what in reversed(mx.hits):
        if y0 <= y <= y1 and x0 <= x <= x1:
            return what
    return None


def strip_at(mx, i):
    """Select strip i (clamped to active bus strips) and return its Strip."""
    limit = len(STRIPS) if BUSES[mx.bus].key == 'stream' else len(STRIPS) - 1
    mx.sel = max(0, min(limit, i))
    return MAIN_FX_STRIP if mx.sel == len(STRIPS) else STRIPS[mx.sel]


def fader_value(spec, y, top, height):
    """Map fader track row y to parameter value."""
    lo, hi = spec[P_MIN], spec[P_MAX]
    if height <= 1:
        return hi
    frac = 1.0 - (y - top) / float(height - 1)
    return int(round(lo + max(0.0, min(1.0, frac)) * (hi - lo)))


def on_mouse(stdscr, mx, y, x, state):
    """One mouse report.  Returns False to quit, like handle()."""
    if stdscr is not None and too_small(*stdscr.getmaxyx()):
        mx.adjust = None
        return True
    if not mx.connected:
        mx.say('No card connected — UI locked (press q or Ctrl+C to quit)', 2.0)
        return True
    what = hit_at(mx, y, x)
    if what is None:
        return True
    kind = what[0]

    mx.adjust = None

    wheel_up = state & curses.BUTTON4_PRESSED
    wheel_dn = state & getattr(curses, 'BUTTON5_PRESSED', 0)
    if wheel_up or wheel_dn:
        if kind != 'fader':
            return True
        strip_at(mx, what[1])
        mx.row = row_index('level')
        return handle(stdscr, mx,
                      curses.KEY_PPAGE if wheel_up else curses.KEY_NPAGE)

    if not (state & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED
                     | curses.BUTTON1_DOUBLE_CLICKED
                     | getattr(curses, 'BUTTON3_PRESSED', 0)
                     | getattr(curses, 'BUTTON3_CLICKED', 0))):
        return True
    alt = bool(state & (getattr(curses, 'BUTTON3_PRESSED', 0)
                        | getattr(curses, 'BUTTON3_CLICKED', 0)))

    if kind != 'cell':
        mx.last_click = None
    if kind == 'bus':
        while mx.bus != what[1]:
            handle(stdscr, mx, ord('\t'))
        return True
    if kind == 'sel':
        strip_at(mx, what[1])
        return True
    if kind == 'mute':
        strip_at(mx, what[1])
        return handle(stdscr, mx, ord('m'))
    if kind == 'solo':
        strip_at(mx, what[1])
        return handle(stdscr, mx, ord('s'))
    if kind == 'cell':
        strip = strip_at(mx, what[1])
        mx.row = what[2]
        target = (mx.sel, mx.row)
        if mx.last_click == target or state & curses.BUTTON1_DOUBLE_CLICKED:
            mx.last_click = None
            act(stdscr, mx, strip, ROWS[mx.row], alt=alt)
        else:
            mx.last_click = target
        return True
    if kind == 'fader':
        _, i, top, height = what
        strip = strip_at(mx, i)
        mx.row = row_index('level')
        why = knob_refusal(mx, strip)
        if why:
            mx.say(why, 2.5)
            return True
        spec = mx.bus_spec(strip, 'Volume')
        if spec:
            mx.put(spec, linked_channels(mx, strip, 'level'),
                   fader_value(spec, y, top, height))
        return True
    return True


def handle(stdscr, mx, key):
    '''Returns False to quit.'''
    if mx.sel == len(STRIPS):
        strip = MAIN_FX_STRIP
    else:
        strip = STRIPS[min(mx.sel, len(STRIPS) - 1)]
    chs = strip.channels
    ch = chs[0]
    vol = None if strip.fx_only else mx.bus_spec(strip, 'Volume')

    if key in (3, ord('q'), ord('Q')):
        return False
    if stdscr is not None and too_small(*stdscr.getmaxyx()):
        if key == 27:
            return False
        mx.adjust = None
        return True
    if not mx.connected:
        if key == 27:
            return False
        mx.say('No card connected — UI locked (press q or Ctrl+C to quit)', 2.0)
        return True
    if mx.adjust and adjusting(mx, strip, key):
        return True
    if key == ord('S'):
        settings_screen(stdscr, mx)
    elif key == ord('?'):
        show_help(stdscr)
    elif key in LEFT_KEYS:
        if mx.sel == 2 and is_merged_pair(mx):
            mx.sel = 0
        else:
            mx.sel = max(0, mx.sel - 1)
        normalize_sel(mx)
    elif key in RIGHT_KEYS:
        limit = len(STRIPS) if BUSES[mx.bus].key == 'stream' else len(STRIPS) - 1
        if mx.sel in (0, 1) and is_merged_pair(mx):
            mx.sel = 2
        else:
            mx.sel = min(limit, mx.sel + 1)
        normalize_sel(mx)
    elif key in UP_KEYS:
        move_row(mx, -1)
        normalize_sel(mx)
    elif key in DOWN_KEYS:
        move_row(mx, 1)
        normalize_sel(mx)
    elif key in (10, 13, curses.KEY_ENTER, ord(' ')):
        act(stdscr, mx, strip, ROWS[mx.row], alt=key == ord(' '))
    elif ord('1') <= key <= ord('0') + len(STRIPS):
        mx.sel = key - ord('1')
        normalize_sel(mx)
    elif key in (ord('\t'), curses.KEY_BTAB):
        mx.bus = (mx.bus + 1) % len(BUSES)
        if BUSES[mx.bus].key != 'stream':
            if mx.row == row_index('fx3'):
                mx.row = row_index('rec')
        normalize_sel(mx)
        mx.say('now on %s' % BUSES[mx.bus].label, 1.5)

    elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE, curses.KEY_HOME,
                 curses.KEY_END, ord('0')):
        lvl_chs = linked_channels(mx, strip, 'level')
        if knob_refusal(mx, strip):
            mx.say(knob_refusal(mx, strip), 2.5)
        elif key == curses.KEY_PPAGE:
            mx.bump(vol, lvl_chs, 8)
        elif key == curses.KEY_NPAGE:
            mx.bump(vol, lvl_chs, -8)
        elif key in (curses.KEY_HOME, ord('0')):
            mx.put(vol, lvl_chs, 103)
        elif key == curses.KEY_END:
            mx.put(vol, lvl_chs, 0)

    elif key in (ord(','), ord('.'), ord('/')):
        spec = mx.spec('MixBalance')
        if not BUSES[mx.bus].knob:
            mx.say('MIX is a monitor control - it is on the MAIN page')
        elif key == ord('/'):
            mx.put(spec, [0], 0)
        else:
            mx.bump(spec, [0], -4 if key == ord(',') else 4)

    elif key == ord('m'):
        spec = mx.bus_spec(strip, 'Mute')
        cur = mx.get(spec, ch)
        mx.put(spec, linked_channels(mx, strip, 'ms'),
               0 if cur else 1)      # 0 is mute, 1 is unmute
    elif key == ord('s'):
        spec = mx.bus_spec(strip, 'Solo')
        if spec is None:
            mx.say('%s has no solo on this bus' % strip.label)
        else:
            mx.put(spec, linked_channels(mx, strip, 'ms'),
                   0 if mx.get(spec, ch) else 1)
    elif key == ord('x'):
        cleared = 0
        for other in STRIPS:
            spec = mx.bus_spec(other, 'Solo')
            if spec and mx.get(spec, other.channels[0]):
                mx.put(spec, other.channels, 0)
                cleared += 1
        mx.say('cleared %d solo(s)' % cleared, 1.5)

    elif key in (ord('['), ord(']'), ord('\\')):
        spec, why = pan_spec(mx, strip)
        if spec is None:
            mx.say(why, 4.0)
        elif key == ord('\\'):
            mx.put(spec, chs, 0)
        else:
            mx.bump(spec, chs, -1 if key == ord('[') else 1)

    elif key in (ord('r'), ord('R')):
        if input_only(mx, strip):
            mx.bump(mx.spec('InputReverbSend'),
                    linked_channels(mx, strip, 'rev'),
                    -2 if key == ord('r') else 2)
    elif key == ord('p'):
        if input_only(mx, strip):
            spec = mx.spec('InputHPF')
            mx.put(spec, linked_channels(mx, strip, 'hpf'),
                   0 if mx.get(spec, ch) else 1)
    elif key == ord('P'):
        settings_screen(stdscr, mx, row=0)
    elif key == ord('i'):
        if input_only(mx, strip):
            spec = mx.spec('InputInvertPhase')
            mx.put(spec, chs, 0 if mx.get(spec, ch) else 1)
    elif key == ord('g'):
        if input_only(mx, strip):
            spec = mx.spec('LineInputLevel')
            mx.put(spec, chs, 0 if mx.get(spec, ch) else 1)
    elif key == ord('e'):
        link_toggle(mx)

    elif key in (ord('f'), ord('v')):
        if input_only(mx, strip):
            slot = '1' if key == ord('f') else '2'
            pick_label = ('INPUT 1 + 2'
                          if (mx.linked() and strip.is_input) else strip.label)
            pick_value(stdscr, mx, mx.spec('InputFX%sType' % slot),
                       linked_channels(mx, strip, 'fx' + slot),
                       '%s - FX SLOT %s' % (pick_label, slot),
                       'loading a slot reloads that unit from the stored '
                       'scene - set the slot first, then dial it in')
    elif key in (ord('F'), ord('V')):
        if input_only(mx, strip):
            slot = '1' if key == ord('F') else '2'
            spec = mx.spec('InputFX%sEnabled' % slot)
            mx.put(spec, linked_channels(mx, strip, 'fx' + slot),
                   0 if mx.get(spec, ch) else 1)

    elif key == ord('t'):
        pick_value(stdscr, mx, mx.spec('ReverbType'), [0], 'REV-X TYPE',
                   'switching the reverb reloads it from the stored scene')
    elif key in (ord('-'), ord('=')):
        mx.bump(mx.spec('ReverbTime'), [0], -1 if key == ord('-') else 1)

    elif key == ord('o'):
        mx.route_toggle('ReverbOutput')
        _, target = mx.route('ReverbOutput')
        mx.say('REV-X returns to %s' % (target.label if target else '?'), 2.5)
    elif key == ord('O'):
        mx.route_toggle('MonitorSource')
        _, target = mx.route('MonitorSource')
        mx.say('the monitor output now listens to %s'
               % (target.label if target else '?'), 2.5)
    return True


def run(stdscr, mx):
    curses.curs_set(0)
    curses.use_default_colors()
    for pair, fg in ((1, curses.COLOR_GREEN), (2, curses.COLOR_YELLOW),
                     (3, curses.COLOR_RED), (4, curses.COLOR_CYAN),
                     (5, curses.COLOR_WHITE), (6, curses.COLOR_BLUE)):
        try:
            curses.init_pair(pair, fg, -1)
        except curses.error:
            pass
    stdscr.nodelay(True)
    try:
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        curses.mouseinterval(120)
    except curses.error:
        pass
    if mx.connected:
        mx.reader.trigger.set()
    last_ka = 0.0
    try:
        while True:
            now = time.time()
            mx.tick += 1
            mx.poll()
            if mx.connected and now - last_ka > 1.0:
                last_ka = now
                mx.backend.keepalive()
            draw(stdscr, mx)
            key = stdscr.getch()
            if key == -1:
                time.sleep(0.05)
                continue
            if key == curses.KEY_RESIZE:
                continue
            if key == curses.KEY_MOUSE:
                try:
                    _, cx, cy, _, state = curses.getmouse()
                except curses.error:
                    continue
                if not on_mouse(stdscr, mx, cy, cx, state):
                    return
                continue
            mx.last_click = None      # a key ends any click-in-progress
            if not handle(stdscr, mx, key):
                return
    finally:
        try:
            curses.mousemask(0)
            curses.curs_set(1)
        except curses.error:
            pass


def main():
    locale.setlocale(locale.LC_ALL, '')
    parser = argparse.ArgumentParser(
        description='Mixing-console surface for the Steinberg UR-C')
    parser.add_argument('--model', '-M', default='auto',
                        choices=sorted(MODELS) + ['auto'])
    parser.add_argument('--card', '-c', default='', metavar='CARD',
                        help='card index, ALSA card/client, or USB port '
                             '(default: first card)')
    parser.add_argument('--list-cards', action='store_true',
                        help='list detected Steinberg UR cards and exit')
    parser.add_argument('--midi-in', '-mi', default='', metavar='PORT')
    parser.add_argument('--midi-out', '-mo', default='', metavar='PORT')
    parser.add_argument('--offline', action='store_true',
                        help='do not touch the hardware')
    parser.add_argument('--demo-meters', action='store_true',
                        help='animate the meters from a generator instead of '
                             'the device, to check the layout without one')
    args = parser.parse_args()

    if args.list_cards:
        cards = urproto.list_ur_cards()
        if not cards:
            print('No Steinberg UR cards detected.')
            return
        for c in cards:
            extra = []
            if c.get('alsa_card') is not None:
                extra.append('ALSA hw:%d' % c['alsa_card'])
            if c.get('client') is not None:
                extra.append('client %s' % c['client'])
            if c.get('usb_port'):
                extra.append('usb %s' % c['usb_port'])
            tag = ' (%s)' % ', '.join(extra) if extra else ''
            print('[%d] %s%s  port: %s' % (c['index'], c['name'], tag, c['in_port']))
        return

    backend = None
    card_info = None
    if not args.offline:
        midi_in, midi_out, card_info = urproto.try_open_card(
            wanted_card=args.card,
            midi_in_name=args.midi_in,
            midi_out_name=args.midi_out,
        )
        if midi_in is not None and midi_out is not None:
            backend = DeviceBackend(
                UR22C(midi_in, midi_out),
                card_selector=args.card,
                midi_in_name=args.midi_in,
                midi_out_name=args.midi_out,
                card_info=card_info,
            )
        else:
            backend = DeviceBackend(
                None,
                card_selector=args.card,
                midi_in_name=args.midi_in,
                midi_out_name=args.midi_out,
            )

    model = args.model
    if model == 'auto':
        model = (card_info['model'] if card_info else urproto.detect_model(args.card)) or 'ur22c'

    units = MODELS[model]
    if 'mixer' not in units:
        sys.exit('%s has no mixer table in urproto.py' % model)
    mixer_unit = units['mixer']

    if args.offline:
        backend = OfflineBackend(model)
        defaults = {}
        for unit in units.values():
            for name, spec in vars(unit).items():
                if name.startswith('_') or not isinstance(spec, tuple):
                    continue
                if spec[P_DEF] is not None:
                    for channel in range(6):
                        defaults[(channel, spec[P_NUM])] = spec[P_DEF]
        backend.seed_defaults(defaults)

    mx = Mixer(backend, model, mixer_unit, demo_meters=args.demo_meters)
    if backend.kind == 'device' and backend.connected:
        backend.request_meters()
    try:
        curses.wrapper(run, mx)
    except KeyboardInterrupt:
        pass
    finally:
        mx.close()


if __name__ == '__main__':
    main()
