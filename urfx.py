#!/usr/bin/env python3
"""DSP effect editor for the Steinberg UR-C series.

Provides curses-based graphical knob/switch panels, response curves,
Sweet Spot Data preset loading, and Morphing snapshot editing across
all onboard DSP units.
"""

import argparse
import curses
import os
import sys
import textwrap
import time

import urbulk
import urproto
import urpanel
import urengine
from urproto import MODELS, UR22C
from urengine import (App, CHANNELS, DERIVED, DeviceBackend, FX_SLOTS,
                      FX_UNITS, GATED, HARDWARE, Look, OTHER_UNITS,
                      OfflineBackend, P_DEF, P_EXPLAIN, P_MAX, P_MIN, P_NOTES,
                      P_NUM, REV_UNITS, SNAPSHOTS, STREAMING_FX, SWEET_BANKS,
                      SWEET_ID, SWEET_NAME, SWEET_NOTE, SWEET_SPEC,
                      UNIT_LABELS, inputs_of, slot_unit, streaming_active,
                      streaming_menu, sweet_bank_for, unit_label, unit_params,
                      value_labels)

BAR_W = urengine.BAR_W
COARSE = urengine.COARSE
GATES = GATED
put = urpanel.put

ENTER = (10, 13, curses.KEY_ENTER)
ESC = 27


# ------------------------------------------------------------------ render

def draw_head(stdscr, app, width, C):
    """Current context as a breadcrumb, not a flat alphabetical tab bar."""
    if app.backend.kind == 'offline':
        tag = 'OFFLINE'
    elif not app.connected:
        tag = 'DISCONNECTED'
    else:
        tag = 'live'
    inp = app.input_idx
    path = ['FX MENU']
    loaded = app.loaded_units(inp)
    if app.unit_name in FX_UNITS.get(app.model, ()):
        path.extend((app.inputs[inp], unit_label(app.unit_name)))
        if app.unit_name == 'chstrip':
            code, name = app.sweet_now.get(inp, (None, None))
            path.append('%s %s' % (code or '----', name or '?'))
    elif app.morphing():
        code, pname = app.sweet_label(inp)
        dirty = '*' if inp in app.morph_preset_dirty else ''
        preset = '%s %s%s' % (code or '----', pname or '?', dirty)
        path.extend(('Preset Editor', app.inputs[inp], preset,
                     'Snapshot %d' % (app.snap_idx + 1)))
    elif app.unit_name in REV_UNITS:
        path.extend(('REV-X', unit_label(app.unit_name)))
    elif app.unit_name == 'ducker':
        axis = {0: 'DAW / Voice', 1: 'Music'}.get(app.channel, '?')
        path.extend(('STREAMING', axis, unit_label(app.unit_name)))
    elif app.unit_name == 'mbcomp':
        path.extend(('STREAMING', 'MAIN', unit_label(app.unit_name)))
    else:
        path.extend(('Other pages', unit_label(app.unit_name)))
    head = ' urproto  %s  [%s]  %s  [%s] ' % (
        app.model, tag, ' > '.join(path), app.view)
    head_shown = head.ljust(max(1, width - 1))[:max(1, width - 1)]
    put(stdscr, 0, 0, head_shown, C(1) | curses.A_BOLD)
    hits = []
    max_x = max(0, len(head_shown) - 1)
    idx = head_shown.find('FX MENU')
    if idx >= 0:
        hits.append((0, 0, idx, min(max_x, idx + len('FX MENU') - 1), ('menu',)))
    if app.unit_name in FX_UNITS.get(app.model, ()) or app.morphing():
        inp_label = app.inputs[inp]
        idx = head_shown.find(inp_label)
        if idx >= 0:
            hits.append((0, 0, idx, min(max_x, idx + len(inp_label) - 1),
                         ('input_next',)))
    if app.morphing():
        snap_label = 'Snapshot %d' % (app.snap_idx + 1)
        idx = head_shown.find(snap_label)
        if idx >= 0:
            hits.append((0, 0, idx, min(max_x, idx + len(snap_label) - 1),
                         ('snap_next',)))
    view_tag = '[%s]' % app.view
    idx = head_shown.rfind(view_tag)
    if idx >= 0:
        hits.append((0, 0, idx, min(max_x, idx + len(view_tag) - 1),
                     ('toggle_view',)))

    slots = app.slots(inp)
    bits = ['%s=%s' % (n.replace('Input FX ', ''), text)
            for n, text, _ in slots]
    suffix = ''
    if app.unit_name in FX_UNITS.get(app.model, ()) and app.unit_name not in loaded:
        suffix = '  · %s not loaded' % unit_label(app.unit_name)
    if app.morphing():
        line = ' 1-9/{}/click: snap  w: save preset  |  tab/m: menu  |  %s' % (
            '  '.join(bits) or 'slot map unavailable')
    else:
        line = ' tab/m menu  |  %s%s' % ('  '.join(bits) or 'slot map unavailable',
                                         suffix)
    line_shown = line[:max(1, width - 2)]
    put(stdscr, 1, 1, line_shown, curses.A_DIM)
    for menu_lbl in ('tab/m: menu', 'tab/m menu'):
        idx = line_shown.find(menu_lbl)
        if idx >= 0:
            hits.append((1, 1, 1 + idx, 1 + idx + len(menu_lbl) - 1, ('menu',)))
            break
    return hits


def draw_panel(stdscr, app, height, width, C):
    look = Look(app)
    bottom = height - (4 if app.show_notes else 2)
    placed, dropped = urpanel.flow(app.blocks, 3, 1, bottom, width - 1)

    app.cells = []
    snap_hits = []
    for block, x, y in placed:
        app.cells.extend(urpanel.cell_positions(block, x, y, look))
        if block.draw is urpanel.morph_curve:
            for snap, col in enumerate(urpanel.morph_dot_cols(block.w)):
                snap_hits.append((y + 1, y + block.h - 1,
                                  x + max(0, col - 2),
                                  x + min(block.w - 1, col + 2),
                                  ('snap', snap)))
    cell_hits = []
    for c in app.cells:
        if c.kind == 'master':
            cell_hits.append((c.y, c.y, c.x, c.x + c.w - 1,
                              ('toggle', c.name, c.spec)))
        elif c.kind == 'chips':
            _, spans, _ = urpanel.chip_text(c.label, c.spec, look(c.name))
            for i, (v, col, opt_w) in enumerate(spans):
                off = col + i
                cell_hits.append((c.y, c.y, c.x + off, c.x + off + opt_w - 1,
                                  ('chip_opt', c.name, c.spec, v)))
            cell_hits.append((c.y, c.y, c.x, c.x + c.w - 1,
                              ('chip_cycle', c.name, c.spec)))
        else:
            cell_hits.append((c.y, c.y + c.h - 1, c.x, c.x + c.w - 1, c.name))
    app.hits = cell_hits + snap_hits
    if app.cells and app.cell(app.cursor) is None:
        app.cursor = app.cells[0].name

    for block, x, y in placed:
        urpanel.draw_block(stdscr, block, x, y, look, app.cursor, C,
                           app.gate_closed)

    if app.held is not None:
        c = app.cell(app.held['name'])
        if c is not None and c.x > 0:
            put(stdscr, c.y + c.h // 2, c.x - 1, '▸',
                C(5) | curses.A_BOLD)

    if not placed:
        put(stdscr, 3, 1, 'terminal too small for the panel - press v for '
                          'the table', C(5))
    return dropped


def draw_table(stdscr, app, height, width, C):
    """urengine's table, with the cursor found by name instead of by index."""
    rows = app.rows
    names = [n for n, _ in rows]
    idx = names.index(app.cursor) if app.cursor in names else 0
    app.hits = []

    put(stdscr, 2, 1,
        '%-26s%7s  %-*s  %-9s MEANING'
        % ('PARAMETER', 'VALUE', BAR_W, '', 'RANGE'),
        curses.A_UNDERLINE)

    foot = 4 if app.show_notes else 2
    view_h = max(1, height - 3 - foot)
    if idx < app.top:
        app.top = idx
    elif idx >= app.top + view_h:
        app.top = idx - view_h + 1

    for i in range(view_h):
        j = app.top + i
        if j >= len(rows):
            break
        name, spec = rows[j]
        val = app.cache.get((app.channel, spec[P_NUM]))
        if app.held is not None and app.held['name'] == name:
            val = app.held['value']
        selected = (j == idx)
        attr = C(3) | curses.A_BOLD if selected else 0

        dval, src = app.derived(spec)
        if src is not None:
            val = dval
        shown = '?' if val is None else str(val)
        meaning = value_labels(spec[P_EXPLAIN]).get(val, '') \
            if val is not None else ''
        shut = app.gate(spec)
        if app.held is not None and app.held['name'] == name:
            mark = '>'
        elif src is not None or HARDWARE.get(app.model, {}).get(spec[P_NUM]):
            mark = '~'
        elif shut is not None and shut[1] is False:
            mark = '-'
        elif (app.channel, spec[P_NUM]) in app.dirty:
            mark = '*'
        elif (app.slot_guard(spec) is not None
              or app.oneknob_guard(spec, 1) is not None):
            mark = '!'
        elif app.opened.get((app.channel, spec[P_NUM]), val) != val:
            mark = 'u'
        else:
            mark = ' '
        line = ('%-26s%7s%s %s  %-9s %s'
                % (name, shown, mark,
                   urengine.bar(val, spec[P_MIN], spec[P_MAX]),
                   '%d..%d' % (spec[P_MIN], spec[P_MAX]), meaning))
        put(stdscr, 3 + i, 1, line.ljust(width - 2),
            attr if src is None or selected else curses.A_DIM)
        app.hits.append((3 + i, 3 + i, 1, width - 2, name))
    return []


def footer(app):
    """Return (header_line, notes_line) for the control under the cursor."""
    name, spec = app.here()
    if spec is None:
        return '', ''
    if spec[P_NUM] == SWEET_ID:
        code, dev = app.sweet_now.get(app.channel, (None, None))
        head = ('SWEET SPOT DATA  %s  %s   %s'
                % (code or '----', dev or '?',
                   app.refuses(spec)
                   or 'enter opens the list of %d' % len(urbulk.presets())))
        return head, 'notes: %s' % spec[P_NOTES]
    sc = urpanel.scale(spec)
    shown = app.cache.get((app.channel, spec[P_NUM]))
    unit = sc.text(shown) if (sc.calibrated or shown in sc.words) else ''
    head = ('%s  id %d  raw %s%s   %s'
            % (name, spec[P_NUM], '?' if shown is None else shown,
               '  = ' + unit if unit else '', spec[P_EXPLAIN] or ''))
    why = app.refuses(spec)
    if why is not None:
        head = '%s  id %d   %s' % (name, spec[P_NUM], why)
    elif app.held is not None and app.held['name'] == name:
        pend = app.held['value']
        punit = '  = ' + sc.text(pend) if (sc.calibrated or pend in sc.words) else ''
        head = ('HELD  %s  %s -> %d%s   arrows adjust, enter keep, esc cancel'
                % (name, '?' if shown is None else str(shown), pend, punit))
    else:
        guard = app.slot_guard(spec) or app.oneknob_guard(spec, 1)
        if guard is not None:
            head = ('%s  id %d   asks before it writes: %s'
                    % (name, spec[P_NUM], guard[1]))
    return head, 'notes: %s' % (spec[P_NOTES] or '(no notes)')


def draw(stdscr, app, flush=True):
    if app.repaint:
        app.repaint = False
        stdscr.clearok(True)
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    C = curses.color_pair

    app.settle_cursor()
    head_hits = draw_head(stdscr, app, width, C)
    body = draw_panel if app.view == 'panel' else draw_table
    dropped = body(stdscr, app, height, width, C)
    app.hits.extend(head_hits)

    foot = 4 if app.show_notes else 2
    head, note = footer(app)
    if head:
        put(stdscr, height - foot, 1, head, C(4))
        if app.show_notes:
            put(stdscr, height - foot + 1, 1, note, curses.A_DIM)

    moved = app.changed()
    if time.time() < app.status_until and app.status:
        msg, attr = app.status, C(5) | curses.A_BOLD
    elif dropped:
        msg = ('press v for the table, or widen the terminal - no room for '
               + ', '.join(dropped))
        attr = C(5)
    elif app.held is not None:
        msg = 'arrows adjust  H/L x10  = exact  enter keep  esc cancel'
        attr = C(5) | curses.A_BOLD
    else:
        msg = ('arrows move  enter pick up  u/U undo  [ ] input  tab/m menu  '
               'v panel/table  r reread  ? help  q quit')
        if moved:
            msg = '%d changed since opened  |  %s' % (len(moved), msg)
        attr = curses.A_DIM
    put(stdscr, height - 1, 1, msg[:max(1, width - 2)], attr)
    if not app.connected:
        urpanel.draw_lock_banner(stdscr, height, width, app.model.upper())
    if flush:
        stdscr.noutrefresh()
        curses.doupdate()


HELP = """
 urfx - FX Editor

 Navigation
   arrows / h j k l      move cursor across controls
   tab / shift-tab / m   open FX navigation menu
   [ / ]                 previous / next input channel
   { / } / 1-9           previous / next / jump Morphing snapshot (1..9)
   v                     toggle panel / table view
   /                     search parameter by name
   w                     save edits to user preset (in Preset Editor)
   click / wheel         move cursor, open menu/view, or pick 1..9 snapshot
   click switch / chip   toggle ON/OFF or select chip option directly

 Editing a control
   enter / click         pick up the cell under the cursor (double-click ok)
   arrows / wheel / drag adjust value - each step is written immediately
   H / L                 adjust by 10 steps
   d / n / x             set to default / minimum / maximum
   =                     enter an exact numeric value
   enter / click         release and keep the new value
   esc / right-click     cancel and restore the value from before pickup

   Hold Shift while dragging with the mouse to select terminal text.

 Sweet Spot Data & Preset Editor
   SWEET SPOT DATA loads a factory or user preset onto the current input's
   Ch.Strip. Press enter to choose from 34 factory presets or your saved User
   presets, or u on the preset cell to restore the previous preset.

   Other pages -> Sweet Spot Preset Editor creates new user presets (from
   current device, factory preset, or blank defaults) and opens the 9-snapshot
   visual curve editor ({ / }, 1..9, or click the red dots). Edits write live
   to the selected Ch.Strip channel; press w to save to your user preset.

 Undo & device sync
   u                     revert the control under the cursor to its value
                         when this page was opened
   U                     revert all changed controls on this page (asks first)
   r                     re-read all parameters on this page from hardware
   N                     show / hide parameter notes
   s                     save all unit parameters to JSON
   ?                     show this help
   q                     quit

 Table markers
   >  held control                     *  written, awaiting readback
   ~  read-only / hardware switch      -  inactive in current mode
   !  prompts for confirmation         u  changed since page opened

 Press any key to close
"""


def preset_level(app, inp, first, last):
    """One bank, current preset first and the remaining codes undisturbed."""
    current = app.sweet_now.get(inp, (None, None))[0]
    out = []
    for idx in range(first, last):
        code, name = urbulk.presets()[idx]
        active = code == current
        out.append(urpanel.menu_item(
            code, '%s  %s' % (code, name),
            payload=('load-preset', inp, idx), active=active, current=active,
            note=SWEET_NOTE))
    return out


def preset_user_level(app, inp):
    """User presets saved locally, sorted by 4-digit code."""
    current = app.sweet_now.get(inp, (None, None))[0]
    out = []
    for entry in getattr(app, 'user_presets', ()):
        code = entry['code']
        active = code == current
        out.append(urpanel.menu_item(
            code, '%s  %s' % (code, entry['name']),
            payload=('load-user-preset', inp, code),
            active=active, current=active, note=SWEET_NOTE))
    return out


def preset_banks(app, inp):
    """Sweet Spot banks, preserving the device's code order inside each."""
    code, name = app.sweet_now.get(inp, (None, None))
    current_bank = sweet_bank_for(code)
    user_presets = getattr(app, 'user_presets', ())
    user_match = any(p['code'] == code for p in user_presets)
    out = []
    if code is not None and current_bank is None and not user_match:
        out.append(urpanel.menu_item(
            'device-current', 'Current device preset · %s  %s' % (code, name),
            active=True, current=True, disabled=True,
            note='On device (read-only)'))
    if user_presets:
        out.append(urpanel.menu_item(
            'User', 'User (%d)' % len(user_presets),
            child=lambda: preset_user_level(app, inp),
            active=user_match, current=user_match))
    for bank, first, last in SWEET_BANKS:
        active = bank == current_bank
        out.append(urpanel.menu_item(
            bank, bank, child=lambda a=first, b=last:
            preset_level(app, inp, a, b), active=active, current=active))
    return out


def factory_seed_level(app, inp, first, last):
    """Pick a factory preset to copy into a new user preset."""
    out = []
    for idx in range(first, last):
        code, name = urbulk.presets()[idx]
        out.append(urpanel.menu_item(
            code, '%s  %s' % (code, name),
            payload=('new-preset-factory', inp, code)))
    return out


def factory_seed_banks(app, inp):
    """Factory Sweet Spot banks as templates for + New preset."""
    return [urpanel.menu_item(
        bank, bank,
        child=lambda a=first, b=last: factory_seed_level(app, inp, a, b))
        for bank, first, last in SWEET_BANKS]


def new_preset_source_level(app, inp):
    """Submenu under + New preset choosing the initial snapshot seed."""
    code, name = app.sweet_label(inp)
    return [
        urpanel.menu_item(
            'new-from-current', 'Copy from current device (%s %s)'
            % (code or '----', name or '?'),
            payload=('new-preset-current', inp)),
        urpanel.menu_item(
            'new-from-factory', 'From factory preset',
            child=lambda: factory_seed_banks(app, inp)),
        urpanel.menu_item(
            'new-blank', 'Blank (flat default)',
            payload=('new-preset-blank', inp)),
    ]


def manage_user_presets_level(app, inp):
    """Saved user presets with Edit / Rename / Delete actions."""
    current = app.sweet_label(inp)[0]
    out = []
    for entry in getattr(app, 'user_presets', ()):
        code = entry['code']
        pname = entry['name']
        active = code == current
        out.append(urpanel.menu_item(
            code, '%s  %s' % (code, pname),
            active=active, current=active,
            child=lambda c=code, n=pname: [
                urpanel.menu_item(
                    'edit', 'Edit snapshots on %s' % app.inputs[inp],
                    payload=('edit-user-preset', inp, c)),
                urpanel.menu_item(
                    'rename', 'Rename "%s"' % n,
                    payload=('rename-user-preset', c)),
                urpanel.menu_item(
                    'delete', 'Delete "%s"' % n,
                    payload=('delete-user-preset', c)),
            ]))
    return out


def preset_editor_channel_level(app, inp):
    """Preset Editor actions for a specific Ch.Strip-enabled input."""
    code, name = app.sweet_label(inp)
    out = [
        urpanel.menu_item(
            'new-preset', '+ New preset',
            child=lambda: new_preset_source_level(app, inp),
            note='Writes live to hardware on %s.' % app.inputs[inp]),
        urpanel.menu_item(
            'edit-current', 'Edit current · %s %s' % (code or '----', name or '?'),
            payload=('open-snapshot', inp, 0),
            note='Writes live to hardware on %s.' % app.inputs[inp]),
    ]
    user_presets = getattr(app, 'user_presets', ())
    if user_presets:
        out.append(urpanel.menu_item(
            'user-presets', 'User presets (%d)' % len(user_presets),
            child=lambda: manage_user_presets_level(app, inp)))
    return out


def preset_editor_root(app):
    """Require at least one Ch.Strip input; prompt to pick when multiple are open."""
    ch_inps = app.chstrip_inputs()
    if not ch_inps:
        return [urpanel.menu_item(
            'need-chstrip', 'Requires Ch.Strip on an input channel',
            unavailable_reason='No input has Ch.Strip loaded. Enable Ch.Strip on '
                               'an input in urmixer first — preset edits write live '
                               'to hardware.')]
    if len(ch_inps) == 1:
        return preset_editor_channel_level(app, ch_inps[0])
    out = []
    for inp in ch_inps:
        code, name = app.sweet_label(inp)
        out.append(urpanel.menu_item(
            ('editor-ch', inp),
            '%s · %s %s' % (app.inputs[inp], code or '----', name or '?'),
            child=lambda i=inp: preset_editor_channel_level(app, i),
            active=True, current=(inp == app.input_idx)))
    return out


def chstrip_level(app, inp):
    code, name = app.sweet_now.get(inp, (None, None))
    sweet = '%s %s' % (code or '----', name or '?')
    current = app.unit_name == 'chstrip' and app.input_idx == inp
    return [
        urpanel.menu_item('live', 'Live controls',
                          payload=('open-unit', inp, 'chstrip'),
                          current=current),
        urpanel.menu_item('sweet', 'Sweet Spot Data · %s' % sweet,
                          child=lambda: preset_banks(app, inp),
                          active=code is not None),
    ]


def unit_page_item(app, inp, name, loaded=False):
    current = app.unit_name == name and app.input_idx == inp
    label = unit_label(name)
    if not loaded:
        label += ' · not loaded'
    child = (lambda: chstrip_level(app, inp)) if name == 'chstrip' else None
    payload = None if child is not None else ('open-unit', inp, name)
    return urpanel.menu_item(name, label, payload=payload, child=child,
                             active=loaded, current=current)


def input_level(app, inp):
    loaded = app.loaded_units(inp)
    rows = []
    for slot_name, text, unit in app.slots(inp):
        short_slot = slot_name.replace('Input FX ', '').title()
        if text == '?':
            rows.append(urpanel.menu_item(
                slot_name, '%s · unread' % short_slot, disabled=True))
        elif unit is None:
            rows.append(urpanel.menu_item(
                slot_name, '%s · No Effect' % short_slot, disabled=True,
                note='Assign in urmixer'))
        else:
            current = app.input_idx == inp and app.unit_name == unit
            child = (lambda u=unit: chstrip_level(app, inp)) \
                    if unit == 'chstrip' else None
            payload = None if child else ('open-unit', inp, unit)
            rows.append(urpanel.menu_item(
                slot_name, '%s · %s' % (short_slot, unit_label(unit)),
                payload=payload, child=child, active=True, current=current))
    pages = [unit_page_item(app, inp, name, name in loaded)
             for name in FX_UNITS.get(app.model, ()) if name in app.units]
    rows.append(urpanel.menu_item(
        'all-input-fx', 'All input FX settings', child=pages))
    return rows


def revx_level(app):
    mixer = app.units.get('mixer')
    spec = getattr(mixer, 'ReverbType', None) if mixer else None
    raw = app.cache.get((0, spec[P_NUM])) if isinstance(spec, tuple) else None
    labels = value_labels(spec[P_EXPLAIN]) if isinstance(spec, tuple) else {}
    active_name = REV_UNITS[raw] if isinstance(raw, int) and 0 <= raw < 4 else None
    out = []
    for i, name in enumerate(REV_UNITS):
        if name not in app.units:
            continue
        active = name == active_name
        current = app.unit_name == name
        label = labels.get(i, unit_label(name))
        if not active:
            label += ' · not active'
        out.append(urpanel.menu_item(
            name, label, payload=('open-unit', app.input_idx, name),
            active=active, current=current))
    return out


def streaming_level(app):
    return streaming_menu(app)


def other_level(app):
    names = [n for n in OTHER_UNITS if n in app.units]
    out = [urpanel.menu_item(
        n, unit_label(n), payload=('open-unit', app.input_idx, n),
        current=app.unit_name == n) for n in names]
    out.append(urpanel.menu_item(
        'preset-editor', 'Sweet Spot Preset Editor',
        child=lambda: preset_editor_root(app),
        current=app.unit_name == 'morphing',
        note='Requires Ch.Strip on an input; writes live to hardware.'))
    return out


def navigation_level(app):
    """Root hierarchy; current context first, then other active branches."""
    inp_branch = app.unit_name in FX_UNITS.get(app.model, ()) \
                 or app.unit_name == 'morphing'
    rows = []
    for inp, label in enumerate(app.inputs):
        current = inp_branch and inp == app.input_idx
        rows.append(urpanel.menu_item(
            ('input', inp), label, child=lambda i=inp: input_level(app, i),
            active=bool(app.loaded_units(inp)), current=current))
    rev_current = app.unit_name in REV_UNITS
    mixer = app.units.get('mixer')
    rev = getattr(mixer, 'ReverbType', None) if mixer else None
    raw = app.cache.get((0, rev[P_NUM])) if isinstance(rev, tuple) else None
    rev_name = value_labels(rev[P_EXPLAIN]).get(raw, '?') \
               if isinstance(rev, tuple) else '?'
    rows.append(urpanel.menu_item(
        'revx', 'REV-X · %s' % rev_name, child=lambda: revx_level(app),
        active=raw is not None, current=rev_current))
    streaming_current = app.unit_name in ('ducker', 'mbcomp')
    if STREAMING_FX.get(app.model):
        rows.append(urpanel.menu_item(
            'streaming', 'STREAMING', child=lambda: streaming_level(app),
            active=streaming_active(app), current=streaming_current))
    rows.append(urpanel.menu_item(
        'other', 'Other pages', child=lambda: other_level(app),
        current=not inp_branch and not rev_current and not streaming_current))
    rows.append(urpanel.menu_item(
        'settings', 'Settings', payload=('open-settings',)))
    return rows


def _create_preset_flow(stdscr, app, inp, body):
    raw = urpanel.prompt(stdscr, 'New preset name (ASCII):')
    app.repaint = True
    if raw is None:
        return
    clean, err = urbulk.validate_preset_name(raw)
    if err is not None:
        app.say(err)
        return
    try:
        code, clean = app.create_user_preset(inp, clean, body)
    except (TimeoutError, ValueError, OSError, *urproto.MIDI_ERRORS) as exc:
        app.say('could not create preset: %s' % exc)
        return
    app.open_context('morphing', inp, 0)
    app.say('Created %s %s on %s - edit 1..9, press w to save'
            % (code, clean, app.inputs[inp]), 8.0)


def dispatch_menu(stdscr, app, action):
    if action is None:
        return
    kind = action[0]
    if kind == 'open-unit':
        _, inp, unit = action
        app.open_context(unit, inp)
        if unit == 'pitchfix':
            app.pitchfix_check_pending = True
    elif kind == 'open-streaming-unit':
        _, unit, channel = action
        app.open_context(unit, channel)
    elif kind == 'open-snapshot':
        _, inp, snap = action
        app.open_context('morphing', inp, snap)
    elif kind == 'open-settings':
        open_settings(stdscr, app)
    elif kind == 'load-preset':
        _, inp, index = action
        app.open_context('chstrip', inp)
        app.sweet_load(index, inp)
    elif kind == 'load-user-preset':
        _, inp, code = action
        app.open_context('chstrip', inp)
        app.sweet_load_user(code, inp)
    elif kind == 'new-preset-current':
        _, inp = action
        try:
            body = app.current_morph_body(inp)
        except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
            app.say('could not read current snapshots: %s' % exc)
            return
        _create_preset_flow(stdscr, app, inp, body)
    elif kind == 'new-preset-factory':
        _, inp, code = action
        body = urbulk.preset_body(code)
        if body is None:
            app.say('factory preset %s has no snapshot body' % code)
            return
        _create_preset_flow(stdscr, app, inp, body)
    elif kind == 'new-preset-blank':
        _, inp = action
        _create_preset_flow(stdscr, app, inp, urbulk.blank_body())
    elif kind == 'edit-user-preset':
        _, inp, code = action
        app.sweet_load_user(code, inp)
        app.open_context('morphing', inp, 0)
    elif kind == 'rename-user-preset':
        _, code = action
        entry = app.user_preset(code)
        if entry is None:
            return
        raw = urpanel.prompt(stdscr, 'Rename %s (ASCII):' % entry['name'])
        app.repaint = True
        if raw is None:
            return
        try:
            clean = app.rename_user_preset(code, raw)
            app.say('Renamed %s to %s' % (code, clean))
        except (TimeoutError, ValueError, OSError, *urproto.MIDI_ERRORS) as exc:
            app.say('could not rename preset: %s' % exc)
    elif kind == 'delete-user-preset':
        _, code = action
        entry = app.user_preset(code)
        if entry is None:
            return
        app.ask('Delete preset %s %s? [y/N]'
                % (code, entry['name']),
                lambda c=code, n=entry['name']: (
                    app.delete_user_preset(c),
                    app.say('deleted preset %s %s' % (c, n))))


def settings_rows(app):
    """Build local urfx settings rows."""
    enabled = bool(app.settings.get('pitchfix_cache'))
    prompt_mode = app.settings.get('pitchfix_prompt', 'ask')
    summary = (app.pitchfix_cache_summary(limit=3)
               if app.pitchfix_cache else 'empty')
    rows = [
        {
            'key': 'pitchfix_cache',
            'label': 'Pitch Fix cache',
            'value': 'on' if enabled else 'off',
            'note': 'Save Pitch Fix edits locally (%s)' % summary,
        },
    ]
    if enabled:
        rows.append({
            'key': 'pitchfix_prompt',
            'label': 'Restore prompt',
            'value': ('ask before restoring'
                      if prompt_mode == 'ask' else 'always restore'),
            'note': 'Ask y/n or restore silently when hardware resets to defaults',
        })
    natural = bool(app.settings.get('fx_wheel_natural', True))
    rows.append({
        'key': 'fx_wheel_natural',
        'label': 'Scroll direction',
        'value': 'natural (touchpad)' if natural else 'standard (mouse)',
        'note': 'Touchpad/phone natural scroll vs standard mouse wheel',
    })
    return rows


def settings_act(app, item):
    key = item['key']
    if key == 'pitchfix_cache':
        new_val = not bool(app.settings.get('pitchfix_cache'))
        outcome = app.set_pitchfix_cache_enabled(new_val)
        if not new_val:
            app.say('Pitch Fix cache disabled')
        elif outcome == 'captured':
            app.say('Pitch Fix cache enabled - saved current settings (%s)'
                    % app.pitchfix_cache_summary(limit=3))
        else:
            app.say('Pitch Fix cache enabled - Pitch Fix edits will be cached')
    elif key == 'pitchfix_prompt':
        app.toggle_pitchfix_prompt()
        mode = app.settings.get('pitchfix_prompt', 'ask')
        app.say('Restore prompt: %s'
                % ('ask before restoring' if mode == 'ask' else 'always restore'))
    elif key == 'fx_wheel_natural':
        new_val = app.toggle_fx_wheel_natural()
        urpanel.set_invert_wheel(new_val)
        app.say('Scroll direction: %s'
                % ('natural (touchpad)' if new_val else 'standard (mouse)'))


def open_settings(stdscr, app, row=0):
    """Render and handle the urfx Settings screen."""
    while True:
        rows = settings_rows(app)
        row = max(0, min(len(rows) - 1, row))
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        put(stdscr, 0, 2, ' SETTINGS ', curses.A_REVERSE | curses.A_BOLD)
        put(stdscr, 0, 15, '%s   %s' % (app.model.upper(), app.backend.kind),
            curses.color_pair(2))
        for i, r in enumerate(rows):
            y = 2 + i * 3
            sel = i == row
            put(stdscr, y, 4, r['label'].ljust(16),
                curses.A_BOLD | (curses.A_REVERSE if sel else 0))
            put(stdscr, y, 22, str(r['value'])[:max(0, w - 24)],
                curses.color_pair(4) | (curses.A_BOLD if sel else 0))
            put(stdscr, y + 1, 22, textwrap.shorten(r['note'], max(20, w - 26)),
                curses.A_DIM)
        y_foot = min(h - 2, 2 + len(rows) * 3 + 1)
        msg = app.status if time.time() < app.status_until and app.status else ''
        if msg:
            for i, line in enumerate(textwrap.wrap(msg, max(20, w - 8))[:2]):
                if y_foot + i < h - 1:
                    put(stdscr, y_foot + i, 4, line,
                        curses.color_pair(5) | curses.A_BOLD)
            y_foot += 2
        foot = 'arrows move   enter/h/l toggle   q/esc back'
        put(stdscr, min(h - 1, y_foot), 4, foot[:max(1, w - 5)],
            curses.color_pair(5))
        stdscr.refresh()

        stdscr.nodelay(False)
        ch = stdscr.getch()
        stdscr.nodelay(True)
        if ch == 3:
            raise KeyboardInterrupt
        if ch == curses.KEY_MOUSE:
            for cy, cx, state in urpanel.drain_mouse():
                if state & urpanel.MOUSE_WHEEL_UP:
                    row = max(0, row - 1)
                elif state & urpanel.MOUSE_WHEEL_DOWN:
                    row = min(len(rows) - 1, row + 1)
                elif state & urpanel.MOUSE_RIGHT_DOWN:
                    return
                elif state & urpanel.MOUSE_LEFT_DOWN:
                    for i in range(len(rows)):
                        ry = 2 + i * 3
                        if ry <= cy <= ry + 1:
                            row = i
                            settings_act(app, rows[row])
                            break
            continue
        if ch in (ord('q'), ord('Q'), ESC):
            return
        if ch in (curses.KEY_UP, ord('k')):
            row = max(0, row - 1)
        elif ch in (curses.KEY_DOWN, ord('j')):
            row = min(len(rows) - 1, row + 1)
        elif ch in (*ENTER, curses.KEY_LEFT, curses.KEY_RIGHT,
                    ord('h'), ord('l'), ord(' ')):
            settings_act(app, rows[row])


def _prompt_pitchfix_restore(stdscr, app):
    """Ask the user whether to restore cached Pitch Fix settings."""
    diffs = app.pitchfix_diff()
    summary = app.pitchfix_cache_summary(limit=5)
    slots_txt = ', '.join(app.inputs[i] for i in app.pitchfix_inputs()) or 'Pitch Fix'
    while True:
        draw(stdscr, app, flush=False)
        h, w = stdscr.getmaxyx()
        bw = min(max(46, w - 8), 72)
        bh = 9
        y0 = max(1, (h - bh) // 2)
        x0 = max(2, (w - bw) // 2)
        for dy in range(bh):
            if 0 < dy < bh - 1:
                put(stdscr, y0 + dy, x0, '│' + ' ' * (bw - 2) + '│', curses.color_pair(2))
        put(stdscr, y0, x0, '┌' + '─' * (bw - 2) + '┐', curses.color_pair(2))
        put(stdscr, y0 + bh - 1, x0, '└' + '─' * (bw - 2) + '┘', curses.color_pair(2))
        put(stdscr, y0 + 1, x0 + 2, 'RESTORE PITCH FIX CACHE?',
            curses.color_pair(5) | curses.A_BOLD)
        put(stdscr, y0 + 2, x0 + 2,
            ('%s uses Pitch Fix, but hardware is at firmware defaults.'
             % slots_txt)[:bw - 4], curses.A_NORMAL)
        lines = textwrap.wrap('Saved (%d modified): %s' % (len(diffs), summary), bw - 4)
        for i, ln in enumerate(lines[:2]):
            put(stdscr, y0 + 4 + i, x0 + 2, ln, curses.color_pair(4))
        btn_txt = '[y] Restore saved config   [n/Esc] Keep defaults'[:bw - 4]
        put(stdscr, y0 + 7, x0 + 2, btn_txt,
            curses.color_pair(5) | curses.A_BOLD)
        stdscr.refresh()

        stdscr.nodelay(False)
        ch = stdscr.getch()
        stdscr.nodelay(True)
        if ch == 3:
            raise KeyboardInterrupt
        if ch == curses.KEY_RESIZE:
            app.repaint = True
            continue
        if ch == curses.KEY_MOUSE:
            for cy, cx, state in urpanel.drain_mouse():
                if state & urpanel.MOUSE_RIGHT_DOWN:
                    return False
                if state & urpanel.MOUSE_LEFT_DOWN:
                    if not (y0 <= cy <= y0 + bh - 1 and x0 <= cx <= x0 + bw - 1):
                        return False
                    if cy == y0 + 7:
                        n_idx = btn_txt.find('[n/Esc]')
                        if n_idx >= 0 and cx >= x0 + 2 + n_idx:
                            return False
                        if x0 + 2 <= cx < (x0 + 2 + n_idx if n_idx >= 0 else x0 + bw - 2):
                            return True
            continue
        if ch in (ord('y'), ord('Y')):
            return True
        if ch in (ord('n'), ord('N'), ord('q'), ord('Q'), ESC):
            return False


def _prompt_confirm_write(stdscr, app):
    """Show a centered modal confirmation popup for guarded writes (1-Knob / FX slot)."""
    pending = app.pending
    guard = app.pending_guard
    app.pending = None
    app.pending_guard = None
    app.status = ''
    app.status_until = 0.0
    if pending is None:
        return False
    spec, value, _ = pending
    short_msg, full_msg = guard or ('Confirm change?', '')
    if app.unit_name == 'mbcomp' and spec[P_NUM] == 325:
        title = 'ENABLE 1-KNOB?'
    else:
        title = 'CONFIRM %s?' % app.name_of(spec).upper()
    while True:
        draw(stdscr, app, flush=False)
        h, w = stdscr.getmaxyx()
        bw = min(max(48, w - 8), 72)
        inner_w = max(20, bw - 4)
        short_lines = textwrap.wrap(short_msg, inner_w) if short_msg else []
        full_lines = textwrap.wrap(full_msg, inner_w) if full_msg else []
        body_rows = len(short_lines) + (1 + len(full_lines) if full_lines else 0)
        bh = max(7, body_rows + 6)
        y0 = max(1, (h - bh) // 2)
        x0 = max(2, (w - bw) // 2)
        for dy in range(bh):
            if 0 < dy < bh - 1:
                put(stdscr, y0 + dy, x0, '│' + ' ' * (bw - 2) + '│', curses.color_pair(2))
        put(stdscr, y0, x0, '┌' + '─' * (bw - 2) + '┐', curses.color_pair(2))
        put(stdscr, y0 + bh - 1, x0, '└' + '─' * (bw - 2) + '┘', curses.color_pair(2))
        put(stdscr, y0 + 1, x0 + 2, title[:inner_w],
            curses.color_pair(5) | curses.A_BOLD)
        ry = y0 + 3
        for ln in short_lines:
            put(stdscr, ry, x0 + 2, ln, curses.A_BOLD)
            ry += 1
        if full_lines:
            ry += 1
            for ln in full_lines:
                put(stdscr, ry, x0 + 2, ln, curses.A_NORMAL)
                ry += 1
        btn_txt = '[y] Confirm   [n/Esc] Cancel'[:inner_w]
        put(stdscr, y0 + bh - 2, x0 + 2, btn_txt,
            curses.color_pair(5) | curses.A_BOLD)
        stdscr.refresh()

        stdscr.nodelay(False)
        ch = stdscr.getch()
        stdscr.nodelay(True)
        if ch == 3:
            raise KeyboardInterrupt
        if ch == curses.KEY_RESIZE:
            app.repaint = True
            continue
        if ch == curses.KEY_MOUSE:
            picked = None
            for cy, cx, state in urpanel.drain_mouse():
                if state & urpanel.MOUSE_RIGHT_DOWN:
                    picked = ord('n')
                    break
                if state & urpanel.MOUSE_LEFT_DOWN:
                    if not (y0 <= cy <= y0 + bh - 1 and x0 <= cx <= x0 + bw - 1):
                        picked = ord('n')
                        break
                    if cy == y0 + bh - 2:
                        n_idx = btn_txt.find('[n/Esc]')
                        if n_idx >= 0 and cx >= x0 + 2 + n_idx:
                            picked = ord('n')
                            break
                        if x0 + 2 <= cx < (x0 + 2 + n_idx if n_idx >= 0 else x0 + bw - 2):
                            picked = ord('y')
                            break
            if picked is None:
                continue
            ch = picked
        if ch in (ord('y'), ord('Y')):
            before = app.status
            app.write(spec, value, confirmed=True)
            if app.status == before:
                app.say('sent %s -> %d' % (app.name_of(spec), value))
            if app.held is not None and app.held['spec'] == spec:
                app.held = None
            app.repaint = True
            return True
        if ch in (ord('n'), ord('N'), ord('q'), ord('Q'), ESC):
            if app.held is not None and app.held['spec'] == spec:
                app.held = None
            app.say('Cancelled')
            app.repaint = True
            return False


def maybe_restore_pitchfix(stdscr, app):
    """Restore cached Pitch Fix settings (or prompt) when firmware reset occurred."""
    if not app.pitchfix_needs_restore():
        return
    if app.settings.get('pitchfix_prompt', 'ask') == 'auto':
        app.restore_pitchfix_cache()
        app.repaint = True
        app.say('Restored saved Pitch Fix settings (%s)'
                % app.pitchfix_cache_summary(limit=3), 6.0)
        return
    if _prompt_pitchfix_restore(stdscr, app):
        app.restore_pitchfix_cache()
        app.say('Restored saved Pitch Fix settings (%s)'
                % app.pitchfix_cache_summary(limit=3), 6.0)
    else:
        app.pitchfix_declined = True
        app.say('Kept device Pitch Fix defaults', 5.0)
    app.repaint = True


def open_navigation(stdscr, app):
    app.refresh_menu_state()
    app.sweet_read()
    action = urpanel.choose_menu(
        stdscr, 'FX MENU', navigation_level(app),
        redraw=lambda: draw(stdscr, app, flush=False))
    dispatch_menu(stdscr, app, action)
    if app.unit_name == 'pitchfix' or app.pitchfix_inputs():
        app.pitchfix_check_pending = True
    app.repaint = True


def sweet_pick(stdscr, app):
    """Open banked Sweet Spot Data; only a selected preset writes once."""
    inp = app.input_idx
    app.sweet_read()
    action = urpanel.choose_menu(
        stdscr, 'Sweet Spot Data · %s' % app.inputs[inp],
        preset_banks(app, inp), note=SWEET_NOTE,
        redraw=lambda: draw(stdscr, app, flush=False))
    dispatch_menu(stdscr, app, action)
    app.repaint = True


def show_help(stdscr):
    stdscr.erase()
    height, _ = stdscr.getmaxyx()
    lines = HELP.strip('\n').split('\n')
    for i, line in enumerate(lines[:max(1, height - 1)]):
        put(stdscr, i, 2, line)
    stdscr.refresh()
    stdscr.nodelay(False)
    while True:
        ch = stdscr.getch()
        if ch == 3:
            raise KeyboardInterrupt
        if ch == curses.KEY_RESIZE:
            continue
        if ch == curses.KEY_MOUSE:
            if any(state & (urpanel.MOUSE_LEFT_DOWN | urpanel.MOUSE_RIGHT_DOWN)
                   for _, _, state in urpanel.drain_mouse()):
                return
            continue
        return


# -------------------------------------------------------------------- loop

def hit_at(app, y, x):
    """The parameter drawn at this cell last frame, or None."""
    for y0, y1, x0, x1, name in app.hits:
        if y0 <= y <= y1 and x0 <= x <= x1:
            return name
    return None


def on_mouse(stdscr, app, y, x, state):
    """Handle mouse click, drag, right-click cancel, and scroll wheel events."""
    if state & urpanel.MOUSE_LEFT_UP:
        drag = getattr(app, 'mouse_drag', None)
        if drag is not None:
            app.mouse_drag = None
            if app.held is not None and app.held['name'] == drag['name']:
                if drag['moved'] or drag['already_held']:
                    app.release(send=True)
        return
    if state & urpanel.MOUSE_MOTION:
        drag = getattr(app, 'mouse_drag', None)
        if (drag is not None and app.held is not None
                and app.held['name'] == drag['name']):
            spec = app.held['spec']
            delta_px = (drag['start_y'] - y) * 2 + (x - drag['start_x'])
            if delta_px != 0:
                span = max(1, spec[P_MAX] - spec[P_MIN])
                scale_step = max(1, int(round(span / 48.0)))
                drag['moved'] = True
                app.turn_to(drag['start_val'] + delta_px * scale_step)
        return

    held = app.held is not None
    wheel_up = state & urpanel.MOUSE_WHEEL_UP
    wheel_dn = state & urpanel.MOUSE_WHEEL_DOWN
    if wheel_up or wheel_dn:
        if held:
            spec = app.held['spec']
            span = max(1, spec[P_MAX] - spec[P_MIN])
            step = max(1, span // 40)
            app.turn(step if wheel_up else -step)
        else:
            app.move_list(-1 if wheel_up else 1)
        return
    if state & urpanel.MOUSE_RIGHT_DOWN:
        app.mouse_drag = None
        if held:
            app.release(send=False)
        return
    if not (state & urpanel.MOUSE_LEFT_DOWN):
        return
    target = hit_at(app, y, x)
    if target is None:
        if held:
            app.mouse_drag = None
            app.release(send=True)
        return
    if held:
        if isinstance(target, str) and app.held['name'] == target:
            if state & curses.BUTTON1_CLICKED:
                app.mouse_drag = None
                app.release(send=True)
            else:
                app.mouse_drag = {
                    'name': target, 'start_y': y, 'start_x': x,
                    'start_val': app.held['value'],
                    'moved': False, 'already_held': True,
                }
        else:
            app.say('Release control first (enter/esc)')
        return
    if isinstance(target, tuple):
        kind = target[0]
        if kind == 'menu':
            open_navigation(stdscr, app)
        elif kind == 'toggle_view':
            app.view = 'table' if app.view == 'panel' else 'panel'
            app.repaint = True
            app.top = 0
        elif kind == 'input_next':
            app.open_input(1)
        elif kind == 'snap_next':
            app.open_snapshot(1)
        elif kind == 'snap':
            app.open_context('morphing', app.input_idx, target[1])
        elif kind == 'toggle':
            _, name, spec = target
            app.cursor = name
            lo, hi = spec[P_MIN], spec[P_MAX]
            cur = app.value_of(spec)
            nxt = hi if cur == lo else lo
            app.write(spec, nxt)
        elif kind == 'chip_opt':
            _, name, spec, val = target
            app.cursor = name
            app.write(spec, val)
        elif kind == 'chip_cycle':
            _, name, spec = target
            app.cursor = name
            lo, hi = spec[P_MIN], spec[P_MAX]
            cur = app.value_of(spec)
            nxt = lo if cur is None else lo + ((cur - lo + 1) % max(1, hi - lo + 1))
            app.write(spec, nxt)
        return
    if target == app.cursor or (state & curses.BUTTON1_DOUBLE_CLICKED):
        app.cursor = target
        if target == SWEET_NAME:
            sweet_pick(stdscr, app)
            app.repaint = True
        else:
            app.grab()
            if app.held is not None and (state & curses.BUTTON1_PRESSED):
                app.mouse_drag = {
                    'name': target, 'start_y': y, 'start_x': x,
                    'start_val': app.held['value'],
                    'moved': False, 'already_held': False,
                }
    else:
        app.cursor = target


def run(stdscr, app):
    curses.curs_set(0)
    try:
        curses.set_escdelay(50)
    except (AttributeError, curses.error):
        pass
    urpanel.enable_mouse()
    urpanel.set_invert_wheel(bool(app.settings.get('fx_wheel_natural', True)))
    app.mouse_drag = None
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(2, curses.COLOR_CYAN, -1)
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_WHITE)
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        curses.init_pair(5, curses.COLOR_YELLOW, -1)
        curses.init_pair(6, curses.COLOR_RED, -1)
        curses.init_pair(7, curses.COLOR_MAGENTA, -1)

    if app.connected:
        app.refresh(note=False)
        app.settle_cursor()
        app.mark_opened()
    else:
        app.say('No card connected - controls locked', 6)

    last_probe = 0.0
    try:
        while True:
            if (app.connected and app.pitchfix_check_pending
                    and app.held is None and app.pending is None
                    and app.confirm is None):
                app.pitchfix_check_pending = False
                maybe_restore_pitchfix(stdscr, app)
            if app.connected and app.pending is not None:
                _prompt_confirm_write(stdscr, app)
                continue
            draw(stdscr, app)
            stdscr.nodelay(True)
            stdscr.timeout(150)
            ch = stdscr.getch()

            now = time.time()
            if app.backend.kind == 'device' and now - last_probe > 1.0:
                last_probe = now
                if app.connected:
                    if hasattr(app.backend, 'check_alive') and not app.backend.check_alive():
                        app.cache.clear()
                        app.dirty.clear()
                        app.held = None
                        app.mouse_drag = None
                        app.pending = None
                        app.pending_guard = None
                        app.confirm = None
                        app.pitchfix_declined = False
                        app.repaint = True
                        app.say('Hardware disconnected - controls locked', 4.0)
                else:
                    if hasattr(app.backend, 'check_reconnect') and app.backend.check_reconnect():
                        app.cache.clear()
                        app.dirty.clear()
                        app.opened.clear()
                        app.refresh(note=False)
                        app.settle_cursor()
                        app.mark_opened()
                        app.pitchfix_check_pending = True
                        app.repaint = True
                        app.say('Hardware connected - loaded device parameters', 4.0)

            if app.connected and app.backend.kind == 'device' and now - app.last_keepalive > 5:
                app.last_keepalive = now
                app.backend.keepalive()
            if app.connected:
                app.verify_dirty()
                app.settle_recompute()
                app.follow()

            if ch == -1:
                continue
            if ch == 3:
                return
            if not app.connected:
                if ch in (ord('q'), ord('Q'), ESC):
                    return
                if ch == curses.KEY_RESIZE:
                    app.repaint = True
                elif ch != curses.KEY_MOUSE:
                    app.say('No card connected — UI locked (press q or Ctrl+C to quit)')
                continue
            if ch == curses.KEY_MOUSE:
                for cy, cx, state in urpanel.drain_mouse():
                    if app.pending is not None or app.confirm is not None:
                        if state & (urpanel.MOUSE_LEFT_DOWN | urpanel.MOUSE_RIGHT_DOWN):
                            app.pending = app.pending_guard = app.confirm = None
                            app.say('Cancelled')
                        continue
                    on_mouse(stdscr, app, cy, cx, state)
                continue
            app.mouse_drag = None

            if app.pending is not None:
                spec, value, deadline = app.pending
                app.pending = None
                if ch == ord('y'):
                    if time.time() < deadline:
                        before = app.status
                        app.write(spec, value, confirmed=True)
                        if app.status == before:
                            app.say('sent %s -> %d' % (app.name_of(spec), value))
                    else:
                        app.say('Timed out')
                    continue
                app.say('Cancelled')
            elif app.confirm is not None:
                question, callback, deadline = app.confirm
                app.confirm = None
                if ch == ord('y'):
                    if time.time() < deadline:
                        callback()
                    else:
                        app.say('Timed out')
                    continue
                app.say('Cancelled')

            held = app.held is not None

            if ch == ESC:
                app.release(send=False)
            elif ch in ENTER:
                if held:
                    app.release(send=True)
                elif app.here()[0] == SWEET_NAME:
                    sweet_pick(stdscr, app)
                    app.repaint = True
                else:
                    app.grab()
            elif ch == ord('q') and not held:
                return
            elif ch in (curses.KEY_RIGHT, ord('l')):
                app.turn(1) if held else app.step(1, 0)
            elif ch in (curses.KEY_LEFT, ord('h')):
                app.turn(-1) if held else app.step(-1, 0)
            elif ch in (curses.KEY_DOWN, ord('j')):
                app.turn(-1) if held else app.step(0, 1)
            elif ch in (curses.KEY_UP, ord('k')):
                app.turn(1) if held else app.step(0, -1)
            elif ch == ord('L'):
                app.turn(COARSE)
            elif ch == ord('H'):
                app.turn(-COARSE)
            elif ch == curses.KEY_NPAGE:
                app.move_list(10)
            elif ch == curses.KEY_PPAGE:
                app.move_list(-10)
            elif ch == curses.KEY_HOME:
                app.move_list(-len(app.names))
            elif ch == curses.KEY_END:
                app.move_list(len(app.names))
            elif ch in (ord('d'), ord('n'), ord('x')):
                app.special({'d': P_DEF, 'n': P_MIN, 'x': P_MAX}[chr(ch)])
            elif ch == ord('u'):
                app.revert_one()
            elif ch == ord('U'):
                app.revert_unit()
            elif ch == ord(']'):
                app.open_input(1)
            elif ch == ord('['):
                app.open_input(-1)
            elif ch == ord('}'):
                app.open_snapshot(1)
            elif ch == ord('{'):
                app.open_snapshot(-1)
            elif app.morphing() and not held and ord('1') <= ch <= ord('9'):
                app.open_context('morphing', app.input_idx, ch - ord('1'))
            elif app.morphing() and not held and ch == ord('w'):
                inp = app.input_idx
                res = app.save_active_user_preset(inp)
                if res is not None:
                    app.say('Saved user preset %s %s' % res)
                else:
                    try:
                        body = app.current_morph_body(inp)
                    except (TimeoutError, ValueError, *urproto.MIDI_ERRORS) as exc:
                        app.say('could not read snapshots: %s' % exc)
                    else:
                        _create_preset_flow(stdscr, app, inp, body)
            elif ch in (ord('\t'), curses.KEY_BTAB, ord('m')):
                if held:
                    app.say('Release control first (enter/esc)')
                else:
                    open_navigation(stdscr, app)
            elif ch == ord('v'):
                app.view = 'table' if app.view == 'panel' else 'panel'
                app.repaint = True
                app.top = 0
            elif ch == ord('r'):
                app.refresh()
            elif ch == ord('N'):
                app.show_notes = not app.show_notes
            elif ch == ord('?'):
                show_help(stdscr)
                app.repaint = True
            elif ch == ord('='):
                name, spec = app.here()
                if spec is not None:
                    raw = urpanel.prompt(stdscr, '%s =' % name)
                    if raw is not None:
                        try:
                            value = int(raw)
                        except ValueError:
                            if raw:
                                app.say('not a number: %r' % raw)
                        else:
                            if held:
                                app.turn_to(value)
                            else:
                                app.write(spec, value)
                    app.repaint = True
            elif ch == ord('/'):
                raw = urpanel.prompt(stdscr, 'search:')
                app.repaint = True
                term = (raw or '').lower()
                if term:
                    names = app.names
                    start = names.index(app.cursor) + 1 \
                        if app.cursor in names else 0
                    order = list(range(start, len(names))) + list(range(start))
                    for i in order:
                        if term in names[i].lower():
                            app.cursor = names[i]
                            break
                    else:
                        app.say('no parameter matching %r' % term)
            elif ch == ord('s'):
                raw = urpanel.prompt(stdscr, 'save snapshot to:')
                app.repaint = True
                if raw is not None:
                    path = raw or 'snapshot.json'
                    try:
                        app.say('wrote %d values to %s'
                                % (urengine.save_snapshot(app, path), path))
                    except OSError as exc:
                        app.say('could not write %s: %s' % (path, exc))
            elif ch == curses.KEY_RESIZE:
                app.repaint = True
    finally:
        urpanel.disable_mouse()
        try:
            curses.curs_set(1)
        except curses.error:
            pass


def main():
    parser = argparse.ArgumentParser(
        description='FX editor for the UR-C')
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
                        help='do not touch the hardware; run against an '
                             'in-memory model of the device')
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
    if args.offline:
        backend = OfflineBackend(model)
        defaults = {}
        for name, unit in units.items():
            span = CHANNELS * SNAPSHOTS if name == 'morphing' else CHANNELS
            for _, spec in unit_params(unit):
                if spec[P_DEF] is not None:
                    for channel in range(span):
                        defaults[(channel, spec[P_NUM])] = spec[P_DEF]
        backend.seed_defaults(defaults)

    app = App(backend, model, units)
    try:
        curses.wrapper(run, app)
    except KeyboardInterrupt:
        pass
    finally:
        app.close()


if __name__ == '__main__':
    main()
