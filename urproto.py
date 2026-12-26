#!/usr/bin/env python3

import argparse
import atexit
import glob
import os
import re
import sys
import threading
import time
import weakref

import rtmidi


_OPEN_DEVICES = weakref.WeakSet()
MIDI_ERRORS = (rtmidi.RtMidiError, RuntimeError, OSError)


def _close_open_devices():
    for dev in list(_OPEN_DEVICES):
        try:
            dev.close()
        except MIDI_ERRORS:
            pass


atexit.register(_close_open_devices)


class RefusedWrite(RuntimeError):
    """Raised when attempting to write to a hardware-only or protected parameter."""


class DeviceDisconnected(RuntimeError):
    """Raised when the MIDI connection to the hardware fails or disconnects."""


# Parameter IDs blocked at the transport layer (e.g. hardware switches/knobs).
NEVER_WRITE = {
    40: 'front-panel +48V switch only - flip the switch on hardware',
    352: 'front-panel MIX knob only - turn the knob on hardware',
}


class UR22C:
    """MIDI SysEx transport and parameter protocol for the Steinberg UR22C.

    SysEx frame formats:
      Keepalive:        F0 43 10 3E 14 00 04 02 F7
      Change Parameter: F0 43 10 3E 14 01 01 00 pp pp 00 00 cc vv vv vv vv vv F7
      Query Parameter:  F0 43 30 3E 14 01 04 02 00 pp pp 00 00 cc F7
      Reply Parameter:  F0 43 10 3E 14 01 04 02 00 pp pp 00 00 cc vv vv vv vv vv F7
      Meter Status:     F0 43 10 3E 14 02 03 ... F7
    """

    def __init__(self, midi_in, midi_out):
        self.midi_in = midi_in
        self.midi_in.ignore_types(sysex=False)
        self.midi_in.set_callback(self._midi_callback, self)
        time.sleep(0.1)

        self.midi_out = midi_out
        self.alive = True
        self._switch_writes = None
        _OPEN_DEVICES.add(self)
        self.received_params = {}
        self.received_param_event = threading.Event()
        self.meters = []
        self.meters_at = 0.0
        self.received_bulk = None
        self.received_bulk_event = threading.Event()
        self.received_sweetspot_apply_event = threading.Event()

    # ---- 7-bit SysEx codec (2 septets for IDs, 5 septets for 32-bit values) ----

    @staticmethod
    def _septets(value, count):
        """Encode `value` as `count` 7-bit bytes, MSB first."""
        v = value & 0xFFFFFFFF
        return [(v >> (7 * i)) & 0x7F for i in range(count - 1, -1, -1)]

    @staticmethod
    def _unseptets(data, signed=False):
        """Decode big-endian 7-bit bytes into an integer."""
        v = 0
        for b in data:
            v = (v << 7) | (b & 0x7F)
        if signed:
            v = (v & 0x7FFFFFFF) - (v & 0x80000000)
        return v

    # ---- Frame definitions ----------------------------------------------

    _SET = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x01, 0x00]
    _GET = [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00]
    _REPLY = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00]
    _B_REPLY = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x05, 0x02, 0x00]
    _B_SET = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x03, 0x00]
    _B_GET = [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x01, 0x05, 0x02, 0x00]
    _METERS = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x02, 0x03]
    _METER_REQUEST = [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x02, 0x03]
    _KEEPALIVE = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x00, 0x04, 0x02, 0xF7]

    @classmethod
    def _read_set(cls, m):
        return {'type': 'change-parameter',
                'param': cls._unseptets(m[8:10]), 'channel': m[12],
                'value': cls._unseptets(m[13:18], signed=True)}

    @classmethod
    def _read_get(cls, m):
        return {'type': 'query-parameter',
                'param': cls._unseptets(m[9:11]), 'channel': m[13]}

    @classmethod
    def _read_reply(cls, m):
        return {'type': 'reply-parameter',
                'param': cls._unseptets(m[9:11]), 'channel': m[13],
                'value': cls._unseptets(m[14:19], signed=True)}

    @classmethod
    def _read_b_reply(cls, m):
        return {'type': 'sweetspot-apply',
                'param': cls._unseptets(m[9:11]), 'channel': m[13],
                'value': cls._unseptets(m[14:19], signed=True)}

    @classmethod
    def _frame_table(cls):
        return ((cls._SET, 19, cls._read_set),
                (cls._GET, 15, cls._read_get),
                (cls._REPLY, 20, cls._read_reply),
                (cls._B_REPLY, 20, cls._read_b_reply))

    @classmethod
    def _sysex_parser(cls, message):
        """Parse an incoming SysEx message into a typed dict."""
        message = list(message)
        for header, length, read in cls._frame_table():
            if message[:len(header)] != header:
                continue
            if len(message) != length:
                return {'type': 'malformed', 'expected': length,
                        'got': len(message)}
            return read(message)

        if message[:len(cls._METERS)] == cls._METERS:
            return {'type': 'meters', 'slots': cls._parse_meter_slots(message)}

        if (len(message) > 64 and message[0] == 0xF0 and message[1] == 0x43
                and (message[2] & 0xF0) == 0x00 and message[3] == 0x3E
                and message[6] == 0x14):
            return {'type': 'bulk', 'frame': bytes(message)}

        return {'type': 'unknown'}

    # Each 4-byte meter slot encodes current and peak level in 0.1 dB units.
    METER_UNUSED = 8191

    @classmethod
    def _parse_meter_slots(cls, message):
        body = message[7:-1] if message and message[-1] == 0xF7 else message[7:]
        slots = []
        for i in range(0, len(body) - 3, 4):
            hi, lo, phi, plo = body[i:i + 4]
            cur = (hi - 128 if hi > 64 else hi) * 128 + lo
            peak = (phi - 128 if phi > 64 else phi) * 128 + plo
            if cur == cls.METER_UNUSED:
                slots.append(None)
                continue
            slots.append((cur / 10.0,
                          None if peak == cls.METER_UNUSED else peak / 10.0))
        return slots

    def _midi_callback(self, event, obj=None):
        message, _timestamp = event
        box = obj if obj is not None else self
        res = self._sysex_parser(message)
        kind = res['type']
        if kind == 'meters':
            box.meters = res['slots']
            box.meters_at = time.time()
        elif kind in ('reply-parameter', 'change-parameter'):
            box.received_params[(res['channel'], res['param'])] = res['value']
            box.received_param_event.set()
        elif kind == 'sweetspot-apply':
            box.received_sweetspot_apply_event.set()
        elif kind == 'bulk':
            box.received_bulk = res['frame']
            box.received_bulk_event.set()

    def allow_switch_writes(self, why):
        """Override NEVER_WRITE for this connection with an explicit reason."""
        self._switch_writes = why
        return self

    # ---- Sending --------------------------------------------------------

    def _send(self, msg):
        if not getattr(self, 'alive', True):
            raise DeviceDisconnected('device connection is closed')
        try:
            self.midi_out.send_message(msg)
        except MIDI_ERRORS as exc:
            self.alive = False
            raise DeviceDisconnected(str(exc)) from exc

    def close(self):
        """Close MIDI handles and mark this connection inactive."""
        self.alive = False
        _OPEN_DEVICES.discard(self)
        for attr in ('midi_in', 'midi_out'):
            port = getattr(self, attr, None)
            setattr(self, attr, None)
            if port is None:
                continue
            try:
                if hasattr(port, 'cancel_callback'):
                    port.cancel_callback()
            except MIDI_ERRORS:
                pass
            try:
                if hasattr(port, 'close_port'):
                    port.close_port()
            except MIDI_ERRORS:
                pass

    def MIDISendChangeParameterValue(self, parameter, value, channel=0):
        why = NEVER_WRITE.get(parameter)
        if why is not None and not getattr(self, '_switch_writes', None):
            raise RefusedWrite('id %d: %s' % (parameter, why))
        self._send(
            self._SET + self._septets(parameter, 2) + [0x00, 0x00, channel]
            + self._septets(value, 5) + [0xF7])

    def MIDISendQueryParameterValue(self, parameter, channel=0):
        self._send(
            self._GET + self._septets(parameter, 2) + [0x00, 0x00, channel]
            + [0xF7])

    def MIDISendSweetSpotApply(self, channel=0, timeout=1.5):
        """Send the B-namespace apply sequence (id 54 = 120) after a bulk preset write."""
        parameter, value = 54, 120
        ident = self._septets(parameter, 2) + [0x00, 0x00, channel]
        self.received_sweetspot_apply_event.clear()
        self._send(self._B_SET + ident + self._septets(value, 5) + [0xF7])
        self._send(self._B_GET + ident + [0xF7])
        return self.received_sweetspot_apply_event.wait(timeout)

    def MIDISendRequestMeters(self, period_ms=50, seconds=127):
        """Configure meter frame period and duration (armed by SendKeepalive)."""
        if not 1 <= seconds <= 127:
            raise ValueError('seconds must be 1..127; 0 latches metering off, '
                             'use StopMeters()')
        self._send(
            self._METER_REQUEST + [max(1, min(127, int(period_ms))),
                                   int(seconds), 0xF7])

    def StopMeters(self):
        """Disable meter frames until MIDISendRequestMeters is called again."""
        self._send(self._METER_REQUEST + [0x32, 0x00, 0xF7])

    def SendKeepalive(self):
        """Send a keepalive frame (keeps metering armed for ~5.5 seconds)."""
        self._send(list(self._KEEPALIVE))

    def SetParameter(self, parameter, value, channel=0, confirm=True,
                     confirm_timeout=3):
        """Write a parameter value and optionally verify via readback."""
        self.MIDISendChangeParameterValue(parameter, value, channel)
        if not confirm:
            return True
        return self.GetParameter(parameter, channel, confirm_timeout) == value

    def GetParameter(self, parameter, channel=0, check_timeout=3):
        """Query a parameter and wait for its matching reply."""
        key = (channel, parameter)
        self.received_params.pop(key, None)
        self.received_param_event.clear()
        self.MIDISendQueryParameterValue(parameter, channel)

        deadline = time.time() + check_timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            woke = self.received_param_event.wait(remaining)
            if woke:
                self.received_param_event.clear()
            if key in self.received_params:
                return self.received_params.pop(key)
            if not woke:
                return None

    def SetParameterByName(self, unit, name, value, input=0):
        param_num, min_val, max_val, def_val, val_descr, notes = getattr(unit, name)
        if not min_val <= value <= max_val:
            raise ValueError('%s takes %d..%d, not %d'
                             % (name, min_val, max_val, value))
        max_ch = 53 if unit is UR22C_Params_Morphing else 5
        if not 0 <= input <= max_ch:
            raise ValueError('channel %d is outside 0..%d' % (input, max_ch))
        return self.SetParameter(param_num, value, input)

    def GetParameterByName(self, unit, name, input=0):
        param_num, min_val, max_val, def_val, val_descr, notes = getattr(unit, name)
        max_ch = 53 if unit is UR22C_Params_Morphing else 5
        if not 0 <= input <= max_ch:
            raise ValueError('channel %d is outside 0..%d' % (input, max_ch))
        return self.GetParameter(param_num, input)


class UR22C_Params_ChStrip:
    """Sweet Spot Morphing Channel Strip."""
    CompEnabled         = ( 43,    0,     1,     0,   "0:on; 1:off", None)
    CompDrive           = ( 44,    0,   200,   100,   "0:0.00; 100:5.00; 200:10.00", None)
    CompAttack          = ( 45,   57,   283,   184,   "57:0.092ms; 184:4.122ms; 283:80.00ms", None)
    CompRelease         = ( 46,   24,   300,   159,   "24:9.3ms; 159:92.0ms; 300:999.0ms", None)
    CompRatio           = ( 47,    0,   120,    30,   "0:1.00; 30:2.50; 60:4.00; 90:14.0; 120:inf", None)
    CompKnee            = ( 48,    0,     2,     1,   "0:soft; 1:medium; 2:hard", None)
    CompSideChEnabled   = (199,    0,     1,     1,   "0:off; 1:on", None)
    CompSideChFreq      = ( 51,    4,   124,    30,   "4:20Hz; 30:90.0Hz; 124:20kHz", None)
    CompSideChGain      = ( 52,    0,   360,   133,   "0:-18.0dB; 133:-4.7dB; 360:18dB", None)
    CompSideChQ         = ( 53,    0,    60,    12,   "0:0.50; 12:1.00; 60:16", None)
    Morphing            = ( 54,    0,   120,   100,   "0:0.00; 100:5.00; 200:10.00",
                           "Interpolates between the 9 stored snapshots across compressor, side-chain and EQ.")
    EQEnabled           = ( 55,    0,     1,     0,   "0:on; 1:off", None)
    EQHighEnabled       = (196,    0,     1,     1,   "0:off; 1:on", None)
    EQHighFreq          = ( 56,   60,   124,   112,   "60:500Hz; 112:10.0kHz; 124:20.0kHz", None)
    EQHighGain          = ( 57,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB", None)
    EQMidEnabled        = (197,    0,     1,     1,   "0:off; 1:on", None)
    EQMidFreq           = ( 58,    4,   124,    71,   "4:20Hz; 71:1.00kHz; 124:20kHz", None)
    EQMidGain           = ( 59,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB", None)
    EQMidQ              = ( 60,    0,    60,    12,   "0:0.50; 12:1.00; 60:16", None)
    EQLowEnabled        = (198,    0,     1,     1,   "0:off; 1:on", None)
    EQLowFreq           = ( 61,    4,    72,    32,   "4:20Hz; 32:100.0Hz; 72:1kHz", None)
    EQLowGain           = ( 62,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB", None)
    OutputLevel         = ( 63,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB", None)


class UR22C_Params_Clean:
    """Guitar Amp Classics: Clean (swept on a UR22C)."""
    Volume              = (104,    0,   100,    19,    "0:0.0; 100:10.0", None)
    Distortion          = (105,    0,   100,     0,    "0:0.0; 100:10.0", "0.0 disables distortion.")
    Blend               = (103,    0,   100,    50,    "0:0.0; 100:10.0", None)
    Modulation          = (116,    0,     2,     1,    "0:Chorus; 1:off; 2:Vibrato", None)
    Bass                = (106,    0,   100,    61,    "0:0.0; 100:10.0", None)
    Middle              = (107,    0,   100,    50,    "0:0.0; 100:10.0", None)
    Treble              = (108,    0,   100,    40,    "0:0.0; 100:10.0", None)
    Presence            = (109,    0,   100,    30,    "0:0.0; 100:10.0", None)
    VibrationSpeed      = (117,    0,   100,    50,    "0:0.0; 100:10.0", None)
    VibrationDepth      = (118,    0,   100,    50,    "0:0.0; 100:10.0", None)
    GateEnabled         = (200,    0,     1,     0,    "0:off; 1:on", None)
    GateLevel           = (201,    0,   100,    20,    "0:0.0; 100:10.0", None)
    GateRange           = (202,    0,   100,     0,    "0:-100dB; 100:0dB",
                           "Attenuation depth while the noise gate is closed (-100 dB to 0 dB).")
    GateAttack          = (203,   57,   283,   143,    "57:0.092ms; 237:20.17ms; 283:80.00ms",
                           "Hidden noise-gate attack time (not shown in dspMixFx).")
    GateHold            = (204,    0,   213,   118,    "0:0.02ms; 101:15.3ms; 213:1960.0ms",
                           "Hidden noise-gate hold time (not shown in dspMixFx).")
    GateDecay           = (205,   24,   300,   230,    "24:9.3ms; 188:150.2ms; 300:999.0ms",
                           "Hidden noise-gate decay time (not shown in dspMixFx).")
    SpeakerType         = (113,    1,     8,     8,    "1:BS 4x12; 2:AC 2x12; 3:AC 1x12; 4:AC 4x10; 5:BC 2x12; 6:AM 4x12; 7:YC 4x12; 8:JC 2x12", None)
    MicPosition         = (115,    0,     1,     0,    "0:Center; 1:Edge", None)
    Output              = (111,    0,   127,    64,    "0:-∞; 1:-84.2dB; 2:-72.1dB; 3:-65.1dB; 4:-60.1dB; 6:-53.0dB; 8:-48.0dB; 11:-42.5dB; 15:-37.1dB; 20:-32.1dB; 26:-27.6dB; 32:-23.9dB; 45:-18.0dB; 63:-12.2dB; 64:-11.9dB; 80:-8.0dB; 96:-4.9dB; 110:-2.5dB; 127:0.0dB", None)


class UR22C_Params_Crunch:
    """Guitar Amp Classics: Crunch (swept on a UR22C)."""
    AmpType             = (121,    0,     1,     1,    "0:Normal; 1:Bright", None)
    Gain                = (122,    0,   100,    46,    "0:0.0; 100:10.0", None)
    Bass                = (124,    0,   100,    47,    "0:0.0; 100:10.0", None)
    Middle              = (125,    0,   100,    70,    "0:0.0; 100:10.0", None)
    Trebble             = (126,    0,   100,    53,    "0:0.0; 100:10.0", None)
    Presence            = (127,    0,   100,    28,    "0:0.0; 100:10.0", None)
    GateEnabled         = (200,    0,     1,     0,    "0:off; 1:on", None)
    GateLevel           = (201,    0,   100,    20,    "0:0.0; 100:10.0", None)
    GateRange           = (202,    0,   100,     0,    "0:-100dB; 100:0dB",
                           "Attenuation depth while the noise gate is closed (-100 dB to 0 dB).")
    GateAttack          = (203,   57,   283,   143,    "57:0.092ms; 237:20.17ms; 283:80.00ms",
                           "Hidden noise-gate attack time (not shown in dspMixFx).")
    GateHold            = (204,    0,   213,   118,    "0:0.02ms; 101:15.3ms; 213:1960.0ms",
                           "Hidden noise-gate hold time (not shown in dspMixFx).")
    GateDecay           = (205,   24,   300,   230,    "24:9.3ms; 188:150.2ms; 300:999.0ms",
                           "Hidden noise-gate decay time (not shown in dspMixFx).")
    SpeakerType         = (131,    1,     8,     4,    "1:BS 4x12; 2:AC 2x12; 3:AC 1x12; 4:AC 4x10; 5:BC 2x12; 6:AM 4x12; 7:YC 4x12; 8:JC 2x12", None)
    MicPosition         = (133,    0,     1,     0,    "0:Center; 1:Edge", None)
    Output              = (129,    0,   127,    47,    "0:-∞; 1:-84.2dB; 2:-72.1dB; 3:-65.1dB; 4:-60.1dB; 6:-53.0dB; 8:-48.0dB; 11:-42.5dB; 15:-37.1dB; 20:-32.1dB; 26:-27.6dB; 32:-23.9dB; 45:-18.0dB; 63:-12.2dB; 64:-11.9dB; 80:-8.0dB; 96:-4.9dB; 110:-2.5dB; 127:0.0dB", None)


class UR22C_Params_Lead:
    """Guitar Amp Classics: Lead (swept on a UR22C)."""
    AmpType             = (139,    0,     1,     0,    "0:High; 1:Low", None)
    Gain                = (140,    0,   100,   100,    "0:0.0; 100:10.0", None)
    Master              = (146,    0,   100,    49,    "0:0.0; 100:10.0", None)
    Bass                = (142,    0,   100,    66,    "0:0.0; 100:10.0", None)
    Middle              = (143,    0,   100,    80,    "0:0.0; 100:10.0", None)
    Treble              = (144,    0,   100,    30,    "0:0.0; 100:10.0", None)
    Presence            = (145,    0,   100,    29,    "0:0.0; 100:10.0", None)
    GateEnabled         = (200,    0,     1,     0,    "0:off; 1:on", None)
    GateLevel           = (201,    0,   100,    20,    "0:0.0; 100:10.0", None)
    GateRange           = (202,    0,   100,     0,    "0:-100dB; 100:0dB",
                           "Attenuation depth while the noise gate is closed (-100 dB to 0 dB).")
    GateAttack          = (203,   57,   283,   143,    "57:0.092ms; 237:20.17ms; 283:80.00ms",
                           "Hidden noise-gate attack time (not shown in dspMixFx).")
    GateHold            = (204,    0,   213,   118,    "0:0.02ms; 101:15.3ms; 213:1960.0ms",
                           "Hidden noise-gate hold time (not shown in dspMixFx).")
    GateDecay           = (205,   24,   300,   230,    "24:9.3ms; 188:150.2ms; 300:999.0ms",
                           "Hidden noise-gate decay time (not shown in dspMixFx).")
    SpeakerType         = (149,    1,     8,     1,    "1:BS 4x12; 2:AC 2x12; 3:AC 1x12; 4:AC 4x10; 5:BC 2x12; 6:AM 4x12; 7:YC 4x12; 8:JC 2x12", None)
    MicPosition         = (151,    0,     1,     0,    "0:Center; 1:Edge", None)
    Output              = (147,    0,   127,    42,    "0:-∞; 1:-84.2dB; 2:-72.1dB; 3:-65.1dB; 4:-60.1dB; 6:-53.0dB; 8:-48.0dB; 11:-42.5dB; 15:-37.1dB; 20:-32.1dB; 26:-27.6dB; 32:-23.9dB; 45:-18.0dB; 63:-12.2dB; 64:-11.9dB; 80:-8.0dB; 96:-4.9dB; 110:-2.5dB; 127:0.0dB", None)


class UR22C_Params_Drive:
    """Guitar Amp Classics: Drive (swept on a UR22C)."""
    AmpType             = (157,    0,     5,     4,    "0:Raw1; 1:Raw2; 2:Vintage1; 3:Vintage2; 4:Modern1; 5:Modern2", None)
    Gain                = (158,    0,   100,    75,    "0:0.0; 100:10.0", None)
    Master              = (164,    0,   100,    40,    "0:0.0; 100:10.0", None)
    Bass                = (160,    0,   100,    40,    "0:0.0; 100:10.0", None)
    Middle              = (161,    0,   100,    50,    "0:0.0; 100:10.0", None)
    Treble              = (162,    0,   100,    80,    "0:0.0; 100:10.0", None)
    Presence            = (163,    0,   100,    90,    "0:0.0; 100:10.0", None)
    GateEnabled         = (200,    0,     1,     0,    "0:off; 1:on", None)
    GateLevel           = (201,    0,   100,    20,    "0:0.0; 100:10.0", None)
    GateRange           = (202,    0,   100,     0,    "0:-100dB; 100:0dB",
                           "Attenuation depth while the noise gate is closed (-100 dB to 0 dB).")
    GateAttack          = (203,   57,   283,   143,    "57:0.092ms; 237:20.17ms; 283:80.00ms",
                           "Hidden noise-gate attack time (not shown in dspMixFx).")
    GateHold            = (204,    0,   213,   118,    "0:0.02ms; 101:15.3ms; 213:1960.0ms",
                           "Hidden noise-gate hold time (not shown in dspMixFx).")
    GateDecay           = (205,   24,   300,   230,    "24:9.3ms; 188:150.2ms; 300:999.0ms",
                           "Hidden noise-gate decay time (not shown in dspMixFx).")
    SpeakerType         = (167,    1,     8,     6,    "1:BS 4x12; 2:AC 2x12; 3:AC 1x12; 4:AC 4x10; 5:BC 2x12; 6:AM 4x12; 7:YC 4x12; 8:JC 2x12", None)
    MicPosition         = (169,    0,     1,     0,    "0:Center; 1:Edge", None)
    Output              = (165,    0,   127,    43,    "0:-∞; 1:-84.2dB; 2:-72.1dB; 3:-65.1dB; 4:-60.1dB; 6:-53.0dB; 8:-48.0dB; 11:-42.5dB; 15:-37.1dB; 20:-32.1dB; 26:-27.6dB; 32:-23.9dB; 45:-18.0dB; 63:-12.2dB; 64:-11.9dB; 80:-8.0dB; 96:-4.9dB; 110:-2.5dB; 127:0.0dB", None)


class UR22C_Params_PitchFix:
    """Pitch Fix parameter definitions."""
    Pitch               = (272,-1200,  1200,     0,    "cents", None)
    PitchCoarseFine     = (360,    0,     1,     1,    "0:coarse; 1:fine (resolution of the Pitch knob)", "Pitch knob step size (coarse: semitones, fine: cents).")
    Formant             = (273,    2,   126,    64,    "2: -62; 64: 0; 126: 62 (displayed = raw - 64)", "Formant shift (-62 to +62).")
    Mix                 = (277,    0,   126,   126,    "0:dry only; 126:wet only", "Dry/wet balance.")
    Speed               = (357,    0,   100,   100,    "0:slowest; 100:fastest (GUI 'Speed')", "Pitch correction speed.")
    Tolerance           = (358,    0,   100,    50,    "0:narrowest; 100:widest (GUI 'Tolerance')", "Pitch detection tolerance window.")
    Correction          = (359,    0,     1,     1,    "GUI 'Correction' switch", "Enable or bypass pitch correction.")
    Key                 = (282,    0,    11,     0,    "0:C; 1:C#; 2:D; 3:D#; 4:E; 5:F; 6:F#; 7:G; 8:G#; 9:A; 10:A#; 11:B", "Root key for scale correction.")
    Scale               = (283,    0,     7,     7,    "0:Custom; 1:Single; 2:Major; 3:Natural Minor; 4:Harmonic Minor; 5: Melodic Minor; 6:Pentatonic; 7:Chromatic", "Target scale (individual note switches apply only when Scale is Custom).")
    NoteC               = (285,    0,     1,     1,    "", None)
    NoteCsharp          = (286,    0,     1,     1,    "", None)
    NoteD               = (287,    0,     1,     1,    "", None)
    NoteDsharp          = (288,    0,     1,     1,    "", None)
    NoteE               = (289,    0,     1,     1,    "", None)
    NoteF               = (290,    0,     1,     1,    "", None)
    NoteFsharp          = (291,    0,     1,     1,    "", None)
    NoteG               = (292,    0,     1,     1,    "", None)
    NoteGsharp          = (293,    0,     1,     1,    "", None)
    NoteA               = (294,    0,     1,     1,    "", None)
    NoteAsharp          = (295,    0,     1,     1,    "", None)
    NoteB               = (296,    0,     1,     1,    "", None)
    NoteLowLimit        = (280,    0,   127,     0,    "0:C-2; 127:G8", "Lowest note subject to pitch correction.")
    NoteHighLimit       = (281,    0,   127,   127,    "0:C-2; 127:G8", "Highest note subject to pitch correction.")
    MidiControl         = (278,    0,     1,     0,    "", None)
    MidiRealTimeControl = (279,    0,     1,     0,    "", None)


class UR22C_Params_Hall:
    """REV-X Hall (Swept on a UR22C)."""
    ReverbTime          = ( 66,    0,    69,    23,    "0:0.103s; 23:2.51s; 69:31.0s", None)
    InitialDelay        = ( 68,    0,   127,     2,    "0:0.1ms; 2:3.2ms; 127:200.0ms", None)
    Decay               = ( 74,    0,    63,    27,    "", None)
    RoomSize            = ( 71,    0,    31,    29,    "", None)
    Diffusion           = ( 67,    0,    10,    10,    "", None)
    HPF                 = ( 69,    0,    52,     4,    "0:20Hz; 4:32Hz; 52:8.0kHz", None)
    LPF                 = ( 70,   34,    60,    50,    "34:1kHz; 50:6.3kHz; 60:20kHz", None)
    HiRatio             = ( 72,    1,    10,     8,    "1:0.1; 8:0.8; 10:1.0", None)
    LowRatio            = ( 73,    1,    14,    12,    "1:0.1; 12:1.2; 14:1.4", None)
    LowFreq             = ( 76,    1,    59,    32,    "1:22Hz; 32:800Hz; 59:18kHz", None)


class UR22C_Params_Room:
    """REV-X Room (Swept on a UR22C)."""
    ReverbTime          = ( 66,    0,    69,     6,    "0:0.152s; 6:3.21s; 69:45.3s", None)
    InitialDelay        = ( 68,    0,   127,     2,    "0:0.1ms; 2:3.2ms; 127:200.0ms", None)
    Decay               = ( 74,    0,    63,    15,    "", None)
    RoomSize            = ( 71,    0,    31,    15,    "", None)
    Diffusion           = ( 67,    0,    10,     8,    "", None)
    HPF                 = ( 69,    0,    52,     6,    "0:20Hz; 6:40Hz; 52:8.0kHz", None)
    LPF                 = ( 70,   34,    60,    47,    "34:1kHz; 47:4.5kHz; 60:20kHz", None)
    HiRatio             = ( 72,    1,    10,     7,    "1:0.1; 8:0.8; 10:1.0", None)
    LowRatio            = ( 73,    1,    14,    11,    "1:0.1; 12:1.2; 14:1.4", None)
    LowFreq             = ( 76,    1,    59,    32,    "1:22Hz; 32:800Hz; 59:18kHz", None)


class UR22C_Params_Plate:
    """REV-X Plate (Swept on a UR22C)."""
    ReverbTime          = ( 66,    0,    69,    21,    "0:0.176s; 21:4.21s; 69:52.0s", None)
    InitialDelay        = ( 68,    0,   127,     2,    "0:0.1ms; 2:3.2ms; 127:200.0ms", None)
    Decay               = ( 74,    0,    63,     5,    "", None)
    RoomSize            = ( 71,    0,    31,    18,    "", None)
    Diffusion           = ( 67,    0,    10,     8,    "", None)
    HPF                 = ( 69,    0,    52,    12,    "0:20Hz; 12:80Hz; 52:8.0kHz", None)
    LPF                 = ( 70,   34,    60,    52,    "34:1kHz; 52:8.0kHz; 60:20kHz", None)
    HiRatio             = ( 72,    1,    10,     9,    "1:0.1; 8:0.8; 10:1.0", None)
    LowRatio            = ( 73,    1,    14,    10,    "1:0.1; 10:1.0; 14:1.4", None)
    LowFreq             = ( 76,    1,    59,    32,    "1:22Hz; 32:800Hz; 59:18kHz", None)


class UR22C_Params_Delay:
    """REV-X Delay (Swept on a UR22C)."""
    Stereo              = (258,    0,     1,     0,   "0:mono; 1:stereo", None)
    DelayTime           = (259,    1, 13000,  2400,   "1:0.1ms; 2400:240.0ms; 13000:1300.0ms", None)
    Feedback            = (261,   64,   127,    80,   "64:0; 80:15; 127:63", None)
    HighRatio           = (260,    1,    10,     8,   "1:0.1; 8:0.8; 10:1.0", None)


class UR22C_Params_Gate:
    """UR22C STREAMING input Gate parameter definitions."""
    Bypass              = (298,    0,     1,     0,    "0:gating; 1:bypassed",
                           "Internal unit bypass (independent of the FX slot enable).")
    Threshold           = (300,    1,    73,     23,   "1:-72dB; 73:0dB", None)
    Range               = (301,    0,    73,     17,   "0:-∞; 1:-72dB; 73:0dB", None)
    Attack              = (302,   57,   283,    237,   "57:0.092ms; 237:20.17ms; 283:80.00ms", None)
    Hold                = (303,    0,   213,    101,   "0:0.02ms; 101:15.3ms; 213:1960.0ms", None)
    Decay               = (304,   24,   300,    188,   "24:9.3ms; 188:150.2ms; 300:999.0ms", None)


class UR22C_Params_Comp:
    """UR22C STREAMING input Compressor parameter definitions."""
    Bypass              = (306,    0,     1,     0,    "0:compressing; 1:bypassed",
                           "Internal unit bypass (independent of the FX slot enable).")
    Threshold           = (308,   19,    73,    55,   "19:-54dB; 55:-18dB; 73:0dB", None)
    Ratio               = (309,    0,   120,    40,   "0:1.00; 30:2.50; 60:4.00; 90:14.0; 120:inf", None)
    Gain                = (313,    0,   180,    20,   "0:0.0dB; 180:18.0dB", "Manual makeup gain (disabled while AutoMakeup is on).")
    Attack              = (310,   57,   283,   255,   "57:0.092ms; 255:34.58ms; 283:80.00ms", None)
    Release             = (311,   24,   300,   210,   "24:9.3ms; 210:218.0ms; 300:999.0ms", None)
    Knee                = (312,    0,     2,     1,   "0:soft; 1:medium; 2:hard", None)
    AutoMakeup          = (314,    0,     1,     0,   "0:off; 1:on", None)


class UR22C_Params_Ducker:
    """UR22C STREAMING Ducker parameter definitions."""
    Input1Source        = (316,    0,     1,     1,    "0:off; 1:on", None)
    Input2Source        = (317,    0,     1,     1,    "0:off; 1:on", None)
    VoiceSource         = (318,    0,     1,     0,    "0:off; 1:on", None)
    Threshold           = (319,   13,    73,    33,    "13:-60dB; 33:-40dB; 73:0dB", None)
    Range               = (320,    3,    73,    49,    "3:-70dB; 50:-24dB; 72:0dB", None)
    Attack              = (321,   57,   283,   237,    "57:0.092ms; 237:20.17ms; 283:80.00ms", None)
    Hold                = (322,    0,   213,    58,    "0:0.02ms; 101:15.3ms; 213:1960.0ms",
                           "Hidden hold time control (not shown in dspMixFx).")
    Decay               = (323,    0,   121,    99,    "0:1.3ms; 99:1.0s; 121:5.0s", None)


class UR22C_Params_MBComp:
    """UR22C STREAMING Multi-Band Compressor parameter definitions."""
    OneKnobEnabled      = (325,    0,     1,     0,    "0:off; 1:on", "Destructive when enabled: discards per-band edits and drives Threshold, Ratio and Gain from OneKnob; turning it off restores nothing.")
    OneKnob             = (326,    0,    48,     0,    None, "Master 1-Knob amount; per-band Threshold, Ratio and Gain still take direct writes but are overwritten when this moves.")
    LowAttack           = (327,    0,    29,    17,    "0:1ms; 17:30ms; 29:200ms", None)
    LowThreshold        = (328,   73,   121,   107,    "73:-54dB; 121:-6dB", None)
    LowRatio            = (329,    0,     7,     2,    "0:1.00; 2:2.0; 7:20.0", None)
    LowGain             = (330,    0,    55,    39,    "0:-∞; 1:-60dB; 39:2dB; 55:18dB", None)
    LowBypass           = (331,    0,     1,     0,    "0:on; 1:off", "0: active, 1: bypassed.")
    MidAttack           = (332,    0,    29,    19,    "0:1ms; 17:30ms; 29:200ms", None)
    MidThreshold        = (333,   73,   121,   107,    "73:-54dB; 121:-6dB", None)
    MidRatio            = (334,    0,     7,     2,    "0:1.00; 2:2.0; 7:20.0", None)
    MidGain             = (335,    0,    55,    39,    "0:-∞; 1:-60dB; 39:2dB; 55:18dB", None)
    MidBypass           = (336,    0,     1,     0,    "0:on; 1:off", "0: active, 1: bypassed.")
    HighAttack          = (337,    0,    29,     9,    "0:1ms; 17:30ms; 29:200ms", None)
    HighThreshold       = (338,   73,   121,   107,    "73:-54dB; 121:-6dB", None)
    HighRatio           = (339,    0,     7,     2,    "0:1.00; 2:2.0; 7:20.0", None)
    HighGain            = (340,    0,    55,    39,    "0:-∞; 1:-60dB; 39:2dB; 55:18dB", None)
    HighBypass          = (341,    0,     1,     0,    "0:on; 1:off", "0: active, 1: bypassed.")
    LMxover             = (342,    5,    96,    36,    "5:21.2Hz; 36:125Hz; 96:4.00kHz", None)
    MHxover             = (343,   17,   108,    93,    "17:42.5Hz; 93:3.35kHz; 108:8.00kHz", None)
    Release             = (344,    0,    23,     7,    "0:10ms; 7:75ms; 23:3000ms", None)


class UR22C_Params_Morphing:
    """Sweet Spot Morphing Channel Strip snapshot storage (ids 83-99).

    Addressed as channel = ch * 9 + snapshot (ch 0..5, snapshot 0..8).
    """
    CompAttack          = ( 83,   57,   283,   184,   "57:0.092ms; 184:4.122ms; 283:80.00ms",        None)
    CompRelease         = ( 84,   24,   300,   159,   "24:9.3ms; 159:92.0ms; 300:999.0ms",           None)
    CompRatio           = ( 85,    0,   120,    30,   "0:1.00; 30:2.50; 60:4.00; 90:14.0; 120:inf",  None)
    CompKnee            = ( 86,    0,     2,     1,   "0:soft; 1:medium; 2:hard",                    None)
    CompThreshold       = ( 87,    0,   200,   100,   "0:-38dB; 100:-19dB; 200:0dB",
                           "Inverse threshold / Drive scaling (maps to hidden ChStrip id 49; lower = deeper compression, 200 = off; scaled by front-panel Drive).")
    CompMakeup          = ( 88,    0,   200,    70,   "0:+0.0dB; 100:+9.0dB; 200:+18.0dB",
                           "Auto-makeup gain scaling (maps to hidden ChStrip id 50; scaled by front-panel Drive and CompThreshold).")
    CompSideChFreq      = ( 89,    4,   124,    30,   "4:20Hz; 30:90.0Hz; 124:20kHz",                None)
    CompSideChGain      = ( 90,    0,   360,   133,   "0:-18.0dB; 133:-4.7dB; 360:18dB",             None)
    CompSideChQ         = ( 91,    0,    60,    12,   "0:0.50; 12:1.00; 60:16",                      None)
    EQHighFreq          = ( 92,   60,   124,   112,   "60:500Hz; 112:10.0kHz; 124:20.0kHz",          None)
    EQHighGain          = ( 93,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB",                None)
    EQMidFreq           = ( 94,    4,   124,    71,   "4:20Hz; 71:1.00kHz; 124:20kHz",               None)
    EQMidGain           = ( 95,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB",                None)
    EQMidQ              = ( 96,    0,    60,    12,   "0:0.50; 12:1.00; 60:16",                      None)
    EQLowFreq           = ( 97,    4,    72,    32,   "4:20Hz; 32:100.0Hz; 72:1kHz",                 None)
    EQLowGain           = ( 98,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB",                None)
    OutputLevel         = ( 99,    0,   360,   180,   "0:-18dB; 180:0.0dB; 360:18dB",                None)


class UR22C_Params_Mixer:
    """UR22C mixer parameter map (monitor, streaming, and secondary buses)."""
    # ---- Streaming mix, bus slot 4 (DSP meter slots 52/53 and 80-83) ----
    StreamingDAWMute    = (221,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    StreamingDAWVolume  = (223,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           None)
    StreamingDAWPan     = (225,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       None)
    StreamingDAWSolo    = (219,    0,    1,      0,   "0:unsolo; 1:solo",                           None)
    StreamingInputMute  = (211,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    StreamingInputVolume= (213,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           None)
    StreamingInputPan   = (215,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       None)
    StreamingInputSolo  = (209,    0,    1,      0,   "0:unsolo; 1:solo",                           None)
    StreamingMusicMute  = (249,    0,    1,      1,   "0:mute; 1:unmute",                           "Channel 0: Music, Channel 1: Voice.")
    StreamingMusicVolume= (253,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Channel 0: Music, Channel 1: Voice.")
    StreamingMusicPan   = (257,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Channel 0: Music, Channel 1: Voice.")
    StreamingMusicSolo  = (245,    0,    1,      0,   "0:unsolo; 1:solo",                           "Channel 0: Music, Channel 1: Voice.")
    StreamingReverbMute = (235,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    StreamingReverbVolume=(237,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           None)

    # ---- Monitor / phones, bus slot 1 (DSP meter slots 10/11) ----
    MonitorDAWMute      = ( 19,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    MonitorDAWVolume    = ( 21,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Inactive parameter: DAW monitor level is controlled by the front-panel MIX knob (MixBalance).")
    MonitorDAWPan       = ( 23,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       None)
    MonitorDAWSolo      = ( 17,    0,    1,      0,   "0:unsolo; 1:solo",                           None)
    MonitorInputMute    = (  9,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    MonitorInputVolume  = ( 12,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Inactive parameter: input monitor level is controlled by the front-panel MIX knob (MixBalance).")
    MonitorInputPan     = ( 15,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused on UR22C: input pan applies only to the STREAMING mix.")
    MonitorInputSolo    = (  7,    0,    1,      0,   "0:unsolo; 1:solo",                           None)
    MonitorMusicMute    = (246,    0,    1,      1,   "0:mute; 1:unmute",                           "Channel 0: Music, Channel 1: Voice.")
    MonitorMusicVolume  = (250,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Channel 0: Music, Channel 1: Voice.")
    MonitorMusicPan     = (254,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Channel 0: Music, Channel 1: Voice.")
    MonitorMusicSolo    = (242,    0,    1,      0,   "0:unsolo; 1:solo",                           "Channel 0: Music, Channel 1: Voice.")
    MonitorReverbMute   = ( 77,    0,    1,      1,   "0:mute; 1:unmute",                           None)
    MonitorReverbVolume = ( 79,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           None)

    # ---- The front-panel MIX knob ----
    MixBalance          = (352,  -63,   63,      0,   "-63:INPUT only; 0:even; 63:DAW only",        "Front-panel MIX crossfader between INPUT and DAW on the MAIN monitor bus.")

    # ---- Analog input path, not bus-specific (-i 1 / -i 2) ----
    LineInputLevel      = ( 41,    0,    1,      1,   "0:+4dB; 1:-10dB",                            "Line input pad (+4 dBu / -10 dBV).")
    InputStereo         = (  0,    0,    1,      0,   "0:off; 1:input1+input2 stereo link",         "Stereo-links Input 1 and 2: overwrites Input 2 with Input 1's settings, drops Guitar Amp Classics / Pitch Fix, and unlinking does not give them back.")
    InputInvertPhase    = (  2,    0,    1,      0,   "0:normal; 1:inverted",                       None)
    InputHPF            = (  3,    0,    1,      0,   "0:off; 1:on",                                None)
    HPFSetting          = (  4,    0,    4,      2,   "0:40Hz; 1:60Hz; 2:80Hz; 3:100Hz; 4:120Hz",   "Global HPF cutoff frequency shared by both inputs.")
    InputReverbSend     = ( 14,    0,  127,      0,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Per-input REV-X send; stereo-linking copies Input 1's send to Input 2 for good.")
    InputFXRec          = (177,    0,    1,      0,   "0:off; 1:on",                                "Print Input FX 1/2 into the USB capture stream instead of monitoring dry.")
    InputFX1Enabled     = (178,    0,    1,   None,   "0:off; 1:on",                                None)
    InputFX1Type        = (182,    0,    6,      0,   "0:No Effect; 1:Ch.Strip; 2:Clean; 3:Crunch; 4:Lead; 5:Drive; 6:Pitch Fix", None)
    InputFX2Enabled     = (179,    0,    1,   None,   "0:off; 1:on",                                None)
    InputFX2Type        = (183,    0,    6,      0,   "0:No Effect; 1:Ch.Strip; 2:Clean; 3:Crunch; 4:Lead; 5:Drive; 6:Pitch Fix", None)

    # ---- Streaming-only FX slot 3 (firmware V3) ----
    InputFX3Instance    = (263,    0,     4,      0,   "0:none; 1:Gate 1; 2:Gate 2; 3:Comp 1; 4:Comp 2", "Active STREAMING slot-3 parameter set (0: none, 1-2: Gate 1-2, 3-4: Comp 1-2).")
    InputFX3Enabled     = (262,    0,    1,   None,   "0:off; 1:on", "Bypass switch for STREAMING input FX slot 3.")
    InputFX3Type        = (264,    0,    2,      0,   "0:No Effect; 1:Gate; 2:Comp", "STREAMING input FX slot 3 selector (Gate / Comp).")
    PCFX3Instance       = (266,    0,     2,      0,   "0:none; 1:instance 1", "Active Ducker parameter set for this playback strip (0: none, 1-2: instance 1-2).")
    PCFX3Enabled        = (265,    0,    1,   None,   "0:off; 1:on", "Bypass switch for STREAMING playback FX slot 3 (Ducker).")
    PCFX3Type           = (267,    0,    1,      0,   "0:No Effect; 1:Ducker", "STREAMING playback FX slot 3 selector (Ducker).")
    MainMix3FXInstance  = (269,    0,     1,      0,   "0:none; 1:instance 1", "Active STREAMING master FX instance (0: none, 1: M.B.Comp).")
    MainMix3FXEnabled   = (268,    0,    1,   None,   "0:off; 1:on", "Bypass switch for STREAMING master M.B.Comp.")
    MainMix3FXType      = (270,    0,    1,      0,   "0:No Effect; 1:M.B.Comp", "STREAMING master FX selector (M.B.Comp); sample-rate gated above 96 kHz (writes are ignored silently).")

    # ---- Reverb (REV-X) ----
    ReverbType          = ( 65,    0,    3,      0,   "0:Hall; 1:Room; 2:Plate; 3:Delay", None)
    ReverbTime          = ( 66,    0,   69,     23,   "0:0.289; 23:2.51; 69:29.0",                  None)
    ReverbOutput        = ( 37,    0,    3,      0,   "0:MAIN; 3:STREAMING", None)

    # ---- Hardware that reports itself ----
    PhantomPower        = ( 40,    0,    1,      0,   "0:off; 1:on",                                "Read-only status of the rear-panel +48V phantom power switch.")
    MonitorSource       = ( 34,    0,    3,      0,   "0:MAIN; 3:STREAMING", None)

    # ---- Secondary DSP bus (meters 12/13) ----
    Bus2DAWSolo         = ( 18,    0,    1,      0,   "0:unsolo; 1:solo",                           "Secondary DSP bus (meters 12/13).")
    Bus2DAWMute         = ( 20,    0,    1,      1,   "0:mute; 1:unmute",                           "Unused firmware parameter (no effect on UR22C).")
    Bus2DAWVolume       = ( 22,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unused firmware parameter (no effect on UR22C).")
    Bus2DAWPan          = ( 24,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused firmware parameter (no effect on UR22C).")
    Bus2InputSolo       = (  8,    0,    1,      0,   "0:unsolo; 1:solo",                           "Secondary DSP bus (meters 12/13).")
    Bus2InputMute       = ( 10,    0,    1,      1,   "0:mute; 1:unmute",                           "Secondary DSP bus (meters 12/13).")
    Bus2InputVolume     = ( 13,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Secondary DSP bus (meters 12/13).")
    Bus2InputPan        = ( 16,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Secondary DSP bus (meters 12/13).")
    Bus2MusicSolo       = (243,    0,    1,      0,   "0:unsolo; 1:solo",                           "Secondary DSP bus (meters 12/13).")
    Bus2MusicMute       = (247,    0,    1,      1,   "0:mute; 1:unmute",                           "Secondary DSP bus (meters 12/13).")
    Bus2MusicVolume     = (251,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Secondary DSP bus (meters 12/13).")
    Bus2MusicPan        = (255,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Secondary DSP bus (meters 12/13).")
    Bus2ReverbMute      = ( 78,    0,    1,      1,   "0:mute; 1:unmute",                           "Secondary DSP bus reverb return (unverified on UR22C).")
    Bus2ReverbVolume    = ( 80,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Secondary DSP bus reverb return (unverified on UR22C).")

    # ---- Unused Bus 3 firmware parameters ----
    Bus3DAWSolo         = (218,    0,    1,      0,   "0:unsolo; 1:solo",                           "Unused firmware parameter (no effect on UR22C).")
    Bus3DAWMute         = (220,    0,    1,      1,   "0:mute; 1:unmute",                           "Unused firmware parameter (no effect on UR22C).")
    Bus3DAWVolume       = (222,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unused firmware parameter (no effect on UR22C).")
    Bus3DAWPan          = (224,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused firmware parameter (no effect on UR22C).")
    Bus3InputSolo       = (208,    0,    1,      0,   "0:unsolo; 1:solo",                           "Unverified Bus 3 firmware parameter.")
    Bus3InputMute       = (210,    0,    1,      1,   "0:mute; 1:unmute",                           "Unverified Bus 3 firmware parameter.")
    Bus3InputVolume     = (212,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unverified Bus 3 firmware parameter.")
    Bus3InputPan        = (214,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unverified Bus 3 firmware parameter.")
    Bus3MusicSolo       = (244,    0,    1,      0,   "0:unsolo; 1:solo",                           "Unused firmware parameter (no effect on UR22C).")
    Bus3MusicMute       = (248,    0,    1,      1,   "0:mute; 1:unmute",                           "Unused firmware parameter (no effect on UR22C).")
    Bus3MusicVolume     = (252,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unused firmware parameter (no effect on UR22C).")
    Bus3MusicPan        = (256,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused firmware parameter (no effect on UR22C).")
    Bus3ReverbMute      = (234,    0,    1,      1,   "0:mute; 1:unmute",                           "Unverified Bus 3 firmware parameter.")
    Bus3ReverbVolume    = (236,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unverified Bus 3 firmware parameter.")

    MainSourceMute1     = ( 28,    0,    1,      1,   "0:mute; 1:unmute",                           "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")
    MainSourceVolume1   = ( 30,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")
    MainSourcePan1      = ( 32,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")
    MainSourceMute4     = (229,    0,    1,      1,   "0:mute; 1:unmute",                           "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")
    MainSourceVolume4   = (231,    0,  127,    103,   "0:-∞; 1:-74dB; 103:0dB; 127:+6dB",           "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")
    MainSourcePan4      = (233,  -16,   16,      0,   "-16:L16; 0:C; 16:R16",                       "Unused firmware parameter (UR22C master output is controlled by the analog OUTPUT knob).")


_SHARED_UNITS = {
    'chstrip':  UR22C_Params_ChStrip,
    'clean':    UR22C_Params_Clean,
    'crunch':   UR22C_Params_Crunch,
    'lead':     UR22C_Params_Lead,
    'drive':    UR22C_Params_Drive,
    'pitchfix': UR22C_Params_PitchFix,
    'hall':     UR22C_Params_Hall,
    'room':     UR22C_Params_Room,
    'plate':    UR22C_Params_Plate,
    'delay':    UR22C_Params_Delay,
    'ducker':   UR22C_Params_Ducker,
    'mbcomp':   UR22C_Params_MBComp,
    'morphing': UR22C_Params_Morphing,
}

MODELS = {
    'ur22c': dict(_SHARED_UNITS, mixer=UR22C_Params_Mixer,
                  gate=UR22C_Params_Gate, comp=UR22C_Params_Comp),
}


_ALSA_PORT_RE = re.compile(r'^(.*?):(.*?)\s+(\d+):(\d+)$')


def _port_model(name):
    up = name.upper()
    for key in MODELS:
        if key.upper() in up:
            return key
    if 'STEINBERG UR' in up:
        return 'ur22c'
    return None


def _alsa_card_info():
    """Map ALSA sequencer client id ('28') -> {'alsa_card', 'alsa_id', 'usb_port'}."""
    info = {}
    for path in glob.glob('/sys/class/sound/card[0-9]*'):
        try:
            num = int(os.path.basename(path)[4:])
            with open(os.path.join(path, 'id')) as fh:
                cid = fh.read().strip()
            dev_link = os.path.realpath(os.path.join(path, 'device'))
            usb_port = os.path.basename(dev_link).split(':')[0]
            info[str(16 + 4 * num)] = {
                'alsa_card': num,
                'alsa_id': cid,
                'usb_port': usb_port,
            }
        except OSError:
            continue
    return info


def list_ur_cards(in_ports=None, out_ports=None):
    """Discover Steinberg UR cards and match each card's DSP control MIDI port.

    On Linux ALSA, each UR-C card exposes two sequencer ports under its client:
    port 0 is the 5-pin DIN MIDI jack, and the higher port (typically port 32)
    is the internal SysEx DSP control port. Cards are returned in discovery order.
    """
    if in_ports is None:
        in_ports = rtmidi.MidiIn().get_ports()
    if out_ports is None:
        out_ports = rtmidi.MidiOut().get_ports()

    groups = {}
    order = []

    for idx, port_name in enumerate(in_ports):
        match = _ALSA_PORT_RE.match(port_name)
        if match:
            cname, _pname, client, port_num = match.groups()
            model = _port_model(cname)
            if not model:
                continue
            if client not in groups:
                groups[client] = {'name': cname, 'model': model,
                                  'client': client, 'in': [], 'out': []}
                order.append(client)
            groups[client]['in'].append((idx, port_name, int(port_num)))
        else:
            model = _port_model(port_name)
            if not model:
                continue
            key = 'nonalsa:%s' % port_name
            if key not in groups:
                groups[key] = {'name': port_name, 'model': model,
                               'client': None, 'in': [], 'out': []}
                order.append(key)
            groups[key]['in'].append((idx, port_name, idx))

    for idx, port_name in enumerate(out_ports):
        match = _ALSA_PORT_RE.match(port_name)
        if match:
            cname, _pname, client, port_num = match.groups()
            if client in groups:
                groups[client]['out'].append((idx, port_name, int(port_num)))
        else:
            key = 'nonalsa:%s' % port_name
            if key in groups:
                groups[key]['out'].append((idx, port_name, idx))

    alsa_info = _alsa_card_info()
    cards = []
    for key in order:
        grp = groups[key]
        if not grp['in'] or not grp['out']:
            continue
        # DSP control port is the highest port number on the client (e.g. 32 vs 0).
        in_p = max(grp['in'], key=lambda item: item[2])
        out_p = max(grp['out'], key=lambda item: item[2])
        extra = alsa_info.get(str(grp['client']), {})
        cards.append({
            'index': len(cards),
            'client': grp['client'],
            'name': grp['name'],
            'model': grp['model'],
            'alsa_card': extra.get('alsa_card'),
            'alsa_id': extra.get('alsa_id'),
            'usb_port': extra.get('usb_port'),
            'in_port': in_p[1],
            'in_index': in_p[0],
            'out_port': out_p[1],
            'out_index': out_p[0],
        })
    return cards


def select_ur_card(cards, wanted=None):
    """Pick a card by selector (index, client, cardN, usb_port, id) or default to first."""
    if not cards:
        return None
    if wanted is None or str(wanted).strip() == '':
        return cards[0]
    w = str(wanted).strip()
    if w.isdigit():
        idx = int(w)
        if 0 <= idx < len(cards):
            return cards[idx]
    for c in cards:
        if str(c.get('client')) == w:
            return c
        ac = c.get('alsa_card')
        if ac is not None and w in (str(ac), 'card%d' % ac, 'hw:%d' % ac):
            return c
        if c.get('usb_port') and c['usb_port'] == w:
            return c
        if c.get('alsa_id') and c['alsa_id'].lower() == w.lower():
            return c
    wl = w.lower()
    for c in cards:
        if wl in c['name'].lower() or wl in c['in_port'].lower():
            return c
    return None


def detect_model(wanted_card=''):
    """Return model name if a matching UR card is on the MIDI bus, else None."""
    cards = list_ur_cards()
    card = select_ur_card(cards, wanted_card)
    return card['model'] if card else None


def try_open_card(wanted_card='', midi_in_name='', midi_out_name='',
                  in_probe=None, out_probe=None):
    """Try opening MIDI ports for a UR card. Returns (midi_in, midi_out, card) or (None, None, None)."""
    in_ports = in_probe.get_ports() if in_probe is not None else rtmidi.MidiIn().get_ports()
    out_ports = out_probe.get_ports() if out_probe is not None else rtmidi.MidiOut().get_ports()

    if midi_in_name or midi_out_name:
        cards = list_ur_cards(in_ports, out_ports)
        card = select_ur_card(cards, wanted_card)
        in_idx = None
        out_idx = None
        if midi_in_name:
            if midi_in_name in in_ports:
                in_idx = len(in_ports) - 1 - in_ports[::-1].index(midi_in_name)
        elif card is not None:
            in_idx = card['in_index']
        if midi_out_name:
            if midi_out_name in out_ports:
                out_idx = len(out_ports) - 1 - out_ports[::-1].index(midi_out_name)
        elif card is not None:
            out_idx = card['out_index']
        if in_idx is None or out_idx is None:
            return None, None, None
        info = card or {
            'index': 0, 'client': None, 'name': midi_in_name or midi_out_name,
            'model': _port_model(midi_in_name or midi_out_name) or 'ur22c',
            'in_port': in_ports[in_idx], 'in_index': in_idx,
            'out_port': out_ports[out_idx], 'out_index': out_idx,
        }
    else:
        cards = list_ur_cards(in_ports, out_ports)
        info = select_ur_card(cards, wanted_card)
        if info is None:
            return None, None, None
        in_idx = info['in_index']
        out_idx = info['out_index']

    midi_in = None
    midi_out = None
    try:
        midi_in = rtmidi.MidiIn()
        midi_in.open_port(in_idx)
        midi_in.ignore_types(sysex=False)
        midi_out = rtmidi.MidiOut()
        midi_out.open_port(out_idx)
        return midi_in, midi_out, info
    except MIDI_ERRORS:
        for p in (midi_in, midi_out):
            if p is not None:
                try:
                    p.close_port()
                except MIDI_ERRORS:
                    pass
        return None, None, None


def open_midi_ports(args):
    """Open in and out MIDI ports for the device, or exit with diagnostics."""
    wanted_card = getattr(args, 'card', '')
    midi_in, midi_out, _ = try_open_card(
        wanted_card=wanted_card,
        midi_in_name=getattr(args, 'midi_in', ''),
        midi_out_name=getattr(args, 'midi_out', ''),
    )
    if midi_in is None or midi_out is None:
        in_ports = rtmidi.MidiIn().get_ports()
        out_ports = rtmidi.MidiOut().get_ports()
        print('No matching Steinberg UR MIDI port (card=%r).  In: %s | Out: %s'
              % (wanted_card or 'first',
                 ', '.join(in_ports) or '(none)',
                 ', '.join(out_ports) or '(none)'),
              file=sys.stderr)
        sys.exit(1)
    return midi_in, midi_out


def main():
    """CLI parameter tool for the Steinberg UR22C."""
    parser = argparse.ArgumentParser(
        description='Command-line control for the Steinberg UR22C over MIDI',
        formatter_class=lambda prog: argparse.HelpFormatter(
            prog, max_help_position=45))
    parser.add_argument('--verbose', '-v', action='store_true')
    parser.add_argument('--card', '-c', metavar='CARD', default='',
                        help='Card index, ALSA card/client, or USB port (default: first card)')
    parser.add_argument('--midi-in', '-mi', metavar='PORT', default='',
                        help='Input MIDI port (default: the UR22C)')
    parser.add_argument('--midi-out', '-mo', metavar='PORT', default='',
                        help='Output MIDI port (default: the UR22C)')
    parser.add_argument('--input', '-i', type=int, metavar='N', default=1,
                        help='Input number, 1-based (default: 1)')
    parser.add_argument('--unit', '-u', metavar='UNIT', default='mixer',
                        help='Unit name (default: mixer)')

    commands = parser.add_argument_group('Commands')
    command = commands.add_mutually_exclusive_group(required=True)
    command.add_argument('--list-cards', action='store_true',
                         help='List detected Steinberg UR cards')
    command.add_argument('--get-midi-ports', '-m', action='store_true',
                         help='Show the MIDI ports on this system')
    command.add_argument('--list-units', '-lu', action='store_true',
                         help='List unit names')
    command.add_argument('--list-parameters', '-l', action='store_true',
                         help='List the parameters in a unit')
    command.add_argument('--get-parameter', '-g', metavar='PARAMETER',
                         help='Read one parameter')
    command.add_argument('--set-parameter', '-s', nargs=2,
                         metavar=('PARAMETER', 'VALUE|min|max|def'),
                         help='Write one parameter')
    args = parser.parse_args()

    units = MODELS['ur22c']
    if args.list_cards:
        cards = list_ur_cards()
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

    if args.verbose and detect_model(args.card) is None and not args.get_midi_ports:
        print('No UR22C on the MIDI ports; the tables are still readable.',
              file=sys.stderr)
    if args.unit not in units:
        parser.error('no unit %r.  Available: %s'
                     % (args.unit, ', '.join(sorted(units))))
    unit = units[args.unit]

    if args.get_midi_ports:
        for label, port in (('Input', rtmidi.MidiIn()),
                            ('Output', rtmidi.MidiOut())):
            print('%s:' % label)
            for name in port.get_ports():
                print('  %s' % name)
        return

    if args.list_units:
        for name in sorted(units):
            print(name)
        return

    if args.list_parameters:
        if args.verbose:
            print('%-20s %7s %7s %7s   %-35s%s'
                  % ('NAME', 'MIN.VAL', 'MAX.VAL', 'DEF.VAL', 'VALUE EXPLAIN',
                     'NOTES'))
        for name, spec in sorted(vars(unit).items()):
            if name.startswith('__') or not isinstance(spec, tuple):
                continue
            if not args.verbose:
                print(name)
                continue
            print('%-20s %7s %7s %7s   %-35s%s'
                  % (name, spec[1], spec[2],
                     '' if spec[3] is None else spec[3], spec[4],
                     spec[5] or ''))
        return

    midi_in, midi_out = open_midi_ports(args)
    device = UR22C(midi_in, midi_out)
    channel = args.input - 1

    if args.get_parameter:
        name = args.get_parameter
        if not hasattr(unit, name):
            parser.error('no parameter %r in unit %r' % (name, args.unit))
        spec = getattr(unit, name)
        value = device.GetParameterByName(unit, name, channel)
        if not args.verbose:
            print(value)
            return
        print('%s  |  %s\n' % (name, spec[4]))
        print('CURRENT VALUE: %s' % value)
        for label, index in (('Minimal', 1), ('Maximum', 2), ('Default', 3)):
            print('%s: %s' % (label, spec[index]))
        if spec[5]:
            print('Notes: %s' % spec[5])
        return

    name, raw = args.set_parameter
    if not hasattr(unit, name):
        parser.error('no parameter %r in unit %r' % (name, args.unit))
    spec = getattr(unit, name)
    named = {'min': spec[1], 'max': spec[2], 'def': spec[3]}
    if raw in named:
        picked = named[raw]
        if picked is None:
            parser.error('%s has no %s in the table' % (name, raw))
        else:
            value = int(picked)
    else:
        try:
            value = int(raw)
        except ValueError:
            parser.error('%r is not a number, nor min/max/def' % raw)
    try:
        ok = device.SetParameterByName(unit, name, value, channel)
    except (RefusedWrite, ValueError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    if not ok:
        print('Error: %s was not accepted by device (expected %d, value unchanged)'
              % (name, value), file=sys.stderr)
        sys.exit(1)


if __name__=='__main__':
    main()
