#!/usr/bin/env python3
"""Offline regression tests for UR22C STREAMING FX slot 3."""

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import urproto
import urfx
import urmixer
import urpanel
import urengine

FAILURES = []


def check(name, passed, detail=''):
    if passed:
        print('ok  ', name)
    else:
        print('FAIL', name, detail)
        FAILURES.append(name)


def test_selectors():
    mixer = urproto.UR22C_Params_Mixer
    expected = {
        'InputFX3Enabled': (262, 0, 1, None),
        'InputFX3Type': (264, 0, 2, 0),
        'PCFX3Enabled': (265, 0, 1, None),
        'PCFX3Type': (267, 0, 1, 0),
        'MainMix3FXEnabled': (268, 0, 1, None),
        'MainMix3FXType': (270, 0, 1, 0),
    }
    for name, prefix in expected.items():
        spec = getattr(mixer, name, None)
        check('%s selector is exact' % name,
              isinstance(spec, tuple) and spec[:4] == prefix, repr(spec))

    check('Input slot 3 labels are exact',
          urengine.value_labels(mixer.InputFX3Type[4]) == {
              0: 'No Effect', 1: 'Gate', 2: 'Comp'})
    check('virtual selector labels are exact',
          urengine.value_labels(mixer.PCFX3Type[4]) == {
              0: 'No Effect', 1: 'Ducker'})
    check('main selector labels are exact',
          urengine.value_labels(mixer.MainMix3FXType[4]) == {
              0: 'No Effect', 1: 'M.B.Comp'})


def test_topology():
    topology = urengine.STREAMING_FX['ur22c']
    inputs = topology['inputs']
    virtual = topology['virtual']
    main = topology['main']

    # No unit_channel on these either.  The two stored Gate/Comp sets are
    # claimed by load order, measured 2026-09-06: loading Gate on Input 1
    # first puts Input 1 on parameter ch0 and Input 2 on ch1, and loading it
    # on Input 2 first swaps them.  This test asserted (0, 0) and (1, 1),
    # which was the same wrong shape the ducker routes carried.
    check('Input 1 and Input 2 have independent selectors and no fixed set',
          [(r['label'], r['selector_channel'], r['instance'],
            'unit_channel' in r) for r in inputs] ==
          [('Input 1', 0, 'InputFX3Instance', False),
           ('Input 2', 1, 'InputFX3Instance', False)], repr(inputs))
    # No ducker route carries a parameter channel, because a route does not
    # have one.  The two stored sets are claimed first-come: enabling DAW then
    # Voice puts DAW on channel 0, and enabling Voice then DAW puts Voice
    # there.  This test asserted a fixed mapping twice, and was wrong twice -
    # first for Music, then for Voice - because each capture it was written
    # from had recorded an activation order and nothing else.
    check('the three ducker routes carry selectors and no parameter channel',
          [(r['label'], r['selector_channel'], r['unit'],
            'unit_channel' in r) for r in virtual] ==
          [('DAW', 0, 'ducker', False), ('Music', 1, 'ducker', False),
           ('Voice', 2, 'ducker', False)], repr(virtual))
    check('the device reports the assignment on PCFX3Instance',
          urproto.UR22C_Params_Mixer.PCFX3Instance[:3] == (266, 0, 2))
    check('M.B.Comp is a singleton with an independent writable bypass',
          len(main) == 1 and main[0]['label'] == 'MAIN' and
          main[0]['unit'] == 'mbcomp' and
          main[0]['instance'] == 'MainMix3FXInstance' and
          'enable_mode' not in main[0], repr(main))
    # All three slot families report their instance one id above Enabled
    check('the three slot families share the Enabled/Instance/Type layout',
          [(getattr(urproto.UR22C_Params_Mixer, n)[0]) for n in
           ('InputFX3Enabled', 'InputFX3Instance', 'InputFX3Type',
            'PCFX3Enabled', 'PCFX3Instance', 'PCFX3Type',
            'MainMix3FXEnabled', 'MainMix3FXInstance', 'MainMix3FXType')] ==
          [262, 263, 264, 265, 266, 267, 268, 269, 270])
    check('Ducker and M.B.Comp are not Other pages',
          'ducker' not in urfx.OTHER_UNITS and
          'mbcomp' not in urfx.OTHER_UNITS)

    backend = urfx.OfflineBackend('ur22c')
    app = urfx.App(backend, 'ur22c', urproto.MODELS['ur22c'])
    mixer = urproto.UR22C_Params_Mixer
    type_specs = {
        route['type']: getattr(mixer, route['type'])
        for route in urengine.streaming_routes('ur22c')
    }
    enable_specs = {
        route['enable']: getattr(mixer, route['enable'])
        for route in urengine.streaming_routes('ur22c')
    }
    for spec in tuple(type_specs.values()) + tuple(enable_specs.values()):
        backend.seed_defaults({(channel, spec[urengine.P_NUM]): spec[urengine.P_DEF]
                               for channel in range(3)
                               if spec[urengine.P_DEF] is not None})
    app.refresh_menu_state()
    app.cache[(0, mixer.InputFX3Type[urengine.P_NUM])] = 1
    app.cache[(0, mixer.InputFX3Enabled[urengine.P_NUM])] = 0
    # The device says which of the two stored Gate/Comp sets this input is
    # on; 1 means parameter channel 0.  Without it the row must stay shut,
    # which the check below the next one asserts.
    app.cache[(0, mixer.InputFX3Instance[urengine.P_NUM])] = 1
    menu = urengine.streaming_menu(app)
    input1 = menu[0]['child'][0]
    check('route resolution labels selected Gate as bypassed',
          input1['label'] == 'Input 1 · Gate · bypassed' and
          input1['payload'] == ('open-streaming-unit', 'gate', 0),
          repr(input1))
    check('STREAMING topology owns route menu construction',
          urfx.streaming_level(app) == menu and urengine.streaming_active(app),
          repr(urfx.streaming_level(app)))


def test_known_parameter_pages():
    gate = dict(urengine.unit_params(urproto.UR22C_Params_Gate))
    # Defaults were None here until 2026-09-06 and are now the device's own:
    # the scene manifest declares 23, 17, 237, 101, 188 and a live read
    # returned exactly those, so this Gate sits where it left the factory.
    check('Gate exposes six controls, five from captures and one measured',
          set(gate) == {'Bypass', 'Threshold', 'Range', 'Attack', 'Hold',
                        'Decay'} and
          gate['Bypass'][:4] == (298, 0, 1, 0) and
          [gate[n][0] for n in ('Threshold', 'Range', 'Attack', 'Hold',
                                'Decay')] == [300, 301, 302, 303, 304] and
          [gate[n][1:4] for n in ('Threshold', 'Range', 'Attack', 'Hold',
                                  'Decay')] ==
          [(1, 73, 23), (0, 73, 17), (57, 283, 237), (0, 213, 101),
           (24, 300, 188)], repr(gate))
    # With real defaults the 2026-08-28 vendor screenshot is a real check
    # rather than a circular one, and it caught Hold: the two-endpoint scale
    # called raw 101 4.653ms where the vendor reads 15.3ms.
    for name, want in (('Threshold', -50.0), ('Range', -56.0),
                       ('Attack', 20.17), ('Hold', 15.3), ('Decay', 150.2)):
        spec = gate[name]
        got = urpanel.scale(spec).value(spec[urengine.P_DEF])
        check('Gate %s renders %g at its default, as the vendor shows it'
              % (name, want),
              got is not None and abs(got - want) <= max(0.3, abs(want) * 0.01),
              repr(got))
    check('UR22C model registers the Gate unit',
          urproto.MODELS['ur22c'].get('gate') is
          urproto.UR22C_Params_Gate)

    comp = dict(urengine.unit_params(urproto.UR22C_Params_Comp))
    check('Comp exposes eight controls, seven from captures and one measured',
          set(comp) == {'Bypass', 'Threshold', 'Ratio', 'Gain', 'Attack',
                        'Release', 'Knee', 'AutoMakeup'} and
          comp['Bypass'][:4] == (306, 0, 1, 0) and
          comp['Threshold'][:4] == (308, 19, 73, 55) and
          comp['Ratio'][:4] == (309, 0, 120, 40) and
          comp['Attack'][:4] == (310, 57, 283, 255) and
          comp['Release'][:4] == (311, 24, 300, 210) and
          comp['Knee'][:4] == (312, 0, 2, 1) and
          comp['Gain'][:4] == (313, 0, 180, 20) and
          comp['AutoMakeup'][:4] == (314, 0, 1, 0), repr(comp))
    check('UR22C model registers the Comp unit',
          urproto.MODELS['ur22c'].get('comp') is
          urproto.UR22C_Params_Comp)

    ducker = dict(urengine.unit_params(urproto.UR22C_Params_Ducker))
    mbcomp = dict(urengine.unit_params(urproto.UR22C_Params_MBComp))
    # Eight, not the vendor's six.  Hold (322) is a real control the V3.0
    # Supplementary Manual's DUCKER page does not show, timed on hardware
    # 2026-09-07 against the scale the Gate's own Hold publishes - see the
    # note on the row.  The count is pinned so that adding a name here stays
    # a decision somebody made rather than something that drifted in.
    check('Ducker exposes eight controls, six of them the vendor\'s',
          set(ducker) == {'Input1Source', 'Input2Source', 'VoiceSource',
                          'Threshold', 'Range', 'Attack', 'Hold', 'Decay'},
          repr(sorted(ducker)))
    check('Ducker Hold is id 322 on the Gate\'s range and scale',
          ducker['Hold'][:4] == (322, 0, 213, 58)
          and ducker['Hold'][4] == urproto.UR22C_Params_Gate.Hold[4],
          repr(ducker['Hold'][:5]))
    check('M.B.Comp exposes the full three-band set plus shared controls',
          set(mbcomp) == {
              'OneKnobEnabled', 'OneKnob', 'Release',
              'LowAttack', 'LowThreshold', 'LowRatio', 'LowGain', 'LowBypass',
              'MidAttack', 'MidThreshold', 'MidRatio', 'MidGain', 'MidBypass',
              'HighAttack', 'HighThreshold', 'HighRatio', 'HighGain',
              'HighBypass', 'LMxover', 'MHxover'}, repr(sorted(mbcomp)))
    check('M.B.Comp per-band ordering is Attack/Threshold/Ratio/Gain/Bypass',
          mbcomp['LowAttack'][0] == 327 and mbcomp['LowThreshold'][0] == 328
          and mbcomp['LowRatio'][0] == 329 and mbcomp['LowGain'][0] == 330
          and mbcomp['LowBypass'][0] == 331 and
          mbcomp['MidAttack'][0] == 332 and mbcomp['HighAttack'][0] == 337
          and mbcomp['HighBypass'][0] == 341, repr(mbcomp))
    check('shared M.B.Comp controls are on the right ids',
          mbcomp['OneKnobEnabled'][0] == 325 and
          mbcomp['OneKnob'][0] == 326 and mbcomp['Release'][0] == 344,
          repr((mbcomp['OneKnobEnabled'], mbcomp['OneKnob'],
                mbcomp['Release'])))
    check('unnamed M.B.Comp ids remain hidden',
          324 not in {s[urengine.P_NUM] for s in mbcomp.values()} and
          345 not in {s[urengine.P_NUM] for s in mbcomp.values()})
    # 315 stays out, and now for a measured reason rather than for want of
    # one.  It is the Ducker's share of the head id every slot-3 block has -
    # Gate 299, Comp 307, M.B.Comp 324, all defaulting to 1 - which looks
    # exactly like a per-unit enable.  The Ducker is the only one of the four
    # testable without a jack, and it is not: 315 reads back both values it
    # is written, and a running duck measures 23 dB deep with it set and
    # 22 dB with it clear.  So the shape does not get to name the other
    # three either.
    check('the Ducker head id stays unnamed',
          315 not in {s[urengine.P_NUM] for s in ducker.values()})


def test_sample_rate_is_read_not_guessed():
    """device_sample_rate parses the driver's line and nothing else.

    The 16.16 fixed-point form in brackets after the frequency is full of
    digits, and a first attempt that swept up every digit on the line read
    44100 Hz as 44100058333.
    """
    import tempfile
    running = (
        'Yamaha Corporation Steinberg UR22C at usb-0000:07:00.4-1.2.1,'
        ' high speed : USB Audio\n\nPlayback:\n  Status: Running\n'
        '    Interface = 1\n    Packet Size = 432\n'
        '    Momentary freq = 44100 Hz (0xb.0e83)\n')
    stopped = running.split('Status:')[0] + 'Status: Stop\n    Altset 1\n'
    other = 'Some Other Card : USB Audio\n  Momentary freq = 192000 Hz (0xc)\n'
    with tempfile.TemporaryDirectory() as root:
        for card, text in (('card0', other), ('card1', running)):
            os.makedirs(os.path.join(root, card))
            with open(os.path.join(root, card, 'stream0'), 'w') as fh:
                fh.write(text)
        check('a running UR-C reports its clock',
              urmixer.device_sample_rate(root) == 44100,
              repr(urmixer.device_sample_rate(root)))
    with tempfile.TemporaryDirectory() as root:
        os.makedirs(os.path.join(root, 'card0'))
        with open(os.path.join(root, 'card0', 'stream0'), 'w') as fh:
            fh.write(stopped)
        check('an idle UR-C answers unknown, not zero',
              urmixer.device_sample_rate(root) is None,
              repr(urmixer.device_sample_rate(root)))
    check('a missing /proc is unknown too',
          urmixer.device_sample_rate('/nonexistent-asound') is None)


class _FakeMixer:
    """Just enough of Mixer for the two methods that judge a refusal."""

    unit = urproto.UR22C_Params_Mixer
    unavailable = urmixer.Mixer.unavailable
    param_label = urmixer.Mixer.param_label
    _report_refused = urmixer.Mixer._report_refused

    def __init__(self, kind='device', rate=None, refused=(), values=None):
        self.backend = type('B', (), {'kind': kind})()
        self.rate, self.refused = rate, set(refused)
        self.values = {} if values is None else dict(values)
        self.model = 'ur22c'
        self.msg = ''

    def say(self, text, seconds=3.0):
        self.msg = text


def test_mbcomp_is_greyed_out_above_96k():
    """The rate gate measured on the hardware 2026-09-05, as the UI sees it.

    Accepted at 48 and 96 kHz, refused at 176.4 and 192, and identical with
    the PCM stream stopped - so the rule is the clock, not the stream.  Gate
    and Ducker took a 1 at every rate and must never be greyed.
    """
    spec = urproto.UR22C_Params_Mixer.MainMix3FXType
    for rate, blocked in ((48000, False), (96000, False),
                          (176400, True), (192000, True)):
        got = _FakeMixer(rate=rate).unavailable(spec)
        check('M.B.Comp %s at %g kHz'
              % ('is unavailable' if blocked else 'can be picked',
                 rate / 1000.0),
              (1 in got) == blocked, repr(got))
    check('an unknown rate does not grey it out on its own',
          _FakeMixer(rate=None).unavailable(spec) == {})
    check('but a refusal already seen keeps it grey while idle',
          1 in _FakeMixer(rate=None, refused=(270,)).unavailable(spec))
    check('offline never greys anything out',
          _FakeMixer(kind='offline', rate=192000).unavailable(spec) == {})
    for name in ('InputFX3Type', 'PCFX3Type'):
        other = getattr(urproto.UR22C_Params_Mixer, name)
        check('%s is not rate limited' % name,
              _FakeMixer(rate=192000).unavailable(other) == {})


def test_a_refused_write_says_so():
    """Optimism that expires in silence is what hid the rate gate."""
    mx = _FakeMixer()
    mx._report_refused([(0, 270)])
    check('a refused M.B.Comp names the reason',
          'MainMix3FXType' in mx.msg and 'kHz' in mx.msg, mx.msg)
    check('and is remembered so the row stays grey', 270 in mx.refused)

    # Ducker shares 2 DSP instances across DAW (ch 0), Music (ch 1), Voice (ch 2).
    ducker_spec = urproto.UR22C_Params_Mixer.PCFX3Type
    full_ducker = _FakeMixer(values={(0, 267): 1, (1, 267): 0, (2, 267): 1})
    got_music = full_ducker.unavailable(ducker_spec, 1)
    check('3rd Ducker route is blocked when 2 instances are active',
          1 in got_music and 'DAW' in got_music[1] and 'Voice' in got_music[1],
          repr(got_music))
    check('already-loaded Ducker routes remain available to turn off',
          full_ducker.unavailable(ducker_spec, 0) == {})
    freed = _FakeMixer(values={(0, 267): 1, (1, 267): 0, (2, 267): 0})
    check('freeing one Ducker instance unblocks the 3rd route',
          freed.unavailable(ducker_spec, 1) == {})

    full_ducker._report_refused([(1, 267)])
    check('a refused PCFX3Type explains the 2-instance Ducker pool limit',
          'PCFX3Type' in full_ducker.msg and '2 Ducker' in full_ducker.msg,
          full_ducker.msg)

    fx1_spec = urproto.UR22C_Params_Mixer.InputFX1Type
    linked = _FakeMixer(values={(0, 0): 1})
    linked_blocked = linked.unavailable(fx1_spec, 0)
    check('stereo link blocks Guitar Amp Classics and Pitch Fix on FX1',
          set(urmixer.LINK_EVICTS) <= set(linked_blocked)
          and 1 not in linked_blocked, repr(linked_blocked))
    linked._report_refused([(0, 182)])
    check('a refused FX1 while linked explains stereo-link limit',
          'InputFX1Type' in linked.msg and 'stereo-linked' in linked.msg,
          linked.msg)
    mono = _FakeMixer(values={(0, 0): 0})
    mono._report_refused([(0, 182)])
    check('a refused FX1 in mono explains DSP resource/slot limit',
          'InputFX1Type' in mono.msg and 'DSP' in mono.msg, mono.msg)

    mx = _FakeMixer()
    mx._report_refused([(1, 213)])
    check('any other refusal is still reported',
          'StreamingInputVolume' in mx.msg, mx.msg)
    mx = _FakeMixer(kind='offline')
    mx._report_refused([(0, 270)])
    check('offline says nothing - its writes always confirm', mx.msg == '')


def test_seconds_and_milliseconds_are_one_scale():
    """Five controls mix the two units in one explain string.

    The ducker's decay is "0:1.3ms; 99:1.0s; 121:5.0s"; only the first unit
    seen became the suffix, so raw 99 printed as 1.000ms where dspMixFx shows
    1.0s - out by a thousand.
    """
    import urpanel
    for unit, name, raw, want in (
            (urproto.UR22C_Params_Ducker, 'Decay', 99, '1.00s'),
            (urproto.UR22C_Params_Ducker, 'Decay', 0, '1.300ms'),
            (urproto.UR22C_Params_Hall, 'ReverbTime', 23, '2.51s'),
            # Plate's interior anchor was a UR44C reading and is gone; its
            # top end still exercises the same seconds handling.
            (urproto.UR22C_Params_Plate, 'ReverbTime', 69, '52.00s')):
        got = urpanel.scale(getattr(unit, name)).text(raw)
        check('%s %s raw %d reads %s' % (unit.__name__, name, raw, want),
              got == want, got)


def test_mbcomp_reads_what_the_vendor_reads():
    """The official panel's own numbers, at the raw values we captured.

    dspMixFx screenshots of the MULTI-BAND COMPRESSOR page, 2026-08-28.  The
    four this table already agreed with are the control: they are what says
    the panel was sitting at the captured defaults rather than somewhere else.
    """
    import urpanel
    m = urproto.UR22C_Params_MBComp
    for name, want in (('LowThreshold', '-20.0dB'), ('LowGain', '+2.0dB'),
                       ('LMxover', '125Hz'), ('MHxover', '3.35kHz'),
                       ('LowAttack', '30.0ms'), ('Release', '75.0ms'),
                       ('LowRatio', '2.00')):
        spec = getattr(m, name)
        got = urpanel.scale(spec).text(spec[urengine.P_DEF])
        check('M.B.Comp %s reads %s' % (name, want), got == want, got)


def test_the_streaming_gate_lives_in_urfx():
    """All unit gating rules live in the shared urengine.GATED table."""
    check('AUTO MAKEUP gates GAIN', urengine.GATED['comp']['ids'] == frozenset(
        (313,)) and urengine.GATED['comp']['gate'] == 314,
        repr(urengine.GATED.get('comp')))
    check('the shared table holds all gated units',
          {'comp', 'mbcomp', 'pitchfix'} <= set(urengine.GATED),
          repr(sorted(urengine.GATED)))
    check('and urfx.GATES aliases urengine.GATED',
          urfx.GATES is urengine.GATED)


def test_no_unit_declares_one_id_twice():
    """A unit with two names on one id has one of them wrong.

    Clean carried Modulation and GateEnabled both on 200 for as long as the
    table has existed; measured 2026-09-05, 200 clamps a written 2 to 1 and
    is the gate, and Modulation is 116.  Checked over every unit, because
    the collision was only ever visible if you went looking for it.
    """
    import collections
    for model, units in sorted(urproto.MODELS.items()):
        for uname, unit in sorted(units.items()):
            ids = [sp[urengine.P_NUM] for _, sp in urengine.unit_params(unit)]
            dupes = {i: n for i, n in collections.Counter(ids).items() if n > 1}
            check('%s %s declares each id once' % (model, uname), not dupes,
                  repr(dupes))


def test_each_amp_owns_its_own_block():
    """Guitar Amp Classics is four 18-id blocks, not four views of Clean's.

    Output, SpeakerType and MicPosition were originally duplicated across all four
    units. Each amp has its own independent 18-id block declared by the device manifest.
    """
    blocks = (('clean', 103, urproto.UR22C_Params_Clean),
              ('crunch', 121, urproto.UR22C_Params_Crunch),
              ('lead', 139, urproto.UR22C_Params_Lead),
              ('drive', 157, urproto.UR22C_Params_Drive))
    # The noise gate sits outside all four 18-id blocks and every amp
    # declares it, because there is one shared gate for whichever amp is loaded.
    shared = {200, 201, 202, 203, 204, 205}
    seen = {}
    for name, base, unit in blocks:
        for pname, spec in urengine.unit_params(unit):
            pid = spec[urengine.P_NUM]
            if pid in shared:
                continue
            check('%s.%s is inside the %s block' % (name, pname, name),
                  base <= pid <= base + 17, 'id %d, block %d..%d'
                  % (pid, base, base + 17))
            check('%s.%s id %d is not another amp\'s' % (name, pname, pid),
                  seen.get(pid, name) == name,
                  'also claimed by %s' % seen.get(pid))
            seen[pid] = name
    # the three that were wrong, at the offsets the manifest puts them
    for offset, pname in ((8, 'Output'), (10, 'SpeakerType'),
                          (12, 'MicPosition')):
        for name, base, unit in blocks:
            spec = getattr(unit, pname)
            check('%s.%s is id %d' % (name, pname, base + offset),
                  spec[urengine.P_NUM] == base + offset, repr(spec[:4]))
    check('Clean.Modulation is 116, measured, not 200',
          urproto.UR22C_Params_Clean.Modulation[urengine.P_NUM] == 116)
    for pname, want in (('GateEnabled', 200), ('GateLevel', 201),
                        ('GateRange', 202), ('GateAttack', 203),
                        ('GateHold', 204), ('GateDecay', 205)):
        check('the gate\'s %s is id %d on all four amps' % (pname, want),
              {getattr(u, pname)[urengine.P_NUM] for _, _, u in blocks} == {want},
              repr(sorted({getattr(u, pname)[urengine.P_NUM]
                           for _, _, u in blocks})))
    # Named off their endpoints, so the endpoints are what the test pins.
    # 57..283 is Attack on the Gate, the Comp and the Ducker alike; 0..213
    # and 24..300 are the Gate's own Hold and Decay.
    for pname, lo, hi in (('GateAttack', 57, 283), ('GateHold', 0, 213),
                          ('GateDecay', 24, 300)):
        spec = getattr(urproto.UR22C_Params_Clean, pname)
        check('%s clamps to %d..%d, as measured' % (pname, lo, hi),
              (spec[urengine.P_MIN], spec[urengine.P_MAX]) == (lo, hi),
              repr(spec[:4]))

    gate = urproto.UR22C_Params_Gate
    check('and those are the Gate unit\'s own three ranges',
          (gate.Attack[1], gate.Attack[2]) == (57, 283) and
          (gate.Hold[1], gate.Hold[2]) == (0, 213) and
          (gate.Decay[1], gate.Decay[2]) == (24, 300))
    claimed = {spec[urengine.P_NUM]
               for _, _, u in blocks
               for _, spec in urengine.unit_params(u)}
    check('206 stays unnamed', 206 not in claimed)
    for _, _, unit in blocks:
        spec = unit.GateRange
        check('GateRange is 202, 0..100, default 0',
              (spec[urengine.P_NUM], spec[urengine.P_MIN],
               spec[urengine.P_MAX], spec[3]) == (202, 0, 100, 0), repr(spec[:4]))
        check('and it carries the measured dB scale, not a percentage',
              spec[4] == '0:-100dB; 100:0dB', repr(spec[4]))


def test_amp_ranges_match_the_sweep():
    """Verify swept endpoint ranges across all four amp blocks.

    Every offset carries the same range in all four blocks, confirming
    the 18-id stride across Clean, Crunch, Lead, and Drive.
    """
    bases = {'clean': 103, 'crunch': 121, 'lead': 139, 'drive': 157}
    swept = {                       # offset -> (min, max), same on all four
        1: (0, 100), 3: (0, 100), 4: (0, 100), 5: (0, 100), 6: (0, 100),
        8: (0, 127), 10: (1, 8), 12: (0, 1), 13: (0, 2),
    }
    byid = {}
    for uname, base in bases.items():
        unit = urproto.MODELS['ur22c'][uname]
        for pname, spec in urengine.unit_params(unit):
            byid[(uname, spec[urengine.P_NUM])] = (pname, spec[1], spec[2])
    for offset, want in sorted(swept.items()):
        for uname, base in sorted(bases.items()):
            got = byid.get((uname, base + offset))
            if got is None:
                continue            # that amp does not name this offset
            pname, lo, hi = got
            check('%s.%s (id %d) is %d..%d'
                  % (uname, pname, base + offset, want[0], want[1]),
                  (lo, hi) == want, 'table says %d..%d' % (lo, hi))
    check('the shared gate is 0..1 and its level 0..100',
          urproto.UR22C_Params_Clean.GateEnabled[1:3] == (0, 1) and
          urproto.UR22C_Params_Clean.GateLevel[1:3] == (0, 100))
    for uname in sorted(bases):
        unit = urproto.MODELS['ur22c'][uname]
        check('%s records that its ranges were swept' % uname,
              'swept on a UR22C' in (unit.__doc__ or ''),
              repr((unit.__doc__ or '')[:60]))


def test_one_knob_marks_but_does_not_refuse():
    """1-Knob is a gate that dims and explains without blocking the write.

    Measured on a UR22C 2026-09-05.  With 325 on, the firmware accepts a
    direct write to all nine per-band Threshold/Ratio/Gain ids - it is the
    vendor's GUI that greys them out.  Refusing them here would invent a
    restriction the device does not have.  What the device really does is
    destructive in a different place: turning 325 *on* discards per-band
    edits, and moving 326 recomputes all nine.
    """
    rule = urfx.GATES.get('mbcomp')
    check('1-Knob gates the nine band Threshold/Ratio/Gain ids',
          rule is not None and rule['ids'] == frozenset(
              (328, 329, 330, 333, 334, 335, 338, 339, 340)),
          repr(rule and sorted(rule['ids'])))
    check('it is keyed on OneKnobEnabled, live while off',
          rule['gate'] == 325 and rule['live'] == (0,))
    check('and it marks rather than refuses',
          rule.get('refuse', True) is False)
    check('comp still refuses writes while auto-makeup is on',
          urfx.GATES['comp'].get('refuse', True) is True)
    check('pitchfix marks derived notes without refusing edits (edits flip Scale to Custom)',
          urfx.GATES['pitchfix'].get('refuse', True) is False)
    # Attack and Release are not driven by 1-Knob and must not be dimmed
    for name in ('LowAttack', 'MidAttack', 'HighAttack', 'Release'):
        pid = getattr(urproto.UR22C_Params_MBComp, name)[urengine.P_NUM]
        check('%s is not gated by 1-Knob' % name, pid not in rule['ids'],
              'id %d' % pid)
    check('enabling 1-Knob is recorded as destructive',
          'discards' in (urproto.UR22C_Params_MBComp
                         .OneKnobEnabled[urengine.P_NOTES] or ''),
          repr(urproto.UR22C_Params_MBComp.OneKnobEnabled[urengine.P_NOTES]))


def test_revx_ranges_were_swept():
    """REV-X was 34 parameters with no evidence of any kind until 2026-09-05.

    Swept with both returns muted so nothing was audible.  Hall, Room and
    Plate measured byte-identical, which is the check that says they really
    are one block reshaped by ReverbType rather than three - the arrangement
    the amps were wrongly given.
    """
    import urpanel
    shared = {66: (0, 69), 67: (0, 10), 68: (0, 127), 69: (0, 52),
              70: (34, 60), 71: (0, 31), 72: (1, 10), 73: (1, 14),
              74: (0, 63), 76: (1, 59)}
    types = {'hall': urproto.UR22C_Params_Hall,
             'room': urproto.UR22C_Params_Room,
             'plate': urproto.UR22C_Params_Plate}
    for uname, unit in sorted(types.items()):
        for pname, spec in urengine.unit_params(unit):
            want = shared.get(spec[urengine.P_NUM])
            if want is None:
                continue
            check('%s.%s (id %d) is %d..%d'
                  % (uname, pname, spec[urengine.P_NUM], want[0], want[1]),
                  (spec[1], spec[2]) == want, 'table says %d..%d'
                  % (spec[1], spec[2]))
    for pname, want in (('Stereo', (0, 1)), ('DelayTime', (1, 13000)),
                        ('HighRatio', (1, 10)), ('Feedback', (64, 127))):
        spec = getattr(urproto.UR22C_Params_Delay, pname)
        check('delay.%s is %d..%d' % (pname, want[0], want[1]),
              (spec[1], spec[2]) == want, 'table says %d..%d'
              % (spec[1], spec[2]))
    check('ReverbType is 0..3 - Hall, Room, Plate and Delay',
          urproto.UR22C_Params_Mixer.ReverbType[1:3] == (0, 3),
          repr(urproto.UR22C_Params_Mixer.ReverbType[:5]))
    check('ids 64 and 75 stay unnamed', not any(
        spec[urengine.P_NUM] in (64, 75)
        for u in list(types.values()) + [urproto.UR22C_Params_Delay]
        for _, spec in urengine.unit_params(u)))
    for uname, unit in (('hall', urproto.UR22C_Params_Hall),
                        ('room', urproto.UR22C_Params_Room),
                        ('plate', urproto.UR22C_Params_Plate),
                        ('delay', urproto.UR22C_Params_Delay)):
        check('%s records that it was swept' % uname,
              'Swept on a UR22C' in (unit.__doc__ or ''))
    # A UR22C does have the Delay reverb: firmware V3 added it, and the
    # Operation Manual that says "Settings: Hall, Room, Plate" is an older
    # revision than the firmware.  Removed on the manual's word 2026-09-05
    # and put straight back when a dspMixFx screenshot showed the type menu
    # reading Delay.  The check is here so nobody does it again.
    check('a UR22C is offered the Delay reverb',
          'delay' in urproto.MODELS['ur22c'],
          repr(sorted(urproto.MODELS['ur22c'])))
    check('and ReverbType reaches it',
          urproto.UR22C_Params_Mixer.ReverbType[1:3] == (0, 3),
          repr(urproto.UR22C_Params_Mixer.ReverbType[:5]))
    # The DELAY window in that screenshot, against the table's defaults.
    # Stereo is not checked: the shot has STEREO selected, which is where the
    # operator had left it, not the stored default - a screenshot shows state,
    # and only a value that matches a *default* says anything about the table.
    for name, want in (('DelayTime', 240.0), ('Feedback', 15.0),
                       ('HighRatio', 0.8)):
        spec = getattr(urproto.UR22C_Params_Delay, name)
        got = urpanel.scale(spec).value(spec[urengine.P_DEF])
        check('Delay %s reads %g, as the vendor window shows it' % (name, want),
              got is not None and abs(got - want) < 0.01, repr(got))
    # The law the same window shows: raw/10 exactly, so the scale must be
    # straight.  It was read as log - a 13000x span with no interior anchor to
    # contradict it - and the default came out 400 times short.
    sc = urpanel.scale(urproto.UR22C_Params_Delay.DelayTime)
    check('delay time is a straight scale, not a log one', not sc.log)
    for raw in (1, 1200, 2400, 6500, 13000):
        check('delay raw %d is %g ms' % (raw, raw / 10.0),
              abs(sc.value(raw) - raw / 10.0) < 0.01, repr(sc.value(raw)))
    for name, lo, hi in (('Hall', '103ms', '31.00s'), ('Room', '152ms', '45.30s'),
                         ('Plate', '176ms', '52.00s')):
        spec = getattr(getattr(urproto, 'UR22C_Params_' + name), 'ReverbTime')
        sc = urpanel.scale(spec)
        check('%s reverb time reads %s to %s, as the manual gives it'
              % (name, lo, hi),
              (sc.text(spec[1]), sc.text(spec[2])) == (lo, hi),
              '%s - %s' % (sc.text(spec[1]), sc.text(spec[2])))


class _FakeApp:
    """Enough of urfx.App to exercise the 1-Knob guard's edges."""
    oneknob_guard = urfx.App.oneknob_guard
    ONEKNOB_COST = urfx.App.ONEKNOB_COST

    def __init__(self, unit='mbcomp'):
        self.unit_name, self.channel = unit, 0
        self.cache, self.opened = {(0, 325): 0}, {}

    def key_of(self, spec):
        return (self.channel, spec[urengine.P_NUM])

    def edit(self, pid, was, now):
        self.opened[(0, pid)] = was
        self.cache[(0, pid)] = now
        return self


def test_slot_instance_is_read_not_assumed():
    """streaming_unit resolves the ducker's channel from id 266.

    Measured 2026-09-06: the two stored parameter sets are claimed
    first-come, so no route owns one.  266 reports the assignment per
    selector channel - 0 for "holding none", otherwise the parameter channel
    plus one - and it agreed with an independent discriminator (claiming an
    instance reloads it) in all three activation orders.

    A route holding nothing must resolve to no channel rather than to a
    default, because a default here is somebody else's settings.
    """
    class App:
        model = 'ur22c'
        units = {'mixer': urproto.UR22C_Params_Mixer,
                 'ducker': urproto.UR22C_Params_Ducker}
        unit_name, channel = None, 0
        backend = type('B', (), {'kind': 'device'})()

        def __init__(self, owned=()):
            spec = urproto.UR22C_Params_Mixer.PCFX3Instance
            self.cache = {(ch, spec[urengine.P_NUM]): v for ch, v in owned}

    routes = {r['label']: r for r in urengine.streaming_routes('ur22c')}
    # DAW claimed first, then Voice: 266 reads 1 and 2 on their selectors
    app = App([(0, 1), (2, 2)])
    for label, want in (('DAW', 0), ('Voice', 1)):
        unit, ch = urengine.streaming_unit(app, routes[label])
        check('%s resolves to parameter channel %d' % (label, want),
              (unit, ch) == ('ducker', want), repr((unit, ch)))
    check('Music, holding none, resolves to no channel',
          urengine.streaming_unit(app, routes['Music']) == ('ducker', None))
    # the same two routes the other way round
    app = App([(0, 2), (2, 1)])
    for label, want in (('DAW', 1), ('Voice', 0)):
        unit, ch = urengine.streaming_unit(app, routes[label])
        check('reversed, %s resolves to parameter channel %d' % (label, want),
              (unit, ch) == ('ducker', want), repr((unit, ch)))
    # nothing claimed at all
    app = App()
    check('with nothing enabled no route claims a channel',
          all(urengine.streaming_unit(app, routes[n])[1] is None
              for n in ('DAW', 'Music', 'Voice')))
    # M.B.Comp is a genuine singleton and keeps its static channel
    # MAIN has a single instance, so 269 reads 1 whenever M.B.Comp is
    # loaded and 0 when it is not - the same shape, read the same way.
    main = [r for r in urengine.streaming_routes('ur22c')
            if r.get('unit') == 'mbcomp'][0]
    spec = urproto.UR22C_Params_Mixer.MainMix3FXInstance
    loaded = App(); loaded.cache = {(0, spec[urengine.P_NUM]): 1}
    check('MAIN with M.B.Comp loaded resolves to its one set',
          urengine.streaming_unit(loaded, main) == ('mbcomp', 0))
    # MAIN falls back to its one set when the slot is empty, which is not a
    # guess - the family has a single instance and the block takes writes
    # while empty, measured 2026-09-05.
    empty = App(); empty.cache = {(0, spec[urengine.P_NUM]): 0}
    check('MAIN with No Effect still resolves to its one set',
          urengine.streaming_unit(empty, main) == ('mbcomp', 0))
    # A two-instance family holding nothing has nothing to point at, and the
    # menu row must stay shut rather than open somebody else's set.
    routes = {r['label']: r for r in urengine.streaming_routes('ur22c')}
    none_held = App()
    none_held.cache = {}
    for label in ('Input 1', 'DAW'):
        unit, ch = urengine.streaming_unit(none_held, routes[label])
        check('%s holding nothing resolves to no set' % label, ch is None,
              repr((unit, ch)))
    shut = urengine.streaming_menu_item(none_held, routes['DAW'])
    check('and its menu row will not open',
          shut['disabled'] and shut['payload'] is None and
          'instance id' in (shut['note'] or ''), repr(shut))


def test_instance_id_counts_across_pools():
    """263 counts sets across every effect the slot holds, not within one.

    Measured 2026-09-07: the input slot reads 1 and 2 for its two Gate sets
    and 3 and 4 for its two Comp sets, because Gate and Comp have a pool
    each - Input 1 on Gate with Input 2 on Comp reads 1 and 3, both of them
    the first set of their own block.  Confirmed by the reload discriminator
    in every combination.

    The first pass at this only ever loaded Gate, saw 1 and 2, read them as a
    plain instance index and shipped `raw - 1`.  That sends Comp to channels
    2 and 3 of a block with two.
    """
    routes = {r['label']: r for r in urengine.streaming_routes('ur22c')}

    class App:
        model, unit_name, channel = 'ur22c', None, 0
        units = {'mixer': urproto.UR22C_Params_Mixer}
        backend = type('B', (), {'kind': 'device'})()

        def __init__(self, value):
            pid = urproto.UR22C_Params_Mixer.InputFX3Instance[urengine.P_NUM]
            self.cache = {(0, pid): value}

    for value, want, what in ((1, 0, 'Gate 1'), (2, 1, 'Gate 2'),
                              (3, 0, 'Comp 1'), (4, 1, 'Comp 2')):
        got = urengine.slot_instance(App(value), routes['Input 1'])
        check('263=%d (%s) resolves to parameter channel %d'
              % (value, what, want), got == want, repr(got))
    check('263=0 resolves to no channel',
          urengine.slot_instance(App(0), routes['Input 1']) is None)
    check('the declaration covers all four positions',
          urproto.UR22C_Params_Mixer.InputFX3Instance[1:3] == (0, 4),
          repr(urproto.UR22C_Params_Mixer.InputFX3Instance[:5]))
    # Every route says how many sets one effect has, because the modulus
    # depends on it and cannot be guessed from the value.
    for label, sets in (('Input 1', 2), ('Input 2', 2), ('DAW', 2),
                        ('Music', 2), ('Voice', 2), ('MAIN', 1)):
        check('%s declares %d set(s) per effect' % (label, sets),
              routes[label].get('sets') == sets, repr(routes[label]))


def test_one_knob_asks_before_it_discards():
    """Turning 1-Knob on is destructive, so it asks - but only when it costs.

    Measured: 325=1 discards every per-band edit and turning it off again
    restores nothing.  Same shape as the FX-slot reload guard, and armed the
    same way - only when there is work to lose, because stopping to ask on a
    unit nobody has touched is noise.
    """
    spec = urproto.UR22C_Params_MBComp.OneKnobEnabled
    check('an untouched unit is not interrupted',
          _FakeApp().oneknob_guard(spec, 1) is None)
    got = _FakeApp().edit(328, 107, 90).edit(327, 17, 25) \
        .oneknob_guard(spec, 1)
    check('edited bands raise the guard, and count',
          got is not None and '2 band value' in got[0], repr(got))
    already = _FakeApp().edit(328, 107, 90)
    already.cache[(0, 325)] = 1
    check('already on is not the edge, so it does not re-ask',
          already.oneknob_guard(spec, 1) is None)
    check('turning it off never asks',
          _FakeApp().edit(328, 107, 90).oneknob_guard(spec, 0) is None)
    check('another id in the same unit does not ask',
          _FakeApp().edit(328, 107, 90).oneknob_guard(
              urproto.UR22C_Params_MBComp.LowGain, 1) is None)
    check('another unit does not ask',
          _FakeApp('comp').edit(328, 107, 90).oneknob_guard(spec, 1) is None)
    check('Attack and Release count as work, because 325 resets them too',
          {327, 332, 337, 344} <= urfx.App.ONEKNOB_COST,
          repr(sorted(urfx.App.ONEKNOB_COST)))


def test_the_refusals_live_under_the_surfaces_not_on_them():
    '''A rule enforced only in a UI is a rule about that UI.

    +48V, the whole-scene reset and the range on a named write were each
    checked in the tools and nowhere else, so a probe, a script or a second
    front end reached the device with nothing in between - and this repo has
    six probes that call urproto directly.  Adding a mouse showed the
    shape of the problem in miniature: a second input path grows its own set
    of refusals unless it goes through the first one's.  A GTK front end is
    a much larger second path than a mouse.

    So the refusal sits at the one place every write passes through, and the
    surfaces keep their own wording for the same ids.
    '''
    class Out:
        def __init__(self):
            self.sent = []

        def send_message(self, m):
            self.sent.append(m)

    ur = urproto.UR22C.__new__(urproto.UR22C)
    ur.midi_out = Out()

    try:
        ur.MIDISendChangeParameterValue(40, 1)
        check('+48V is refused at the transport', False, 'it was sent')
    except urproto.RefusedWrite as exc:
        check('+48V is refused at the transport', True, str(exc)[:40])
    try:
        ur.MIDISendChangeParameterValue(352, 0)
        check('MixBalance is refused at the transport', False, 'it was sent')
    except urproto.RefusedWrite as exc:
        check('MixBalance is refused at the transport', True, str(exc)[:40])
    check('and nothing went out', not ur.midi_out.sent,
          '%r' % (ur.midi_out.sent,))

    ur.MIDISendChangeParameterValue(41, 1)
    check('an ordinary id still goes out', len(ur.midi_out.sent) == 1, '')

    # Liftable, because a probe asking whether the box takes it is a real
    # thing to want - but only by saying so.
    ur.allow_switch_writes('a test, checking the door opens')
    ur.MIDISendChangeParameterValue(40, 1)
    check('an explicit override lifts it', len(ur.midi_out.sent) == 2, '')

    # The two tables name the same ids.  urengine keeps its own wording for the
    # surface; what must not drift is which ids are on the list.
    check('the surface and the transport refuse the same ids',
          set(urengine.HARDWARE['ur22c']) == set(urproto.NEVER_WRITE),
          '%r vs %r' % (sorted(urengine.HARDWARE['ur22c']),
                        sorted(urproto.NEVER_WRITE)))

    # There used to be a ResetConfig here that wrote a captured UR44C scene
    # over every parameter on the device, and three checks that it refused
    # anything short of a typed-out confirmation.  It is gone, along with
    # the blob, and the strongest thing to assert about a whole-device
    # overwrite is that the code cannot perform one at all.
    check('there is no whole-scene overwrite to refuse',
          not hasattr(urproto.UR22C, 'ResetConfig')
          and not hasattr(urproto, 'initialize_bulk_message'), '')
    check('and one model is declared, the one anybody can test',
          list(urproto.MODELS) == ['ur22c'], repr(list(urproto.MODELS)))

    # And it reaches the surfaces as a failed write, not as a traceback out
    # of curses.wrapper - which would leave a wrecked terminal and no
    # message, the worst way for a refusal to present itself.
    class Refusing:
        def MIDISendChangeParameterValue(self, param, value, channel):
            raise urproto.RefusedWrite('id %d: no' % param)

    backend = urengine.DeviceBackend.__new__(urengine.DeviceBackend)
    backend.ur = Refusing()
    check('a refused write comes back False, not as an exception',
          backend.write(40, 0, 1) is False, '')

    try:
        urproto.UR22C.SetParameterByName(
            ur, urproto.UR22C_Params_Mixer, 'MonitorDAWVolume', 999)
        check('a named write checks its range', False, 'it was accepted')
    except ValueError as exc:
        # Not an assert: python -O deletes those, and a bounds check that
        # a flag can remove is not a bounds check.
        check('a named write checks its range', True, str(exc))


def test_the_destructive_ones_say_what_they_cost():
    """Verify notes explain both the destructive action and what specifically is lost."""
    m = urproto.UR22C_Params_Mixer
    mb = urproto.UR22C_Params_MBComp
    cases = (
        ('InputStereo', m.InputStereo, ('overwrit',), ('not give them back',)),
        ('InputReverbSend', m.InputReverbSend, ('link',), ('for good',)),
        ('MainMix3FXType', m.MainMix3FXType, ('gated', 'rate'), ('silent',)),
        ('OneKnobEnabled', mb.OneKnobEnabled, ('destructive',),
         ('discards', 'restores nothing')),
        ('OneKnob', mb.OneKnob, ('overwrit',), ('direct write', 'still take')),
    )
    for name, spec, says, costs in cases:
        note = (spec[urengine.P_NOTES] or '').lower()
        check('%s says it is dangerous' % name,
              any(w in note for w in says), repr(note[:70]))
        check('%s says what that costs' % name,
              any(w in note for w in costs), repr(note[:90]))


def test_pitch_fix_counts_octaves_the_way_the_vendor_does():
    """Raw 0 is C-2, not C2, and the arithmetic forces it.

    The note limits are MIDI note numbers over 0..127 and the top is G8, so
    the bottom is 127 semitones below G8: G8 is 127, C8 is 120, and counting
    octaves down from there lands on C-2 at raw 0 - Yamaha's numbering, where
    middle C is C3.  The table said "0:C2", which names a real note that is
    actually raw 48, so a reader setting a low limit of C2 would have been
    told to write 0 and cut nothing.

    Confirmed against the vendor's own PITCH FIX panel, whose two limit
    sliders are labelled C-2 at the left end and G8 at the right.
    """
    pf = urproto.UR22C_Params_PitchFix
    for pname in ('NoteLowLimit', 'NoteHighLimit'):
        spec = getattr(pf, pname)
        lo, hi = spec[urengine.P_MIN], spec[urengine.P_MAX]
        check('%s spans the 128 MIDI notes' % pname, (lo, hi) == (0, 127),
              repr((lo, hi)))
        lab = urpanel.labels_of(spec)
        check('%s calls raw 0 C-2' % pname, lab.get(0) == 'C-2', repr(lab))
        check('%s calls raw 127 G8' % pname, lab.get(127) == 'G8', repr(lab))
        # the two anchors have to be 127 semitones apart or one of them is wrong
        names = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B']
        def number(text):
            i = 2 if len(text) > 1 and text[1] == '#' else 1
            return names.index(text[:i]) + (int(text[i:]) + 2) * 12
        check('%s: C-2 to G8 is exactly the 0..127 span' % pname,
              number(lab[127]) - number(lab[0]) == 127,
              '%d' % (number(lab[127]) - number(lab[0])))
    # Everything the vendor panel shows has a home in the table, the pitch
    # shift included - it is 272, in cents, with 360 choosing the step size.
    check('the pitch shift is ID 272 and reaches an octave either way',
          (pf.Pitch[urengine.P_NUM], pf.Pitch[urengine.P_MIN],
           pf.Pitch[urengine.P_MAX]) == (272, -1200, 1200), repr(pf.Pitch[:4]))
    check('and Chromatic is one of the scales it can be set to',
          'Chromatic' in (pf.Scale[4] or ''), repr(pf.Scale[4]))

    # Every default in this unit against the device's own scene manifest.
    # Pitch Fix can carry this check where the REV-X types cannot: it is one
    # instance in its own block, so the manifest has exactly one value per id,
    # while Hall, Room and Plate share ids 66-74 and the manifest can only
    # hold whichever was loaded.
    #
    # Three of these were wrong until 2026-09-19 - Speed 49, Tolerance 64 and
    # Scale 0 against the device's 100, 50 and 7 - and wrong defaults are not
    # cosmetic here: urfx binds 'd' to write a parameter back to this column.
    import json, os
    man = {r['id']: r.get('default') for r in json.load(open(os.path.join(
        os.path.dirname(__file__), '..', 'data',
        'ur22c_manifest.json')))}
    for pname, spec in urengine.unit_params(pf):
        want = man.get(spec[urengine.P_NUM])
        if want is None:
            continue
        check('%s default matches the manifest' % pname,
              spec[urengine.P_DEF] == want,
              'table %r, manifest %r' % (spec[urengine.P_DEF], want))


def test_the_block_heads_are_named_only_where_they_were_measured():
    """Six ids sat in front of the Gate and the Comp and needed a jack.

    With a microphone on Input 1 and the unit loaded on slot 3, the middle
    one of each three turns out to be a bypass inside the unit - at 1 the
    audio comes back to exactly the level it has with the unit not acting,
    -18 against -18 for the Gate and -16 against -16 for the Comp, measured
    both ways round.  Those two are named.

    The other four are not, and that is the finding rather than a gap.  297
    and 305 moved nothing observable at any of their three values; 299 and
    307 move the gain-reduction slot and not the audio, which is the same
    answer the Ducker's 315 gave.  All four of the slot-3 blocks have a head
    id defaulting to 1 that looks exactly like a per-unit enable, and both
    that could be tested are not one.
    """
    gate, comp = urproto.UR22C_Params_Gate, urproto.UR22C_Params_Comp
    claimed = {s[urengine.P_NUM]
               for u in (gate, comp)
               for _, s in urengine.unit_params(u)}
    check('the two bypasses are named', {298, 306} <= claimed, repr(sorted(claimed)))
    check('and the four that were not measured are still unnamed',
          not ({297, 299, 305, 307} & claimed),
          repr(sorted({297, 299, 305, 307} & claimed)))
    for unit, name in ((gate, 'Gate'), (comp, 'Comp')):
        note = (unit.Bypass[urengine.P_NOTES] or '').lower()
        check('%s.Bypass says it is the unit\'s, not the slot\'s' % name,
              'slot' in note and 'unit' in note, repr(note[:70]))


if __name__ == '__main__':
    test_selectors()
    test_topology()
    test_known_parameter_pages()
    test_sample_rate_is_read_not_guessed()
    test_mbcomp_is_greyed_out_above_96k()
    test_a_refused_write_says_so()
    test_seconds_and_milliseconds_are_one_scale()
    test_mbcomp_reads_what_the_vendor_reads()
    test_the_streaming_gate_lives_in_urfx()
    test_no_unit_declares_one_id_twice()
    test_each_amp_owns_its_own_block()
    test_the_refusals_live_under_the_surfaces_not_on_them()
    test_the_destructive_ones_say_what_they_cost()
    test_the_block_heads_are_named_only_where_they_were_measured()
    test_pitch_fix_counts_octaves_the_way_the_vendor_does()
    test_amp_ranges_match_the_sweep()
    test_one_knob_marks_but_does_not_refuse()
    test_revx_ranges_were_swept()
    test_slot_instance_is_read_not_assumed()
    test_instance_id_counts_across_pools()
    test_one_knob_asks_before_it_discards()
    if FAILURES:
        print('%d failed: %s' % (len(FAILURES), ', '.join(FAILURES)))
        sys.exit(1)
    print('all passed')
