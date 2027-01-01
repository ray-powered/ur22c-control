#!/usr/bin/env python3
'''Drive urmixer.py in a pty and read the screen it actually draws.

    python3 tests/test_urmixer_screen.py

Offline only.  The MIX knob on MAIN owns the INPUT and DAW faders: they
are drawn from id 352 (read-only front-panel knob status), and no key or
mouse action on the surface writes it.  They are one crossfader, drawn the
way dspMixFx draws it: at the centre detent both ends sit at half travel,
not both pinned at full.

The +48V readout lives here too.  It is the mixing page you have open
when you plug a microphone in, and it is read-only on every page,
because id 40 is a front-panel switch that no write can throw.
'''
import os, pty, select, sys, time

try:
    import pyte
except ImportError:
    sys.exit('needs pyte: pip install pyte')

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
COLS, ROWS = 110, 32


class Mixer:
    def __init__(self, env=None, cols=COLS, rows=ROWS):
        import fcntl, struct, termios
        self.cols, self.rows = cols, rows
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ.setdefault('UR22C_USB_CONFIG', '2')
            for k, v in (env or {}).items():
                os.environ[k] = v
            os.environ['TERM'] = 'xterm-256color'
            os.environ.pop('LINES', None)
            os.environ.pop('COLUMNS', None)
            fcntl.ioctl(0, termios.TIOCSWINSZ,
                        struct.pack('HHHH', rows, cols, 0, 0))
            os.chdir(ROOT)
            os.execvp(sys.executable,
                      [sys.executable, 'urmixer.py', '--offline', '-M', 'ur22c'])
        self.pump(2.0)

    def resize(self, cols, rows):
        import fcntl, signal, struct, termios
        self.cols, self.rows = cols, rows
        self.screen.resize(rows, cols)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                    struct.pack('HHHH', rows, cols, 0, 0))
        os.kill(self.pid, signal.SIGWINCH)
        self.pump(0.5)

    def pump(self, seconds=0.5):
        end = time.time() + seconds
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if not r:
                continue
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if not data:
                return
            self.stream.feed(data)

    def send(self, keys, seconds=0.4):
        os.write(self.fd, keys.encode())
        self.pump(seconds)

    def lines(self):
        return [l.rstrip() for l in self.screen.display]

    def mix_line(self):
        for l in self.lines():
            if 'MIX  INPUT' in l:
                return l
        return ''

    def head_line(self):
        return self.lines()[1] if len(self.lines()) > 1 else ''

    def level_line(self):
        for l in self.lines():
            if l.lstrip().startswith('LEVEL') or 'LEVEL' in l[:10]:
                return l
        return ''

    def route_line(self):
        '''Row 2: REV-X settings, then where the two routing ids point.'''
        return self.lines()[2] if len(self.lines()) > 2 else ''

    def routes(self):
        '''Row 2 parsed as {'rev': 'MAIN', 'ears': 'STREAMING'}.'''
        import re
        return dict(re.findall(r'(rev|ears)→([A-Z]+|\?)', self.route_line()))

    def rev_strip_arrow(self):
        '''The arrow the REV-X strip carries in its own REV row.

        Found by looking rather than by computing the row: the top block
        shrinks on a short terminal, so its y is not a constant.
        '''
        import re
        for l in self.lines()[5:]:
            m = re.search(r'→([A-Z]+|\?)', l)
            if m and 'rev→' not in l:
                return m.group(1)
        return ''

    def grid_row(self, label):
        '''One row of the grid, as the six strip cells, found by its label.

        The gutter is the row's name and the strips are fixed-width columns
        after it, so a row can be read back by the name the operator sees
        rather than by counting lines down the screen.
        '''
        import urmixer
        for l in self.lines():
            if l[:urmixer.GUTTER].strip() == label:
                return [l[urmixer.GUTTER + i * urmixer.STRIP_W:
                          urmixer.GUTTER + (i + 1) * urmixer.STRIP_W].strip()
                        for i in range(len(urmixer.STRIPS))]
        return []

    def pair_span(self, label):
        """Merged 2-column stereo span for Input 1 + 2 on row `label`."""
        import urmixer
        for l in self.lines():
            if l[:urmixer.GUTTER].strip() == label:
                return l[urmixer.GUTTER:urmixer.GUTTER + 2 * urmixer.STRIP_W]
        return ''

    def to_row(self, label):
        """Put the cursor on a row by its name.

        Counting `j` presses breaks every time a row is added above the one
        a test is aiming at, which is a test failing for a reason that has
        nothing to do with what it checks.  Up is clamped, not wrapped, so
        enough `k` pins the cursor at the top and the index is the rest.
        """
        import urmixer
        streaming = 'Streaming loopback' in self.head_line()
        visible = [r for r in urmixer.ROWS
                   if not (r.key == 'fx3' and not streaming)]
        steps = next(i for i, r in enumerate(visible) if r.label == label)
        self.send('k' * (len(urmixer.ROWS) + 2), 0.4)
        if steps:
            self.send('j' * steps, 0.4)

    def meter_columns(self, index):
        '''How many meter columns one strip draws.

        Counted where urmixer puts them - just right of the fader groove -
        so a strip with no meter reads 0 and a stereo pair reads 2, offline,
        where the columns are drawn empty but drawn.
        '''
        import urmixer
        x = urmixer.GUTTER + index * urmixer.STRIP_W + 3 + 4
        return max([l[x:x + 2].count('│') for l in self.lines()] or [0])

    def click(self, y, x, button=0, seconds=0.45, release=True):
        """One mouse report, in whatever encoding this terminfo asks for.

        `kmous` is what ncurses matches against, and on a current terminfo
        xterm-256color it is `\\E[<` - the SGR form, `CSI < b ; col ; row M`
        with one-based coordinates and `m` for the release.  The older
        `\\E[M` plus three offset bytes is still what most write-ups show,
        and sending that here does not produce a KEY_MOUSE at all: ncurses
        hands the bytes over as an escape, a bracket, and then whatever the
        coordinates spell, which on this surface spelt space - enter's
        sibling - and toggled Channel Link on Input 1.  A test that drives
        the wrong encoding does not fail, it presses something else.
        """
        seq = '\033[<%d;%d;%dM' % (button, x + 1, y + 1)
        if release and button < 64:
            seq += '\033[<%d;%d;%dm' % (button, x + 1, y + 1)
        os.write(self.fd, seq.encode())
        self.pump(seconds)

    def drag(self, y0, x0, y1, x1, button=0, steps=3, seconds=0.45):
        """Send an SGR button press, intermediate drag reports, and release."""
        seq = '\033[<%d;%d;%dM' % (button, x0 + 1, y0 + 1)
        for s in range(1, max(1, steps) + 1):
            xi = int(round(x0 + (x1 - x0) * s / float(max(1, steps))))
            yi = int(round(y0 + (y1 - y0) * s / float(max(1, steps))))
            seq += '\033[<%d;%d;%dM' % (button + 32, xi + 1, yi + 1)
        seq += '\033[<%d;%d;%dm' % (button, x1 + 1, y1 + 1)
        os.write(self.fd, seq.encode())
        self.pump(seconds)

    def at(self, needle):
        """(row, column) of the first occurrence of needle, or None."""
        for y, l in enumerate(self.lines()):
            x = l.find(needle)
            if x >= 0:
                return y, x
        return None

    def title_line(self):
        """Row 0, which names the selected strip and the bus it is on."""
        return self.lines()[0]

    def strip_x(self, index):
        """The middle of strip `index`'s column."""
        import urmixer
        return urmixer.GUTTER + index * urmixer.STRIP_W + 3

    def fader_rows(self, index):
        """Which screen rows strip `index`'s fader groove occupies.

        draw_fader writes three characters starting at the fader's x, so the
        groove itself is one column right of where a click is aimed.
        """
        x = self.strip_x(index) + 1
        return [y for y, l in enumerate(self.lines())
                if len(l) > x and l[x] in '\u2502\u2503\u2588?\u250a']

    def footer(self):
        return self.lines()[-1]

    def close(self):
        try:
            self.send('q', 0.3)
            os.close(self.fd)
        except OSError:
            pass


FAILURES = []


def check(label, ok, detail=''):
    print('%-4s %s%s' % ('ok' if ok else 'FAIL', label,
                         '' if not detail else '   [%s]' % detail))
    if not ok:
        FAILURES.append(label)


def parse_levels(line):
    """LEVEL row is 'LEVEL   +6.0    +6.0    -∞     ...' after centering."""
    import re
    return re.findall(r'[+\-∞?][0-9.∞]*', line)


HALF = None          # set in main() from urmixer's own taper


def test_knob_draws_faders():
    import urengine, urmixer, urproto
    m = Mixer()
    try:
        check('opened on MAIN', 'MAIN' in (m.lines()[1] if m.lines() else ''),
              m.lines()[1] if len(m.lines()) > 1 else '')

        mix = m.mix_line()
        lv = parse_levels(m.level_line())
        check('MIX bar reads stored hardware value (-44)',
              '-44' in mix and '?' not in mix, mix)
        in_expect = urmixer.fmt_db(int(round(127 * (44 + 63) / 126.0))).strip()
        daw_expect = urmixer.fmt_db(int(round(127 * (-44 + 63) / 126.0))).strip()
        check('LEVEL matches MixBalance -44',
              len(lv) >= 3 and lv[0] == in_expect and lv[1] == in_expect
              and lv[2] == daw_expect,
              m.level_line() + ' parsed=%r want %r/%r' % (lv, in_expect, daw_expect))

        for k in (',', '.', '/'):
            m.send(k, 0.25)
        check('comma, dot, slash do not change MIX bar',
              m.mix_line() == mix, '%r -> %r' % (mix, m.mix_line()))
        check('comma, dot, slash do not change LEVEL',
              parse_levels(m.level_line()) == lv,
              '%r -> %r' % (lv, parse_levels(m.level_line())))
    finally:
        m.close()

    mx = urmixer.Mixer(urengine.OfflineBackend('ur22c'), 'ur22c',
                       urproto.MODELS['ur22c']['mixer'])
    try:
        mx.values[(0, 352)] = 0
        c_in = urmixer.fmt_db(mx.knob_drawn('Input')).strip()
        c_daw = urmixer.fmt_db(mx.knob_drawn('DAW')).strip()
        check('centre: Input and DAW both at half travel',
              c_in == HALF and c_daw == HALF,
              'in=%r daw=%r want %r' % (c_in, c_daw, HALF))
        check('centre is not full', HALF != '+6.0', 'HALF=' + repr(HALF))

        mx.values[(0, 352)] = -63
        l_in = urmixer.fmt_db(mx.knob_drawn('Input')).strip()
        l_daw = urmixer.fmt_db(mx.knob_drawn('DAW')).strip()
        check('hard INPUT: DAW at -∞, Input full',
              l_in == '+6.0' and l_daw == '-∞',
              'in=%r daw=%r' % (l_in, l_daw))

        mx.values[(0, 352)] = 63
        r_in = urmixer.fmt_db(mx.knob_drawn('Input')).strip()
        r_daw = urmixer.fmt_db(mx.knob_drawn('DAW')).strip()
        check('hard DAW: Input at -∞, DAW full',
              r_in == '-∞' and r_daw == '+6.0',
              'in=%r daw=%r' % (r_in, r_daw))
    finally:
        mx.close()


def test_phantom_indicator():
    m = Mixer()
    try:
        head = m.head_line()
        # Offline the box has never pushed id 40, but the query answers with
        # the stored value, so the reading is definite rather than '?'.  A
        # '?' here would mean the page never asked.
        check('+48V reads a state, not a question mark',
              '+48V off' in head or '+48V ON' in head, head)
        check('it sits at the right-hand end of the header',
              head.rstrip().endswith('48V off')
              or head.rstrip().endswith('48V ON'), head)
        # It shares the row with the note about what this mix is for.  The
        # note is written first and clipped; if the tag had been allowed to
        # land on top of it the sentence would be missing its tail.
        check('and does not sit on top of the mix note',
              'MIX knob' in head, head)

        m.send('\t', 0.6)
        head = m.head_line()
        check('still there on the other tab',
              '+48V' in head and 'STREAMING' in head, head)

        # Nothing on this page writes it.  Walk the keys that do write -
        # faders, mutes, the knob - and the reading must not budge, and the
        # offline dry-run must never name id 40.
        before = head.split('+48V')[-1]
        for key in 'jkmsf,.':
            m.send(key, 0.1)
        head = m.head_line()
        check('and no key on this page moves it',
              head.split('+48V')[-1] == before, head)
        check('nothing claims to have sent id 40',
              not any(' 40 ' in l and 'send' in l.lower() for l in m.lines()),
              next((l for l in m.lines() if ' 40 ' in l), ''))
    finally:
        m.close()


def test_routing_does_not_follow_the_tab_key():
    '''Where the signal goes is not which page you have open.

    id 37 sends the REV-X return to one mix and id 34 picks the mix the
    monitor output listens to.  Neither was on the surface, so `tab` was the
    only thing on screen that looked like it moved them - and it moves
    neither.  The REV-X strip in particular used to be drawn identically on
    both pages, with a fader as live-looking as its neighbours', while its
    return was on one of them.
    '''
    m = Mixer()
    try:
        r = m.routes()
        check('row 2 says where both routes point',
              set(r) == {'rev', 'ears'}, m.route_line())
        check('and they name buses, not raw numbers',
              all(v in ('MAIN', 'STREAMING') for v in r.values()),
              m.route_line())
        check('the REV-X strip carries the same answer as row 2',
              m.rev_strip_arrow() == r.get('rev'),
              '%r vs %r' % (m.rev_strip_arrow(), r.get('rev')))

        # The whole point.  Changing page must not change either route.
        m.send('\t', 0.5)
        check('tab does not move either route', m.routes() == r,
              '%r -> %r' % (r, m.routes()))
        check('tab did change the page',
              'STREAMING' in m.head_line() and 'Streaming' in m.head_line(),
              m.head_line())

        # And the keys that do move them, move only their own id.
        m.send('o', 0.5)
        after = m.routes()
        check('o steps the REV-X return to the other mix',
              after.get('rev') != r.get('rev')
              and after.get('rev') in ('MAIN', 'STREAMING'),
              '%r -> %r' % (r, after))
        check('o leaves the monitor source alone',
              after.get('ears') == r.get('ears'), '%r -> %r' % (r, after))

        # `h` used to be this key.  It is the left-hand end of hjkl now, and
        # a navigation key that quietly re-routed the monitor output would be
        # the worst kind of collision - so the check is both halves: the
        # letter moved to `O`, and `h` moves nothing.
        m.send('h', 0.4)
        check('h no longer touches either route', m.routes() == after,
              '%r -> %r' % (after, m.routes()))

        m.send('O', 0.5)
        last = m.routes()
        check('O steps the monitor source to the other mix',
              last.get('ears') != after.get('ears')
              and last.get('ears') in ('MAIN', 'STREAMING'),
              '%r -> %r' % (after, last))
        check('O leaves the REV-X return alone',
              last.get('rev') == after.get('rev'), '%r -> %r' % (after, last))

        # Only the two positions this model has.  urproto.py declares both
        # ids 0..4 off the firmware's mix1/mix2/mix3 legend, which has no 3
        # in it and so is not this model's; a UR22C has two mixes.  Stepping
        # either id must never land on an unnamed number.
        for _ in range(6):
            m.send('o', 0.15)
            m.send('O', 0.15)
        r = m.routes()
        check('stepping never lands on an undocumented position',
              set(r) == {'rev', 'ears'}
              and all(v in ('MAIN', 'STREAMING') for v in r.values()),
              m.route_line())
    finally:
        m.close()


def test_the_cursor_walks_the_grid():
    '''hjkl and the arrows move a cursor; enter acts on the cell under it.

    What this replaces was thirty single-letter keys - `g` for the pad, `V`
    for the second slot's bypass - which is a surface you cannot use without
    the help screen open beside it.  The cursor makes the grid the interface
    and the footer say what enter will do before it is pressed.
    '''
    m = Mixer()
    try:
        check('opens with the footer describing the cell, not listing keys',
              'hjkl' in m.footer() and 'enter' in m.footer(), m.footer())

        # The cursor walks to HPF; the footer must have followed.  PHASE is
        # the row above it, which is what k has to land on.
        m.to_row('HPF')
        check('j moves the cursor down and the footer follows',
              'toggle HPF' in m.footer(), m.footer())
        m.send('k', 0.4)
        check('k moves it back up', 'invert phase' in m.footer(),
              m.footer())

        # l moves along the strips; the header says which one is selected.
        m.send('l', 0.4)
        check('l selects the next strip', 'INPUT 2' in m.lines()[0],
              m.lines()[0])
        m.send('h', 0.4)
        check('h selects the previous one', 'INPUT 1' in m.lines()[0],
              m.lines()[0])

        # Arrows do the same thing.  They are SS3 here, not CSI: urmixer
        # calls keypad(True), which puts the terminal in application cursor
        # mode, so a raw CSI arrow is not what curses would ever see.
        m.send('\x1bOC', 0.4)
        check('the right arrow is the same key as l',
              'INPUT 2' in m.lines()[0], m.lines()[0])
        m.send('\x1bOD', 0.4)
        check('and the left arrow the same as h', 'INPUT 1' in m.lines()[0],
              m.lines()[0])

        # A row a strip does not have answers rather than doing nothing.
        m.send('4', 0.4)                       # MUSIC has no input path
        m.send('\r', 0.5)
        check('enter on a row this strip has not got says so',
              'Input 1/2 only' in m.lines()[-1], m.lines()[-1])
    finally:
        m.close()


def test_fx_rec_is_on_the_surface_and_is_per_channel():
    '''The FX REC button, and the two inputs holding it separately.

    id 177 was in the parameter table and on no page of the mixer, so the
    one control that decides whether the insert effect is printed into the
    recording or only monitored could not be seen or set from here.  It is
    per input channel: the two follow each other only when the inputs are
    stereo-linked, and that is the link doing it, not this id.
    '''
    m = Mixer()
    try:
        row = m.grid_row('FX REC')
        check('there is an FX REC row', len(row) == 6, row)
        check('and both inputs read a state, not a question mark',
              row[:2] == ['off', 'off'] or row[:2] == ['on', 'on'], row)
        check('the strips with no input path leave it blank',
              row[2:5] == ['·', '·', '·'], row)

        before = row[0]
        m.to_row('FX REC')
        check('the footer explains it before enter is pressed',
              'toggle FX REC' in m.footer(), m.footer())
        m.send('\r', 0.6)
        row = m.grid_row('FX REC')
        check('enter toggles it on the selected input',
              row[0] != before, '%r -> %r' % (before, row))
        check('and leaves the other input alone', row[1] == before, row)
    finally:
        m.close()


def test_one_high_pass_frequency_for_the_whole_box():
    '''The switch is per channel.  The frequency is not, and is not here.

    dspMixFx offers one 40/60/80/100/120 Hz for both inputs - reported off
    the hardware on 2026-08-26.  This grid drew it as one cell per channel,
    which read as two independent settings, and picking one on input 2
    silently moved input 1.  Writing both channels on every edit stopped
    them from ever disagreeing but left the grid still claiming they could.

    It is on the settings screen now - S - one row for one setting, which is
    where the vendor keeps it as well.  What this checks is that the move
    was a move: the row gone, the per-input switch still here, and the key
    that used to open it saying where it went.
    '''
    m = Mixer()
    try:
        # The row is gone from the grid, and that is the point: it was one
        # cell per input for a control that is one setting for the whole box.
        check('HPF Hz is no longer a row on the grid',
              m.grid_row('HPF Hz') == [], repr(m.grid_row('HPF Hz')))
        check('the switch, which really is per input, stayed',
              len(m.grid_row('HPF')) == 6, repr(m.grid_row('HPF')))

        # P opened the frequency list when it was a cell here.  It opens
        # the settings screen on that row now - the control did not stop
        # existing, it stopped being per-strip, so the key goes to where it
        # went rather than printing directions to it.
        m.send('1', 0.4)
        m.send('P', 1.2)
        check('P opens the settings screen',
              'SETTINGS' in m.lines()[0], m.lines()[0])
        check('on the high-pass row',
              any('HPF frequency' in l for l in m.lines()[:6]),
              repr(m.lines()[1:4]))
        m.send('q', 0.6)
        check('and q comes back to the mixer',
              'MIXER' in m.lines()[0], m.lines()[0])
    finally:
        m.close()


def test_the_stereo_link_is_a_row_and_not_a_hidden_letter():
    '''Channel Link (id 0) is the vendor's item 1, and it was hidden.

    It has been reachable all along, on `e`, and there was no way to see
    whether it was on.  It is one control for a pair, so both input cells
    draw the same value - the firmware keeps it on input 1 - and the message
    names the two things the manual says a linked pair loses.

    The message is a warning, not a label.  probe/linktest.py measured what
    the link does on 2026-08-26: input 2 is overwritten with input 1's
    settings, and unlinking does not give them back.
    '''
    m = Mixer()
    try:
        row = m.grid_row('LINK')
        check('there is a LINK row', len(row) == 6, row)
        check('it reads a state on both inputs, and the same one',
              row[0] == row[1] and row[0] in ('mono', '1 + 2'), row)
        check('the strips with no input path leave it blank',
              row[2:5] == ['\u00b7', '\u00b7', '\u00b7'], row)

        before = row[0]
        m.to_row('LINK')
        check('the footer warns before enter is pressed',
              'stereo link' in m.footer() and 'Input 1 -> 2' in m.footer(),
              m.footer())
        m.send('\r', 0.6)
        span = m.pair_span('LINK')
        check('enter toggles link on and merges Input 1 + 2 into one centered cell',
              span.strip() == '1 + 2' and 'INPUT 1 + 2' in m.lines()[3],
              'header=%r span=%r' % (m.lines()[3], span))
        check('the message notes Input 1 -> 2 copy',
              'Input 1 -> 2' in m.lines()[-1], m.lines()[-1])

        m.send('e', 0.6)
        check('the old letter unlinks back to separate mono columns',
              m.grid_row('LINK')[:2] == ['mono', 'mono'], m.grid_row('LINK'))
    finally:
        m.close()


def test_linking_says_which_unit_it_threw_out():
    """The link empties an FX slot, and the surface should name what went.

    probe/linkfx.py measured it on 2026-08-26: a linked pair holds only
    Ch.Strip and No Effect, and turning the link on over one of the four
    Guitar Amp Classics or over Pitch Fix drops it - the slot reads 0
    afterwards.  The manual says those units "cannot be used"; the box
    enforces it.  A warning that says something may have been lost is not
    worth reading, so the message names the unit by the label the picker
    used.
    """
    m = Mixer()
    try:
        if m.grid_row('LINK')[0] == '1 + 2':
            m.to_row('LINK')
            m.send('\r', 0.6)

        m.to_row('FX 1')
        m.send('\r', 0.6)
        m.send('k' * 10, 0.4)
        m.send('j' * 6, 0.4)          # the last unit in the list
        m.send('\r', 0.6)
        row = m.grid_row('FX 1')
        check('Pitch Fix is in slot 1 of input 1',
              'Pitch' in row[0], row)

        m.to_row('LINK')
        m.send('\r', 0.8)
        said = m.lines()[-1]
        check('the link went on', m.pair_span('LINK').strip() == '1 + 2',
              repr(m.pair_span('LINK')))
        check('and the message names the unit it cost',
              'Pitch Fix' in said and 'dropped' in said, said)

        m.send('e', 0.6)              # put the pair back
    finally:
        m.close()


def test_no_input_pan_on_the_main_mix():
    '''A UR22C pans its inputs into the streaming mix and nowhere else.

    UR-C V3.0 Supplementary Manual, Channel Area 3: on the UR22C pan "is
    displayed only when Streaming mix has been selected in the MIX area".
    MonitorInputPan (id 15) is in the firmware table and will take the write
    anyway, the way a good half of that table will on a box that does not own
    the feature - so the cell is empty and the key refuses, rather than
    offering a knob that moves on screen and nothing else.
    '''
    m = Mixer()
    try:
        row = m.grid_row('PAN')
        check('MAIN draws no pan for either input', row[:2] == ['—', '—'], row)
        check('but it does for the playback strips',
              all(c not in ('—', '·') for c in row[2:5]), row)

        m.to_row('PAN')
        m.send('\r', 0.6)
        check('enter on it explains rather than writes',
              'no pan on MAIN' in m.lines()[-1], m.lines()[-1])
        check('the cell stayed empty', m.grid_row('PAN')[:2] == ['—', '—'],
              m.grid_row('PAN'))
        m.send(']', 0.5)
        check('and so does the old pan key', 'no pan on MAIN' in m.lines()[-1],
              m.lines()[-1])

        # The streaming mix is where it lives, and there it works.
        m.send('\t', 0.6)
        row = m.grid_row('PAN')
        check('STREAMING has a pan for the inputs',
              row[:2] not in (['—', '—'],), row)
        m.send('\r', 0.5)                     # start dialling
        m.send('l', 0.5)
        after = m.grid_row('PAN')
        check('and it moves', after[0] != row[0], '%r -> %r' % (row, after))
        check('only on the strip it was aimed at', after[1] == row[1], after)
    finally:
        m.close()


def test_revx_has_a_meter():
    """Verify REV-X returns and displays peak level columns."""
    m = Mixer()
    try:
        import urmixer
        rev = next(i for i, s in enumerate(urmixer.STRIPS) if s.key == 'rev')
        daw = next(i for i, s in enumerate(urmixer.STRIPS) if s.key == 'daw')
        check('REV-X draws meter columns at all', m.meter_columns(rev) > 0,
              'columns=%d' % m.meter_columns(rev))
        check('as many as the other stereo strips',
              m.meter_columns(rev) == m.meter_columns(daw),
              '%d vs %d' % (m.meter_columns(rev), m.meter_columns(daw)))
        check('and they are the pair the probe found',
              urmixer.STRIPS[rev].meter == (30, 31),
              repr(urmixer.STRIPS[rev].meter))
    finally:
        m.close()


def test_streaming_fx_slot_three_is_on_the_surface():
    """Every STREAMING slot-3 selector is a visible mixer cell.

    Enter changes Type and Space changes Enabled on every slot-3 route,
    MAIN's M.B.Comp included - its id 268 is a writable bypass, not status.
    The MAIN bus effect gets a seventh cell on this row rather than pretending
    to be another source strip.
    """
    m = Mixer()
    try:
        import urmixer
        check('MAIN does not show the STREAMING-only FX 3 row',
              not m.grid_row('FX 3'), m.grid_row('FX 3'))
        m.send('\t', 0.5)
        m.to_row('FX 3')
        row = m.grid_row('FX 3')
        check('STREAMING FX 3 is a visible row', len(row) == 6, row)
        check('all five source routes show an independent selector',
              row[:5] == ['—'] * 5, row)
        check('REV-X has no slot 3 selector', row[5] == '·', row)
        main_x = urmixer.GUTTER + len(urmixer.STRIPS) * urmixer.STRIP_W
        check('MAIN M.B.Comp selector is drawn beside the source routes',
              '—' in ''.join(l[main_x:main_x + urmixer.STRIP_W]
                             for l in m.lines()), m.grid_row('FX 3'))

        # Returning to MAIN removes the row and moves the cursor to the next
        # real MAIN row instead of leaving an invisible selected cell.
        m.send('\t', 0.5)
        check('switching back to MAIN hides FX 3',
              not m.grid_row('FX 3'), m.grid_row('FX 3'))
        check('MAIN cursor leaves the hidden row',
              'FX 3' not in m.footer(), m.footer())
        m.send('\t', 0.5)
        m.to_row('FX 3')

        # Input 1: choose Gate.  The list starts at No Effect.
        m.send('\r', 0.5)
        m.send('j\r', 0.7)
        after_type = m.grid_row('FX 3')
        check('enter selects Gate on Input 1', after_type[0].startswith('Gate'),
              after_type)
        check('type selection leaves the other routes alone',
              after_type[1:5] == row[1:5], '%r -> %r' % (row, after_type))

        # Enabled is still the independent zero seeded by the offline capture,
        # so Gate is bypass-marked.  Space must remove that marker without
        # changing the selected type.
        check('selected type still shows its independent bypass state',
              after_type[0].endswith('·'), after_type)
        m.send(' ', 0.7)
        after_enable = m.grid_row('FX 3')
        check('space enables Gate without changing its type',
              after_enable[0] == 'Gate', '%r -> %r' % (after_type, after_enable))
        check('enabled toggle leaves every other selector alone',
              after_enable[1:5] == after_type[1:5], after_enable)

        # The virtual routes have their own selector channels and list only
        # Ducker.  MAIN is reached one cell beyond REV-X on this row only.
        m.send('3', 0.3)
        m.send('\rj\r', 0.7)
        check('DAW independently selects Ducker',
              m.grid_row('FX 3')[2].startswith('Ducker'), m.grid_row('FX 3'))
        m.send('l' * 4, 0.5)
        main_before = next((line[main_x:main_x + urmixer.STRIP_W].strip()
                            for line in m.lines()
                            if line[main_x:main_x + urmixer.STRIP_W].strip()
                            == '—'), '')
        m.send('\rj\r', 0.7)
        main_after = next((line[main_x:main_x + urmixer.STRIP_W].strip()
                           for line in m.lines()
                           if 'M.B.Comp' in
                           line[main_x:main_x + urmixer.STRIP_W]), '')
        check('right reaches and operates the row-only MAIN FX cell',
              main_after != main_before, '%r -> %r' % (main_before, main_after))
        check('MAIN independently selects M.B.Comp, still bypassed',
              main_after == 'M.B.Comp·', main_after)
        # Space toggles id 268, a writable bypass, just as it does on the
        # source routes.  Offline the type select leaves enabled at its
        # captured default 0, so one press enables it and drops the marker.
        m.send(' ', 0.6)
        main_enabled = next((line[main_x:main_x + urmixer.STRIP_W].strip()
                             for line in m.lines()
                             if 'M.B.Comp' in
                             line[main_x:main_x + urmixer.STRIP_W]), '')
        check('space enables the MAIN M.B.Comp bypass',
              main_enabled == 'M.B.Comp', '%r' % main_enabled)
    finally:
        m.close()


def test_the_mouse_reaches_the_same_surface_the_keys_do():
    '''A click moves the cursor the keys move, and refuses what they refuse.

    The risk in bolting a mouse onto a surface built for keys is not that a
    click does nothing - that is obvious the first time - but that a click
    quietly does something the keys will not.  Two of the faders on the
    monitor mix are the front-panel MIX knob, and the id behind them takes a
    write and does nothing; the keyboard has said so since that was measured.
    A fader you can drag while the sound stays put is a worse answer than one
    that will not drag, so the mouse goes through the same handler and
    inherits the same sentence.
    '''
    m = Mixer()
    try:
        import urmixer
        names_y = 3

        # A click on a strip name selects that strip.
        m.click(names_y, m.strip_x(4))          # VOICE
        check('clicking a strip name selects it',
              'VOICE' in m.title_line(), m.title_line())
        m.click(names_y, m.strip_x(0))          # INPUT 1
        check('and clicking another moves there',
              'INPUT 1' in m.title_line(), m.title_line())

        # A click on a page tab changes the page and nothing else.  Same
        # promise `tab` makes: a page is not a route.
        before = m.routes()
        tabs = m.lines()[1]
        m.click(1, tabs.index('STREAMING') + 1)
        check('clicking a tab switches the page',
              'Streaming loopback' in m.head_line(), m.head_line())
        check('and moves neither route', m.routes() == before,
              '%r -> %r' % (before, m.routes()))
        m.click(1, tabs.index('MAIN') + 1)
        check('and clicking back returns',
              'Monitor mix (MIX knob)' in m.head_line(), m.head_line())

        # The refusal.  DAW on the monitor mix is the MIX crossfader.
        daw = next(i for i, s in enumerate(urmixer.STRIPS) if s.key == 'daw')
        rows = m.fader_rows(daw)
        check('the DAW fader is on screen to be clicked', len(rows) > 2,
              '%r' % rows)
        m.click(rows[len(rows) // 2], m.strip_x(daw))
        check('clicking the crossfader says why it will not move',
              'MIX knob' in m.footer(), m.footer())
        m.click(rows[1], m.strip_x(daw), button=64)      # wheel up
        check('and the wheel says the same', 'MIX knob' in m.footer(),
              m.footer())

        # On the streaming mix the same fader is a fader, and a click puts it
        # where it was clicked rather than nudging it.
        m.send('\t', 0.5)
        rows = m.fader_rows(daw)
        m.click(rows[-2], m.strip_x(daw))                # near the bottom
        low = m.grid_row('LEVEL')[daw]
        m.click(rows[1], m.strip_x(daw))                 # near the top
        high = m.grid_row('LEVEL')[daw]
        check('a click low on the fader and a click high differ',
              low != high, '%r vs %r' % (low, high))
        check('and the high one is the louder', _db(high) > _db(low),
              '%r vs %r' % (low, high))
        # Two clicks means two clicks on the same cell.  The first rule here
        # was "the cell the cursor is already on", and the cursor opens on
        # INPUT 1 / LINK - so one exploratory click at the top left satisfied
        # it and ran the link, which overwrites input 2 with input 1 and does
        # not give it back.
        m.send('\t', 0.5)                       # back to MAIN
        m.send('k' * 20, 0.4)                   # cursor to the top row, LINK
        m.send('1', 0.3)                        # and to INPUT 1
        link = m.at('LINK')
        check('the LINK row is on screen', link is not None, '%r' % (link,))
        ly = link[0]
        m.click(ly, m.strip_x(1))               # INPUT 2's LINK cell, once
        check('one click on LINK does not link',
              'linked' not in m.footer(), m.footer())
        m.click(ly, m.strip_x(1))               # the same cell again
        check('the second click on that cell does', 'Linked 1+2' in m.footer(),
              m.footer())

        # [M] and [S] are hit targets of their own, and only their colour
        # says so - the text is [M] either way.
        m.send('\t', 0.5)                       # STREAMING
        ms = m.at('[M]')
        check('the M/S row is on screen', ms is not None, '%r' % (ms,))
        my = ms[0]
        mx_ = urmixer.GUTTER + 3 * urmixer.STRIP_W + 2      # MUSIC's [M]
        check('MUSIC is not muted to begin with',
              not m.screen.buffer[my][mx_].reverse, '')
        m.click(my, mx_)
        check('clicking [M] mutes it', m.screen.buffer[my][mx_].reverse, '')
        m.click(my, mx_)
        check('and clicking it again unmutes',
              not m.screen.buffer[my][mx_].reverse, '')
    finally:
        m.close()


def _db(text):
    """The dB reading out of a LEVEL cell, or -999 for -inf."""
    import re
    if not text or '\u221e' in text:
        return -999.0
    hit = re.search(r'-?\d+(?:\.\d+)?', text)
    return float(hit.group(0)) if hit else -999.0


def test_music_and_voice_go_grey_in_compatibility_mode():
    '''A strip with nowhere to get audio from should not look live.

    USB configuration 1 is the class-compliant one every Linux box gets by
    default: two channels out, four in, and everything the machine plays
    arrives as DAW.  Music and Voice exist as DSP - the ids answer and store
    on either configuration - but nothing can feed them.  So this is not the
    "inert parameter" case and is not drawn as one; it is the bus-slot-2
    distinction again, a real control with no path to it.

    Faked through UR22C_USB_CONFIG rather than by switching the card,
    because the real switch re-enumerates the device and stops every stream
    on it - not something a test does to a machine somebody is using.
    '''
    import urmixer
    m = Mixer(env={'UR22C_USB_CONFIG': '1'})
    try:
        m.send('\t', 0.6)                    # STREAMING
        m.pump(2.2)                          # let the page message expire

        def name_cell(i):
            return m.screen.buffer[3][urmixer.GUTTER + i * urmixer.STRIP_W + 2]

        live = [i for i, s in enumerate(urmixer.STRIPS)
                if s.label in ('INPUT 1', 'INPUT 2', 'DAW')]
        quiet = [i for i, s in enumerate(urmixer.STRIPS)
                 if s.label in ('MUSIC', 'VOICE')]
        check('the strips that still carry audio are drawn normally',
              all(name_cell(i).bold for i in live),
              repr([(urmixer.STRIPS[i].label, name_cell(i).fg) for i in live]))
        check('MUSIC and VOICE are drawn quiet',
              all(name_cell(i).fg == 'blue' and not name_cell(i).bold
                  for i in quiet),
              repr([(urmixer.STRIPS[i].label, name_cell(i).fg,
                     name_cell(i).bold) for i in quiet]))

        # Grey says "not this one" and nothing else, so the reason has to be
        # somewhere without pressing a key for it.
        m.send('4', 0.5)
        m.pump(2.2)
        foot = m.lines()[-1]
        check('the footer says why, with the cursor on MUSIC',
              'Compatibility mode' in foot and 'Card mode' in foot, foot)
        check('and the whole reason fits, uncut',
              '…' not in foot, foot)

        # And the write is refused at put(), so the keys and the mouse get
        # the same answer rather than each growing their own.
        m.send('\033[5~', 0.6)               # PgUp, the fader key
        check('the fader key is refused and says so',
              'inactive in Compatibility mode' in m.lines()[-1],
              m.lines()[-1])
    finally:
        m.close()


def test_the_strips_are_live_again_on_the_vendor_configuration():
    '''The greying is about the configuration, not about the strips.'''
    import urmixer
    m = Mixer(env={'UR22C_USB_CONFIG': '2'})
    try:
        m.send('\t', 0.6)
        m.pump(2.2)
        cells = [m.screen.buffer[3][urmixer.GUTTER + i * urmixer.STRIP_W + 2]
                 for i, s in enumerate(urmixer.STRIPS)
                 if s.label in ('MUSIC', 'VOICE')]
        check('on configuration 2 MUSIC and VOICE are ordinary strips',
              all(c.bold for c in cells), repr([(c.fg, c.bold) for c in cells]))
    finally:
        m.close()


def test_the_settings_screen_separates_the_device_from_the_machine():
    '''Two rows: one device parameter, and one host setting.

    It lived on urfx for a while and none of it was FX: the high-pass
    cutoff is a mixer parameter that came off this very grid, and the USB
    configuration is this machine rather than the device.  It is here
    now, and `P` - which used to say the control had moved to another
    program - opens this screen on that row.

    The high-pass frequency came here from urmixer's grid, where it was one
    cell per input for a control that is one setting for the whole box.  The
    vendor agrees about where it belongs: the UR22C Operation Manual puts
    the on/off in the Channel Area and says of the frequency "to select the
    cutoff frequency of the high pass filter, use the Setup Window".

    The second row is not the device: it is the USB configuration the card
    is on, which is true and changeable whatever the MIDI backend is doing -
    which is why it is marked, and why --offline does not disable it.
    Refusing it offline would be worse than the confusion it avoids: being
    on the wrong USB configuration is one of the reasons a session is
    offline.
    '''
    import urmixer
    cfg = urmixer.card_configuration() or 2
    m = Mixer(env={'UR22C_USB_CONFIG': str(cfg)})
    try:
        m.send('S', 1.2)
        text = '\n'.join(m.lines())
        check('S opens the settings screen', 'SETTINGS' in m.lines()[0],
              m.lines()[0])
        for label in ('HPF frequency', 'Card mode'):
            check('it has a %s row' % label, label in text, '')
        check('removed PipeWire settings rows are absent',
              'PipeWire split' not in text and 'Input jacks' not in text, text)
        check('the host row is marked and the mark is explained',
              '*' in text and '* = local' in text, '')

        # The frequency is a device parameter and moves with the arrows.
        before = next(l for l in m.lines() if 'HPF frequency' in l)
        m.send('l', 0.6)
        after = next(l for l in m.lines() if 'HPF frequency' in l)
        check('left and right change the frequency', before != after,
              '%r -> %r' % (before.strip(), after.strip()))
        check('and it reads as a frequency', 'Hz' in after, after)

        # Nothing on this screen acts without asking, so walking onto a
        # host row and pressing enter must land on a question, never on a
        # change.
        m.send('j', 0.4)
        m.send('\r', 0.8)
        shown = '\n'.join(m.lines())
        check('enter on the card row asks first',
              'Confirm? [y/N]' in shown, m.lines()[0])
        check('and the question says what it costs',
              're-enumerates' in shown or 'stream' in shown, '')
        m.send('n', 0.6)
        check('answering no leaves the screen alone',
              'SETTINGS' in m.lines()[0], m.lines()[0])
    finally:
        m.send('q', 0.4)
        m.close()


def test_the_hpf_frequency_still_writes_both_inputs():
    """One setting for the whole box means both channel bytes, every time.

    id 4 is the cutoff and id 3 is the on/off; the second is per input and
    the first is not.  probe/ur22c_params.json has id 4 reading 2 on all six
    channels while id 3 reads 1,1,0,0,0,0.  urmixer wrote both channels on
    every edit so the two inputs could never be caught disagreeing about a
    filter that has one frequency, and the control has since moved to
    the settings screen.  The behaviour had to move with it - a control
    that changes rooms and drops its reason on the way is how the reason
    gets lost.
    """
    import urmixer, urproto, urengine
    class Backend:
        kind = 'offline'

        def __init__(self):
            self.wrote = []
            self.value = 2

        def read(self, wants):
            return {w: self.value for w in wants}

        def write(self, param, channel, value):
            self.wrote.append((param, channel, value))
            self.value = value
            return True

    # Enough of urmixer.Mixer for settings_act: it reads .unit for the
    # table, .backend to talk to the device and .say to report.  Named for
    # what it stands in for rather than kept as urfx's App, which is where
    # this test was written and which spells the unit differently.
    class Mx:
        def __init__(self):
            self.backend = Backend()
            self.unit = urproto.UR22C_Params_Mixer
            self.model = 'ur22c'
            self.said = []

        def say(self, text, seconds=4.0):
            self.said.append(text)

    app = Mx()
    rows = {r['key']: r for r in urmixer.settings_rows(app)}
    check('the settings screen offers the frequency', 'hpf' in rows,
          repr(sorted(rows)))
    urmixer.settings_act(None, app, rows['hpf'], 1)
    spec = urproto.UR22C_Params_Mixer.HPFSetting
    check('one step writes the id twice, once per input channel',
          [w[:2] for w in app.backend.wrote]
          == [(spec[urengine.P_NUM], 0), (spec[urengine.P_NUM], 1)],
          repr(app.backend.wrote))
    check('and both writes carry the same value',
          len({w[2] for w in app.backend.wrote}) == 1, repr(app.backend.wrote))
    check('it says which frequency it moved to',
          any('Hz' in t for t in app.said), repr(app.said))

    # And it stops at the ends rather than wrapping, because a cutoff that
    # jumps from 120 Hz back to 40 Hz on one keypress is a surprise nobody
    # asked for.
    app.backend.value = spec[urengine.P_MAX]
    app.backend.wrote = []
    urmixer.settings_act(None, app, {r['key']: r
                                  for r in urmixer.settings_rows(app)}['hpf'], 1)
    check('at the top of the range another step writes nothing',
          app.backend.wrote == [], repr(app.backend.wrote))


def test_card_mode_switch_runs_vendor_config_sh():
    """Card mode confirms first, invokes vendor-config.sh via sudo, and reports new mode."""
    import urmixer, urproto
    calls, said, cfg = [], [], {'now': 2}

    class Mx:
        model = 'ur22c'
        unit = urproto.UR22C_Params_Mixer

        def say(self, text, seconds=4.0):
            said.append(text)

    saved = (urmixer.ask, urmixer.run_outside_curses, urmixer.card_configuration)
    urmixer.ask = lambda *a: True
    urmixer.card_configuration = lambda *a: cfg['now']

    def ok_switch(stdscr, argv, prompt):
        calls.append(list(argv))
        cfg['now'] = 1
        return 0

    urmixer.run_outside_curses = ok_switch
    try:
        urmixer.settings_act(None, Mx(), {'key': 'card', 'raw': 2}, 1)
        check('card switch invokes sudo vendor-config.sh off',
              calls == [['sudo', urmixer.VENDOR_CFG_SH, 'off']], repr(calls))
        check('card switch reports compatibility mode when card_configuration reads 1',
              any('compatibility mode: configuration 1' in s for s in said),
              repr(said))
    finally:
        (urmixer.ask, urmixer.run_outside_curses, urmixer.card_configuration) = saved


def test_nothing_the_footer_says_gets_cut_off():
    """Every fixed sentence this writes has to fit the line it writes on.

    The footer truncates with an ellipsis, and a message cut off before it
    reaches its point is worse than no message: the `P` redirect lost the
    name of the screen it was pointing at, the compatibility-mode reason
    lost the word DAW, and the same sentence lost it again when the screen
    moved.  Three times, each found by a different accident.

    So this is blunt on purpose.  It pulls the fixed strings out of the
    module rather than pressing keys, because the set is small and finite
    and the point is to stop the next one at the source.  A message built
    from a format string is measured with its longest plausible filling -
    the widest strip label, the widest bus name.
    """
    import urmixer
    width = COLS - 3                      # what short() is given for the footer

    longest_strip = max(len(s.label) for s in urmixer.STRIPS)
    longest_bus = max(len(b.label) for b in urmixer.BUSES)
    filled = []

    for strip in urmixer.STRIPS:
        for bus in urmixer.BUSES:
            filled.append(('knob_refusal(%s, %s)' % (bus.label, strip.label),
                           '%s on %s uses front-panel MIX knob'
                           % (strip.label, bus.label)))
    for strip in urmixer.STRIPS:
        filled.append(('strip_silent(%s)' % strip.label,
                       '%s inactive in Compatibility mode (S -> Card mode)'
                       % strip.label))
    for row in urmixer.ROWS:
        if row.hint:
            filled.append(('the %s row hint' % row.label,
                           'hjkl / arrows move   %s   tab page  ? keys  q quit'
                           % row.hint))

    over = [(what, len(text)) for what, text in filled if len(text) > width]
    check('every footer sentence fits in %d columns' % width,
          not over, repr(over[:3]))
    check('the labels this was sized against are still the widest',
          longest_strip == len('INPUT 1') and longest_bus == len('STREAMING'),
          '%d / %d' % (longest_strip, longest_bus))


def test_ui_locks_when_disconnected_and_syncs_on_reconnect():
    '''Disconnected mode locks UI controls; reconnecting wipes cache and reads device.'''
    sys.path.insert(0, ROOT)
    import curses
    import urmixer, urproto

    class FakeBackend:
        kind = 'device'

        def __init__(self):
            self.connected = False
            self.wrote = []
            self.meters_requested = 0
            self.alive_ok = True
            self.reconnect_ready = False
            self.hw_values = {(0, 66): 99}

        def read(self, wants):
            return {k: self.hw_values.get(k) for k in wants}

        def write(self, param, channel, value):
            if not self.connected:
                return False
            self.wrote.append((param, channel, value))
            return True

        def keepalive(self):
            return self.connected

        def check_alive(self):
            return self.connected and self.alive_ok

        def check_reconnect(self):
            if self.reconnect_ready:
                self.connected = True
                return True
            return False

        def request_meters(self):
            self.meters_requested += 1

        def meters(self):
            return None

        def close(self):
            pass

    backend = FakeBackend()
    mx = urmixer.Mixer(backend, 'ur22c', urproto.UR22C_Params_Mixer)
    mx.values[(0, 66)] = 10
    mx.pending[(0, 66)] = (12, 0.0)
    try:
        # When disconnected, controls are locked
        before_sel = mx.sel
        before_bus = mx.bus
        check('arrow right returns True and does not move cursor when locked',
              urmixer.handle(None, mx, curses.KEY_RIGHT) is True
              and mx.sel == before_sel, repr(mx.sel))
        check('tab returns True and does not switch bus when locked',
              urmixer.handle(None, mx, ord('\t')) is True
              and mx.bus == before_bus, repr(mx.bus))
        check('mute key writes nothing when locked',
              urmixer.handle(None, mx, ord('m')) is True
              and not backend.wrote, repr(backend.wrote))
        check('mouse event does nothing when locked',
              urmixer.on_mouse(None, mx, 1, 1, curses.BUTTON1_CLICKED) is True
              and not backend.wrote, '')
        check('Esc quits cleanly when locked',
              urmixer.handle(None, mx, 27) is False, '')
        check('Ctrl+C (key 3) quits cleanly when locked',
              urmixer.handle(None, mx, 3) is False, '')
        check('q quits cleanly when locked',
              urmixer.handle(None, mx, ord('q')) is False, '')

        # Reconnect wipes stale cache, requests meters, and triggers read of card data
        backend.reconnect_ready = True
        mx._last_probe = 0.0
        mx.poll()
        check('reconnect restores connected state', mx.connected is True, '')
        check('reconnect clears stale pending writes', not mx.pending, repr(mx.pending))
        check('reconnect wipes old cache before loading card data',
              (0, 66) not in mx.values, repr(mx.values))
        check('reconnect requests meters', backend.meters_requested == 1,
              repr(backend.meters_requested))
        time.sleep(0.1)
        mx.poll()
        check('reconnect read loads hardware data from device',
              mx.values.get((0, 66)) == 99, repr(mx.values))
    finally:
        mx.close()


def test_ctrl_c_exits_cleanly():
    '''Sending Ctrl+C (\\x03) to urmixer exits cleanly without a traceback.'''
    m = Mixer()
    try:
        m.send('\x03')
        m.pump(0.4)
        _, status = os.waitpid(m.pid, 0)
        m.pid = None
        output = '\n'.join(m.lines())
        check('Ctrl+C exits cleanly with status 0',
              os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0,
              'status=%r' % status)
        check('Ctrl+C produces no KeyboardInterrupt traceback',
              'Traceback' not in output and 'KeyboardInterrupt' not in output,
              output)
    finally:
        if m.pid is not None:
            m.close()


def test_sibling_fx_slot_hides_occupied_effect():
    """An effect active in FX 1 / FX 2 is hidden from the sibling slot menu."""
    def popup_text(lines):
        inside, x0, x1 = [], 0, None
        for line in lines:
            if x1 is None:
                if 'INPUT 1 - FX SLOT' in line:
                    x0 = line.index('┌')
                    x1 = line.index('┐', x0) + 1
                    inside.append(line[x0:x1])
                continue
            inside.append(line[x0:x1])
            if '└' in line[x0:x1]:
                break
        return '\n'.join(inside)

    m = Mixer()
    try:
        if m.grid_row('LINK')[0] == '1 + 2':
            m.to_row('LINK')
            m.send('\r', 0.6)
        # Seeded offline defaults: Input 1 FX 1 is '—', FX 2 is 'Ch.Strip·'.
        m.to_row('FX 1')
        m.send('\r', 0.5)
        fx1_menu = popup_text(m.lines())
        check('FX 1 menu keeps No Effect', 'No Effect' in fx1_menu, fx1_menu)
        check('FX 1 menu hides Ch.Strip already in FX 2',
              'Ch.Strip' not in fx1_menu, fx1_menu)
        # Pick Clean (now directly below No Effect) and open FX 2 menu.
        m.send('j\r', 0.6)
        check('FX 1 selected Clean', 'Clean' in m.grid_row('FX 1')[0],
              m.grid_row('FX 1'))
        m.to_row('FX 2')
        m.send('\r', 0.5)
        fx2_menu = popup_text(m.lines())
        check('FX 2 menu keeps No Effect and its own Ch.Strip',
              'No Effect' in fx2_menu and 'Ch.Strip' in fx2_menu, fx2_menu)
        check('FX 2 menu hides Clean already in FX 1',
              'Clean' not in fx2_menu, fx2_menu)
        m.send('q', 0.4)
    finally:
        m.close()


def test_narrow_terminal_scrolls_horizontally():
    """On a narrow terminal showing 5 strips + »1, moving right scrolls REV-X and MASTER into view."""
    m = Mixer(cols=66, rows=32)
    try:
        names0 = m.lines()[3]
        check('66-col MAIN initially shows INPUT 1..VOICE and »1',
              'INPUT 1' in names0 and 'VOICE' in names0
              and 'REV-X' not in names0 and '»1' in names0, repr(names0))

        # Move right to REV-X (col 5): viewport slides to col0=1 with «1 on left
        m.send('l' * 5, 0.5)
        names1 = m.lines()[3]
        check('moving right onto REV-X scrolls REV-X into view and shows «1',
              'REV-X' in names1 and '«1' in names1
              and 'INPUT 1' not in names1 and '»' not in names1, repr(names1))
        check('header names REV-X -> MAIN cleanly on 66 cols',
              'REV-X' in m.lines()[0], repr(m.lines()[0]))

        # Switch to STREAMING: MASTER sits off-screen right as »1, then moving right reaches it
        m.send('\t', 0.5)
        check('STREAMING at col0=1 with REV-X selected shows »1 for MASTER',
              '»1' in m.lines()[3] and 'MASTER' not in m.lines()[3], repr(m.lines()[3]))
        m.send('l', 0.5)
        names2 = m.lines()[3]
        check('moving right onto MASTER scrolls MASTER into view and shows «2',
              'MASTER' in names2 and '«2' in names2 and '»' not in names2, repr(names2))

        # Jump back to strip 1 with '1': viewport returns to col0=0
        m.send('1', 0.4)
        check('jumping back to strip 1 scrolls viewport back to INPUT 1',
              'INPUT 1' in m.lines()[3] and '«' not in m.lines()[3], repr(m.lines()[3]))
        m.send('q', 0.3)
    finally:
        m.close()


def test_too_small_terminal_locks_until_resized():
    """Below MIN_W x MIN_H, urmixer shows a resize notice and blocks edits until resized."""
    m = Mixer(cols=32, rows=14)
    try:
        scr = '\n'.join(m.lines())
        check('small 32x14 terminal displays TERMINAL TOO SMALL lock notice',
              'TERMINAL TOO SMALL' in scr and '36x16' in scr, scr)

        # Sending control keys while too small must not panic or switch pages/draw strips
        m.send('\tmm\r', 0.5)
        scr2 = '\n'.join(m.lines())
        check('control keys stay locked while terminal is below minimum size',
              'TERMINAL TOO SMALL' in scr2 and 'INPUT 1' not in scr2, scr2)

        # Resizing above minimum unlocks the mixer immediately
        m.resize(80, 24)
        scr3 = '\n'.join(m.lines())
        check('resizing terminal to 80x24 unlocks the mixer UI',
              'INPUT 1' in scr3 and 'TERMINAL TOO SMALL' not in scr3, scr3)
        m.send('q', 0.3)
    finally:
        m.close()


def test_linked_inputs_merge_like_dspmixfx():
    """Linked Input 1 + 2 merge coupled rows/fader/M-S into one double-width strip while keeping PAD/PHASE/PAN independent."""
    import urmixer
    m = Mixer()
    try:
        if m.pair_span('LINK').strip() != '1 + 2':
            m.send('e', 0.6)

        hdr = m.lines()[3]
        rule = m.lines()[4]
        span_end = urmixer.GUTTER + 2 * urmixer.STRIP_W
        check('header renders merged INPUT 1 + 2 with continuous rule',
              'INPUT 1 + 2' in hdr[:span_end]
              and '─' * (2 * urmixer.STRIP_W - 1) in rule[:span_end],
              repr((hdr[:span_end], rule[:span_end])))
        check('M / S row merges into a single [M] [S] pair',
              m.pair_span('M / S').count('[M]') == 1
              and m.pair_span('M / S').count('[S]') == 1,
              repr(m.pair_span('M / S')))

        # Single fader groove + 2-column stereo meter across the merged span
        fader_lines = [l[urmixer.GUTTER:span_end] for l in m.lines()[14:25]
                       if '█' in l[urmixer.GUTTER:span_end] or '┃' in l[urmixer.GUTTER:span_end]]
        check('merged fader draws one handle instead of two',
              bool(fader_lines) and all(l.count('█') <= 3 and l.count('┃') <= 1 for l in fader_lines),
              repr(fader_lines[:3]))

        # Coupled row (LINK): moving right jumps straight to DAW, left returns to INPUT 1+2
        m.to_row('LINK')
        m.send('l', 0.4)
        check('right from merged LINK jumps straight to DAW',
              'DAW  →  MAIN' in m.lines()[0], repr(m.lines()[0]))
        m.send('h', 0.4)
        check('left from DAW returns to INPUT 1+2',
              'INPUT 1+2  →  MAIN' in m.lines()[0], repr(m.lines()[0]))

        # Split rows (PHASE, PAD, PAN on STREAMING): Input 1 and Input 2 move/edit independently
        m.to_row('PHASE')
        m.send('l', 0.4)
        check('right on PHASE selects INPUT 2 (1+2) instead of DAW',
              'INPUT 2 (1+2)' in m.lines()[0], repr(m.lines()[0]))
        m.send('\r', 0.5)
        check('toggling Input 2 PHASE leaves Input 1 normal',
              m.grid_row('PHASE')[:2] == ['normal', 'Ø INVERT'],
              repr(m.grid_row('PHASE')[:2]))

        m.send('\t', 0.5)  # STREAMING
        m.to_row('PAN')
        m.send('l', 0.4)
        check('right on STREAMING PAN selects INPUT 2 (1+2)',
              'INPUT 2 (1+2)' in m.lines()[0], repr(m.lines()[0]))
        m.send('\rl\r', 0.6)
        check('editing Input 2 STREAMING PAN leaves Input 1 centered',
              m.grid_row('PAN')[:2] == ['C', 'R1'], repr(m.grid_row('PAN')[:2]))

        # Moving from split INPUT 2 up to coupled FX REC snaps back to INPUT 1+2
        m.to_row('FX REC')
        check('moving to coupled row snaps cursor back to INPUT 1+2',
              'INPUT 1+2' in m.lines()[0], repr(m.lines()[0]))

        # Opening FX 1 while linked hides mono-only units and (n/a) / grey legend
        m.to_row('FX 1')
        m.send('\r', 0.5)
        fx1_box = '\n'.join(l for l in m.lines()
                            if 'FX SLOT 1' in l or 'No Effect' in l
                            or 'Clean' in l or 'Crunch' in l or 'Lead' in l
                            or 'Drive' in l or 'Pitch Fix' in l or '(n/a)' in l
                            or 'grey = n/a' in l)
        check('linked FX 1 menu shows No Effect and omits Clean/Crunch/Lead/Drive/Pitch Fix and (n/a)',
              'No Effect' in fx1_box and '(n/a)' not in fx1_box
              and 'grey = n/a' not in fx1_box
              and all(u not in fx1_box for u in ('Clean', 'Crunch', 'Lead', 'Drive', 'Pitch Fix')),
              fx1_box)
        m.send('\x1b', 0.4)

        m.send('e', 0.5)  # restore unlinked
        m.send('q', 0.3)
    finally:
        m.close()

    # Narrow 66x32 terminal while linked: moving right to REV-X scrolls cleanly past both cols
    m2 = Mixer(cols=66, rows=32)
    try:
        m2.send('e', 0.6)
        check('66-col linked view shows INPUT 1 + 2, DAW, MUSIC, VOICE and »1',
              'INPUT 1 + 2' in m2.lines()[3] and 'VOICE' in m2.lines()[3]
              and '»1' in m2.lines()[3], repr(m2.lines()[3]))
        m2.send('l' * 4, 0.5)
        check('moving right onto REV-X scrolls past merged strip cleanly (shows «2)',
              'REV-X' in m2.lines()[3] and '«2' in m2.lines()[3]
              and 'INPUT' not in m2.lines()[3], repr(m2.lines()[3]))
        m2.send('1', 0.4)
        check('jumping back to strip 1 brings full INPUT 1 + 2 back on screen',
              'INPUT 1 + 2' in m2.lines()[3] and '«' not in m2.lines()[3],
              repr(m2.lines()[3]))
        m2.send('q', 0.3)
    finally:
        m2.close()


def test_mouse_drag_scroll_routes_and_menus():
    """Verify fader/MIX drag, right-click bypass, «/» scroll, route clicks, and menus."""
    import urmixer
    m = Mixer(cols=100, rows=32)
    try:
        # 1. Right-click populated FX cell toggles bypass on a single click without polluting last_click
        fx_label = None
        fx_spot = None
        for cand in ('FX 1', 'FX 2'):
            sp = m.at(cand)
            if sp is not None:
                val = m.lines()[sp[0]][urmixer.GUTTER:urmixer.GUTTER + urmixer.STRIP_W].strip()
                if val and val not in ('—', '·', '?'):
                    fx_label, fx_spot = cand, sp
                    break
        check('a populated Input 1 FX slot is visible', fx_spot is not None, '')
        if fx_spot is not None:
            fy = fx_spot[0]
            before_cell = m.lines()[fy][urmixer.GUTTER:urmixer.GUTTER + urmixer.STRIP_W].strip()
            m.click(fy, m.strip_x(0), button=2)
            after_cell = m.lines()[fy][urmixer.GUTTER:urmixer.GUTTER + urmixer.STRIP_W].strip()
            check('single right-click on %s toggles bypass' % fx_label,
                  before_cell != after_cell, '%r -> %r' % (before_cell, after_cell))
            # A subsequent left-click on the same cell selects only (does not open picker)
            m.click(fy, m.strip_x(0), button=0)
            check('left-click after right-click does not open FX picker',
                  'FX SLOT' not in '\n'.join(m.lines()), '')
            # Restore bypass
            m.click(fy, m.strip_x(0), button=2)

        # 2. REV-X time slider click/drag/type menu, rev→ toggle, and read-only MIX bar
        rv_spot = m.at('REV-X Hall ')
        check('REV-X slider is rendered on row 2', rv_spot is not None, m.lines()[2])
        if rv_spot is not None:
            rv_bar_x0 = rv_spot[1] + len('REV-X Hall ')
            rv_bar = m.lines()[2][rv_bar_x0:rv_bar_x0 + urmixer.REV_W]
            check('REV-X slider contains thumb marker #', '#' in rv_bar, repr(rv_bar))
            m.drag(2, rv_bar_x0, 2, rv_bar_x0 + urmixer.REV_W - 1, steps=4)
            check('dragging REV-X slider right sets 29.0s',
                  '29.0s' in m.lines()[2], m.lines()[2])
            m.drag(2, rv_bar_x0 + urmixer.REV_W - 1, 2, rv_bar_x0, steps=4)
            check('dragging REV-X slider left sets 0.29s',
                  '0.29s' in m.lines()[2], m.lines()[2])
            m.click(2, rv_spot[1] + 2)
            check('clicking REV-X Hall opens REV-X TYPE menu',
                  'REV-X TYPE' in '\n'.join(m.lines()), '')
            m.click(0, 0)
            check('clicking outside closes REV-X TYPE menu',
                  'REV-X TYPE' not in '\n'.join(m.lines()), '')
        rev_spot = m.at('rev→MAIN')
        check('rev→MAIN is visible on row 2', rev_spot is not None, m.lines()[2])
        if rev_spot is not None:
            m.click(rev_spot[0], rev_spot[1] + 1)
            check('clicking rev→MAIN switches to rev→STREAMING',
                  'rev→STREAMING' in m.lines()[2], m.lines()[2])
            m.click(rev_spot[0], rev_spot[1] + 1)
        mix_spot = m.at('MIX  INPUT ')
        check('MIX bar is visible on MAIN', mix_spot is not None, m.lines()[2])
        if mix_spot is not None:
            bar_x0 = mix_spot[1] + len('MIX  INPUT ')
            before_mix = m.lines()[2][mix_spot[1]:]
            m.drag(2, bar_x0, 2, bar_x0 + urmixer.MIX_W - 1, steps=4)
            m.click(2, bar_x0 + urmixer.MIX_W - 1, button=0)
            m.click(2, bar_x0, button=2)
            m.click(2, bar_x0 + 2, button=64, release=False)
            after_mix = m.lines()[2][mix_spot[1]:]
            check('mouse interactions on MIX bar do not change MixBalance',
                  before_mix == after_mix, '%r -> %r' % (before_mix, after_mix))

        # 3. Fader drag on STREAMING DAW changes volume smoothly (wider hit box)
        tabs = m.lines()[1]
        m.click(1, tabs.index('STREAMING') + 1)
        daw = 2
        rows = m.fader_rows(daw)
        level_y = m.at('LEVEL')[0]
        check('DAW fader rows exist on STREAMING', len(rows) > 3, repr(rows))
        if rows:
            # Drag on the left edge of the strip column (outside the 3-col groove)
            fx_edge = urmixer.GUTTER + daw * urmixer.STRIP_W
            m.drag(rows[-1], fx_edge, rows[1], fx_edge, steps=4)
            hi_db = m.lines()[level_y][fx_edge:fx_edge + urmixer.STRIP_W - 1].strip()
            m.drag(rows[1], fx_edge, rows[-1], fx_edge, steps=4)
            lo_db = m.lines()[level_y][fx_edge:fx_edge + urmixer.STRIP_W - 1].strip()
            check('dragging fader edge changes DAW level', hi_db != lo_db,
                  '%r -> %r' % (hi_db, lo_db))

        # 4. FX picker menu responds to mouse outside-click cancel and row click
        fx1_spot = m.at('FX 1')
        if fx1_spot is not None:
            fy = fx1_spot[0]
            m.click(fy, m.strip_x(0))
            m.click(fy, m.strip_x(0))
            check('double-clicking FX 1 opens FX picker',
                  'FX SLOT 1' in '\n'.join(m.lines()), '')
            # Click outside menu box (row 0, col 0) cancels cleanly
            m.click(0, 0)
            check('clicking outside FX picker cancels it',
                  'FX SLOT 1' not in '\n'.join(m.lines()), '')
            # Re-open and click an option directly
            m.click(fy, m.strip_x(0))
            m.click(fy, m.strip_x(0))
            opt = m.at('No Effect')
            check('FX picker lists No Effect', opt is not None, '')
            if opt is not None:
                m.click(opt[0], opt[1] + 2)
                check('clicking No Effect in FX picker closes menu and applies',
                      'FX SLOT 1' not in '\n'.join(m.lines()), '')

        # 5. Settings screen mouse selection, act, and right-click back
        m.send('S', 0.6)
        check('S opens settings', 'SETTINGS' in m.lines()[0], m.lines()[0])
        hpf_spot = m.at('HPF frequency')
        check('HPF frequency row visible', hpf_spot is not None, '')
        if hpf_spot is not None:
            before_hpf = m.lines()[hpf_spot[0]]
            m.click(hpf_spot[0], hpf_spot[1] + 2)
            after_hpf = m.lines()[hpf_spot[0]]
            check('clicking selected HPF row changes frequency',
                  before_hpf != after_hpf, '%r -> %r' % (before_hpf.strip(), after_hpf.strip()))
        m.click(0, 0, button=2)
        check('right-click exits settings screen',
              'SETTINGS' not in m.lines()[0], m.lines()[0])
    finally:
        m.close()

    # 6. Narrow 66x32 terminal: clicking »1 and «1 scrolls horizontally
    m2 = Mixer(cols=66, rows=32)
    try:
        r_arrow = m2.at('»')
        check('narrow terminal draws right scroll indicator »',
              r_arrow is not None, repr(m2.lines()[3]))
        if r_arrow is not None:
            m2.click(r_arrow[0], r_arrow[1])
            check('clicking » scrolls viewport right (shows «1)',
                  '«1' in m2.lines()[3], repr(m2.lines()[3]))
            l_arrow = m2.at('«')
            check('left scroll indicator « is visible',
                  l_arrow is not None, repr(m2.lines()[3]))
            if l_arrow is not None:
                m2.click(l_arrow[0], l_arrow[1])
                check('clicking « scrolls viewport left back to INPUT 1',
                      'INPUT 1' in m2.lines()[3] and '«' not in m2.lines()[3],
                      repr(m2.lines()[3]))
    finally:
        m2.close()


def test_scroll_direction_setting_in_urmixer():
    """urmixer defaults to natural/touchpad scroll and persists independent toggle."""
    import json, shutil, tempfile, urmixer
    cfg_dir = tempfile.mkdtemp(prefix='urmixer-wheel-')
    m = None
    try:
        m = Mixer(env={'UR22C_CONFIG_DIR': cfg_dir})
        # Switch to STREAMING so DAW fader is movable
        m.send('\t', 0.5)
        daw = next(i for i, s in enumerate(urmixer.STRIPS) if s.key == 'daw')
        rows = m.fader_rows(daw)
        check('DAW fader rows visible for scroll test', len(rows) > 4, repr(rows))
        if rows:
            mid_y = rows[len(rows) // 2]
            m.click(mid_y, m.strip_x(daw))
            db0 = _db(m.grid_row('LEVEL')[daw])
            m.click(mid_y, m.strip_x(daw), button=65)
            db_dn = _db(m.grid_row('LEVEL')[daw])
            check('default natural scroll: button=65 raises DAW fader',
                  db_dn > db0, '%.2f -> %.2f' % (db0, db_dn))
            m.click(mid_y, m.strip_x(daw), button=64)
            db_up = _db(m.grid_row('LEVEL')[daw])
            check('default natural scroll: button=64 lowers DAW fader',
                  db_up < db_dn, '%.2f -> %.2f' % (db_dn, db_up))

        m.send('S', 1.0)
        scr = '\n'.join(m.lines())
        check('urmixer Settings shows Scroll direction = natural (touchpad)',
              'Scroll direction' in scr and 'natural (touchpad)' in scr, scr)
        m.send('jj\r', 0.5)
        scr = '\n'.join(m.lines())
        check('urmixer Scroll direction toggles to standard (mouse)',
              'standard (mouse)' in scr, scr)
        m.send('q', 0.4)

        if rows:
            mid_y = rows[len(rows) // 2]
            m.click(mid_y, m.strip_x(daw))
            db0 = _db(m.grid_row('LEVEL')[daw])
            m.click(mid_y, m.strip_x(daw), button=64)
            db_up = _db(m.grid_row('LEVEL')[daw])
            check('standard scroll: button=64 raises DAW fader',
                  db_up > db0, '%.2f -> %.2f' % (db0, db_up))
            m.click(mid_y, m.strip_x(daw), button=65)
            db_dn = _db(m.grid_row('LEVEL')[daw])
            check('standard scroll: button=65 lowers DAW fader',
                  db_dn < db_up, '%.2f -> %.2f' % (db_up, db_dn))
        m.send('q', 0.4)
        m.close()
        m = None

        saved = json.load(open(os.path.join(cfg_dir, 'settings.json')))
        check('settings.json persisted mixer_wheel_natural=False and kept fx_wheel_natural=True',
              saved.get('mixer_wheel_natural') is False
              and saved.get('fx_wheel_natural') is True, repr(saved))

        m = Mixer(env={'UR22C_CONFIG_DIR': cfg_dir})
        m.send('S', 1.0)
        scr = '\n'.join(m.lines())
        check('urmixer Scroll direction reloads as standard (mouse)',
              'standard (mouse)' in scr, scr)
        m.send('qq', 0.4)
    finally:
        if m is not None:
            m.close()
        shutil.rmtree(cfg_dir, ignore_errors=True)


if __name__ == '__main__':
    # What the crossfader reads at half travel, from urmixer's own measured
    # taper - the fader table is not a straight line and 64 is not -28 dB.
    sys.path.insert(0, ROOT)
    import urmixer
    HALF = urmixer.fmt_db(int(round(127 / 2.0))).strip()

    test_knob_draws_faders()
    print()
    test_phantom_indicator()
    print()
    test_routing_does_not_follow_the_tab_key()
    test_the_mouse_reaches_the_same_surface_the_keys_do()
    test_music_and_voice_go_grey_in_compatibility_mode()
    test_the_settings_screen_separates_the_device_from_the_machine()
    test_the_hpf_frequency_still_writes_both_inputs()
    test_card_mode_switch_runs_vendor_config_sh()
    test_nothing_the_footer_says_gets_cut_off()
    test_the_strips_are_live_again_on_the_vendor_configuration()
    print()
    test_the_cursor_walks_the_grid()
    print()
    test_fx_rec_is_on_the_surface_and_is_per_channel()
    print()
    test_the_stereo_link_is_a_row_and_not_a_hidden_letter()
    print()
    test_linking_says_which_unit_it_threw_out()
    print()
    test_one_high_pass_frequency_for_the_whole_box()
    print()
    test_no_input_pan_on_the_main_mix()
    print()
    test_streaming_fx_slot_three_is_on_the_surface()
    print()
    test_revx_has_a_meter()
    print()
    test_ui_locks_when_disconnected_and_syncs_on_reconnect()
    test_ctrl_c_exits_cleanly()
    test_sibling_fx_slot_hides_occupied_effect()
    test_narrow_terminal_scrolls_horizontally()
    test_too_small_terminal_locks_until_resized()
    test_linked_inputs_merge_like_dspmixfx()
    test_mouse_drag_scroll_routes_and_menus()
    test_scroll_direction_setting_in_urmixer()
    print()
    if FAILURES:
        print('%d failed: %s' % (len(FAILURES), ', '.join(FAILURES)))
        sys.exit(1)
    print('all passed')
