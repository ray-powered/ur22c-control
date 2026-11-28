#!/usr/bin/env python3
"""Drive the SysEx transport against a simulated device and verify byte encoding/decoding.

    python3 tests/test_urproto_transport.py

Verifies 7-bit SysEx encoding, signed value translation, frame parsing,
meter packet decoding, read-back confirmation, and timeouts without hardware.
"""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))

import urproto                                          # noqa: E402

FAILURES = []


def check(label, ok, detail=''):
    print('%-4s %s%s' % ('ok' if ok else 'FAIL', label,
                         '' if not detail else '   [%s]' % detail))
    if not ok:
        FAILURES.append(label)


class FakeIn:
    """The device's side of the cable, as far as rtmidi is concerned."""

    def __init__(self):
        self.callback = None
        self.ignored = None

    def ignore_types(self, **kw):
        self.ignored = kw

    def set_callback(self, fn, data=None):
        self.callback, self.data = fn, data

    def deliver(self, frame):
        """Push a frame up as if the device had sent it."""
        self.callback((list(frame), 0.0), self.data)


class FakeOut:
    def __init__(self):
        self.sent = []
        self.on_send = None

    def send_message(self, message):
        self.sent.append(list(message))
        if self.on_send:
            self.on_send(list(message))

    def last(self):
        return self.sent[-1] if self.sent else None


def device(answers=True):
    """A UR22C wired to fakes, optionally answering its own queries.

    With answers on, a query frame going out produces the matching reply
    coming back, which is what makes the read-back confirm testable without
    a cable.  The reply value is whatever `box['value']` holds, so a test
    can make the device disagree with what was written - the case that
    matters, because that is what a refused write looks like from here.
    """
    mi, mo = FakeIn(), FakeOut()
    ur = urproto.UR22C(mi, mo)
    box = {'value': None}

    def maybe_answer(msg):
        if not answers:
            return
        if len(msg) == 15 and msg[:9] == [0xF0, 0x43, 0x30, 0x3E, 0x14,
                                          0x01, 0x04, 0x02, 0x00]:
            p1, p0, ch = msg[9], msg[10], msg[13]
            v = box['value'] if box['value'] is not None else 0
            v32 = v & 0xFFFFFFFF
            mi.deliver([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
                        p1, p0, 0x00, 0x00, ch,
                        (v32 >> 28) & 0x7F, (v32 >> 21) & 0x7F,
                        (v32 >> 14) & 0x7F, (v32 >> 7) & 0x7F, v32 & 0x7F,
                        0xF7])
        elif len(msg) == 19 and msg[:8] == [0xF0, 0x43, 0x10, 0x3E, 0x14,
                                            0x01, 0x01, 0x00]:
            v32 = (msg[13] * 128**4 + msg[14] * 128**3 + msg[15] * 128**2
                   + msg[16] * 128 + msg[17])
            box['value'] = (v32 & 0x7FFFFFFF) - (v32 & 0x80000000)

    mo.on_send = maybe_answer
    return ur, mi, mo, box


def meter_frame(slots):
    """(current, peak) pairs in tenths of a dB, as the device sends them."""
    body = []
    for cur, peak in slots:
        for v in (cur, peak):
            hi, lo = divmod(v & 0x3FFF, 128)
            body += [hi, lo]
    return [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x02, 0x03] + body + [0xF7]


def test_the_bytes_of_every_frame_this_sends():
    '''Exact bytes, because a transport is its wire format and nothing else.

    These came off captures of dspMixFx and were matched by hand; if a
    rewrite changes one of them the device stops answering and no other
    test in this repo would notice.
    '''
    ur, mi, mo, _ = device(answers=False)

    ur.MIDISendChangeParameterValue(66, 23, 0)
    check('a parameter write is the 19-byte 0x01/0x01 frame',
          mo.last() == [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x01, 0x00,
                        0, 66, 0x00, 0x00, 0, 0, 0, 0, 0, 23, 0xF7],
          repr(mo.last()))

    ur.MIDISendChangeParameterValue(300, 1, 2)
    check('the id is two 7-bit bytes, high first',
          mo.last()[8:10] == [2, 44] and mo.last()[12] == 2,
          repr(mo.last()[8:13]))

    ur.MIDISendQueryParameterValue(66, 1)
    check('a query is the 15-byte 0x30 0x04 frame',
          mo.last() == [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
                        0, 66, 0x00, 0x00, 1, 0xF7], repr(mo.last()))

    ur.SendKeepalive()
    check('the keepalive is nine bytes and is what arms metering',
          mo.last() == [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x00, 0x04, 0x02, 0xF7],
          repr(mo.last()))

    ur.MIDISendRequestMeters(period_ms=50, seconds=127)
    check('the meter request carries the period and the arming length',
          mo.last() == [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x02, 0x03,
                        50, 127, 0xF7], repr(mo.last()))

    # seconds=0 is a latch that turns metering off until the box is
    # replugged.  It is rejected here rather than sent and regretted.
    try:
        ur.MIDISendRequestMeters(seconds=0)
        check('seconds=0 is refused, not sent', False, 'it was accepted')
    except ValueError:
        check('seconds=0 is refused, not sent', True, '')


def test_values_survive_the_seven_bit_round_trip():
    '''Five septets carry 35 bits and the sign sits at bit 31.

    Pan is the only signed parameter in the tables, so a sign bug would
    show up on exactly one control and nowhere else.
    '''
    ur, mi, mo, _ = device(answers=False)
    for value in (0, 1, 103, 127, 128, 300, -1, -16, 16, 2147483647):
        mo.sent = []
        ur.MIDISendChangeParameterValue(66, value, 0)
        back = urproto.UR22C._sysex_parser(mo.last())
        check('%d survives encode and decode' % value,
              back['type'] == 'change-parameter' and back['value'] == value,
              repr(back))
    mo.sent = []
    ur.MIDISendChangeParameterValue(66, -16, 0)
    check('and a negative really is five full septets, not a short frame',
          mo.last()[13:18] == [15, 127, 127, 127, 112], repr(mo.last()[13:18]))


def test_the_parser_names_each_frame_and_refuses_to_guess():
    ur, mi, mo, _ = device(answers=False)
    P = urproto.UR22C._sysex_parser

    reply = [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
             0, 66, 0x00, 0x00, 1, 0, 0, 0, 0, 23, 0xF7]
    got = P(reply)
    check('a reply carries channel, id and value',
          got == {'type': 'reply-parameter', 'channel': 1, 'param': 66,
                  'value': 23}, repr(got))

    query = [0xF0, 0x43, 0x30, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
             0, 66, 0x00, 0x00, 1, 0xF7]
    check('a query is told apart from a reply', P(query)['type']
          == 'query-parameter', repr(P(query)))

    check('a meter frame is recognised',
          P(meter_frame([(100, 120)] * 89))['type'] == 'meters', '')

    # Dispatch matches the header first and the length second, so a frame
    # this build cannot read is told apart from a frame nobody here sent.
    # The old parser keyed on length alone and both came out 'unknown',
    # which made a truncated reply from the device look like noise from
    # somebody else on the wire.
    for bad, why in ((reply[:-1], 'a reply one byte short'),
                     (reply + [0x00], 'a reply one byte long')):
        got = P(bad)
        check('%s is malformed, not unknown' % why,
              got['type'] == 'malformed' and got['expected'] == 20,
              repr(got))
    check('while an unknown sub-command really is unknown',
          P([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x09, 0x09, 0xF7])['type']
          == 'unknown', '')
    check('and neither is mistaken for the frame nearest it in size',
          P(reply[:-1])['type'] != 'query-parameter', '')

    # Whatever the parser calls it, the callback has to survive it: these
    # arrive on the rtmidi thread, where an exception goes nowhere useful.
    ur2, mi2, _, _ = device(answers=False)
    for frame in (reply[:-1], [0xF0, 0x43, 0x10, 0x3E, 0x14, 0x09, 0x09, 0xF7],
                  [0xF0, 0xF7], []):
        try:
            mi2.deliver(frame)
        except Exception as exc:                       # noqa: BLE001
            check('the callback survives %r' % (frame[:6],), False, repr(exc))
            break
    else:
        check('the callback drops frames it cannot read without raising',
              True, '')


def test_meters_decode_to_tenths_of_a_db():
    P = urproto.UR22C._parse_meter_slots
    slots = P(meter_frame([(-300, -250), (0, 0),
                           (urproto.UR22C.METER_UNUSED,
                            urproto.UR22C.METER_UNUSED),
                           (-120, urproto.UR22C.METER_UNUSED)]))
    check('four slots in, four out', len(slots) == 4, repr(slots))
    check('a level is tenths of a dB and signed',
          slots[0] == (-30.0, -25.0), repr(slots[0]))
    check('zero is zero', slots[1] == (0.0, 0.0), repr(slots[1]))
    check('the unused sentinel is a slot this model does not populate',
          slots[2] is None, repr(slots[2]))
    # The sentinel turns up in the peak field alone, on slots whose current
    # level is real, just after the stream is armed.  Decoded as a number it
    # reads +819.1 dB and throws the peak marker off the top of the meter.
    check('the sentinel in the peak field alone means no peak yet',
          slots[3] == (-12.0, None), repr(slots[3]))


def test_the_callback_puts_each_frame_where_it_belongs():
    ur, mi, mo, _ = device(answers=False)

    mi.deliver(meter_frame([(-300, -250)] * 4))
    check('a meter frame lands in .meters', ur.meters == [(-30.0, -25.0)] * 4,
          repr(ur.meters))
    check('and is timestamped, so a stale frame can be told from a fresh one',
          ur.meters_at > 0, repr(ur.meters_at))

    mi.deliver([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
                0, 66, 0x00, 0x00, 1, 0, 0, 0, 0, 23, 0xF7])
    check('a reply lands in the cache under (channel, id)',
          ur.received_params.get((1, 66)) == 23, repr(ur.received_params))

    # The device sends change-parameter frames on its own when the front
    # panel moves - the MIX knob at about 10 Hz, +48V once per flip.  These
    # were parsed and dropped for a while, so a surface could only ever see
    # what it had asked for.
    ur.received_params.clear()
    mi.deliver([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x01, 0x00,
                2, 96, 0x00, 0x00, 0, 0, 0, 0, 0, 64, 0xF7])
    check('an unsolicited push from the front panel reaches the cache too',
          ur.received_params.get((0, 352)) == 64, repr(ur.received_params))

    ur.received_bulk = None
    mi.deliver([0xF0, 0x43, 0x00, 0x3E, 0x2D, 0x6F, 0x14] + [0] * 60 + [0xF7])
    check('a bulk dump is kept whole for urbulk to parse',
          ur.received_bulk is not None and ur.received_bulk[:4]
          == bytes([0xF0, 0x43, 0x00, 0x3E]), repr(ur.received_bulk[:6]))


def test_a_write_is_confirmed_by_reading_it_back():
    '''The whole silent-refusal detection rests on this answering False.

    The device accepts writes it will not act on - M.B.Comp above 96 kHz is
    the measured case - and says nothing.  What makes that visible anywhere
    is SetParameter querying afterwards and comparing, so "took the write
    and ignored it" has to come back as False rather than as an exception
    or as an optimistic True.
    '''
    ur, mi, mo, box = device()
    check('a write the device keeps confirms True',
          ur.SetParameter(66, 23, 0, confirm_timeout=2) is True, '')

    # The device answers with something else: the shape of a refusal.
    def stubborn(msg):
        if len(msg) == 19:
            return                      # swallow the write, keep the old value
        mo.on_send = None
        try:
            answer(msg)
        finally:
            mo.on_send = stubborn
    answer = mo.on_send
    mo.on_send = stubborn
    check('a write the device ignores confirms False',
          ur.SetParameter(66, 99, 0, confirm_timeout=2) is False, '')
    mo.on_send = answer

    check('confirm=False does not wait for an answer and claims nothing',
          ur.SetParameter(66, 7, 0, confirm=False) is True, '')


def test_a_read_with_nobody_answering_gives_up():
    ur, mi, mo, _ = device(answers=False)
    t0 = time.time()
    got = ur.GetParameter(66, 0, check_timeout=0.3)
    check('GetParameter returns None rather than blocking for ever',
          got is None, repr(got))
    check('and waits about as long as it was told to',
          0.25 <= time.time() - t0 < 2.0, '%.2fs' % (time.time() - t0))


def test_every_read_waits_on_the_same_event():
    '''Pinned because it is a hazard, not because it is a feature.

    There is one threading.Event for all outstanding reads, so anything
    that sets it wakes whoever is waiting - including the device's own
    unsolicited pushes, which arrive at about 10 Hz while the MIX knob
    turns.  GetParameter survives that by re-checking its own key in the
    cache rather than trusting the wake, and this pins that: a push for a
    different id must not make a read for id 66 return the pushed value.

    A rewrite that gives each read its own event would also pass this.
    What must not pass is one that treats the wake as the answer.
    '''
    ur, mi, mo, _ = device(answers=False)
    out = {}

    def reader():
        out['got'] = ur.GetParameter(66, 0, check_timeout=1.5)

    th = threading.Thread(target=reader)
    th.start()
    time.sleep(0.2)
    # the MIX knob, not what the reader asked for
    mi.deliver([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x01, 0x00,
                2, 96, 0x00, 0x00, 0, 0, 0, 0, 0, 64, 0xF7])
    time.sleep(0.2)
    still_waiting = th.is_alive()
    mi.deliver([0xF0, 0x43, 0x10, 0x3E, 0x14, 0x01, 0x04, 0x02, 0x00,
                0, 66, 0x00, 0x00, 0, 0, 0, 0, 0, 23, 0xF7])
    th.join(timeout=2)
    check('a push for another id does not answer this read', still_waiting, '')
    check('and the read returns its own value when it arrives',
          out.get('got') == 23, repr(out.get('got')))


def test_multi_card_discovery_and_disconnect_safety():
    '''Multi-card discovery picks DSP control port (:32) and defaults to card 0.'''
    import urengine
    ports = [
        'Midi Through:Midi Through Port-0 14:0',
        'Steinberg UR22C:Steinberg UR22C MIDI 1 24:0',
        'Steinberg UR22C:Steinberg UR22C MIDI 1 24:32',
        'Steinberg UR22C:Steinberg UR22C MIDI 1 28:0',
        'Steinberg UR22C:Steinberg UR22C MIDI 1 28:32',
    ]
    cards = urproto.list_ur_cards(in_ports=ports, out_ports=ports)
    check('two cards detected', len(cards) == 2, repr(cards))
    check('first card uses control port 24:32 not DIN 24:0',
          cards[0]['in_port'].endswith('24:32') and cards[0]['in_index'] == 2,
          repr(cards[0]))
    check('second card uses control port 28:32 not DIN 28:0',
          cards[1]['in_port'].endswith('28:32') and cards[1]['in_index'] == 4,
          repr(cards[1]))
    check('default card selector picks the first card',
          urproto.select_ur_card(cards, '')['client'] == '24',
          repr(urproto.select_ur_card(cards, '')))
    check('index selector 1 picks the second card',
          urproto.select_ur_card(cards, '1')['client'] == '28',
          repr(urproto.select_ur_card(cards, '1')))
    check('client selector 28 picks the second card',
          urproto.select_ur_card(cards, '28')['client'] == '28',
          repr(urproto.select_ur_card(cards, '28')))

    # Disconnect safety: send failure marks ur.alive False and transitions DeviceBackend
    ur, mi, mo, _ = device()

    def boom(_msg):
        raise RuntimeError('No such device')

    mo.on_send = boom
    backend = urengine.DeviceBackend(ur)
    check('backend starts connected', backend.connected is True, '')
    ok = backend.write(66, 0, 10)
    check('write returns False on device disconnect rather than raising',
          ok is False, repr(ok))
    check('backend marks itself disconnected after I/O failure',
          backend.connected is False and ur.alive is False, '')
    check('keepalive on disconnected backend returns False cleanly',
          backend.keepalive() is False, '')


if __name__ == '__main__':
    test_the_bytes_of_every_frame_this_sends()
    test_values_survive_the_seven_bit_round_trip()
    test_the_parser_names_each_frame_and_refuses_to_guess()
    test_meters_decode_to_tenths_of_a_db()
    test_the_callback_puts_each_frame_where_it_belongs()
    test_a_write_is_confirmed_by_reading_it_back()
    test_a_read_with_nobody_answering_gives_up()
    test_every_read_waits_on_the_same_event()
    test_multi_card_discovery_and_disconnect_safety()
    print('%d failed' % len(FAILURES) if FAILURES else 'all passed')
    sys.exit(1 if FAILURES else 0)
