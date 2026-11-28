#!/usr/bin/env python3
"""The snapshot body is what a Sweet Spot write has to carry.

A code+name-only write was measured on hardware and moved nothing on the
strip.  A write of one contiguous 216-byte run at data+1560+216*channel
moved two parameters of seventeen, because the table is parameter-major:
one channel owns 17 windows of 18 or 9 bytes at uneven strides, not a
run.  These checks are the codec half of that: set_morphing_preset with a
body fills exactly those windows, omitting it leaves them, a neighbouring
channel is untouched, and a code we have not captured has no body to send.
"""
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))

import urbulk
import urproto


def payload(code='0001', name='01 Basic', body=None, channel=0):
    """A write-form F_MorphingTable with one channel filled in."""
    if body is None:
        body = bytes(range(256)) * 2
        body = body[:urbulk.BODY_W]
    data = bytearray(urbulk.BODY_AT + urbulk.TABLE_W)
    for i in range(6):
        data[4 * i:4 * i + 4] = b'0001'
        at = urbulk.NAME_AT + urbulk.NAME_W * i
        data[at:at + 8] = b'01 Basic'
    data[4 * channel:4 * channel + 4] = code.encode()
    at = urbulk.NAME_AT + urbulk.NAME_W * channel
    data[at:at + urbulk.NAME_W] = name.encode('latin1').ljust(urbulk.NAME_W, b'\0')
    cut = 0
    for at, w in urbulk.body_windows(channel):
        data[at:at + w] = body[cut:cut + w]
        cut += w
    idx = b'\0' * 88
    mid = b'\0' * 24
    head = b'F_MorphingTable'.ljust(24, b'\0')
    out = bytearray(head)
    out += struct.pack('<II', urbulk.MAGIC, len(idx))
    out += idx
    out += mid
    out += struct.pack('<II', urbulk.MAGIC, len(data))
    out += data
    out += b'\0\0'
    return bytes(out)


def _raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def check(label, ok, detail=''):
    print('  %s  %s' % ('ok' if ok else 'FAIL', label))
    if not ok and detail:
        print('        %s' % detail)
    return not ok


def main():
    failed = 0
    d = payload()
    codes, names = urbulk.morphing_record(d)
    failed += check('a synthetic table parses',
                    codes[0] == '0001' and names[0] == '01 Basic',
                    (codes, names[0]))
    failed += check('the body gathers to %d bytes' % urbulk.BODY_W,
                    len(urbulk.morphing_body(d, 0)) == urbulk.BODY_W)
    failed += check('the body is 17 windows at uneven strides, not a run',
                    urbulk.body_windows(0)[:3] == [(1560, 18), (1668, 18), (1776, 9)]
                    and len(urbulk.body_windows(0)) == 17,
                    urbulk.body_windows(0)[:3])
    covered = sorted((at, w) for ch in range(urbulk.N_BODY_CH)
                     for at, w in urbulk.body_windows(ch))
    flat = [i for at, w in covered for i in range(at, at + w)]
    failed += check('the six channels tile the table exactly once',
                    flat == list(range(urbulk.BODY_AT,
                                       urbulk.BODY_AT + urbulk.TABLE_W)),
                    '%d bytes covered, %d distinct' % (len(flat), len(set(flat))))
    failed += check('body_values round-trips a real preset',
                    urbulk.body_values(urbulk.preset_body('0001'))[(83, 0)]
                    == struct.unpack_from(
                        '<H', urbulk.preset_body('0001'), 0)[0])
    failed += check('a narrow parameter decodes as one byte',
                    urbulk.body_values(urbulk.preset_body('0026'))[(86, 0)] < 256)

    new = bytes((255 - (b & 0xFF)) for b in range(urbulk.BODY_W))
    edited = urbulk.set_morphing_preset(d, 0, '0031', '25 ZK Bass', new)
    codes, names = urbulk.morphing_record(edited)
    failed += check('code and name move',
                    codes[0] == '0031' and names[0] == '25 ZK Bass',
                    (codes[0], names[0]))
    failed += check('and the body moves with them',
                    urbulk.morphing_body(edited, 0) == new)

    named_only = urbulk.set_morphing_preset(d, 0, '0002', '02 Color')
    failed += check('omitting the body leaves it',
                    urbulk.morphing_body(named_only, 0) == urbulk.morphing_body(d, 0))
    failed += check('but still rewrites the code',
                    urbulk.morphing_record(named_only)[0][0] == '0002')

    other = urbulk.morphing_body(edited, 1)
    failed += check('a write on channel 0 leaves channel 1 alone',
                    other == urbulk.morphing_body(d, 1))
    failed += check('and leaves channel 2 alone',
                    urbulk.morphing_body(edited, 2) == urbulk.morphing_body(d, 2))
    failed += check('a channel with no snapshot body is refused',
                    urbulk.morphing_body.__doc__ is not None
                    and _raises(lambda: urbulk.body_windows(urbulk.N_BODY_CH)))

    failed += check('an uncaptured code has no body to send',
                    urbulk.preset_body('9999') is None)
    body = urbulk.preset_body('0001')
    failed += check('a captured factory body is %d bytes' % urbulk.BODY_W,
                    body is not None and len(body) == urbulk.BODY_W,
                    '0001 -> %s' % (None if body is None else len(body)))

    bodies = [urbulk.preset_body(code) for code, _ in urbulk.presets()]
    failed += check('no two factory presets share a body',
                    len(set(bodies)) == len(bodies),
                    '%d distinct of %d' % (len(set(bodies)), len(bodies)))
    failed += check('every factory preset has a captured body',
                    len(bodies) == 34 and all(body is not None for body in bodies),
                    '%d bodies for %d presets' % (len(urbulk.SWEETSPOT_BODY),
                                                  len(urbulk.presets())))
    failed += check('every captured factory body is %d bytes' % urbulk.BODY_W,
                    all(len(body) == urbulk.BODY_W for body in bodies))

    class MidiOut:
        def __init__(self):
            self.frames = []

        def send_message(self, frame):
            self.frames.append(frame)

    class MidiIn:
        def ignore_types(self, **_):
            pass

        def set_callback(self, *_):
            pass

    class Event:
        def clear(self):
            pass

        def wait(self, _):
            return True

    midi_out = MidiOut()
    apply = urproto.UR22C(MidiIn(), midi_out)
    apply.received_sweetspot_apply_event = Event()
    apply.MIDISendSweetSpotApply(0)
    failed += check('Sweet Spot apply sends dspMixFx B-set then B-query',
                    midi_out.frames == [
                        [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x03, 0x00,
                         0x00, 0x36, 0x00, 0x00, 0x00,
                         0x00, 0x00, 0x00, 0x00, 0x78, 0xF7],
                        [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x01, 0x05, 0x02,
                         0x00, 0x00, 0x36, 0x00, 0x00, 0x00, 0xF7],
                    ], midi_out.frames)

    try:
        urbulk.set_morphing_preset(d, 0, '0001', '01 Basic', b'short')
    except ValueError:
        failed += check('a short body is refused', True)
    else:
        failed += check('a short body is refused', False)

    reply_subhdr = [0x01, 0x02, 0x02, 0x00, 0x00, 0x00, 0x00, 0x02]
    reply_body = reply_subhdr + list(urbulk.pack(d))
    reply_n = len(reply_body)
    reply_frame = (
        [0xF0, 0x43, 0x00, 0x3E, (reply_n >> 7) & 0x7F, reply_n & 0x7F, 0x14]
        + reply_body + [(-sum(reply_body)) % 128, 0xF7]
    )
    dump_out = MidiOut()
    dump_ur = urproto.UR22C(MidiIn(), dump_out)

    def reply_on_request(frame):
        dump_out.frames.append(frame)
        if frame == urbulk.REQUEST:
            dump_ur._midi_callback((reply_frame, 0.0), dump_ur)

    dump_out.send_message = reply_on_request
    try:
        got_dump = urbulk.request_dump(dump_ur, timeout=1.0)
        failed += check('request_dump returns payload over UR22C._send',
                        got_dump == d)
    except Exception as exc:
        failed += check('request_dump returns payload over UR22C._send',
                        False, repr(exc))

    def fail_send(_frame):
        raise OSError('port unplugged')

    dump_out.send_message = fail_send
    try:
        urbulk.request_dump(dump_ur, timeout=1.0)
    except urproto.DeviceDisconnected:
        failed += check('request_dump propagates DeviceDisconnected on I/O failure',
                        True)
    except Exception as exc:
        failed += check('request_dump propagates DeviceDisconnected on I/O failure',
                        False, repr(exc))
    else:
        failed += check('request_dump propagates DeviceDisconnected on I/O failure',
                        False, 'did not raise')

    # pack_body / blank_body / user preset store checks
    b01 = urbulk.preset_body('0001')
    failed += check('pack_body round-trips a factory preset body',
                    urbulk.pack_body(urbulk.body_values(b01)) == b01)
    blank = urbulk.blank_body()
    failed += check('blank_body produces 216 bytes',
                    len(blank) == urbulk.BODY_W)
    failed += check('validate_preset_name rejects empty and non-latin1',
                    urbulk.validate_preset_name('')[0] is None
                    and urbulk.validate_preset_name('测试')[0] is None
                    and urbulk.validate_preset_name(' My Vocal ') == ('My Vocal', None))
    failed += check('next_user_code starts at 1001 and skips existing',
                    urbulk.next_user_code([]) == '1001'
                    and urbulk.next_user_code([{'code': '1001'}]) == '1002')
    with tempfile.TemporaryDirectory() as tmpdir:
        store = os.path.join(tmpdir, 'presets.json')
        entries = [{'code': '1001', 'name': 'Test Vox', 'body': blank}]
        urbulk.save_user_presets(entries, store)
        loaded = urbulk.load_user_presets(store)
        failed += check('user preset store round-trips over JSON',
                        loaded == entries, repr(loaded))

    if failed:
        print('%d failed' % failed)
        return 1
    print('all passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
