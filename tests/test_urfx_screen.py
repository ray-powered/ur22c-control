#!/usr/bin/env python3
'''Drive urfx.py in a pty and read the screen it actually draws.

    python3 tests/test_urfx_screen.py

Runs against --offline, so it needs no hardware and writes to nothing.

The pty and pyte plumbing is tests/test_harness.py's - see the long note
at the top of that file for why a curses screen has to be replayed into a
grid to be judged at all, and for why the arrow keys have to be SS3 and not
CSI.  Only the program being driven is different.

What is under test here is the thing urfx exists for: that moving the cursor
and changing a value are two separate acts.  In urengine.py an arrow key is a
write, so "did the cursor move" and "did the device change" are the same
question.  Here they are not, and every check below is one half or the other:

  * left and right walk a row of knobs and write nothing
  * enter picks a knob up; the arrows then move a number that has not been
    sent, and the cached value stays where it was
  * esc puts it back and sends nothing; enter sends it once
  * u returns a cell to what it read when the unit was opened, and the
    status line counts what has moved

The footer is the cursor's witness: it names the parameter under the cursor,
its id and its raw value, so "the cursor moved" and "the value did not" are
both readable off one line.  While a cell is held that line says HELD and
carries `from -> to`, which is the pending value that has not gone out.
'''
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)

from harness import (Tui, check, FAILURES,  # noqa: E402
                               UP, DOWN, LEFT, RIGHT)
import urengine  # noqa: E402
import urfx  # noqa: E402
import urproto  # noqa: E402


class Fx(Tui):
    prog = 'urfx.py'

    def goto_unit(self, name):
        """Use the hierarchy rather than relying on the removed flat tabs."""
        if name == 'morphing':
            # Other pages > Sweet Spot Preset Editor > Input 1 > Edit current
            self.send('mjjjj\rj\r\rj\r', 1.4)
        elif name == 'mixer':
            # Other pages > Mixer; STREAMING now precedes Other pages.
            self.send('mjjjj\r\r', 1.2)
        elif name == 'chstrip':
            # Input 1 > loaded Ch.Strip > Live controls
            self.send('m\r\r\r', 1.0)
        elif name == 'mbcomp':
            # STREAMING > MAIN > selected M.B.Comp settings.
            self.send('mjjj\rjj\r\r', 1.3)
        elif name == 'pitchfix':
            # Input 1 > All input FX settings > Pitch Fix
            self.send('m\rjj\rjjjjj\r', 1.4)
        else:
            return False
        labels = {'morphing': 'Snapshot ', 'mixer': 'Other pages > Mixer',
                  'chstrip': '> Ch.Strip', 'mbcomp': 'MAIN > M.B.Comp',
                  'pitchfix': '> Pitch Fix'}
        return labels[name] in self.lines()[0]


def foot(t):
    """The footer line: what the cursor is on, and what it reads."""
    for line in t.lines():
        bare = line.strip()
        if bare.startswith('HELD ') or bare.startswith('SWEET SPOT DATA '):
            # The preset cell has no id to report - it is not a parameter -
            # so it gets a line of its own shape.
            return bare
        if '  id ' in line:
            # Not `and ' raw '`: a cell urfx refuses to pick up has no raw
            # value on the line, only its name, its id and the reason.
            return bare
    return ''


def name_at(t):
    line = foot(t)
    if line.startswith('HELD '):
        return line.split()[1]
    if line.startswith('SWEET SPOT DATA '):
        return 'SweetSpot'
    return line.split()[0] if line else ''


def raw_at(t):
    """The raw value the footer reports for the cell under the cursor."""
    parts = foot(t).split()
    if 'raw' in parts:
        return parts[parts.index('raw') + 1]
    return ''


def pending(t):
    """The value a held cell would be sent to, or None if nothing is held."""
    line = foot(t)
    if not line.startswith('HELD '):
        return None
    # A footer caught half-drawn has the HELD prefix and not yet the arrow,
    # and splitting on a separator that is not there yet gives one element -
    # so [1] raises instead of this returning "nothing pending", and the
    # raise takes the rest of the file with it.  Same shape as the NoteC
    # crash in test_harness.py.
    parts = line.split('->')
    if len(parts) < 2 or not parts[1].split():
        return None
    return parts[1].split()[0]


def status(t):
    return t.lines()[-1]


def walk_to(t, want, keys, limit=12):
    """Press keys until the cursor is on `want`.  Returns whether it got there."""
    for _ in range(limit):
        if name_at(t) == want:
            return True
        t.send(keys, 0.25)
    return name_at(t) == want


def test_arrows_move_and_do_not_write():
    """Left and right walk the row of knobs.  In a browser that writes on every arrow they would adjust."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('the panel opens with the cursor on something',
              name_at(t) != '', foot(t))
        ok = walk_to(t, 'CompRelease', DOWN)
        check('down reaches the compressor knob row', ok, foot(t))

        before = raw_at(t)
        t.send(LEFT, 0.3)
        check('left moves to the knob drawn next to it',
              name_at(t) == 'CompAttack', foot(t))
        t.send(LEFT, 0.3)
        check('and again, to the one next to that',
              name_at(t) == 'CompDrive', foot(t))
        t.send(RIGHT, 0.3)
        check('right comes back the way it went',
              name_at(t) == 'CompAttack', foot(t))
        t.send(RIGHT, 0.3)
        check('and back to where it started',
              name_at(t) == 'CompRelease', foot(t))
        check('four arrow presses wrote nothing', raw_at(t) == before,
              'raw %s, was %s' % (raw_at(t), before))
        check('and the status line has nothing to report',
              '->' not in status(t), status(t))
    finally:
        t.close()


def test_the_cursor_crosses_a_section_boundary():
    """Nothing to the right inside this section, so it leaves the section."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        ok = walk_to(t, 'CompKnee', DOWN)
        check('down reaches the knee switch', ok, foot(t))
        t.send(RIGHT, 0.3)
        check('right leaves the compressor for the section beside it',
              name_at(t).startswith('CompSideCh'), foot(t))
    finally:
        t.close()


def test_enter_picks_it_up_and_esc_puts_it_back():
    """Pick up, hear each step, esc writes the opened value back."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        walk_to(t, 'CompRelease', DOWN)
        before = raw_at(t)
        t.send('\r', 0.4)
        check('enter picks the cell up', foot(t).startswith('HELD'), foot(t))
        check('and the footer says how to put it back',
              'esc cancel' in foot(t), foot(t))

        t.send(RIGHT, 0.3)
        t.send(RIGHT, 0.3)
        check('the arrows move the value',
              pending(t) == str(int(before) + 2),
              '%s -> %s' % (before, pending(t)))
        check('and each step is already written',
              (foot(t).split()[2:3] or [None])[0] == pending(t), foot(t))

        t.send('\x1b', 0.5)
        check('esc lets go', not foot(t).startswith('HELD'), foot(t))
        check('the value is back where it was', raw_at(t) == before,
              'raw %s, was %s' % (raw_at(t), before))
        check('and it says it put it back', 'restored' in status(t),
              status(t))
    finally:
        t.close()


def test_enter_again_lets_go():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        walk_to(t, 'CompRelease', DOWN)
        before = raw_at(t)
        t.send('\r', 0.4)
        t.send(RIGHT, 0.3)
        t.send('\r', 0.5)
        check('the arrow already wrote it', raw_at(t) == str(int(before) + 1),
              'raw %s, was %s' % (raw_at(t), before))
        check('enter just lets go',
              'left at' in status(t) or not foot(t).startswith('HELD'),
              status(t))
        check('nothing is held any more', not foot(t).startswith('HELD'),
              foot(t))
    finally:
        t.close()


def test_u_puts_a_cell_back():
    """Not an undo stack - the write went out.  This is the way back."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        walk_to(t, 'CompRelease', DOWN)
        opened = raw_at(t)
        t.send('\r', 0.4)
        t.send(RIGHT, 0.3)
        t.send(RIGHT, 0.3)
        t.send('\r', 0.5)
        check('two steps up from what the unit was opened with',
              raw_at(t) == str(int(opened) + 2), raw_at(t))

        t.pump(4.6)      # let the status line fall back to the default
        check('the status line counts what has moved',
              '1 changed since opened' in status(t), status(t))

        t.send('u', 0.5)
        check('u puts the cell back', raw_at(t) == opened,
              'raw %s, opened at %s' % (raw_at(t), opened))
        t.pump(4.6)
        check('and the count goes with it',
              'changed since opened' not in status(t), status(t))
    finally:
        t.close()


def test_the_table_marks_what_has_moved():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        walk_to(t, 'CompRelease', DOWN)
        opened = raw_at(t)
        t.send('\r', 0.4)
        t.send(RIGHT, 0.3)
        t.send('\r', 0.5)
        t.send('v', 0.6)
        row = t.find('CompRelease')
        check('the table marks the moved row with a u',
              row is not None and ('%7s%s' % (str(int(opened) + 1), 'u')) in row,
              row or '(no row)')
    finally:
        t.close()


def test_a_row_that_is_not_a_control_is_not_picked_up():
    """Refused before the grab, not after it.

    Picking up a knob and only then being told the write will be refused is a
    worse way to find out than not being able to pick it up.
    """
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.table()
        t.goto_unit('mixer')
        t.send('/MonitorDAWVolume\n', 0.8)
        check('found the drawn fader', name_at(t) == 'MonitorDAWVolume',
              foot(t))
        t.send('\r', 0.5)
        check('enter refuses to pick up a drawn row',
              not foot(t).startswith('HELD'), foot(t))
        check('and names the control that does move it',
              'id 352' in status(t), status(t))
    finally:
        t.close()


def test_phantom_is_still_a_switch():
    """The refusals urengine holds are not re-learned here, they are shared."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.table()
        t.goto_unit('mixer')
        t.send('/PhantomPower\n', 0.8)
        check('found +48V', name_at(t) == 'PhantomPower', foot(t))
        t.send('\r', 0.5)
        check('+48V cannot be picked up either',
              not foot(t).startswith('HELD'), foot(t))
        check('and it says to flip the switch',
              'Hardware switch' in status(t), status(t))
        t.send('/MixBalance\n', 0.8)
        check('found MixBalance', name_at(t) == 'MixBalance', foot(t))
        t.send('\r', 0.5)
        check('MixBalance cannot be picked up either',
              not foot(t).startswith('HELD'), foot(t))
        check('and it says hardware knob',
              'Hardware knob' in status(t), status(t))
    finally:
        t.close()


def test_help_describes_the_grab():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.send('?', 0.8)
        body = '\n'.join(t.lines())
        check('the help explains picking a cell up',
              'pick up the cell under the cursor' in body,
              [l for l in t.lines() if 'pick up' in l][:1])
        check('and says each step is written',
              'each step is written' in body,
              [l for l in t.lines() if 'written' in l][:1])
        t.send(' ', 0.4)
    finally:
        t.close()


def test_the_preset_cell_is_on_the_panel():
    """The Sweet Spot Data preset, which is not a parameter and has no id."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('the channel strip panel draws the cell',
              t.find('SWEET SPOT DATA') is not None,
              t.lines()[3] if len(t.lines()) > 3 else '(no panel)')
        check('the cursor starts on it', name_at(t) == 'SweetSpot', foot(t))
        check('and the footer notes offline restriction',
              'offline' in foot(t).lower(), foot(t))
        t.send('\r', 0.6)
        check('offline still opens the captured bank list',
              t.find('Generic') is not None and t.find('ZK') is not None,
              t.find('Generic') or '(no banks)')
        t.send('q', 0.5)
        check('and cancelling restores the panel',
              t.find('COMPRESSOR') is not None, t.lines()[8:9])
    finally:
        t.close()


def test_the_preset_is_not_moved_by_the_parameter_keys():
    """A preset is a table on another channel, not a number to step.

    d/n/x and `=` all reach App.write(), which is where the refusal lives -
    so the check is that none of them turns into a bulk write, and that each
    one says what to press instead.
    """
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('the cursor is on the preset cell',
              name_at(t) == 'SweetSpot', foot(t))
        t.send('d', 0.5)
        check('the default key does not load a preset',
              'Press enter to pick a preset' in status(t), status(t))
        t.send('u', 0.5)
        check('and u has nothing to put back yet',
              'no preset change to put back' in status(t), status(t))

        t.table()
        row = t.find('SweetSpot')
        check('the table carries the row too, unread',
              row is not None and '?' in row and '0..33' in row,
              row or '(no row)')
    finally:
        t.close()


def head(t):
    return t.lines()[0]


def test_the_morphing_page_has_a_snapshot_axis():
    """Two axes, because the block is addressed by two.

    The morphing parameters are stored nine times per input - the snapshots
    the MORPHING knob interpolates between - and the channel byte carries
    `input * 9 + snapshot`.  the older browser had one key pair for that byte, so `]`
    stepped it from 0 to 1, called it Input 2, and was showing Input 1's
    snapshot 1.
    """
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('tab reaches the morphing unit', t.goto_unit('morphing'),
              head(t))
        check('the header names the input', 'Input 1' in head(t), head(t))
        check('and the snapshot beside it', 'Snapshot 1' in head(t),
              head(t))

        t.send('}', 0.5)
        check('} moves to the next snapshot', 'Snapshot 2' in head(t),
              head(t))
        check('and stays on the same input', 'Input 1' in head(t),
              head(t))

        for _ in range(8):
            t.send('}', 0.25)
        check('nine of them, wrapping inside the input, not into the next',
              'Snapshot 1' in head(t) and 'Input 1' in head(t),
              head(t))

        t.send('}', 0.4)
        t.send(']', 0.6)
        check('] moves the whole input', 'Input 2' in head(t), head(t))
        check('and keeps the snapshot you were on',
              'Snapshot 2' in head(t), head(t))
        check('which is channel 10 on the wire, and it answers',
              raw_at(t) != '?' and raw_at(t) != '', foot(t))
    finally:
        t.close()


def test_the_snapshot_key_is_only_the_morphing_axis():
    """Every other unit has one set of values per input, so it says so."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.goto_unit('chstrip')
        t.send('}', 0.5)
        check('the key explains itself where there are no snapshots',
              'Morphing only' in status(t), status(t))
        check('and the header still names one axis',
              'Snapshot' not in head(t), head(t))
    finally:
        t.close()


def test_preset_builder_puts_device_state_first():
    class State:
        sweet_now = {0: ('0014', '08 MR Vocal')}

    banks = urfx.urpanel.active_first(urfx.preset_banks(State(), 0))
    check('the active Sweet Spot bank is first',
          banks[0]['key'] == 'MR' and banks[0]['active'], banks[0]['label'])
    presets = urfx.urpanel.active_first(banks[0]['child']())
    check('the active preset is first inside its bank',
          presets[0]['key'] == '0014' and presets[0]['active'],
          presets[0]['label'])
    check('the remaining bank entries retain code order',
          [x['key'] for x in presets[1:]] == ['0015', '0016'],
          str([x['key'] for x in presets]))

    State.sweet_now = {0: ('9999', 'User Curve')}
    unknown = urfx.urpanel.active_first(urfx.preset_banks(State(), 0))
    check('an unknown current preset is shown first and disabled',
          unknown[0]['key'] == 'device-current' and unknown[0]['disabled']
          and '9999' in unknown[0]['label'], unknown[0]['label'])


def test_hierarchy_is_active_first_and_write_free():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        before = raw_at(t)
        t.send('m', 0.7)
        root = t.lines()
        input1 = next((i for i, l in enumerate(root) if 'Input 1 >' in l), -1)
        input2 = next((i for i, l in enumerate(root) if 'Input 2 >' in l), -1)
        check('menu opens with the current input first',
              0 <= input1 < input2, '%d / %d' % (input1, input2))
        check('the active input carries the device marker',
              any('>* Input 1' in l for l in root),
              next((l for l in root if 'Input 1' in l), ''))

        t.send('\r', 0.5)
        check('the populated slot comes before the empty slot',
              next(i for i,l in enumerate(t.lines()) if 'Slot 2' in l) <
              next(i for i,l in enumerate(t.lines()) if 'Slot 1' in l),
              ' | '.join(l.strip() for l in t.lines() if 'Slot ' in l))
        # Descend into Ch.Strip -> Sweet Spot Data (tall 9-item menu), then
        # back out twice to verify no ghost borders or rows remain on screen.
        t.send('\rj\r', 0.6)
        check('descending into Sweet Spot Data shows banks',
              any('Generic >' in l for l in t.lines()), '')
        t.send('\x1b\x1b', 0.5)
        after_back = '\n'.join(t.lines())
        check('backing out of a taller submenu leaves no ghost rows behind',
              'Generic >' not in after_back and 'ZK >' not in after_back,
              after_back)
        t.send('\x1b', 0.3)
        t.send('\x1b', 0.5)
        check('cancelling hierarchy restores the same control value',
              raw_at(t) == before, '%s -> %s' % (before, raw_at(t)))
        check('and browsing made no session change',
              'changed since opened' not in status(t), status(t))
    finally:
        t.close()


def test_menu_does_not_release_a_held_control():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        walk_to(t, 'CompRelease', DOWN)
        before = raw_at(t)
        t.send('\r', 0.3)
        t.send('m', 0.4)
        check('menu key while held leaves the control held',
              foot(t).startswith('HELD'), foot(t))
        check('and says how to finish the edit first',
              'Release control first' in status(t), status(t))
        t.send(RIGHT, 0.25)
        t.send('\x1b', 0.5)
        check('esc still restores the grab-time value', raw_at(t) == before,
              '%s -> %s' % (before, raw_at(t)))
    finally:
        t.close()


def test_sweet_spot_is_banked():
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.send('\r', 0.7)
        body = '\n'.join(t.lines())
        check('Sweet Spot is grouped into factory banks',
              all((' %s >' % x) in body for x in
                  ('Generic', 'AK', 'MZ', 'MR', 'SH', 'OK', 'IO', 'TK', 'ZK')),
              'banks shown')
        t.send('\r', 0.5)
        check('the bank contains code-ordered presets',
              t.find('0001  01 Basic') is not None and
              t.find('0006  06 Lo Cut') is not None,
              t.find('0001') or '(no preset)')
        t.send('q', 0.5)
    finally:
        t.close()


def test_mbcomp_panel_has_all_twenty_controls():
    """The official-style panel must not collapse M.B.Comp to five knobs."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('M.B.Comp opens through the STREAMING MAIN route',
              t.goto_unit('mbcomp'), head(t))
        body = '\n'.join(t.lines())
        for title in ('1-KNOB', 'BAND DIVISION', 'LOW BAND', 'MID BAND',
                      'HIGH BAND'):
            check('M.B.Comp draws ' + title, title in body, body[:400])
        for label in ('AMOUNT', 'RELEASE', 'L-M XOVER', 'M-H XOVER'):
            check('M.B.Comp draws ' + label, label in body, body[:800])
        # The model-level block order is the reliable complete count even when
        # the terminal is too short to draw every section in one column.
        import urproto
        import urpanel
        import urengine
        blocks = urpanel.build('mbcomp', urproto.UR22C_Params_MBComp,
                               urengine.unit_params(urproto.UR22C_Params_MBComp))
        ordered = urpanel.order(blocks)
        check('M.B.Comp panel exposes all twenty controls',
              len(ordered) == 20 and len(set(ordered)) == 20,
              repr(ordered))
        check('M.B.Comp has one shared release and one 1-knob pair',
              ordered.count('Release') == 1 and
              {'OneKnobEnabled', 'OneKnob'} <= set(ordered), repr(ordered))
    finally:
        t.close()


def test_no_panel_draws_a_parameter_twice():
    """One cell per parameter, on every unit that has a layout.

    Fx.cell() resolves a name to the *first* cell carrying it, so a parameter
    drawn in two sections gives the cursor two homes and one set of
    coordinates: M.B.Comp used to put GAIN in both BAND DIVISION and its own
    band, and stepping right off LOW RATIO moved the highlight two sections up
    the screen because the move was computed from the other copy.  Hand-drawn
    layouts are where this can happen, so check every one of them rather than
    only the one that was wrong.
    """
    import collections
    import urproto
    import urpanel
    import urengine
    units = urproto.MODELS['ur22c']
    for name in sorted(units):
        unit = units[name]
        rows = urengine.unit_params(unit)
        blocks = urpanel.build(name, unit, rows)
        get = lambda n: None
        get.spec = lambda n: getattr(unit, n, None)
        seen = [c.name for b in blocks
                for c in urpanel.cell_positions(b, 0, 0, get)]
        dupes = [n for n, k in collections.Counter(seen).items() if k > 1]
        check('%s draws each parameter once' % name, not dupes,
              '%d cells, duplicated: %r' % (len(seen), dupes))


def test_a_bypass_section_is_not_titled_bypass():
    """The tag carries the state; the title must not name the switch too.

    'LOW BAND · BYPASS' over an ON tag reads as "bypass is on" and means the
    opposite - the band is compressing.  Ids 331/336/341 are raw bypass bits
    ('0:on; 1:off'), so switch_on already reports them the right way round and
    only the wording was inverted.
    """
    import urpanel
    for title, master, _ in urpanel.MBCOMP:
        check('%r does not repeat its switch in the title' % title,
              'BYPASS' not in title.upper(), 'master=%r' % (master,))


def test_the_mouse_keeps_the_pickup_model():
    '''A click moves the cursor; only a knob that has been picked up moves.

    The whole point of this surface is that moving the cursor and changing a
    value are two acts, so that a slip cannot write to the device.  A wheel
    that turned whatever it happened to be over would hand that back, and a
    click that grabbed on the way past would too.  So the mouse makes the
    same split the arrows make: with nothing held the wheel walks the cursor,
    and with something held it turns that one knob and nothing else.
    '''
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('opened the channel strip', t.goto_unit('chstrip'),
              t.lines()[0])
        spot = t.at('ATTACK')
        check('the panel drew an ATTACK knob', spot is not None, t.lines()[0])
        if spot is None:
            return
        y, x = spot

        t.click(y, x)
        check('a click moves the cursor to that knob', 'Attack' in foot(t),
              foot(t))
        check('and picks nothing up', not foot(t).startswith('HELD'), foot(t))

        t.click(y, x)
        check('clicking the knob the cursor is on picks it up',
              foot(t).startswith('HELD'), foot(t))

        held = foot(t)
        t.click(y, x, button=64)                 # wheel up
        check('the wheel turns a held knob', foot(t) != held,
              '%r -> %r' % (held, foot(t)))
        check('and it is still held, so nothing has been sent',
              foot(t).startswith('HELD'), foot(t))

        t.click(y, x)
        check('clicking again lets it go', not foot(t).startswith('HELD'),
              foot(t))

        # The table builds its hit list in a different function from the
        # panel's, so it needs its own click.
        check('switched to the table', t.table(), t.lines()[0])
        row = t.at('CompRatio')
        check('the table drew CompRatio', row is not None, '%r' % (row,))
        if row is not None:
            t.click(row[0], row[1] + 2)
            check('clicking a table row moves the cursor there',
                  'CompRatio' in foot(t), foot(t))
            check('and picks nothing up', not foot(t).startswith('HELD'),
                  foot(t))
        check('back to the panel', t.panel(), t.lines()[0])
        t.click(y, x)                            # cursor back on ATTACK

        # And the other half: with nothing held the wheel is a cursor key.
        was = foot(t)
        t.click(y, x, button=65)                 # wheel down
        check('with nothing held the wheel moves the cursor', foot(t) != was,
              '%r -> %r' % (was, foot(t)))
        check('and still holds nothing', not foot(t).startswith('HELD'),
              foot(t))
    finally:
        t.send('q', 0.3)


def test_ctrl_c_exits_cleanly():
    '''Sending Ctrl+C (\\x03) to urfx exits cleanly without a traceback.'''
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.send('\x03', 0.4)
        _, status = os.waitpid(t.pid, 0)
        t.pid = None
        output = '\n'.join(t.lines())
        check('urfx Ctrl+C exits cleanly with status 0',
              os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0,
              'status=%r' % status)
        check('urfx Ctrl+C produces no KeyboardInterrupt traceback',
              'Traceback' not in output and 'KeyboardInterrupt' not in output,
              output)
    finally:
        if t.pid is not None:
            t.send('q', 0.2)


def test_chstrip_menu_omits_morphing_snapshots():
    """Old Morphing snapshots submenu inside Ch.Strip is removed."""
    class MockApp:
        model = 'ur22c'
        inputs = ('Input 1', 'Input 2')
        unit_name = 'chstrip'
        input_idx = 0
        sweet_now = {0: ('0001', '01 Basic')}

    labels = [x['label'] for x in urfx.chstrip_level(MockApp(), 0)]
    check('Ch.Strip submenu has Live controls and Sweet Spot Data only',
          len(labels) == 2 and all('Morphing snapshots' not in l for l in labels),
          repr(labels))


def test_preset_editor_requires_and_selects_chstrip():
    """Preset Editor enforces Ch.Strip precondition and skips picker for 1 channel."""
    class MockApp:
        inputs = ('Input 1', 'Input 2')
        input_idx = 0
        user_presets = []
        def __init__(self, loaded):
            self._loaded = loaded
        def chstrip_inputs(self):
            return list(self._loaded)
        def sweet_label(self, inp):
            return ('0001', '01 Basic')

    none = urfx.preset_editor_root(MockApp([]))
    check('0 Ch.Strip channels gives unavailable warning',
          len(none) == 1 and bool(none[0].get('unavailable_reason')),
          repr(none))

    one = urfx.preset_editor_root(MockApp([1]))
    check('1 Ch.Strip channel skips picker directly to + New preset',
          one[0]['key'] == 'new-preset'
          and one[1]['payload'] == ('open-snapshot', 1, 0)
          and 'Input 2' in one[1]['note'], repr([x['label'] for x in one]))

    two = urfx.preset_editor_root(MockApp([0, 1]))
    check('2 Ch.Strip channels prompts user to pick Input 1 or Input 2',
          len(two) == 2 and 'Input 1' in two[0]['label']
          and 'Input 2' in two[1]['label'], repr([x['label'] for x in two]))


def test_preset_editor_new_preset_and_visual_curves():
    """Create a preset under Other pages and verify visual curve + 9 red dots."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        # Other pages > Sweet Spot Preset Editor > Input 1 > + New preset
        t.send('mjjjj\rj\r\r\r', 1.3)
        sub = '\n'.join(t.lines())
        check('+ New preset shows Copy from current, From factory, and Blank',
              'Copy from current device' in sub
              and 'From factory preset' in sub
              and 'Blank (flat default)' in sub, sub)
        # Select Blank (flat default), name it 'Warm Vox'
        t.send('jj\r', 0.5)
        t.send('Warm Vox\r', 0.9)
        body = '\n'.join(t.lines())
        check('new preset opens visual editor with 1001 Warm Vox',
              'Preset Editor > Input 1 > 1001 Warm Vox' in head(t), head(t))
        check('visual editor draws MORPHING 1..9, COMPRESSOR CURVE, EQ CURVE',
              'MORPHING 1..9' in body and 'COMPRESSOR CURVE' in body
              and 'EQ CURVE' in body, body[:800])
        check('COMPRESSOR includes THRESH and MAKEUP without Unknown88',
              'THRESH' in body and 'MAKEUP' in body
              and 'Unknown88' not in body, body[:600])
        check('MORPHING 1..9 shows 9 snapshot markers and [1]',
              '[1]' in body and '9' in body and ('◆' in body or '●' in body),
              body)

        # Number keys jump snapshots directly and update red-dot axis
        t.send('5', 0.5)
        check('key 5 jumps straight to Snapshot 5',
              'Snapshot 5' in head(t) and '[5]' in '\n'.join(t.lines()),
              head(t))

        # Click dot #2 on the MORPHING 1..9 axis row
        axis_row = next((i for i, l in enumerate(t.lines()) if '[5]' in l), -1)
        dot2_col = t.lines()[axis_row].find(' 2 ') + 1 if axis_row >= 0 else -1
        if axis_row >= 0 and dot2_col >= 0:
            t.click(axis_row, dot2_col)
        check('clicking snapshot 2 jumps to Snapshot 2',
              'Snapshot 2' in head(t), head(t))

        # Edit EQHighGain on Snapshot 2, save with w, verify Sweet Spot Data shows User bank
        walk_to(t, 'EQHighGain', DOWN)
        t.send('\rL\r', 0.6)
        t.send('w', 0.6)
        check('w saves changes into user preset',
              'Saved user preset 1001 Warm Vox' in status(t), status(t))

        # Switch to Ch.Strip -> Sweet Spot Data (cursor starts on SweetSpot) and verify User bank appears
        t.send('m\r\rj\r\r', 1.0)
        check('Sweet Spot Data lists User (1) bank',
              'User (1)' in '\n'.join(t.lines()), '\n'.join(t.lines()))
        t.send('q', 0.4)
    finally:
        t.close()


def _seeded_offline(pitchfix_slot_inp=None):
    units = urproto.MODELS['ur22c']
    backend = urengine.OfflineBackend('ur22c')
    defaults = {}
    for name, unit in units.items():
        span = urengine.CHANNELS * urengine.SNAPSHOTS if name == 'morphing' else urengine.CHANNELS
        for _, spec in urengine.unit_params(unit):
            if spec[urengine.P_DEF] is not None:
                for ch in range(span):
                    defaults[(ch, spec[urengine.P_NUM])] = spec[urengine.P_DEF]
    backend.seed_defaults(defaults)
    for _, sp in urengine.unit_params(units['pitchfix']):
        backend.values[(0, sp[urengine.P_NUM])] = sp[urengine.P_DEF]
    if pitchfix_slot_inp is not None:
        backend.values[(pitchfix_slot_inp, 183)] = 6  # InputFX2Type = Pitch Fix
    return backend, units


def test_pitchfix_input2_uses_wire_channel_zero():
    """Pitch Fix on Input 2 must address hardware wire channel 0 while tracking input 2."""
    backend, units = _seeded_offline(pitchfix_slot_inp=1)
    # Zero out wire channel 1 for Pitch Fix Mix (id 277, def 126) so ch=1 vs ch=0 is unambiguous
    backend.values[(1, 277)] = 0
    app = urengine.App(backend, 'ur22c', units)
    app.open_context('pitchfix', 1)

    check('Input 2 Pitch Fix preserves input_idx == 1',
          app.input_idx == 1, repr(app.input_idx))
    check('Input 2 Pitch Fix addresses wire channel 0',
          app.channel == 0, repr(app.channel))
    check('Input 2 Pitch Fix reads Mix default from wire channel 0',
          app.cache.get((0, 277)) == 126, repr(app.cache.get((0, 277))))
    check('Input 2 Pitch Fix slots() reports Input 2 slot 2 == Pitch Fix',
          ('Input FX slot 2', 'Pitch Fix', 'pitchfix') in app.slots(),
          repr(app.slots()))

    app.write(app.spec_of('Pitch'), 240)
    check('write to Input 2 Pitch Fix sends to wire channel 0, not channel 1',
          backend.values[(0, 272)] == 240 and backend.values[(1, 272)] != 240,
          'ch0=%r ch1=%r' % (backend.values[(0, 272)], backend.values[(1, 272)]))

    app.open_unit(1)
    check('stepping to next unit after Input 2 Pitch Fix stays on Input 2',
          app.input_idx == 1, repr(app.input_idx))


def test_pitchfix_settings_menu_in_urfx():
    """FX MENU > Settings provides 2-level Pitch Fix cache toggles and persists to JSON."""
    cfg_dir = tempfile.mkdtemp(prefix='urfx-cfg-')
    old_env = os.environ.get('UR22C_CONFIG_DIR')
    os.environ['UR22C_CONFIG_DIR'] = cfg_dir
    t = None
    try:
        t = Fx('--offline', '-M', 'ur22c')
        # Root FX MENU: Input 1, Input 2, REV-X, STREAMING, Other pages, Settings (5 downs)
        t.send('mjjjjj\r', 1.2)
        scr = '\n'.join(t.lines())
        check('urfx Settings screen opens from FX MENU',
              'SETTINGS' in scr and 'Pitch Fix cache' in scr and 'off' in scr, scr)
        check('Restore prompt child row is hidden while Pitch Fix cache is off',
              'Restore prompt' not in scr, scr)

        # Toggle Level 1 ON
        t.send('\r', 0.5)
        scr = '\n'.join(t.lines())
        check('Enabling Pitch Fix cache shows Restore prompt = ask before restoring',
              'Pitch Fix cache' in scr and 'on' in scr
              and 'Restore prompt' in scr and 'ask before restoring' in scr, scr)

        # Toggle Level 2 -> always restore
        t.send('j\r', 0.5)
        scr = '\n'.join(t.lines())
        check('Restore prompt toggles to always restore',
              'always restore' in scr, scr)

        # Toggle Level 1 back OFF -> child row hides again
        t.send('k\r', 0.5)
        scr = '\n'.join(t.lines())
        check('Disabling Pitch Fix cache hides Restore prompt row again',
              'Restore prompt' not in scr, scr)

        # Turn Level 1 back ON -> remembered Restore prompt is still always restore; exit & restart
        t.send('\r', 0.5)
        scr = '\n'.join(t.lines())
        check('Re-enabling Pitch Fix cache preserves always restore preference',
              'on' in scr and 'always restore' in scr, scr)
        t.send('qq', 0.5)
        t.close()
        t = None

        saved = json.load(open(os.path.join(cfg_dir, 'settings.json')))
        check('settings.json persisted both toggles',
              saved.get('pitchfix_cache') is True
              and saved.get('pitchfix_prompt') == 'auto', repr(saved))

        t = Fx('--offline', '-M', 'ur22c')
        t.send('mjjjjj\r', 1.2)
        scr = '\n'.join(t.lines())
        check('Settings reload on restart with on + always restore',
              'on' in scr and 'always restore' in scr, scr)
        t.send('qq', 0.4)
    finally:
        if t is not None:
            t.close()
        if old_env is None:
            os.environ.pop('UR22C_CONFIG_DIR', None)
        else:
            os.environ['UR22C_CONFIG_DIR'] = old_env
        shutil.rmtree(cfg_dir, ignore_errors=True)


def test_pitchfix_cache_save_restore_and_decline():
    """Pitch Fix cache saves user edits, ignores firmware defaults, and restores cleanly."""
    cfg_dir = tempfile.mkdtemp(prefix='urfx-pf-')
    try:
        backend, units = _seeded_offline(pitchfix_slot_inp=1)
        app = urengine.App(backend, 'ur22c', units, config_dir=cfg_dir)

        check('default settings do not trigger restore even with Pitch Fix active',
              not app.pitchfix_needs_restore(), 'expected False when disabled')

        app.set_pitchfix_cache_enabled(True)
        app.open_context('pitchfix', 1)
        app.write(app.spec_of('Pitch'), 200)
        app.write(app.spec_of('Formant'), 48)
        app.write(app.spec_of('Scale'), 0)      # Custom scale
        app.write(app.spec_of('NoteC'), 0)

        cache_file = os.path.join(cfg_dir, 'pitchfix_cache.json')
        check('pitchfix_cache.json written after editing Pitch Fix',
              os.path.exists(cache_file), cache_file)

        # Simulate hardware/slot reset back to firmware defaults (Pitch=0, Formant=64, Scale=7, NoteC=1)
        for name, sp in urengine.unit_params(units['pitchfix']):
            backend.values[(0, sp[urengine.P_NUM])] = sp[urengine.P_DEF]

        app2 = urengine.App(backend, 'ur22c', units, config_dir=cfg_dir)
        check('fresh App detects firmware-default Pitch Fix + saved non-default cache',
              app2.pitchfix_needs_restore(), 'expected needs_restore True')

        # Never overwrite cache when defaults are read
        app2.open_context('pitchfix', 1)
        check('reading defaults does not clobber cached Pitch Fix values',
              app2.pitchfix_cache.get('Pitch') == 200
              and app2.pitchfix_cache.get('NoteC') == 0,
              repr(app2.pitchfix_cache))

        # Decline once -> does not nag repeatedly while Pitch Fix stays in slot
        app2.pitchfix_declined = True
        check('declining mutes repeated prompt in active Pitch Fix session',
              not app2.pitchfix_needs_restore(), 'expected declined mute')

        # Clearing slot resets declined flag; re-adding Pitch Fix prompts again
        backend.values[(1, 183)] = 0
        app2.refresh_menu_state()
        check('unloading Pitch Fix resets declined state',
              not app2.pitchfix_needs_restore() and not app2.pitchfix_declined,
              repr(app2.pitchfix_declined))
        backend.values[(1, 183)] = 6
        app2.refresh_menu_state()
        check('reloading Pitch Fix re-enables restore check',
              app2.pitchfix_needs_restore(), 'expected True after slot reload')

        # Restore writes Custom scale notes and edited parameters to wire channel 0
        app2.restore_pitchfix_cache()
        check('restore_pitchfix_cache writes Pitch, Formant, Scale, NoteC to ch 0',
              backend.values[(0, 272)] == 200
              and backend.values[(0, 273)] == 48
              and backend.values[(0, 283)] == 0
              and backend.values[(0, 285)] == 0,
              repr({k: backend.values[(0, k)] for k in (272, 273, 283, 285)}))
        check('after restore, hardware no longer needs restore',
              not app2.pitchfix_needs_restore(), 'expected False post-restore')
    finally:
        shutil.rmtree(cfg_dir, ignore_errors=True)


def test_pitchfix_key_labels_and_scale_note_sync():
    """Pitch Fix Key renders note names, Key refreshes notes unless Custom, and note edits switch Scale to Custom."""
    backend, units = _seeded_offline(pitchfix_slot_inp=0)
    app = urengine.App(backend, 'ur22c', units)
    app.open_context('pitchfix', 0)

    key_spec = app.spec_of('Key')
    sc = urengine.urpanel.scale(key_spec)
    labels = [sc.text(i) for i in range(12)]
    check('Key scale maps 0..11 to C..B note names instead of numbers',
          labels == ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'],
          repr(labels))

    # Non-Custom (Scale=2 Major): changing Key triggers re-read of NoteC..NoteB
    reads = []
    orig_read = backend.read
    def tracked_read(wants):
        reads.append(list(wants))
        return orig_read(wants)
    backend.read = tracked_read
    try:
        app.write(app.spec_of('Scale'), 2)
        reads.clear()
        app.write(key_spec, 2)  # D
        reread_pids = {pid for batch in reads for _, pid in batch}
        check('changing Key under non-Custom Scale refreshes NoteC..NoteB from backend',
              set(range(285, 297)) <= reread_pids, repr(reread_pids))

        # Editing NoteC while Scale=2 switches Scale to Custom (0) instead of refusing
        check('NoteC is not refused under Major scale',
              app.refuses(app.spec_of('NoteC')) is None,
              repr(app.refuses(app.spec_of('NoteC'))))
        app.write(app.spec_of('NoteC'), 0)
        check('editing NoteC under Major scale switches Scale to 0 (Custom)',
              app.cache.get((0, 283)) == 0 and backend.values[(0, 283)] == 0,
              'cache=%r hw=%r' % (app.cache.get((0, 283)), backend.values[(0, 283)]))

        # Under Custom (Scale=0), changing Key does not overwrite/re-read NoteC..NoteB
        reads.clear()
        app.write(key_spec, 5)
        reread_after_custom = {pid for batch in reads for _, pid in batch}
        check('changing Key under Custom Scale does not re-read NoteC..NoteB',
              not (set(range(285, 297)) & reread_after_custom),
              repr(reread_after_custom))
    finally:
        backend.read = orig_read

    # Verify PTY UI renders Key note name (D# / D) inside knob, table, and footer
    t = Fx('--offline', '-M', 'ur22c')
    try:
        t.goto_unit('pitchfix')
        t.send('/Key\n', 0.6)
        t.send('\r' + RIGHT + RIGHT, 0.5)
        check('Pitch Fix Key footer shows note name = D while held',
              '= D' in foot(t), foot(t))
        t.send('\r', 0.4)
        body = '\n'.join(t.lines())
        check('Pitch Fix Key knob displays note name D instead of numeric 2',
              '   D   ' in body, body)
        t.send('v', 0.5)
        row = t.find('Key')
        check('Pitch Fix Key table row displays note meaning D',
              row is not None and row.rstrip().endswith('D'), repr(row))
        t.send('q', 0.4)
    finally:
        t.close()


def test_mbcomp_graphs_react_to_parameters():
    """CROSSOVER BANDS and BAND CURVES reflect Gain, Crossover, Threshold, Ratio, Bypass."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('M.B.Comp opens for dynamic graph checks',
              t.goto_unit('mbcomp'), head(t))
        body = '\n'.join(t.lines())
        check('CROSSOVER BANDS block is drawn', 'CROSSOVER BANDS' in body, body[:400])
        check('BAND CURVES block is drawn', 'BAND CURVES' in body, body)
        for tag in ('L -20dB 2.0:1', 'M -20dB 2.0:1', 'H -20dB 2.0:1'):
            check('BAND CURVES draws header %r' % tag, tag in body, body)
        check('CROSSOVER BANDS shows default 125Hz and 3.35kHz crossovers',
              '125Hz' in body and '3.35kHz' in body, body)

        def band_block_slice():
            lines = t.lines()
            top = next(i for i, l in enumerate(lines) if 'CROSSOVER BANDS' in l)
            bot = next(i for i, l in enumerate(lines) if 'BAND CURVES' in l)
            return '\n'.join(lines[top:bot])

        before_fill = band_block_slice().count('█')
        t.send('/LowGain\n', 0.5)
        t.send('=10\n', 0.5)
        after_fill = band_block_slice().count('█')
        check('lowering LowGain drops the LOW block fill height',
              after_fill < before_fill, '%d -> %d' % (before_fill, after_fill))

        t.send('/LMxover\n', 0.5)
        t.send('=60\n', 0.5)
        after_xo = band_block_slice()
        check('raising LMxover updates the crossover tag from 125Hz',
              '125Hz' not in after_xo, after_xo)

        t.send('/LowThreshold\n', 0.5)
        t.send('=85\n', 0.5)
        after_thr = '\n'.join(t.lines())
        check('changing LowThreshold updates the L curve header',
              'L -20dB' not in after_thr and 'L -42dB' in after_thr, after_thr)

        t.send('/LowBypass\n', 0.5)
        t.send('\r' + RIGHT + '\r', 0.5)
        after_byp = '\n'.join(t.lines())
        check('bypassing LOW shows L BYPASS in BAND CURVES',
              'L BYPASS' in after_byp, after_byp)
        check('bypassing LOW renders shaded block in CROSSOVER BANDS',
              '░' in band_block_slice(), band_block_slice())

        t.send('q', 0.4)
    finally:
        t.close()


def test_streaming_gate_comp_ducker_curves_react():
    """GATE, COMP, and DUCKER graphs track handles, headroom, and bypass."""
    import urpanel

    class GridWin:
        def __init__(self, h=14, w=48):
            self.h, self.w = h, w
            self.rows = [[' '] * w for _ in range(h)]

        def getmaxyx(self):
            return self.h, self.w

        def addnstr(self, y, x, text, n, attr=0):
            for i, ch in enumerate(str(text)[:n]):
                if 0 <= y < self.h and 0 <= x + i < self.w:
                    self.rows[y][x + i] = ch

        def text(self):
            return '\n'.join(''.join(r) for r in self.rows)

        def find_char(self, ch):
            for y, r in enumerate(self.rows):
                for x, c in enumerate(r):
                    if c == ch:
                        return y, x
            return None

    def make_get(unit_cls, overrides=None, focus=None):
        vals = {name: spec[urpanel.P_DEF]
                for name, spec in urengine.unit_params(unit_cls)}
        if overrides:
            vals.update(overrides)

        class Get:
            focus_name = focus

            def spec(self, n):
                return getattr(unit_cls, n, None)

            def __call__(self, n):
                return vals.get(n)
        return Get()

    C = lambda n: n << 8

    # 1. GATE: Threshold moves T horizontally, Range moves R vertically without fake -60 floor
    g_def = GridWin()
    urpanel.gate_curve(g_def, 0, 0, 46, 13,
                       make_get(urproto.UR22C_Params_Gate), C)
    def_t = g_def.find_char('T')
    def_r = g_def.find_char('R')
    check('Gate default (Thr=-50, Range=-56) draws no fake yellow floor left of T',
          def_t is not None and def_r is not None
          and '▄' not in g_def.rows[def_r[0]][4:def_t[1]]
          and '▀' not in g_def.rows[def_r[0]][4:def_t[1]],
          g_def.text())
    g1 = GridWin()
    urpanel.gate_curve(g1, 0, 0, 46, 13,
                       make_get(urproto.UR22C_Params_Gate,
                                {'Threshold': 53, 'Range': 33}), C)
    g2 = GridWin()
    urpanel.gate_curve(g2, 0, 0, 46, 13,
                       make_get(urproto.UR22C_Params_Gate,
                                {'Threshold': 63, 'Range': 63}), C)
    t1, t2 = g1.find_char('T'), g2.find_char('T')
    r1, r2 = g1.find_char('R'), g2.find_char('R')
    check('Gate T handle moves right when Threshold rises',
          t1 is not None and t2 is not None and t2[1] > t1[1],
          '%r -> %r' % (t1, t2))
    check('Gate R handle moves up when Range is shallower',
          r1 is not None and r2 is not None and r2[0] < r1[0],
          '%r -> %r' % (r1, r2))
    g_zero = GridWin()
    urpanel.gate_curve(g_zero, 0, 0, 46, 13,
                       make_get(urproto.UR22C_Params_Gate,
                                {'Threshold': 23, 'Range': 73}), C)
    rz = g_zero.find_char('R')
    check('Gate R handle aligns with 0dB line when Range is +0dB (even at Thr=-50dB)',
          rz is not None and ''.join(g_zero.rows[rz[0]][:3]).strip() == '0',
          '%r\n%s' % (rz, g_zero.text()))
    gb = GridWin()
    urpanel.gate_curve(gb, 0, 0, 46, 13,
                       make_get(urproto.UR22C_Params_Gate, {'Bypass': 1}), C)
    check('Gate Bypass draws BYPASS state cleanly',
          'BYPASS' in gb.text() and gb.find_char('T') is None, gb.text())

    # 2. COMP: +18dB Gain headroom raises R handle, Bypass disables
    c1 = GridWin()
    urpanel.comp_curve_threshold(c1, 0, 0, 46, 13,
                                 make_get(urproto.UR22C_Params_Comp,
                                          {'Gain': 0}), C)
    c2 = GridWin()
    urpanel.comp_curve_threshold(c2, 0, 0, 46, 13,
                                 make_get(urproto.UR22C_Params_Comp,
                                          {'Gain': 180}), C)
    cr1, cr2 = c1.find_char('R'), c2.find_char('R')
    check('Comp R handle rises above 0dB when +18dB Gain is applied',
          cr1 is not None and cr2 is not None and cr2[0] < cr1[0],
          '%r -> %r\n%s' % (cr1, cr2, c2.text()))
    check('Comp T handle sits at Threshold knee',
          c1.find_char('T') is not None, c1.text())
    cb = GridWin()
    urpanel.comp_curve_threshold(cb, 0, 0, 46, 13,
                                 make_get(urproto.UR22C_Params_Comp,
                                          {'Bypass': 1}), C)
    check('Comp Bypass draws BYPASS state cleanly',
          'BYPASS' in cb.text() and cb.find_char('T') is None, cb.text())

    # 3. DUCKER: fixed Y-axis moves R vertically; Attack/Decay move A/D independently
    d1 = GridWin()
    urpanel.ducker_curve(d1, 0, 0, 46, 13,
                         make_get(urproto.UR22C_Params_Ducker,
                                  {'Range': 13, 'Attack': 80, 'Decay': 20}), C)
    d2 = GridWin()
    urpanel.ducker_curve(d2, 0, 0, 46, 13,
                         make_get(urproto.UR22C_Params_Ducker,
                                  {'Range': 61, 'Attack': 260, 'Decay': 110}), C)
    dr1, dr2 = d1.find_char('R'), d2.find_char('R')
    da1, da2 = d1.find_char('A'), d2.find_char('A')
    dd1, dd2 = d1.find_char('D'), d2.find_char('D')
    check('Ducker R handle moves up on fixed dB axis when Range shrinks',
          dr1 is not None and dr2 is not None and dr2[0] < dr1[0],
          '%r -> %r' % (dr1, dr2))
    check('Ducker A handle moves right when Attack increases',
          da1 is not None and da2 is not None and da2[1] > da1[1],
          '%r -> %r' % (da1, da2))
    check('Ducker D handle moves right when Decay increases',
          dd1 is not None and dd2 is not None and dd2[1] > dd1[1],
          '%r -> %r' % (dd1, dd2))


def test_oneknob_guard_opens_modal_popup():
    """Enabling 1-Knob with edited band values opens a centered modal popup."""
    t = Fx('--offline', '-M', 'ur22c')
    try:
        check('M.B.Comp opens for 1-Knob modal check',
              t.goto_unit('mbcomp'), head(t))
        t.send('/LowThreshold\n', 0.5)
        t.send('=90\n', 0.5)

        t.send('/OneKnobEnabled\n', 0.5)
        t.send('\r' + RIGHT, 0.5)
        modal = '\n'.join(t.lines())
        check('enabling 1-Knob pops centered modal ENABLE 1-KNOB?',
              'ENABLE 1-KNOB?' in modal and '[y] Confirm' in modal, modal)
        check('bottom bar does not repeat press y prompt underneath modal',
              'press y to send' not in modal, modal)

        t.send('n', 0.5)
        after_no = '\n'.join(t.lines())
        check('pressing n dismisses 1-Knob modal and cancels',
              'ENABLE 1-KNOB?' not in after_no and 'Cancelled' in status(t),
              after_no)
        check('OneKnobEnabled stays off after cancel',
              'asks before it writes' in foot(t) and '1-KNOB' in after_no
              and 'OFF ─' in after_no, after_no)

        t.send('=1\n', 0.5)
        modal2 = '\n'.join(t.lines())
        check('setting OneKnobEnabled=1 opens the modal popup too',
              'ENABLE 1-KNOB?' in modal2, modal2)
        t.send('y', 0.5)
        after_yes = '\n'.join(t.lines())
        check('pressing y confirms and closes the modal',
              'ENABLE 1-KNOB?' not in after_yes and 'raw 1' in foot(t),
              after_yes)
        t.send('q', 0.4)
    finally:
        t.close()


def test_mouse_direct_chips_drag_header_and_modal():
    """Verify direct-click chips/switches, knob drag, right-click cancel, header, and modals."""
    t = Fx('--offline', '-M', 'ur22c', cols=120, rows=42)
    try:
        check('opened chstrip', t.goto_unit('chstrip'), t.lines()[0])

        # 1. Direct-click KNEE chip option 'hard' writes immediately without pickup
        knee = t.at('hard')
        check('KNEE hard chip option visible', knee is not None, '')
        if knee is not None:
            t.click(knee[0], knee[1])
            check('clicking hard selects it directly without HELD',
                  'CompKnee' in foot(t) and 'raw 2' in foot(t)
                  and not foot(t).startswith('HELD'), foot(t))

        # 2. Direct-click COMPRESSOR master switch toggles ON <-> OFF immediately
        comp = t.at('COMPRESSOR')
        check('COMPRESSOR header visible', comp is not None, '')
        if comp is not None:
            line = t.lines()[comp[0]]
            on_pos = line.find(' ON ', comp[1])
            if on_pos >= 0:
                t.click(comp[0], on_pos + 1)
                check('clicking master ON toggles it to OFF',
                      ' OFF ' in t.lines()[comp[0]]
                      and not foot(t).startswith('HELD'),
                      t.lines()[comp[0]])
                off_pos = t.lines()[comp[0]].find(' OFF ', comp[1])
                t.click(comp[0], off_pos + 1)
                check('clicking master OFF toggles it back to ON',
                      ' ON ' in t.lines()[comp[0]], t.lines()[comp[0]])

        # 3. Click + drag on ATTACK knob changes value and commits on release
        atk = t.at('ATTACK')
        check('ATTACK knob visible', atk is not None, '')
        if atk is not None:
            t.click(atk[0], atk[1])  # select ATTACK
            before = foot(t)
            t.drag(atk[0], atk[1], atk[0] - 2, atk[1] + 2, steps=4)
            after = foot(t)
            check('dragging ATTACK knob changes value and releases on mouse-up',
                  after != before and not after.startswith('HELD'),
                  '%r -> %r' % (before, after))

            # 4. Right-click while held cancels and restores original value
            was = foot(t)
            t.click(atk[0], atk[1])  # pick up
            check('ATTACK picked up for cancel test',
                  foot(t).startswith('HELD'), foot(t))
            t.click(atk[0], atk[1], button=64)  # wheel up
            check('wheel moved held ATTACK', foot(t) != was, foot(t))
            t.click(atk[0], atk[1], button=2)   # right-click cancels
            check('right-click cancels held knob and restores value',
                  not foot(t).startswith('HELD') and 'raw ' in foot(t)
                  and foot(t).split('raw ')[1].split()[0]
                  == was.split('raw ')[1].split()[0],
                  '%r vs %r' % (was, foot(t)))

        # 5. Header [panel] toggles to [table] and FX MENU opens/cancels via mouse
        view_spot = t.at('[panel]')
        check('header [panel] badge visible', view_spot is not None, t.lines()[0])
        if view_spot is not None:
            t.click(view_spot[0], view_spot[1] + 1)
            check('clicking [panel] switches to [table]',
                  '[table]' in t.lines()[0], t.lines()[0])
        menu_spot = t.at('FX MENU')
        check('header FX MENU visible', menu_spot is not None, t.lines()[0])
        if menu_spot is not None:
            t.click(menu_spot[0], menu_spot[1] + 1)
            check('clicking FX MENU opens navigation menu',
                  'Other pages' in '\n'.join(t.lines()), '')
            t.click(0, 0)
            check('clicking outside FX MENU closes it',
                  'Other pages' not in '\n'.join(t.lines()), '')

        # 6. Direct-clicking 1-Knob 'on' after editing a band opens modal;
        #    release does NOT dismiss it, and clicking [n/Esc] cancels it.
        check('switched to mbcomp', t.goto_unit('mbcomp'), t.lines()[0])
        check('back to panel view for mbcomp', t.panel(), t.lines()[0])
        # Move Low Threshold to dirty a band parameter
        t.send('\r', 0.2)
        thr = t.at('THRESHOLD')
        if thr is not None:
            t.send('\x1b', 0.15)
            t.click(thr[0], thr[1])
            t.drag(thr[0], thr[1], thr[0] - 2, thr[1], steps=3)
        # Click master 'OFF' switch on the 1-KNOB block header
        ok_hdr = t.at('1-KNOB')
        on_xy = None
        if ok_hdr is not None:
            line = t.lines()[ok_hdr[0]]
            px = line.find(' OFF ', ok_hdr[1])
            if px >= 0:
                on_xy = (ok_hdr[0], px + 1)
        check('1-Knob OFF master switch visible', on_xy is not None,
              t.lines()[ok_hdr[0]] if ok_hdr else '')
        if on_xy is not None:
            t.click(on_xy[0], on_xy[1])
            body = '\n'.join(t.lines())
            check('clicking 1-Knob OFF opens ENABLE 1-KNOB? modal without release cancelling it',
                  'ENABLE 1-KNOB?' in body, body[:200])
            cancel_spot = t.at('[n/Esc]')
            if cancel_spot is not None:
                t.click(cancel_spot[0], cancel_spot[1] + 1)
                check('clicking [n/Esc] cancels modal cleanly',
                      'ENABLE 1-KNOB?' not in '\n'.join(t.lines()), '')
    finally:
        t.send('q', 0.3)


def test_scroll_direction_setting_in_urfx():
    """urfx defaults to natural/touchpad scroll and persists independent toggle."""
    cfg_dir = tempfile.mkdtemp(prefix='urfx-wheel-')
    old_env = os.environ.get('UR22C_CONFIG_DIR')
    os.environ['UR22C_CONFIG_DIR'] = cfg_dir
    t = None
    try:
        def raw_val(fx):
            line = foot(fx)
            if ' -> ' in line:
                return int(line.split(' -> ')[1].split()[0])
            if 'raw ' in line:
                return int(line.split('raw ')[1].split()[0])
            return None

        t = Fx('--offline', '-M', 'ur22c')
        t.goto_unit('chstrip')
        atk = t.at('ATTACK')
        check('ATTACK knob visible for scroll test', atk is not None, t.lines()[0])
        if atk is not None:
            t.click(atk[0], atk[1])
            t.click(atk[0], atk[1])  # pick up
            r0 = raw_val(t)
            t.click(atk[0], atk[1], button=65)
            r_dn = raw_val(t)
            check('default natural scroll: button=65 increases held ATTACK',
                  r0 is not None and r_dn is not None and r_dn > r0,
                  '%r -> %r' % (r0, r_dn))
            t.click(atk[0], atk[1], button=64)
            r_up = raw_val(t)
            check('default natural scroll: button=64 decreases held ATTACK',
                  r_dn is not None and r_up is not None and r_up < r_dn,
                  '%r -> %r' % (r_dn, r_up))
            t.send('\x1b', 0.3)

        # Open FX MENU > Settings (Pitch Fix cache is off, so Scroll direction is row 1)
        t.send('mjjjjj\r', 1.2)
        scr = '\n'.join(t.lines())
        check('urfx Settings shows Scroll direction = natural (touchpad)',
              'Scroll direction' in scr and 'natural (touchpad)' in scr, scr)
        t.send('j\r', 0.5)
        scr = '\n'.join(t.lines())
        check('Scroll direction toggles to standard (mouse)',
              'standard (mouse)' in scr, scr)
        t.send('q', 0.4)

        if atk is not None:
            t.click(atk[0], atk[1])  # cursor is already on ATTACK, so 1 click picks it up
            if not foot(t).startswith('HELD'):
                t.click(atk[0], atk[1])
            r0 = raw_val(t)
            t.click(atk[0], atk[1], button=64)
            r_up = raw_val(t)
            check('standard scroll: button=64 increases held ATTACK',
                  r0 is not None and r_up is not None and r_up > r0,
                  '%r -> %r' % (r0, r_up))
            t.click(atk[0], atk[1], button=65)
            r_dn = raw_val(t)
            check('standard scroll: button=65 decreases held ATTACK',
                  r_up is not None and r_dn is not None and r_dn < r_up,
                  '%r -> %r' % (r_up, r_dn))
            t.send('\x1b', 0.3)
        t.send('q', 0.4)
        t.close()
        t = None

        saved = json.load(open(os.path.join(cfg_dir, 'settings.json')))
        check('settings.json persisted fx_wheel_natural=False and kept mixer_wheel_natural=True',
              saved.get('fx_wheel_natural') is False
              and saved.get('mixer_wheel_natural') is True, repr(saved))

        t = Fx('--offline', '-M', 'ur22c')
        t.send('mjjjjj\r', 1.2)
        scr = '\n'.join(t.lines())
        check('urfx Scroll direction reloads as standard (mouse)',
              'standard (mouse)' in scr, scr)
        t.send('qq', 0.4)
    finally:
        if t is not None:
            t.close()
        if old_env is None:
            os.environ.pop('UR22C_CONFIG_DIR', None)
        else:
            os.environ['UR22C_CONFIG_DIR'] = old_env
        shutil.rmtree(cfg_dir, ignore_errors=True)


if __name__ == '__main__':
    test_preset_builder_puts_device_state_first()
    print()
    test_hierarchy_is_active_first_and_write_free()
    print()
    test_menu_does_not_release_a_held_control()
    print()
    test_sweet_spot_is_banked()
    print()
    test_arrows_move_and_do_not_write()
    print()
    test_the_cursor_crosses_a_section_boundary()
    print()
    test_enter_picks_it_up_and_esc_puts_it_back()
    print()
    test_enter_again_lets_go()
    print()
    test_u_puts_a_cell_back()
    print()
    test_the_table_marks_what_has_moved()
    print()
    test_the_preset_cell_is_on_the_panel()
    print()
    test_the_preset_is_not_moved_by_the_parameter_keys()
    print()
    test_the_morphing_page_has_a_snapshot_axis()
    print()
    test_the_snapshot_key_is_only_the_morphing_axis()
    print()
    test_a_row_that_is_not_a_control_is_not_picked_up()
    test_phantom_is_still_a_switch()
    print()
    test_help_describes_the_grab()
    print()
    test_mbcomp_panel_has_all_twenty_controls()
    print()
    test_no_panel_draws_a_parameter_twice()
    print()
    test_a_bypass_section_is_not_titled_bypass()
    test_the_mouse_keeps_the_pickup_model()
    test_ctrl_c_exits_cleanly()
    test_chstrip_menu_omits_morphing_snapshots()
    test_preset_editor_requires_and_selects_chstrip()
    test_preset_editor_new_preset_and_visual_curves()
    print()
    test_pitchfix_input2_uses_wire_channel_zero()
    test_pitchfix_settings_menu_in_urfx()
    test_pitchfix_cache_save_restore_and_decline()
    test_pitchfix_key_labels_and_scale_note_sync()
    test_mbcomp_graphs_react_to_parameters()
    test_streaming_gate_comp_ducker_curves_react()
    test_oneknob_guard_opens_modal_popup()
    test_mouse_direct_chips_drag_header_and_modal()
    test_scroll_direction_setting_in_urfx()
    print()
    if FAILURES:
        print('%d failed: %s' % (len(FAILURES), ', '.join(FAILURES)))
        sys.exit(1)
    print('all passed')
