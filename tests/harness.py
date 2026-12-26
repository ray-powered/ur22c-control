#!/usr/bin/env python3
"""Drive a curses program in a pty and inspect the rendered screen grid with pyte.

Used by curses screen regression tests to verify UI layout and navigation
without physical hardware or a real terminal attached.
"""
import os, pty, select, subprocess, sys, time

try:
    import pyte
except ImportError:
    sys.exit('needs pyte: pip install pyte')

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

COLS, ROWS = 130, 46

# Arrows in application cursor mode - what keypad(True) asks the terminal for.
UP, DOWN, RIGHT, LEFT = '\x1bOA', '\x1bOB', '\x1bOC', '\x1bOD'


class Tui:
    # Which program to drive.  tests/test_urfx_screen.py subclasses this and
    # points it at urfx.py rather than copying ninety lines of pty plumbing.
    prog = 'urmixer.py'

    def __init__(self, *argv, cols=COLS, rows=ROWS):
        self.cols, self.rows = cols, rows
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ['TERM'] = 'xterm-256color'
            os.environ['LINES'] = str(rows)
            os.environ['COLUMNS'] = str(cols)
            os.chdir(ROOT)
            os.execvp(sys.executable,
                      [sys.executable, self.prog] + list(argv))
        self.pump(2.0)

    def pump(self, seconds=0.6):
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

    def send(self, keys, seconds=0.5):
        os.write(self.fd, keys.encode())
        self.pump(seconds)

    def lines(self):
        return [l.rstrip() for l in self.screen.display]

    def click(self, y, x, button=0, seconds=0.6):
        """One mouse report, in the encoding this terminfo's kmous names.

        On a current xterm-256color that is `\\E[<`, the SGR form: `CSI < b ;
        col ; row M` one-based, with `m` for the release.  Both halves are
        sent, because ncurses holds the press until it knows whether a
        release follows - send only presses and the surface answers the first
        one and then stops.  The older `\\E[M` plus three offset bytes is not
        decoded at all here; ncurses passes the bytes through as an escape, a
        bracket, and whatever the coordinates happen to spell.
        """
        seq = '\033[<%d;%d;%dM' % (button, x + 1, y + 1)
        if button < 64:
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

    def find(self, needle):
        'the first line containing needle, or None'
        for l in self.lines():
            if needle in l:
                return l
        return None

    def view(self, want):
        for _ in range(3):
            if ('[%s]' % want) in self.lines()[0]:
                return True
            self.send('v', 0.4)
        return False

    def table(self):
        return self.view('table')

    def panel(self):
        return self.view('panel')

    def goto_unit(self, name):
        for _ in range(20):
            if ('unit %s ' % name) in (self.lines()[0] + ' '):
                return True
            self.send('\t', 0.25)
        return False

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



