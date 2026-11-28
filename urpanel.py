#!/usr/bin/env python3
"""Panel widgets for urengine.py: knobs, switches, and response curves.

Renders parameter knobs with engineering unit scales, switch chips,
and graphical EQ/dynamics response curves based on calibration tables in urproto.py.
"""

import collections
import curses
import math
import re
import textwrap


# same layout as urproto.py's parameter tuples
P_NUM, P_MIN, P_MAX, P_DEF, P_EXPLAIN, P_NOTES = range(6)

KNOB_W, KNOB_H = 11, 3           # incl. the value inside and the label under
SECT_W = KNOB_W * 3 + 4          # three knobs across, plus a one-column frame
CURVE_W, CURVE_H = 46, 14

_ANCHOR_RE = re.compile(r'(-?\d+)\s*:\s*([^;]+)')
_NUM_RE = re.compile(r'^\s*([+-]?\d+(?:\.\d+)?)\s*(kHz|Hz|ms|s|dB|%)?\s*$')

LIT, UNLIT, PIN = '●', '·', '◆'      # ● · ◆
UPPER, LOWER, BOTH = '▀', '▄', '█'   # ▀ ▄ █


def put(win, y, x, text, attr=0):
    """addnstr that silently declines to draw off the edge of the screen."""
    height, width = win.getmaxyx()
    if y < 0 or y >= height or x >= width or x < 0:
        return
    room = width - x - 1
    if room <= 0:
        return
    try:
        win.addnstr(y, x, text, room, attr)
    except curses.error:
        pass


def short(text, width):
    """Truncate `text` to `width` characters with an ellipsis."""
    text = text or ''
    return text if len(text) <= width else text[:width - 1] + '…'


def draw_lock_banner(stdscr, h, w, model_label):
    """Draw a centred modal banner when the hardware interface is unplugged."""
    lines = [
        'NO %s DETECTED — CONTROLS LOCKED' % model_label,
        'Plug in the audio interface to read & control hardware.',
        'Press q, Esc, or Ctrl+C to quit.',
    ]
    inner = min(w - 6, max(len(line) for line in lines) + 4)
    if inner < 20 or h < 7:
        return
    top = max(2, (h - (len(lines) + 2)) // 2)
    left = max(1, (w - inner - 2) // 2)
    border = curses.color_pair(3) | curses.A_BOLD
    put(stdscr, top, left, '┌' + '─' * inner + '┐', border)
    for idx, line in enumerate(lines):
        text = short(line, inner - 2).center(inner)
        put(stdscr, top + 1 + idx, left, '│', border)
        put(stdscr, top + 1 + idx, left + 1, text,
            curses.A_BOLD | (curses.color_pair(3) if idx == 0 else 0))
        put(stdscr, top + 1 + idx, left + 1 + inner, '│', border)
    put(stdscr, top + 1 + len(lines), left, '└' + '─' * inner + '┘', border)


# ------------------------------------------------------------------ scales

class Scale:
    """Converts raw parameter values to engineering units using explain string anchors."""

    def __init__(self, spec):
        self.spec = spec
        self.points = []         # [(raw, value)] ascending in raw
        self.suffix = ''
        self.words = {}          # raw -> label, for anything not a number
        for m in _ANCHOR_RE.finditer(spec[P_EXPLAIN] or ''):
            try:
                raw = int(m.group(1))
            except ValueError:
                continue
            num = _NUM_RE.match(m.group(2))
            if num is None:
                self.words[raw] = m.group(2).strip()
                continue
            val = float(num.group(1))
            unit = num.group(2) or ''
            if unit == 'kHz':
                val, unit = val * 1000.0, 'Hz'
            elif unit == 's':
                val, unit = val * 1000.0, 'ms'
            self.points.append((raw, val))
            if unit and not self.suffix:
                self.suffix = unit
        self.points.sort()
        self.log = self._is_log()

    def _is_log(self):
        """Detect whether parameter scaling is logarithmic or linear."""
        pts = self.points
        vals = [v for _, v in pts]
        if len(vals) < 2 or min(vals) <= 0:
            return False
        ratio = max(vals) / min(vals) >= 8.0
        if len(pts) < 3:
            return ratio
        (r0, v0), (r1, v1) = pts[0], pts[-1]
        if r1 == r0:
            return ratio
        lin_err = log_err = 0.0
        for raw, val in pts[1:-1]:
            t = (raw - r0) / float(r1 - r0)
            lin = v0 + t * (v1 - v0)
            lg = math.exp(math.log(v0) + t * (math.log(v1) - math.log(v0)))
            lin_err += abs(lin - val) / max(abs(val), 1e-9)
            log_err += abs(lg - val) / max(abs(val), 1e-9)
        return log_err < lin_err

    @property
    def calibrated(self):
        return len(self.points) >= 2

    def value(self, raw):
        """Engineering value for a raw number, or None if uncalibrated."""
        if raw is None or not self.calibrated:
            return None
        pts = self.points
        if raw <= pts[0][0]:
            return pts[0][1]
        if raw >= pts[-1][0]:
            return pts[-1][1]
        for (r0, v0), (r1, v1) in zip(pts, pts[1:]):
            if r0 <= raw <= r1:
                if r1 == r0:
                    return v0
                t = (raw - r0) / float(r1 - r0)
                if self.log and v0 > 0 and v1 > 0:
                    return math.exp(math.log(v0)
                                    + t * (math.log(v1) - math.log(v0)))
                return v0 + t * (v1 - v0)
        return pts[-1][1]

    def raw_of(self, value):
        """Inverse, used to find where zero dB sits on a bipolar knob."""
        pts = self.points
        if not self.calibrated:
            return None
        for (r0, v0), (r1, v1) in zip(pts, pts[1:]):
            lo, hi = min(v0, v1), max(v0, v1)
            if lo <= value <= hi and v1 != v0:
                return r0 + (value - v0) / float(v1 - v0) * (r1 - r0)
        return None

    def text(self, raw):
        """At most seven characters, which is what fits inside a knob."""
        if raw is None:
            return '?'
        if raw in self.words:
            return self.words[raw][:7]
        val = self.value(raw)
        if val is None:
            return str(raw)
        s = self.suffix
        if s == 'Hz':
            if val >= 9995:
                return '%.1fkHz' % (val / 1000.0)
            if val >= 999.5:
                return '%.2fkHz' % (val / 1000.0)
            return '%.0fHz' % val
        if s == 'ms':
            if val >= 999.5:
                return '%.2fs' % (val / 1000.0)
            if val >= 100:
                return '%.0fms' % val
            if val >= 10:
                return '%.1fms' % val
            return '%.3fms' % val
        if s == 'dB':
            return '%+.1fdB' % val
        if s:
            return ('%.1f' % val) + s
        return '%.2f' % val if val < 100 else '%.1f' % val


_SCALES = {}


_MISSING = (0, 0, 1, 0, '', None)


def scale(spec):
    """Return cached Scale for spec (or fallback empty scale if spec is None)."""
    if spec is None:
        spec = _MISSING
    got = _SCALES.get(id(spec))
    if got is None:
        got = _SCALES[id(spec)] = Scale(spec)
    return got


def labels_of(spec):
    out = {}
    if spec is None:
        return out
    for m in _ANCHOR_RE.finditer(spec[P_EXPLAIN] or ''):
        try:
            out[int(m.group(1))] = m.group(2).strip()
        except ValueError:
            pass
    return out


def is_enum(spec):
    """Check if a parameter should be rendered as a discrete selector switch."""
    if spec is None:
        return False
    lab = labels_of(spec)
    span = spec[P_MAX] - spec[P_MIN]
    if span == 1:
        return True
    return 2 <= span <= 3 and all(v in lab
                                  for v in range(spec[P_MIN], spec[P_MAX] + 1))


def switch_on(spec, raw):
    """Determine boolean on/off state for a switch parameter."""
    if raw is None or spec is None:
        return None
    word = labels_of(spec).get(raw, '').lower()
    if word.startswith('on'):
        return True
    if word.startswith('off'):
        return False
    return bool(raw)


# ------------------------------------------------------------------ widgets

# Clockwise from the bottom left, the way a knob sweeps: the two shoulders on
# the middle row and nine positions across the top.
RING = [(1, 0)] + [(0, c) for c in range(1, KNOB_W - 1)] + [(1, KNOB_W - 1)]


def knob(win, y, x, label, raw, spec, sel, dim, C):
    """Render a rotary dial knob with engineering units inside and label below."""
    sc = scale(spec)
    n = len(RING)
    lo, hi = spec[P_MIN], spec[P_MAX]
    span = float(hi - lo) or 1.0
    here = None if raw is None else int(round((raw - lo) / span * (n - 1)))

    zero = None
    v_lo, v_hi = sc.value(lo), sc.value(hi)
    if sc.calibrated and v_lo is not None and v_lo < 0 < v_hi:
        rz = sc.raw_of(0.0)
        if rz is not None:
            zero = int(round((rz - lo) / span * (n - 1)))

    base = curses.A_DIM if dim else 0
    for i, (ry, rx) in enumerate(RING):
        if here is None:
            ch, attr = UNLIT, curses.A_DIM
        elif i == here:
            ch, attr = PIN, (C(2) | curses.A_BOLD)
        elif zero is None and i < here:
            ch, attr = LIT, (C(4) | base)
        elif zero is not None and min(zero, here) <= i <= max(zero, here):
            ch, attr = LIT, (C(4) | base)
        else:
            ch, attr = UNLIT, curses.A_DIM
        put(win, y + ry, x + rx, ch, attr)

    text = sc.text(raw)[:KNOB_W - 4]
    put(win, y + 1, x + 2, text.center(KNOB_W - 4),
        (C(2) | curses.A_BOLD) if sel else base)
    put(win, y + 2, x, label[:KNOB_W].center(KNOB_W),
        (C(3) | curses.A_BOLD) if sel else base)


def chip_text(label, spec, raw):
    """The one-line form of a switch or selector, and where its options sit."""
    lab = labels_of(spec)
    opts = [(v, lab.get(v, str(v)).split('(')[0].strip()[:9] or str(v))
            for v in range(spec[P_MIN], spec[P_MAX] + 1)]
    head = label + ' '
    parts, spans = [], []
    col = len(head)
    for v, name in opts:
        piece = ' %s ' % name
        spans.append((v, col, len(piece)))
        parts.append(piece)
        col += len(piece)
    return head + '|'.join(parts), spans, len(head) + sum(
        len(p) for p in parts) + max(0, len(parts) - 1)


def text_line(label, spec, raw, width):
    """Format a wide selector as its label and currently selected value."""
    lab = labels_of(spec)
    now = '?' if raw is None else lab.get(raw, str(raw))
    return ('%-8s%s' % (label, now))[:width].ljust(width)


def chip(win, y, x, label, raw, spec, sel, dim, C):
    text, spans, _ = chip_text(label, spec, raw)
    base = curses.A_DIM if dim else 0
    put(win, y, x, text, (C(3) | curses.A_BOLD) if sel else base)
    for i, (v, col, width) in enumerate(spans):
        off = col + i
        if v == raw:
            on = switch_on(spec, raw)
            attr = curses.A_REVERSE | curses.A_BOLD
            attr |= C(4) if on is not False else C(5)
            put(win, y, x + off, text[off:off + width], attr)


# ------------------------------------------------------------------- curves

def _plot(win, y, x, w, h, ys, C, lo, hi, zero_row=None):
    """Draw a column of half-blocks per sample, so h rows carry 2h steps."""
    if hi <= lo:
        return
    for col, val in enumerate(ys):
        if val is None or col >= w:
            continue
        frac = (val - lo) / float(hi - lo)
        frac = max(0.0, min(1.0, frac))
        half = int(round(frac * (2 * h - 1)))         # 0 at the bottom
        row = h - 1 - half // 2
        ch = LOWER if half % 2 == 0 else UPPER
        attr = C(2) | curses.A_BOLD
        if zero_row is not None and row == zero_row:
            ch = BOTH
        put(win, y + row, x + col, ch, attr)


def comp_curve(win, y, x, w, h, get, C):
    """Plot compressor transfer curve (input level vs output level in dBFS)."""
    has_drive = get.spec('CompDrive') is not None
    ratio_raw = get('CompRatio')
    knee_raw = get('CompKnee')
    if has_drive:
        drive = get('CompDrive')
        if drive is None or ratio_raw is None:
            put(win, y + h // 2, x + 2, 'no compressor values yet', curses.A_DIM)
            return
        d = scale(get.spec('CompDrive')).value(drive) or 0.0     # 0..10
        thr = -4.0 * d
        makeup = 0.0
    else:
        t_raw = get('CompThreshold')
        m_raw = get('CompMakeup')
        if t_raw is None or ratio_raw is None:
            put(win, y + h // 2, x + 2, 'no compressor values yet', curses.A_DIM)
            return
        scale_t = max(0.0, (200.0 - t_raw) / 100.0)
        thr = -19.0 * scale_t
        makeup = ((m_raw or 0.0) / 200.0) * 18.0 * min(1.5, scale_t)

    rv = scale(get.spec('CompRatio')).value(ratio_raw)
    ratio = 1e6 if rv is None or ratio_raw >= 120 else max(1.0, rv)
    knee = {0: 18.0, 1: 9.0, 2: 1.0}.get(knee_raw, 9.0)
    lo, hi = -60.0, 0.0

    ys = []
    for col in range(w):
        xin = lo + (hi - lo) * col / float(max(1, w - 1))
        if 2 * (xin - thr) < -knee:
            out = xin
        elif abs(2 * (xin - thr)) <= knee:
            out = xin + (1.0 / ratio - 1.0) * \
                (xin - thr + knee / 2.0) ** 2 / (2.0 * knee)
        else:
            out = thr + (xin - thr) / ratio
        ys.append(max(lo, min(hi, out + makeup)))
    _plot(win, y, x, w, h - 1, ys, C, lo, hi)

    # On the axis row, not over the trace: at high drive the curve runs
    # along the top of the box and a label there sits on top of it.
    if has_drive:
        tag = 'thr %+.0fdB  %s' % (
            thr, 'ratio inf' if ratio > 1e5 else 'ratio %.1f' % ratio)
    else:
        tag = 'thr %+.0fdB mk %+.0fdB %s' % (
            thr, makeup, 'inf' if ratio > 1e5 else '%.1f' % ratio)
    axis = ('in -60dBFS' + ' ' * w)[:w - 5] + '0dBFS'
    axis = axis[:14] + tag.ljust(len(axis) - 14 - 5)[:len(axis) - 19] + \
        axis[-5:]
    put(win, y + h - 1, x, axis, curses.A_DIM)


def _db(get, name):
    """A parameter in the engineering units its own table declares."""
    return scale(get.spec(name)).value(get(name))


def _axis(win, y, x, w, left, right, C):
    put(win, y, x, (left + ' ' * w)[:max(0, w - len(right))] + right,
        curses.A_DIM)


def gate_curve(win, y, x, w, h, get, C):
    """Plot gate transfer curve (input level vs output level in dBFS)."""
    thr, rng = _db(get, 'Threshold'), _db(get, 'Range')
    if thr is None or rng is None:
        put(win, y + h // 2, x + 2, 'no gate values yet', curses.A_DIM)
        return
    lo, hi = -60.0, 0.0
    ys = []
    for col in range(w):
        xin = lo + (hi - lo) * col / float(max(1, w - 1))
        ys.append(max(lo, xin + rng) if xin < thr else xin)
    _plot(win, y, x, w, h - 1, ys, C, lo, hi)
    put(win, y + h - 1, x, ('in -60dBFS  thr %+.0fdB  range %+.0fdB'
                            % (thr, rng)).ljust(w)[:w], curses.A_DIM)


def comp_curve_threshold(win, y, x, w, h, get, C):
    """Plot streaming compressor transfer curve with threshold/ratio controls."""
    thr, ratio = _db(get, 'Threshold'), scale(get.spec('Ratio')).value(
        get('Ratio'))
    if thr is None or ratio is None:
        put(win, y + h // 2, x + 2, 'no compressor values yet', curses.A_DIM)
        return
    if get('Ratio') is not None and get('Ratio') >= get.spec('Ratio')[P_MAX]:
        ratio = 1e6
    ratio = max(1.0, ratio)
    knee = {0: 18.0, 1: 9.0, 2: 1.0}.get(get('Knee'), 9.0)
    gain = _db(get, 'Gain') or 0.0
    if switch_on(get.spec('AutoMakeup'), get('AutoMakeup')):
        gain = 0.0            # the DSP is choosing it; do not draw a guess
    lo, hi = -60.0, 0.0
    ys = []
    for col in range(w):
        xin = lo + (hi - lo) * col / float(max(1, w - 1))
        if 2 * (xin - thr) < -knee:
            out = xin
        elif abs(2 * (xin - thr)) <= knee:
            out = xin + (1.0 / ratio - 1.0) * \
                (xin - thr + knee / 2.0) ** 2 / (2.0 * knee)
        else:
            out = thr + (xin - thr) / ratio
        ys.append(max(lo, min(hi, out + gain)))
    _plot(win, y, x, w, h - 1, ys, C, lo, hi)
    tag = 'thr %+.0fdB  %s' % (
        thr, 'ratio inf' if ratio > 1e5 else 'ratio %.1f:1' % ratio)
    put(win, y + h - 1, x, ('in -60dBFS  ' + tag).ljust(w)[:w], curses.A_DIM)


def ducker_curve(win, y, x, w, h, get, C):
    """Plot ducker envelope curve (gain over time)."""
    atk, dec = _db(get, 'Attack'), _db(get, 'Decay')
    rng = _db(get, 'Range')
    if atk is None or dec is None or rng is None:
        put(win, y + h // 2, x + 2, 'no ducker values yet', curses.A_DIM)
        return
    pad = max(atk, dec) * 0.4 or 1.0
    marks = [pad, pad + atk, pad + atk + pad, pad + atk + pad + dec]
    total = marks[-1] + pad
    lo, hi = min(rng, -6.0) - 3.0, 3.0
    ys = []
    for col in range(w):
        t = total * col / float(max(1, w - 1))
        if t <= marks[0]:
            ys.append(0.0)
        elif t <= marks[1]:
            ys.append(rng * (t - marks[0]) / max(1e-9, atk))
        elif t <= marks[2]:
            ys.append(rng)
        elif t <= marks[3]:
            ys.append(rng * (1.0 - (t - marks[2]) / max(1e-9, dec)))
        else:
            ys.append(0.0)
    _plot(win, y, x, w, h - 1, ys, C, lo, hi)
    put(win, y, x, '%+.0fdB' % 0.0, curses.A_DIM)
    put(win, y + h - 2, x, '%+.0fdB' % rng, curses.A_DIM)
    put(win, y + h - 1, x,
        ('time ->   attack %s   decay %s'
         % (scale(get.spec('Attack')).text(get('Attack')),
            scale(get.spec('Decay')).text(get('Decay')))).ljust(w)[:w],
        curses.A_DIM)


def bands_bar(win, y, x, w, h, get, C):
    """Plot 3-band multiband compressor crossover boundaries on a log axis."""
    lm, mh = _db(get, 'LMxover'), _db(get, 'MHxover')
    if lm is None or mh is None:
        put(win, y + h // 2, x + 2, 'no crossover values yet', curses.A_DIM)
        return
    flo, fhi = 20.0, 20000.0
    rows = max(1, h - 2)
    bands = (('LOW', 'LowBypass', C(4)), ('MID', 'MidBypass', C(2)),
             ('HIGH', 'HighBypass', C(6)))

    def col_of(f):
        f = max(flo, min(fhi, f))
        return int(round(math.log(f / flo) / math.log(fhi / flo) * (w - 1)))

    edges = [0, col_of(lm), col_of(mh), w]
    for i, (name, sw, colour) in enumerate(bands):
        live = switch_on(get.spec(sw), get(sw)) is not False
        ch = BOTH if live else UPPER
        attr = colour | (curses.A_BOLD if live else curses.A_DIM)
        for col in range(edges[i], edges[i + 1]):
            for r in range(rows):
                put(win, y + r, x + col, ch, attr)
        mid = (edges[i] + edges[i + 1] - len(name)) // 2
        put(win, y + rows // 2, x + max(edges[i], mid), name,
            curses.A_REVERSE | curses.A_BOLD)
    for col, tag in ((col_of(lm), scale(get.spec('LMxover')).text(
            get('LMxover'))),
            (col_of(mh), scale(get.spec('MHxover')).text(get('MHxover')))):
        put(win, y + rows, x + max(0, min(w - len(tag), col - len(tag) // 2)),
            tag, curses.A_BOLD)
    axis = [' '] * w
    for f, tag in ((20.0, '20'), (100.0, '100'), (1000.0, '1k'),
                   (10000.0, '10k'), (20000.0, '20k')):
        col = max(0, min(w - len(tag), col_of(f) - len(tag) // 2))
        axis[col:col + len(tag)] = list(tag)
    put(win, y + h - 1, x, ''.join(axis), curses.A_DIM)


def _shelf(f, f0, gain, high):
    """First-order shelf magnitude in dB - flat one side, gain the other."""
    if f0 <= 0:
        return 0.0
    g = 10.0 ** (gain / 20.0)
    r = (f / f0) ** 2
    if high:
        mag2 = (1.0 + g * g * r) / (1.0 + r)
    else:
        mag2 = (g * g + r) / (1.0 + r)
    return 10.0 * math.log10(max(mag2, 1e-12))


def _bell(f, f0, gain, q):
    if f0 <= 0 or f <= 0:
        return 0.0
    x = f / f0 - f0 / f
    return gain / (1.0 + (q * x) ** 2)


def eq_curve(win, y, x, w, h, get, C):
    """Plot 3-band EQ magnitude response (20 Hz to 20 kHz, +/-18 dB)."""
    flo, fhi = 20.0, 20000.0
    bands = []
    for name, sw, fp, gp, qp, kind in (
            ('high', 'EQHighEnabled', 'EQHighFreq', 'EQHighGain', None, 'hi'),
            ('mid', 'EQMidEnabled', 'EQMidFreq', 'EQMidGain', 'EQMidQ', 'bell'),
            ('low', 'EQLowEnabled', 'EQLowFreq', 'EQLowGain', None, 'lo')):
        if switch_on(get.spec(sw), get(sw)) is False:
            continue
        f0 = scale(get.spec(fp)).value(get(fp))
        g = scale(get.spec(gp)).value(get(gp))
        q = scale(get.spec(qp)).value(get(qp)) if qp else None
        if f0 is None or g is None:
            continue
        bands.append((kind, f0, g, q or 1.0))

    master = switch_on(get.spec('EQEnabled'), get('EQEnabled'))
    ys = []
    for col in range(w):
        t = col / float(max(1, w - 1))
        f = flo * (fhi / flo) ** t
        total = 0.0
        if master is not False:
            for kind, f0, g, q in bands:
                if kind == 'bell':
                    total += _bell(f, f0, g, q)
                else:
                    total += _shelf(f, f0, g, kind == 'hi')
        ys.append(max(-18.0, min(18.0, total)))

    ph = h - 1                      # the last row carries the frequency axis
    zero_row = ph - 1 - (ph - 1) // 2
    for col in range(w):
        put(win, y + zero_row, x + col, '─', curses.A_DIM)
    _plot(win, y, x, w, ph, ys, C, -18.0, 18.0)

    put(win, y, x, '+18', curses.A_DIM)
    put(win, y + ph - 1, x, '-18', curses.A_DIM)
    put(win, y + zero_row, x, ' 0 ', curses.A_DIM)
    axis = [' '] * w
    for f, tag in ((20.0, '20'), (100.0, '100'), (1000.0, '1k'),
                   (10000.0, '10k'), (20000.0, '20k')):
        col = int(round(math.log(f / flo) / math.log(fhi / flo) * (w - 1)))
        col = max(0, min(w - len(tag), col - len(tag) // 2))
        axis[col:col + len(tag)] = list(tag)
    put(win, y + h - 1, x, ''.join(axis), curses.A_DIM)
    if master is False:
        put(win, y + ph // 2, x + w // 2 - 4, ' EQ OFF ',
            C(5) | curses.A_BOLD)


def morph_dot_cols(w):
    """Return 9 evenly spaced x offsets inside curve width `w` for snapshots 1..9."""
    span = max(1, w - 5)
    return [2 + int(round(i * span / 8.0)) for i in range(9)]


def morph_curve(win, y, x, w, h, get, C):
    """Plot the focused parameter's trajectory across snapshots 1..9 with 9 red dots."""
    focus = getattr(get, 'focus_name', None)
    spec = get.spec(focus) if focus else None
    if spec is None or spec[P_NUM] < 0:
        focus = 'EQHighGain'
        spec = get.spec(focus)
    if spec is None:
        put(win, y + h // 2, x + 2, 'no morphing parameter selected', curses.A_DIM)
        return

    snap_fn = getattr(get, 'snapshot_values', None)
    vals = snap_fn(focus) if callable(snap_fn) else [None] * 9
    active = getattr(get, 'active_snapshot', 0)
    if not isinstance(active, int) or not 0 <= active < 9:
        active = 0

    sc = scale(spec)
    cur_txt = sc.text(vals[active])
    head_left = short('%s  #%d=%s' % (focus, active + 1, cur_txt), max(8, w - 10))
    head_right = '%d..%d' % (spec[P_MIN], spec[P_MAX])
    put(win, y, x, head_left.ljust(max(1, w - len(head_right))) + head_right,
        curses.A_DIM)

    ph = max(2, h - 2)
    py0 = y + 1
    lo, hi = float(spec[P_MIN]), float(spec[P_MAX])
    if hi <= lo:
        hi = lo + 1.0

    # Reference zero line (0 dB for bipolar parameters, else midpoint).
    ref_row = ph // 2
    v_lo, v_hi = sc.value(spec[P_MIN]), sc.value(spec[P_MAX])
    if sc.calibrated and v_lo is not None and v_lo < 0 < v_hi:
        rz = sc.raw_of(0.0)
        if rz is not None:
            rfrac = max(0.0, min(1.0, (rz - lo) / (hi - lo)))
            ref_row = ph - 1 - int(round(rfrac * (2 * ph - 1))) // 2
    for col in range(w):
        put(win, py0 + ref_row, x + col, '─', curses.A_DIM)

    cols = morph_dot_cols(w)
    known = [(cols[i], float(vals[i])) for i in range(9) if vals[i] is not None]
    if known:
        ys = []
        for col in range(w):
            if col <= known[0][0]:
                ys.append(known[0][1])
            elif col >= known[-1][0]:
                ys.append(known[-1][1])
            else:
                v = known[-1][1]
                for (c0, v0), (c1, v1) in zip(known, known[1:]):
                    if c0 <= col <= c1:
                        t = (col - c0) / float(max(1, c1 - c0))
                        v = v0 + t * (v1 - v0)
                        break
                ys.append(v)
        _plot(win, py0, x, w, ph, ys, C, lo, hi)

    red = C(6) | curses.A_BOLD
    for i in range(9):
        if vals[i] is not None:
            frac = max(0.0, min(1.0, (float(vals[i]) - lo) / (hi - lo)))
            half = int(round(frac * (2 * ph - 1)))
            row_i = ph - 1 - half // 2
            marker = '◆' if i == active else '●'
            put(win, py0 + row_i, x + cols[i], marker, red)

    axis_y = y + h - 1
    put(win, axis_y, x, ' ' * w, curses.A_DIM)
    for i, c in enumerate(cols):
        if i == active and c >= 1 and c + 1 < w:
            put(win, axis_y, x + c - 1, '[%d]' % (i + 1), red | curses.A_REVERSE)
        elif i == active:
            put(win, axis_y, x + c, str(i + 1), red | curses.A_REVERSE)
        else:
            put(win, axis_y, x + c, str(i + 1), curses.A_DIM)


# ------------------------------------------------------------------- layout

class Block:
    """One framed section, or one graph, with the size it wants."""

    def __init__(self, kind, title, w, h, lines=(), master=None, draw=None):
        self.kind = kind          # 'sect' | 'curve'
        self.title = title
        self.w, self.h = w, h
        self.lines = list(lines)  # [('knobs', [(label, name, spec), ...]), ...]
        self.master = master      # (label, name, spec) drawn in the title bar
        self.draw = draw

    def names(self):
        out = []
        if self.master:
            out.append(self.master[1])
        for kind, cells in self.lines:
            out.extend(c[1] for c in cells)
        return out


def _cells(unit, names):
    out = []
    for label, attr in names:
        spec = getattr(unit, attr, None)
        if isinstance(spec, tuple):
            out.append((label, attr, spec))
    return out


def _section(unit, title, rows, master=None):
    """One framed section, dynamically sized to fit its contents."""
    lines, h = [], 1
    mcell = None
    if master:
        cells = _cells(unit, [(master, master)])
        mcell = cells[0] if cells else None
    width = SECT_W
    for kind, names in rows:
        cells = _cells(unit, names)
        if not cells:
            continue
        lines.append((kind, cells))
        if kind == 'knobs':
            h += KNOB_H + 1
            width = max(width, 1 + len(cells) * (KNOB_W + 1))
        else:
            h += 1
            width = max(width, 1 + sum(chip_text(c[0], c[2], None)[2] + 2
                                       for c in cells))
    if not lines and mcell is None:
        return None
    if mcell is not None:
        width = max(width, len(title) + 10)
    return Block('sect', title, width, h, lines, mcell)


def _auto(title, rows, per=3):
    """Auto-chunk parameter blocks for units without manual layout."""
    knobs = [(n, n, sp) for n, sp in rows if not is_enum(sp)]
    chips = [(n, n, sp) for n, sp in rows if is_enum(sp)]
    grid = [knobs[i:i + 3] for i in range(0, len(knobs), 3)]
    out = []
    for i in range(0, len(grid), per):
        chunk = grid[i:i + per]
        out.append(Block('sect', title if i == 0 else title + ' (cont)',
                         SECT_W, 1 + len(chunk) * (KNOB_H + 1),
                         [('knobs', c) for c in chunk]))
    # Pack switches across rows to conserve vertical terminal space
    lines, row, used = [], [], 0
    for c in chips:
        w = chip_text(c[0], c[2], None)[2] + 2
        if row and used + w > SECT_W - 2:
            lines.append(('chips', row))
            row, used = [], 0
        row.append(c)
        used += w
    if row:
        lines.append(('chips', row))
    for i in range(0, len(lines), 8):
        chunk = lines[i:i + 8]
        out.append(Block('sect', 'SWITCHES', SECT_W, 1 + len(chunk), chunk))
    return out


# One cell per parameter, with clean section titles.
MBCOMP = [
    ('1-KNOB', 'OneKnobEnabled', [
        ('knobs', [('AMOUNT', 'OneKnob')]),
    ]),
    ('BAND DIVISION', None, [
        ('knobs', [('L-M XOVER', 'LMxover'), ('M-H XOVER', 'MHxover'),
                   ('RELEASE', 'Release')]),
    ]),
    ('LOW BAND', 'LowBypass', [
        ('knobs', [('ATTACK', 'LowAttack'), ('THRESHOLD', 'LowThreshold'),
                   ('RATIO', 'LowRatio')]),
        ('knobs', [('GAIN', 'LowGain')]),
    ]),
    ('MID BAND', 'MidBypass', [
        ('knobs', [('ATTACK', 'MidAttack'), ('THRESHOLD', 'MidThreshold'),
                   ('RATIO', 'MidRatio')]),
        ('knobs', [('GAIN', 'MidGain')]),
    ]),
    ('HIGH BAND', 'HighBypass', [
        ('knobs', [('ATTACK', 'HighAttack'), ('THRESHOLD', 'HighThreshold'),
                   ('RATIO', 'HighRatio')]),
        ('knobs', [('GAIN', 'HighGain')]),
    ]),
]


GATE = [
    ('GATE', None, [
        ('knobs', [('THRESHOLD', 'Threshold'), ('RANGE', 'Range')]),
        ('knobs', [('ATTACK', 'Attack'), ('HOLD', 'Hold'),
                   ('DECAY', 'Decay')]),
    ]),
]

COMP = [
    ('COMPRESSOR', None, [
        ('knobs', [('THRESHOLD', 'Threshold'), ('RATIO', 'Ratio'),
                   ('GAIN', 'Gain')]),
        ('knobs', [('ATTACK', 'Attack'), ('RELEASE', 'Release')]),
        ('chips', [('KNEE', 'Knee')]),
        ('chips', [('AUTO MAKEUP', 'AutoMakeup')]),
    ]),
]

DUCKER = [
    ('DUCKER SOURCE', None, [
        ('chips', [('INPUT 1', 'Input1Source'), ('INPUT 2', 'Input2Source'),
                   ('VOICE', 'VoiceSource')]),
    ]),
    ('DUCKER', None, [
        ('knobs', [('THRESHOLD', 'Threshold'), ('RANGE', 'Range')]),
        ('knobs', [('ATTACK', 'Attack'), ('DECAY', 'Decay')]),
    ]),
]

CHSTRIP = [
    ('COMPRESSOR', 'CompEnabled', [
        ('knobs', [('DRIVE', 'CompDrive'), ('ATTACK', 'CompAttack'),
                   ('RELEASE', 'CompRelease')]),
        ('knobs', [('RATIO', 'CompRatio')]),
        ('chips', [('KNEE', 'CompKnee')]),
    ]),
    ('SIDE CHAIN', 'CompSideChEnabled', [
        ('knobs', [('SC FREQ', 'CompSideChFreq'), ('SC GAIN', 'CompSideChGain'),
                   ('SC Q', 'CompSideChQ')]),
    ]),
    ('EQUALISER', 'EQEnabled', [
        ('chips', [('HIGH', 'EQHighEnabled'), ('MID', 'EQMidEnabled'),
                   ('LOW', 'EQLowEnabled')]),
        ('knobs', [('HI FREQ', 'EQHighFreq'), ('HI GAIN', 'EQHighGain')]),
        ('knobs', [('MID FREQ', 'EQMidFreq'), ('MID GAIN', 'EQMidGain'),
                   ('MID Q', 'EQMidQ')]),
        ('knobs', [('LO FREQ', 'EQLowFreq'), ('LO GAIN', 'EQLowGain')]),
    ]),
    ('MORPH / OUT', None, [
        ('knobs', [('MORPHING', 'Morphing'), ('OUTPUT', 'OutputLevel')]),
    ]),
]

MORPHING = [
    ('COMPRESSOR', None, [
        ('knobs', [('THRESH', 'CompThreshold'), ('MAKEUP', 'CompMakeup'),
                   ('RATIO', 'CompRatio')]),
        ('knobs', [('ATTACK', 'CompAttack'), ('RELEASE', 'CompRelease')]),
        ('chips', [('KNEE', 'CompKnee')]),
    ]),
    ('SIDE CHAIN', None, [
        ('knobs', [('SC FREQ', 'CompSideChFreq'), ('SC GAIN', 'CompSideChGain'),
                   ('SC Q', 'CompSideChQ')]),
    ]),
    ('EQUALISER', None, [
        ('knobs', [('HI FREQ', 'EQHighFreq'), ('HI GAIN', 'EQHighGain')]),
        ('knobs', [('MID FREQ', 'EQMidFreq'), ('MID GAIN', 'EQMidGain'),
                   ('MID Q', 'EQMidQ')]),
        ('knobs', [('LO FREQ', 'EQLowFreq'), ('LO GAIN', 'EQLowGain')]),
    ]),
    ('OUTPUT', None, [
        ('knobs', [('OUTPUT', 'OutputLevel')]),
    ]),
]


def build(unit_name, unit, rows):
    """Construct layout blocks for a DSP effect unit."""
    if unit_name == 'chstrip':
        blocks = []
        for title, master, lines in CHSTRIP:
            b = _section(unit, title, lines, master)
            if b is not None:
                blocks.append(b)
        blocks.append(Block('curve', 'COMPRESSOR CURVE',
                            CURVE_W, CURVE_H, draw=comp_curve))
        blocks.append(Block('curve', 'EQ CURVE',
                            CURVE_W, CURVE_H, draw=eq_curve))
        placed = set()
        for b in blocks:
            placed.update(b.names())
        rest = [(n, s) for n, s in rows if n not in placed]
        blocks.extend(_auto('OTHER', rest))
        return blocks

    if unit_name == 'morphing':
        blocks = []
        for title, master, lines in MORPHING:
            b = _section(unit, title, lines, master)
            if b is not None:
                blocks.append(b)
        blocks.append(Block('curve', 'MORPHING 1..9',
                            CURVE_W, 10, draw=morph_curve))
        blocks.append(Block('curve', 'COMPRESSOR CURVE',
                            CURVE_W, 10, draw=comp_curve))
        blocks.append(Block('curve', 'EQ CURVE',
                            CURVE_W, 11, draw=eq_curve))
        placed = set()
        for b in blocks:
            placed.update(b.names())
        rest = [(n, s) for n, s in rows if n not in placed]
        blocks.extend(_auto('OTHER', rest))
        return blocks

    if unit_name == 'mbcomp':
        blocks = []
        blocks.append(Block('curve', 'CROSSOVER BANDS',
                            CURVE_W, 7, draw=bands_bar))
        for title, master, lines in MBCOMP:
            b = _section(unit, title, lines, master)
            if b is not None:
                blocks.append(b)
        placed = set()
        for b in blocks:
            placed.update(b.names())
        blocks.extend(_auto('OTHER', [(n, s) for n, s in rows
                                      if n not in placed]))
        return blocks

    hand = {'gate': (GATE, 'GATE CURVE', gate_curve),
            'comp': (COMP, 'COMPRESSOR CURVE',
                     comp_curve_threshold),
            'ducker': (DUCKER, 'DUCKER ENVELOPE',
                       ducker_curve)}.get(unit_name)
    if hand is not None:
        layout, curve_title, curve = hand
        blocks = []
        for title, master, lines in layout:
            b = _section(unit, title, lines, master)
            if b is not None:
                blocks.append(b)
        blocks.append(Block('curve', curve_title, CURVE_W, CURVE_H,
                            draw=curve))
        placed = set()
        for b in blocks:
            placed.update(b.names())
        blocks.extend(_auto('OTHER', [(n, s) for n, s in rows
                                      if n not in placed]))
        return blocks

    return _auto(unit_name.upper(), rows)


def flow(blocks, top, left, bottom, right):
    """Flow blocks into columns top to bottom, moving right when full."""
    placed, x, y, colw = [], left, top, 0
    for b in blocks:
        if y + b.h > bottom and y > top:
            x += colw + 2
            y, colw = top, 0
        if x + b.w > right:
            break
        if y + b.h > bottom:
            continue        # taller than a whole column; the rest still fit
        placed.append((b, x, y))
        colw = max(colw, b.w)
        y += b.h + 1
    seen = {id(b) for b, _, _ in placed}
    return placed, [b.title for b in blocks if id(b) not in seen]


def order(blocks):
    """Parameter names in the order the eye walks the panel."""
    seen, out = set(), []
    for b in blocks:
        for n in b.names():
            if n not in seen:
                seen.add(n)
                out.append(n)
    return out


Cell = collections.namedtuple('Cell', 'kind label name spec x y w h')


def cell_positions(b, x, y, get):
    """Yield Cell(kind, label, name, spec, x, y, w, h) for each control in a block."""
    if b.master:
        label, name, spec = b.master
        on = switch_on(spec, get(name))
        tag = '?' if on is None else ('ON' if on else 'OFF')
        yield Cell('master', label, name, spec,
                   x + b.w - len(tag) - 3, y, len(tag) + 2, 1)
    if b.kind == 'curve':
        return
    row = y + 1
    for kind, cells in b.lines:
        if kind == 'knobs':
            for i, (label, name, spec) in enumerate(cells):
                yield Cell('knobs', label, name, spec,
                           x + 1 + i * (KNOB_W + 1), row, KNOB_W, KNOB_H)
            row += KNOB_H + 1
        elif kind == 'text':
            for label, name, spec in cells:
                yield Cell('text', label, name, spec, x + 1, row, b.w - 2, 1)
                row += 1
        else:
            col = x + 1
            for label, name, spec in cells:
                _, _, width = chip_text(label, spec, get(name))
                yield Cell('chips', label, name, spec, col, row, width, 1)
                col += width + 2
            row += 1


def draw_block(win, b, x, y, get, cursor, C, inert=None):
    """Render a single block, framing title, its controls, and its active/inert state."""
    put(win, y, x, ('\u2500\u2500 %s ' % b.title).ljust(b.w, '\u2500'),
        C(2) | curses.A_BOLD)

    dim = bool(b.master) and switch_on(b.master[2], get(b.master[1])) is False

    for c in cell_positions(b, x, y, get):
        raw = get(c.name)
        off = dim or bool(inert and inert(c.name))
        if c.kind == 'master':
            on = switch_on(c.spec, raw)
            tag = '?' if on is None else ('ON' if on else 'OFF')
            attr = curses.A_BOLD | (C(4) if on else C(5))
            if cursor == c.name:
                attr = C(3) | curses.A_BOLD
            put(win, c.y, c.x, ' %s ' % tag, attr | curses.A_REVERSE)
        elif c.kind == 'knobs':
            knob(win, c.y, c.x, c.label, raw, c.spec, cursor == c.name, off, C)
        elif c.kind == 'text':
            attr = curses.A_DIM if off else 0
            if cursor == c.name:
                attr = C(3) | curses.A_BOLD
            text_for = getattr(get, 'text_for', None)
            custom = text_for(c.name) if callable(text_for) else None
            line = ('%-8s%s' % (c.label, custom))[:c.w].ljust(c.w) \
                if custom is not None else text_line(c.label, c.spec, raw, c.w)
            put(win, c.y, c.x, line, attr)
        else:
            chip(win, c.y, c.x, c.label, raw, c.spec, cursor == c.name, off, C)

    if b.kind == 'curve':
        b.draw(win, y + 1, x, b.w, b.h - 1, get, C)


def prompt(stdscr, label):
    """Prompt for a single line of text at the bottom of the screen; return None on Esc."""
    height, width = stdscr.getmaxyx()
    col0 = len(label) + 2
    buf = []
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    stdscr.nodelay(False)
    try:
        while True:
            put(stdscr, height - 1, 1, ' ' * max(0, width - 2))
            put(stdscr, height - 1, 1, label, curses.A_BOLD)
            text = ''.join(buf)
            put(stdscr, height - 1, col0, text[:max(0, width - col0 - 2)])
            try:
                stdscr.move(height - 1, min(width - 2, col0 + len(text)))
            except curses.error:
                pass
            stdscr.refresh()
            k = stdscr.getch()
            if k == 3:
                raise KeyboardInterrupt
            if k == 27:
                return None
            if k in (10, 13, curses.KEY_ENTER):
                return ''.join(buf).strip()
            if k in (curses.KEY_BACKSPACE, 127, 8):
                if buf:
                    buf.pop()
            elif 32 <= k <= 126 and len(buf) < 40:
                buf.append(chr(k))
    finally:
        try:
            curses.curs_set(0)
        except curses.error:
            pass


def menu_item(key, label, payload=None, child=None, active=False,
              current=False, disabled=False, note=None,
              unavailable_reason=None):
    """Build a menu row descriptor for choose_menu()."""
    return {'key': key, 'label': label, 'payload': payload, 'child': child,
            'active': bool(active), 'current': bool(current),
            'disabled': bool(disabled or unavailable_reason),
            'note': note, 'unavailable_reason': unavailable_reason}


def active_first(items):
    """Stable current -> active -> remaining partition of menu rows."""
    return ([i for i in items if i.get('current')]
            + [i for i in items if i.get('active') and not i.get('current')]
            + [i for i in items
               if not i.get('active') and not i.get('current')])


def choose_menu(stdscr, title, items, note=None, redraw=None,
                sort_items=True, initial_idx=0, foot=None,
                min_inner=60, max_inner=64):
    """Walk a menu hierarchy (or flat list) and return one leaf payload, or None.

    Enter/right descends, left/escape ascends, and escape at the root (or q
    anywhere) cancels.  `*` is device-active state, independent of the
    reverse-video cursor.  Rows with `unavailable_reason` display why in the
    note box when selected instead of returning.
    """
    mark = '  (n/a)'
    root = active_first(list(items)) if sort_items else list(items)
    stack = [{'title': title, 'items': root, 'idx': initial_idx}]
    reason = ''
    stdscr.nodelay(False)
    try:
        while True:
            level = stack[-1]
            options = level['items']
            if not options:
                if len(stack) == 1:
                    return None
                stack.pop()
                continue
            level['idx'] = max(0, min(level['idx'], len(options) - 1))
            idx = level['idx']
            item = options[idx]
            breadcrumb = ' > '.join(x['title'] for x in stack)
            item_note = item.get('note') or note

            if callable(redraw):
                redraw()
            elif redraw is not False:
                stdscr.erase()

            h, w = stdscr.getmaxyx()
            foot_text = foot or ('enter/right open   left/esc back   q cancel   '
                                 '* = active')
            labels = [i['label'] + (' >' if i.get('child') is not None
                                    else (mark if i.get('unavailable_reason')
                                          else ''))
                      for i in options]
            inner = max(min_inner, len(breadcrumb) + 4, len(foot_text),
                        max((len(x) for x in labels), default=0) + 5)
            inner = max(16, min(inner, max(16, w - 6), max_inner))
            lines = textwrap.wrap(item_note, inner) if item_note else []
            reasons = [i['unavailable_reason'] for i in options
                       if i.get('unavailable_reason')]
            body_rows = max([len(lines)] + [len(textwrap.wrap(r, inner))
                                            for r in reasons]) \
                if (lines or reasons) else 0
            shown = textwrap.wrap(reason, inner) if reason else lines
            rows_for_note = body_rows + 1
            height = min(len(options) + rows_for_note + 3, max(7, h - 2))
            view = max(1, height - rows_for_note - 3)
            top = max(0, (h - height) // 2)
            left = max(0, (w - inner - 2) // 2)
            first = max(0, min(idx - view // 2,
                               max(0, len(options) - view)))
            bar = curses.color_pair(4)
            put(stdscr, top, left, '┌' + '─' * inner + '┐', bar)
            max_crumb = max(4, inner - 4)
            crumb_str = ('...' + breadcrumb[-(max_crumb - 3):]
                         if len(breadcrumb) > max_crumb else breadcrumb)
            put(stdscr, top, left + 2, ' %s ' % crumb_str,
                curses.A_BOLD)
            for r in range(view):
                put(stdscr, top + 1 + r, left, '│', bar)
                put(stdscr, top + 1 + r, left + 1, ' ' * inner)
                put(stdscr, top + 1 + r, left + 1 + inner, '│', bar)
                i = first + r
                if i >= len(options):
                    continue
                rowitem = options[i]
                sel = i == idx
                off = bool(rowitem.get('unavailable_reason'))
                suffix = (' >' if rowitem.get('child') is not None
                          else (mark if off else ''))
                row = '%s%s %s%s' % (
                    '>' if sel else ' ',
                    '*' if rowitem.get('active') else ' ',
                    rowitem['label'], suffix)
                attr = ((curses.A_REVERSE | curses.A_BOLD) if sel else 0)
                if off:
                    attr = ((curses.A_REVERSE | curses.A_DIM) if sel
                            else curses.A_DIM)
                elif rowitem.get('disabled'):
                    attr |= curses.A_DIM
                put(stdscr, top + 1 + r, left + 1,
                    short(row, inner).ljust(inner), attr)
            y = top + 1 + view
            put(stdscr, y, left, '├' + '─' * inner + '┤', bar)
            for r in range(body_rows):
                put(stdscr, y + 1 + r, left, '│', bar)
                text = shown[r] if r < len(shown) else ''
                put(stdscr, y + 1 + r, left + 1, text.ljust(inner),
                    curses.color_pair(3) if reason else curses.A_DIM)
                put(stdscr, y + 1 + r, left + 1 + inner, '│', bar)
            put(stdscr, y + rows_for_note, left, '│', bar)
            put(stdscr, y + rows_for_note, left + 1,
                short(foot_text, inner).ljust(inner), curses.A_DIM)
            put(stdscr, y + rows_for_note, left + 1 + inner, '│', bar)
            put(stdscr, y + rows_for_note + 1, left,
                '└' + '─' * inner + '┘', bar)
            stdscr.refresh()

            k = stdscr.getch()
            reason = ''
            if k == 3:
                raise KeyboardInterrupt
            if k in (curses.KEY_UP, ord('k')):
                level['idx'] = max(0, idx - 1)
            elif k in (curses.KEY_DOWN, ord('j')):
                level['idx'] = min(len(options) - 1, idx + 1)
            elif k == curses.KEY_PPAGE:
                level['idx'] = max(0, idx - view)
            elif k == curses.KEY_NPAGE:
                level['idx'] = min(len(options) - 1, idx + view)
            elif k == curses.KEY_HOME:
                level['idx'] = 0
            elif k == curses.KEY_END:
                level['idx'] = len(options) - 1
            elif k in (curses.KEY_LEFT, 27):
                if len(stack) == 1:
                    return None
                stack.pop()
            elif k == ord('q'):
                return None
            elif k in (curses.KEY_RIGHT, 10, 13, curses.KEY_ENTER):
                if item.get('unavailable_reason'):
                    reason = item['unavailable_reason']
                    continue
                if item.get('disabled'):
                    continue
                child = item.get('child')
                if child is not None:
                    child = child() if callable(child) else child
                    items_next = (active_first(list(child))
                                  if sort_items else list(child))
                    stack.append({'title': item['label'],
                                  'items': items_next, 'idx': 0})
                else:
                    return item.get('payload')
    finally:
        stdscr.nodelay(True)
        stdscr.erase()


def choose(stdscr, title, options, current, note=None, unavailable=None):
    """Pick a value from a flat (value, label) list; return chosen value or None."""
    unavailable = unavailable or {}
    idx = next((i for i, (v, _) in enumerate(options) if v == current), 0)
    foot = 'enter select   esc cancel   * = current'
    if unavailable:
        foot += '   grey = n/a'
    items = [menu_item(v, label, payload=v, active=(v == current),
                       current=(v == current),
                       unavailable_reason=unavailable.get(v))
             for v, label in options]
    return choose_menu(stdscr, title, items, note=note, redraw=False,
                       sort_items=False, initial_idx=idx, foot=foot,
                       min_inner=16, max_inner=56)
