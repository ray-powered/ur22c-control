#!/usr/bin/env python3
"""Render terminal escape sequences to a PNG image for documentation.

Usage:
    tmux new-session -d -s shot -x 100 -y 40
    tmux send-keys -t shot 'python3 urmixer.py' Enter
    sleep 5
    tmux capture-pane -p -e -t shot | python3 tools/ansishot.py out.png 2
"""
import re
import sys

from PIL import Image, ImageDraw, ImageFont

OUT = sys.argv[1]
SCALE = int(sys.argv[2]) if len(sys.argv) > 2 else 2
FONT = '/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Regular.ttf'
BOLDF = '/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Bold.ttf'
SIZE = 16 * SCALE
PAD = 12 * SCALE

BG, FG = (24, 24, 28), (208, 208, 212)
BASE = [(40, 42, 48), (222, 94, 94), (126, 196, 126), (216, 186, 108),
        (108, 158, 226), (196, 124, 208), (110, 200, 200), (196, 198, 204),
        (96, 98, 106), (240, 128, 128), (150, 220, 150), (238, 210, 130),
        (140, 182, 240), (218, 150, 228), (140, 224, 224), (238, 240, 246)]


def xterm256(n):
    if n < 16:
        return BASE[n]
    if n < 232:                       # the 6x6x6 cube
        n -= 16
        lv = [0, 95, 135, 175, 215, 255]
        return (lv[n // 36], lv[n // 6 % 6], lv[n % 6])
    v = 8 + (n - 232) * 10            # the 24 step grey ramp
    return (v, v, v)


class Cell:
    __slots__ = ('ch', 'fg', 'bg', 'bold')


def parse(lines):
    '''One screen of text with escapes -> a grid of Cells.'''
    grid, fg, bg, bold = [], None, None, False
    for line in lines:
        row, i = [], 0
        while i < len(line):
            m = re.match(r'\x1b\[([0-9;]*)m', line[i:])
            if m:
                args = [int(x) for x in m.group(1).split(';') if x != ''] or [0]
                j = 0
                while j < len(args):
                    a = args[j]
                    if a == 0:
                        fg = bg = None
                        bold = False
                    elif a == 1:
                        bold = True
                    elif a == 22:
                        bold = False
                    elif a == 7:
                        fg, bg = bg or FG, fg or BG
                    elif a == 39:
                        fg = None
                    elif a == 49:
                        bg = None
                    elif 30 <= a <= 37:
                        fg = BASE[a - 30]
                    elif 90 <= a <= 97:
                        fg = BASE[a - 90 + 8]
                    elif 40 <= a <= 47:
                        bg = BASE[a - 40]
                    elif 100 <= a <= 107:
                        bg = BASE[a - 100 + 8]
                    elif a in (38, 48) and j + 1 < len(args):
                        c = None
                        if args[j + 1] == 5 and j + 2 < len(args):
                            c = xterm256(args[j + 2])
                            j += 2
                        elif args[j + 1] == 2 and j + 4 < len(args):
                            c = tuple(args[j + 2:j + 5])
                            j += 4
                        if a == 38:
                            fg = c
                        else:
                            bg = c
                    j += 1
                i += m.end()
                continue
            if line[i] == '\x1b':     # some other sequence: drop it, do not draw it
                k = line.find('m', i)
                i = k + 1 if k > 0 else i + 1
                continue
            c = Cell()
            c.ch, c.fg, c.bg, c.bold = line[i], fg or FG, bg, bold
            row.append(c)
            i += 1
        grid.append(row)
    return grid


grid = parse(sys.stdin.read().split('\n'))
# capture-pane pads to the full height; trailing blank rows are not screen.
while grid and not any(c.ch.strip() for c in grid[-1]):
    grid.pop()
if not grid:
    sys.exit('nothing on stdin - did capture-pane run against a live pane?')
cols, rows = max(len(r) for r in grid), len(grid)

font = ImageFont.truetype(FONT, SIZE)
bfont = ImageFont.truetype(BOLDF, SIZE)
cw = int(round(font.getlength('M')))
ch = SIZE + 4 * SCALE

img = Image.new('RGB', (cols * cw + 2 * PAD, rows * ch + 2 * PAD), BG)
d = ImageDraw.Draw(img)
for y, row in enumerate(grid):
    for x, c in enumerate(row):
        px, py = PAD + x * cw, PAD + y * ch
        if c.bg:
            d.rectangle([px, py, px + cw, py + ch], fill=c.bg)
        if c.ch != ' ':
            d.text((px, py + 2 * SCALE), c.ch,
                   font=bfont if c.bold else font, fill=c.fg)
img.save(OUT)
print('%s  %dx%d chars -> %dx%d px' % (OUT, cols, rows, *img.size))
