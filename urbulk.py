#!/usr/bin/env python3
"""Bulk SysEx read and write for the Steinberg UR-C series.

Handles F_MorphingTable bulk transfers for reading and writing Sweet Spot Data presets
(Morphing snapshots).

Frame structure:
    F0 43 0n 3E cc cc 14 <sub-header> <packed payload> ck F7
    N = (cc_hi << 7) | cc_lo, counted from index 7; total length N + 9
    checksum: (sum(frame[7:7+N]) + ck) % 128 == 0
"""
import json, os, struct, tempfile, time

REQUEST = [0xF0, 0x43, 0x20, 0x3E, 0x14, 0x01, 0x02, 0x02,
           0x00, 0x00, 0x00, 0x00, 0x02, 0xF7]
SUBHDR_WRITE = [0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x02]
REPLY_DATA_AT = 15          # dev->host sub-header is one byte longer
MAGIC = 10204


def depack(data):
    """7-bit payload -> bytes.  Groups of eight, [d0..d6][msb], msb bit 6-j."""
    out = bytearray()
    for i in range(0, len(data), 8):
        g = data[i:i + 8]
        if len(g) == 8:
            for j, d in enumerate(g[:7]):
                out.append(d | (((g[7] >> (6 - j)) & 1) << 7))
        else:
            out.extend(g)
    return bytes(out)


def pack(data):
    """bytes -> 7-bit payload.  Inverse of depack when len is a multiple of 7."""
    if len(data) % 7:
        raise ValueError('payload must be a multiple of 7 bytes')
    out = bytearray()
    for i in range(0, len(data), 7):
        msb = 0
        for j, b in enumerate(data[i:i + 7]):
            if b & 0x80:
                msb |= 1 << (6 - j)
            out.append(b & 0x7F)
        out.append(msb)
    return bytes(out)


def check_frame(f):
    """(N, payload_start) for a well-formed bulk frame, else raise."""
    if len(f) < 9 or f[0] != 0xF0 or f[1] != 0x43 or f[3] != 0x3E:
        raise ValueError('not a Yamaha bulk frame')
    N = (f[4] << 7) | f[5]
    if len(f) != N + 9:
        raise ValueError(f'length {len(f)} != N+9 ({N + 9})')
    if (sum(f[7:7 + N]) + f[7 + N]) % 128:
        raise ValueError('checksum mismatch')
    return N


def parse_payload(d):
    """Split a depacked payload into its two length-prefixed regions."""
    magic, index_len = struct.unpack_from('<II', d, 24)
    if magic != MAGIC:
        raise ValueError(f'unexpected magic {magic}')
    idx_end = 32 + index_len
    magic2, data_len = struct.unpack_from('<II', d, idx_end + 24)
    if magic2 != MAGIC:
        raise ValueError(f'unexpected second magic {magic2}')
    return dict(name=d[:16].rstrip(b'\0').decode(), index_len=index_len,
                idx_end=idx_end, data_len=data_len, data_start=idx_end + 32,
                pad=len(d) - (idx_end + 32 + data_len))


def reply_to_write(d, keep_index=88, drop_data=198):
    """Convert a device-to-host dump payload into a host-to-device write payload."""
    p = parse_payload(d)
    idx = d[32:32 + p['index_len']][:keep_index]
    data = d[p['data_start']:p['data_start'] + p['data_len']]
    data = data[:len(data) - drop_data]
    mid = d[p['idx_end']:p['idx_end'] + 24]
    out = bytearray(d[:24])
    out += struct.pack('<II', MAGIC, len(idx))
    out += idx
    out += mid
    out += struct.pack('<II', MAGIC, len(data))
    out += data
    out += b'\0' * 2
    return bytes(out)


def build_write(payload):
    body = SUBHDR_WRITE + list(pack(payload))
    N = len(body)
    return ([0xF0, 0x43, 0x00, 0x3E, (N >> 7) & 0x7F, N & 0x7F, 0x14]
            + body + [(-sum(body)) % 128, 0xF7])


def read_dump(midi_in, midi_out, timeout=4.0):
    """Ask for the morphing table and return its depacked payload."""
    while midi_in.get_message() is not None:
        pass
    midi_out.send_message(REQUEST)
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = midi_in.get_message()
        if m is None:
            time.sleep(0.002)
            continue
        f = m[0]
        if len(f) > 64 and f[1] == 0x43 and (f[2] & 0xF0) == 0x00:
            N = check_frame(f)
            return depack(bytes(f[REPLY_DATA_AT:7 + N]))
    raise TimeoutError('no bulk dump came back')


# The F_MorphingTable data region:
#     data+0                      six four-digit codes, 4 bytes each
#     data+24  + 256*channel      that channel's preset name, NUL-padded
#     data+1560                   the snapshot table, 1296 bytes
#
# The snapshot table is parameter-major: one slot per morphing parameter,
# containing each channel's 9 snapshot values back-to-back:
#     value(id, channel, snapshot)
#         = data + 1560 + SLOT_AT[id] + w*9*channel + w*snapshot
#     w = 2 for 16-bit parameters, 1 for 8-bit parameters
#     channel 0..5 (0 == Input 1)
#     snapshot 0..8 (the nine points interpolated by the MORPHING knob)
NAME_AT = 24
NAME_W = 256
BODY_AT = NAME_AT + NAME_W * 6      # 1560
N_SNAP = 9
N_BODY_CH = 6
MORPH_IDS = tuple(range(83, 100))
WIDE_IDS = frozenset((83, 84, 90, 93, 95, 98, 99))


def _width(pid):
    return 2 if pid in WIDE_IDS else 1


def _layout():
    at, slots = 0, {}
    for pid in MORPH_IDS:
        w = _width(pid)
        slots[pid] = at
        at += w * N_SNAP * N_BODY_CH
    return slots, at


SLOT_AT, TABLE_W = _layout()        # 1296
BODY_W = sum(_width(pid) * N_SNAP for pid in MORPH_IDS)     # 216


def body_windows(channel):
    """Return the 17 (offset, width) windows for one channel in MORPH_IDS order."""
    if not 0 <= channel < N_BODY_CH:
        raise ValueError('channel %d has no snapshot body (0..%d)'
                         % (channel, N_BODY_CH - 1))
    out = []
    for pid in MORPH_IDS:
        w = _width(pid) * N_SNAP
        out.append((BODY_AT + SLOT_AT[pid] + w * channel, w))
    return out


def body_values(body):
    """Parse one channel's 216-byte body into {(id, snapshot): value} for ids 83-99."""
    if len(body) != BODY_W:
        raise ValueError('body must be %d bytes, not %d' % (BODY_W, len(body)))
    out, cut = {}, 0
    for pid in MORPH_IDS:
        w = _width(pid)
        for snap in range(N_SNAP):
            at = cut + w * snap
            out[(pid, snap)] = (body[at] if w == 1
                                else struct.unpack_from('<H', body, at)[0])
        cut += w * N_SNAP
    return out


def morphing_record(d):
    """Extract the six per-channel preset codes and preset names."""
    p = parse_payload(d)
    s = p['data_start']
    codes = [d[s + 4 * i: s + 4 * i + 4].decode() for i in range(6)]
    names = [d[s + NAME_AT + NAME_W * i:
               s + NAME_AT + NAME_W * i + NAME_W].split(b'\0')[0].decode('latin1')
             for i in range(6)]
    return codes, names


def morphing_body(d, channel):
    """Extract one channel's 216-byte snapshot body across its 17 strided windows."""
    p = parse_payload(d)
    s = p['data_start']
    return b''.join(bytes(d[s + at: s + at + w])
                    for at, w in body_windows(channel))


def set_morphing_preset(d, channel, code, name, body=None):
    """Return a copy of a dump payload with one channel's preset updated."""
    if len(code) != 4 or not code.isdigit():
        raise ValueError('code must be four digits')
    raw = name.encode('latin1')
    if len(raw) > NAME_W:
        raise ValueError('name must fit the %d-byte field' % NAME_W)
    if body is not None and len(body) != BODY_W:
        raise ValueError('body must be %d bytes, not %d' % (BODY_W, len(body)))
    if body is not None and not 0 <= channel < N_BODY_CH:
        raise ValueError('channel %d has no snapshot body' % channel)
    p = parse_payload(d)
    s = p['data_start']
    out = bytearray(d)
    out[s + 4 * channel: s + 4 * channel + 4] = code.encode()
    at = s + NAME_AT + NAME_W * channel
    out[at: at + NAME_W] = raw.ljust(NAME_W, b'\0')
    if body is not None:
        cut = 0
        for at, w in body_windows(channel):
            out[s + at: s + at + w] = body[cut:cut + w]
            cut += w
    return bytes(out)


# ------------------------------------------------ through a urproto.UR22C


def request_dump(ur, timeout=4.0):
    """Ask a urproto.UR22C for the morphing table; return its payload."""
    ur.received_bulk = None
    ur.received_bulk_event.clear()
    if hasattr(ur, '_send'):
        ur._send(REQUEST)
    else:
        ur.midi_out.send_message(REQUEST)
    if not ur.received_bulk_event.wait(timeout):
        raise TimeoutError('no bulk dump came back')
    f = ur.received_bulk
    N = check_frame(f)
    return depack(bytes(f[REPLY_DATA_AT:7 + N]))


def send_table(ur, payload):
    """Send a dev->host payload back as a write and return the frame length."""
    frame = build_write(reply_to_write(payload))
    if hasattr(ur, '_send'):
        ur._send(frame)
    else:
        ur.midi_out.send_message(frame)
    return len(frame)


# ------------------------------------------------------- Sweet Spot Data
#
# 34 factory Morphing presets (codes 0001..0034 across 9 banks:
# Generic, AK, MZ, MR, SH, OK, IO, TK, ZK). Sorted by 4-digit code.

SWEETSPOT = {
    '0001': '01 Basic',              '0018': '12 SH Drums',
    '0002': '02 Color',              '0019': '13 SH Master',
    '0003': '03 Tone',               '0020': '14 OK Master - Vocal',
    '0004': '04 Sweep - Boost',      '0021': '15 OK Master - Bass',
    '0005': '05 Sweep - Cut',        '0022': '16 OK Master - Vigour',
    '0006': '06 Lo Cut',             '0023': '17 OK Master - TV',
    '0007': '01 AK Bass',            '0024': '18 IO Vocal',
    '0008': '02 AK Drums',           '0025': '19 IO A.Guitar',
    '0009': '03 AK Master',          '0026': '20 IO Drums',
    '0010': '04 MZ A.Guitar',        '0027': '21 TK Notch - Resonation',
    '0011': '05 MZ Kick',            '0028': '22 TK Programmed Kick',
    '0012': '06 MZ Snare',           '0029': '23 TK Pumping',
    '0013': '07 MZ Master',          '0030': '24 ZK Vocal',
    '0014': '08 MR Vocal',           '0031': '25 ZK Bass',
    '0015': '09 MR Drums',           '0032': '26 ZK Drums',
    '0016': '10 MR Master',          '0033': '27 ZK Master',
    '0017': '11 SH Piano',           '0034': '28 ZK Filter',
}


def presets():
    """[(code, name)] in the device's own order."""
    return sorted(SWEETSPOT.items())


# 216-byte preset parameter snapshots for the 34 factory presets.
SWEETSPOT_BODY = {
    '0001': bytes.fromhex(
        'b800a5009300b500d700c800b90087005f009f00aa00b50087005a0053004c00'
        '76007e001e2d3c4956493c5860010101010100000102646464645a6464646446'
        '465e4038405046401e3247454432204b778500cd00040187002b008a00ea00fe'
        '0012010c0c0c0c0c0c0c0c0c707471767071737476b40097006400ae000401ea'
        '00b400e6001d01483547434450606b6fb400d2000d01bb0069009e00a000bf00'
        'd2000c0e10101310101010201e1c1e1f20241e0bb40098005900a300f500fa00'
        'fc00d0009000b400b400b400b400b400b400b400b400b400'
    ),  # 01 Basic
    '0002': bytes.fromhex(
        'af00f500b700d900ea00d200ba0079003900a80063009c00c200e900be009400'
        '830073003c285645344556677800000101010102020264646464645e58514a4a'
        '40383e4442404346242444516d6966594c550055002b009200de00c100890063'
        '003d000c0c0c1116110c0f13707370737774727374b400c6000e010101f400dc'
        '00c500db00f100482d3a58736e66563eb400d100d000ea000401ed00d600d300'
        'd0001413101113110f0d0c20081c1c1c1004101cb4009700ea00b10078008700'
        '9700b500d400b400b4009c00ab00b400b400b400a9009e00'
    ),  # 02 Color
    '0003': bytes.fromhex(
        'a800a800a800a800a800a800a800a800a800a700a700a700a700a700a700a700'
        'a700a700202224262824201c1801010101010101010152535556585b5e61643c'
        '3c3c3c3c37322d281e252c343c4e60666c000000000000000000000000000000'
        '0000000a0b0d0e1010101010707070707071727374b400b400b400b400b400ba'
        '00c100c700cd003234373d4453626a73df00d400c900be00b400bd00c700cf00'
        'd80010101010100f0e0d0c040a10161c16100a04ad00af00b100b200b400ad00'
        'a700a1009b009b00a100a800ae00b400b100ae00a900a500'
    ),  # 03 Tone
    '0004': bytes.fromhex(
        'ae00ae00ae00ae00ae00ae00ae00ae00ae009c009c009c009c009c009c009c00'
        '9c009c001e1e1e1e1e1e1e1e1e0000000000000000006464646464646464644c'
        '4c4c4c4c4c4c4c4c1d1d2d3a4854606c74b4000e010e010e010e010e010e010e'
        '010e01101010101010101010707070707070707070b400b400b400b400b400b4'
        '00b400b400b4001d1d2d3a4854606c74b400ee00ee00ee00ee00ee00ee00ee00'
        'ee000c0c0c0c0c0c0c0c0c1c1c1c1c1c1c1c1c1cb400b400b400b400b400b400'
        'b400b400b400b4009a009a009a009a009a009a009a009a00'
    ),  # 04 Sweep - Boost
    '0005': bytes.fromhex(
        'ae00ae00ae00ae00ae00ae00ae00ae00ae009c009c009c009c009c009c009c00'
        '9c009c001e1e1e1e1e1e1e1e1e0000000000000000006464646464646464644c'
        '4c4c4c4c4c4c4c4c1d1d2d3a4854606c74b4005a005a005a005a005a005a005a'
        '005a00101010101010101010707070707070707070b400b400b400b400b400b4'
        '00b400b400b4001d1d2d3a4854606c74b4007b007b007b007b007b007b007b00'
        '7b001010101010101010101c1c1c1c1c1c1c1c1cb400b400b400b400b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 05 Sweep - Cut
    '0006': bytes.fromhex(
        'ae00ae00b200ae00ab00a700a300a300a3009c009c009c009900970094009100'
        '910091001e1e1e1e1e1e1e1e1e01010101010101010164646464646464646464'
        '64646464646464641f1f606366696c6c6c480048001c011c011c011c011c011c'
        '011c0105050a0a0b0b0c0e10707070707070707070b400b400b400b400b400b4'
        '00b400b400b400313131313131313131b400b400b400af00aa00a4009f009000'
        '82001010101010101010100404101316181b1b1bb40000000000000000000000'
        '000000000000b400b400b400ba00c100c700cd00d600df00'
    ),  # 06 Lo Cut
    '0007': bytes.fromhex(
        '7f0085008c008c008c00ad00ce00ce00ce001800500088008800880092009c00'
        '9c009c005a4b3c3c3c3b3b3b3b01010101010101010143484d4d4d433939392f'
        '2a2626262a2f271f22222222222222222211000f000d000d000d000f00110011'
        '0011000c0c0c0c0c0c0c0c0c60697271705f4e4e4e0700340061008a00b400d4'
        '00f500fc00030155555655544638383868014b012e01f100b4008a0061004900'
        '3200090a0c0c0c0a09090904122020201f1e1e1e00005a00b400b400b400db00'
        '03011e013901b400b400b400b400b400b400b400b400b400'
    ),  # 01 AK Bass
    '0008': bytes.fromhex(
        '3b0068009600a300b000b900c200bf00bd005d006e007f009e00be009f008100'
        '820083002a333c3c3c3c3c2d1f0101020101010101016464646363564a423a54'
        '483c332b29283b4e222222222222222222560034001200110011000800000009'
        '0012000c0c0c0c0c0c0c0c0c6c6f73737373737373000000000000030006005d'
        '00b400b400b400555b62626262625a5236012401120111011001f900e300cb00'
        'b40009090909090909090905122020202020202061008a00b400b400b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 02 AK Drums
    '0009': bytes.fromhex(
        'e200b7008d00910096006700390039003900d9007f0025006500a50060001b00'
        '1b001b00282828323c3c3c5a780000010102020202024c5762595050505d6a54'
        '53524d484f56514c222222222222222222440044004400220000000000000000'
        '000000151515151515151515707070707070707070d400dd00e600e500e500dc'
        '00d400dd00e600545454575b5b5b5b5ba600a600a600a400a200a400a600a200'
        '9f00130e0a0e130e090909181818202920181818b400b900bf00b900b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 03 AK Master
    '0010': bytes.fromhex(
        'a000990092009d00a800a800a800a800a8009c005a0018001800180018001800'
        '180018003b3b3b42494949494901010101010101010170553a35303030303064'
        '64646464646464643c3c3c3c3c3c3c3c3cb400b400b400b400b400b400b400b4'
        '00b400141414141414141414707173717070707070d400d000cd00c000b400b4'
        '00b400b400b400545f6b4f343b43576bb400bf00ca00f5002001220124012a01'
        '3101141414283c3c3c3c3c1414141b23222222227700770077009d00c300c300'
        'c300d300e300b400b400b400b400b400b400b400b400b400'
    ),  # 04 MZ A.Guitar
    '0011': bytes.fromhex(
        '5c00a200e800e900ea00cb00ad00cc00ec001800180018001800180018001800'
        '180018007845132537404a2b0d010101000001020202703d0a11182e44392e64'
        '64646464320000003c3c3c200423434343b400b400b4005a0000005a00b400b4'
        '00b4001414140a00000000006d67614e3c3c3c475241006a00940051000e008a'
        '000601a1003d0054504c464044494643df00ae007e00c1000401820000007500'
        'ea001414141c2515051a2f1919191b1e252c231ae300e300e300d300c300fc00'
        '36010001ca00b400bd00c600c200be00b900b400dd000701'
    ),  # 05 MZ Kick
    '0012': bytes.fromhex(
        '98007e006400640064004f003b005100680046002f00180052008c0052001800'
        '180018004040405c7860494949010101010101020202546474563860886e542a'
        '2a2a2a2a2a2a2a2a3c3c3c3c3c3c3c3c3cb400b400b400b400b400b400b400b4'
        '00b400141414141414141414706e6c62595a5b544dc600e100fc00fc00fc00a4'
        '004c009700e3002c2c2c2c2c4c6d6863dc0094004c0061007700c0000a01ab00'
        '4c0020202020201e1d0e00141c242220202020207700b200ee0003011901ea00'
        'bb00b700b400ea00df00d400d800dc00c800b400e1000e01'
    ),  # 06 MZ Snare
    '0013': bytes.fromhex(
        'ae009a008600b900ec00ec00ec00a70062004e00330018001800180018001800'
        '41006b003b444e4e4e31142c440101010101010101019e8164462878c8844064'
        '64646464646464643c3c3c3c3c3c3c3f42b400b400b400b400b400b400b4005a'
        '000000141414141414141414747474767979795a3cee00df00d100d100d100d1'
        '00d10068000000413c373b3f49545a60a900a500a200a500a900c200dc006e00'
        '0000140e09090909090400202020202020202c38cd00c700c200c200c200c200'
        'c200d000df00b400b400b400b400b400bf00ca00af009400'
    ),  # 07 MZ Master
    '0014': bytes.fromhex(
        'e600cf00b800c400d000c700be009900750061004b00350029001e003a005600'
        '4b004100361d042648423c424802020201010102020264646464646464646437'
        '3737373737373737283644362828282828b4009c008500a000bb00af00a30094'
        '0085002c2116212c2c2c2c2c767676797c7a787a7cce00ce00ce00de00ef00e4'
        '00da00e400ef005c5c5c606464646566dd00dd00dd00e300ea00ed00f100f100'
        'f200171717171717171717101010141916131619b400b400b400a7009b00a300'
        'ab00a3009b00b400b400b400b400b400b400b400b400b400'
    ),  # 08 MR Vocal
    '0015': bytes.fromhex(
        'eb00d900c700ba00ad00980083006a0052003d00370031003100310035003900'
        '390039002426282828394a5560020202020202020202714d2929292929292919'
        '1d2222222c373a3d3c332a211919191a1cb400850056003700190021002a0039'
        '0048002c1a08080808080f17595959595959596068c100c100c100c100c100c1'
        '00c100be00bc004b4b4b4b4b4d4f5052c200c200c200c200c200c000be00bf00'
        'c100000000000000000000101010101012151515cd00cd00cd00cd00cd00d300'
        'd900d900d900b400b400b400b400b400b400b400b400b400'
    ),  # 09 MR Drums
    '0016': bytes.fromhex(
        'd000bd00ab00980086009f00b800d000e900590059005900590059004b003d00'
        '2e002000261f19120b12191f260101020202020201016464646464605d59552f'
        '2f2f2f2f2f2f2f2f232323232325282a2d8e008e008e008e008e008100750068'
        '005b002626262626211d1814767676767676767676bf00bf00bf00bf00bf00bf'
        '00bf00bf00bf005c5c5c5c5c5c5c5c5cc400c400c400c400c400c400c400c400'
        'c400202020202020202020191919191919191919d000d000d000d000d000d000'
        'd000d000d000b400b400b400b400b400b400b400b400b400'
    ),  # 10 MR Master
    '0017': bytes.fromhex(
        'ce00ce00ce00b00093008a008100790072002b002b002b002100180021002b00'
        '45006000141e28333e4d5c6a78000001010101010102746d665e564d44362830'
        '30303030384044483f3f3f3f3f3f3f3f3fb400b400b400b400b400b400b400b4'
        '00b4001f1f1f1f1f1f1f1f1f7b7977736f6f6f5f50d400d000cd00db00ea00dd'
        '00d100c600bb00756e6858493f353434d100d300d500e800fc00010107010701'
        '07013a2c1e1e1e1d1d0f012c2c2c2c2c2c2c241dc600cd00d400d400d400e100'
        'ee00b8008200b400b400b400b400b400b400b400b400b400'
    ),  # 11 SH Piano
    '0018': bytes.fromhex(
        'f200e600db00dc00dd00d100c500bb00b100180023002e003900440040003c00'
        '4000440029323c4146494d50530101010101010202026e5a464d5442302a241c'
        '2228221c28343d464848484848433f3f3fb400b400b400b400b400b400b400b4'
        '00b4001f1f1f1f1f1f1f1f1f73706d6a6767687078f800e000c900d900e900d7'
        '00c600b2009e005a4e423a3239403d3ab400d400f500f300f100f100f100eb00'
        'e6001a1b1c1916110c1014201e1d1e201e1c1c1cf100f100f100f100f100ed00'
        'ea00ef00f500b400b400b400b400b400b400b400b400b400'
    ),  # 12 SH Drums
    '0019': bytes.fromhex(
        'e500dd00d500c400b300b600b80079003b0020002000200027002e0037003f00'
        '2b00180015191d2d3c42475360010101010102020202745d4655645f5a5a5a64'
        '6464646466686c703f3f3f3f3f3f3f3f3fb400b400b400b400b400b400b400b4'
        '00b4001f1f1f1f1f1f1f1f1f7c7a78757272726a63df00d800d100d300d400c4'
        '00b40099007e00706c6861594e434241c600dc00f100ea00e300e900ee000001'
        '12013b31262625221e1915202020202020202020ca00d300dc00dc00dc00d500'
        'ce00ce00ce00b400b400b400b400b400b400b400b400b400'
    ),  # 13 SH Master
    '0020': bytes.fromhex(
        '93008f008b00860082007d007900740070008400840084008400840084008400'
        '840084001c1c1c1c1c1c1c1c1c01010101010101010164605d5956524f4b4821'
        '262c31373c42474c5e5e5e5e5e5e5e5e5edc00d300cb00c200ba00b100a900a0'
        '0098002c2c2c2c2c2c2c2c2c606060606060606060b400b400b400b400b400b4'
        '00b400b400b400505050505050505050b400b800bd00c100c600cb00d000d400'
        'd900000000000000000000202020202020202020b400b400b400b400b400b400'
        'b400b400b400b400b000ad00a900a500a1009d0099009500'
    ),  # 14 OK Master - Vocal
    '0021': bytes.fromhex(
        '79007c008000840088008b008f00920096004b00500056005b00610066006c00'
        '71007600000205070a0c0f1114000000000101020202645a51463c31271d1300'
        '0c192634414e5a671a1a1a1a1a1a1a1a1ab800b500b200ae00ab00a700a400a1'
        '009e00050505050505050505606060606060606060b400b400b400b400b400b4'
        '00b400b400b400585858585858585858b400b400b400b400b400b400b400b400'
        'b4000000000000000000001a1a1a1a1a1a1a1a1abe00c100c500c900cd00d100'
        'd500d800dc00b400b600b900bc00bf00c200c500c700ca00'
    ),  # 15 OK Master - Bass
    '0022': bytes.fromhex(
        '92008b0084007d00770070006a0063005c0055005c0063006900700076007d00'
        '83008a0020212324252628292a020202020202020202c8b098816b533c240d00'
        '1021303f4f5f6e7e3c3c3c3c3c3c3c3c3cb400b400b400b400b400b400b400b4'
        '00b4002c2c2c2c2c2c2c2c2c606060606060606060b400b600b800b900bb00bd'
        '00bf00c000c200585858585858585858b400b500b700b800b900ba00bc00bd00'
        'bf00000102020304050506202020202020202020b400b500b600b700b800b900'
        'ba00ba00bb00b400b500b700b800ba00bb00bd00be00c000'
    ),  # 16 OK Master - Vigour
    '0023': bytes.fromhex(
        'a600a400a200a100a0009c0099008e0084007600730070006f006e006a006600'
        '59004c0000020506070b0f1b2701010101010101010164646464646464646400'
        '050a0b0d141b30453c404445464b516172b400b400b400b400b400b400b400b4'
        '00b4002c2a28272724221a12606060606060606060b400b500b600b600b600b7'
        '00b900bd00c100585858585858585858b400b500b600b600b700b900bb00c000'
        'c600000000000000000000202020202020202020b400b400b400b400b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 17 OK Master - TV
    '0024': bytes.fromhex(
        '5f009600ce00c500bd007b0039005c0080004f00630077007d0084004e001800'
        '7100cb00484d523f2c3c4c37220202020100010201012824201d1b18162e465c'
        '544d525867765b41454a4f48424b554f49b40071002e007100b400cc00e400d4'
        '00c400151515191e23281e1567666565656565686cbf005f0000006300c600c6'
        '00c700c900cb0058534e3b282f37414b4a014e0152014a0143010b01d300bb00'
        'a300321d091624180d1b2a15263723101c29221c3a001d000000120025002500'
        '25006c00b400ad00ad00ad00b800c400b800ad00ad00ad00'
    ),  # 18 IO Vocal
    '0025': bytes.fromhex(
        '4a008800c7009b006f0061005300730094006f006d006c00670062009500c800'
        'c800c9004f4842362b38462a0e010102010100000000353f493f3536384a5d64'
        '64646464738273644052645b53595f4f40b400ef002a010401de00ad007c0098'
        '00b4001e13090400050a141e69696969696c6f6c69e600e600e600e600e60001'
        '011c010101e6004b4b4b40363739424baf00af00af00a4009a007c005e008600'
        'af002a2a2a2a2a2c2f2c2a1c1c1c1c1c2936291cb400b400b400b400b4005a00'
        '00005a00b400ad00aa00a700a700a700ad00b400bf00cb00'
    ),  # 19 IO A.Guitar
    '0026': bytes.fromhex(
        '6b0062005a009000c60088004b005a006a00610058004f00470040006d009b00'
        '810068002d231a31484a4c36210101010101010201012e3e4e4a46403a3d4154'
        '687c3e00387162533c3c3c454f3b273441b400b400b4008c0065009c00d400c4'
        '00b40014141414151d26221e686b6e69646464686dd100b1009200c700fc00fc'
        '00fc00dd00bf003636363d44444444443a013a013a011901f800f000e800ce00'
        'b4002727271300050b0b0b1c1e211e1c1c1c1f23fc00a20048007e00b400d800'
        'fc00f500ef0085009700aa00a3009c00910086009d00b400'
    ),  # 20 IO Drums
    '0027': bytes.fromhex(
        '3c007e00c100e2000401e200c1007e003c00bc00c500cf00d300d800d300cf00'
        'c500bc0078787878787878787800000001020101010264646464646464646464'
        '64646464646464647454342414243454740000000000005a00b4000e01680168'
        '0168013030301903193030306c5c4c5c6c5c4c5c6cb400b400b400b400b400b4'
        '00b400b400b4007454342414243454740000000000005a00b4000e0168016801'
        '6801303030303030303030483a2d3a483a2d3a48b400b400b400b400b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 21 TK Notch - Resonation
    '0028': bytes.fromhex(
        '39009e00040107010a01f000d700f9001b01180019001b006800b60067001800'
        '280039007576777778675667780000010000000000015946344250667d5c3b50'
        '371e252c37432100201c1817172f482f170000000000001e003c00aa0018013a'
        '015d01000001060c192713005b626a6a6a6e736e6ab40087005a008700b400b4'
        '00b400b400b4002c251e212436494848b400b400b400b400b400b400b400b400'
        'b40027313b37342414100c171717171817171b20b400aa00a000b400c800be00'
        'b400eb002201b400b400b400b400b400b400b400b400b400'
    ),  # 22 TK Programmed Kick
    '0029': bytes.fromhex(
        '0101e800cf00ab0088006d0053004600390079007c007f008800920091009100'
        '54001800786f666f7878787878000000000000000000726b6487aaaaaa8e7238'
        '4e6582a082645a5004182c4054606d747c680168016801680168016801680168'
        '0168010001030100040804006c6c6d686464646464b400b600b900b600b400b7'
        '00bb00bd00bf00484848484848484848c400c200c000ba00b400b400b400b400'
        'b400000000000000000000202020202020202020b400b400b400b400b400b400'
        'b400b400b400be00c300c800c800c800d400e000eb00f700'
    ),  # 23 TK Pumping
    '0030': bytes.fromhex(
        'dd008b003900390039003900390039003900a400a400a4005e0018003a005c00'
        '66007000785f465f785a3d240b0000010102020201006454445464584c515650'
        '5050463c363030303c4d5e42264a6e4e2eb400c600d800c600b4005a000000b4'
        '006801141b2322221b141b2261656a71786f676e75cd00dd00ed007600000077'
        '00ee00ec00ea003e3d3d4752463a4c5eb400bf00ca00fe0032010101d100d600'
        'dc001414141e2929291e14151f292d312f2d22179e00be00df00730007007e00'
        'f500fe000701b400b400b400b400b400b400a600b400b400'
    ),  # 24 ZK Vocal
    '0031': bytes.fromhex(
        '74007400740081008f0085007b0085008f00a400a400a40077004a008800c600'
        '88004a0078787864505254483c0000000001010101016464644b323232323264'
        '64646464646464643c3c3c475345374553b400b400b400d100ee002b0168012b'
        '01ee001414141414161916146666665c5252525252f500c1008d0083007a0097'
        '00b4005a0000003e39344d6666666666f100e600dc00a20069007b008d004800'
        '04001414140a00000000001c1c1c1d1e1e1e1e1ea200ab00b400bd00c600da00'
        'ee00ee00ee00b400b400b400b400b400b400b400b400b400'
    ),  # 25 ZK Bass
    '0032': bytes.fromhex(
        'dd00c800b300c800dd00da00d700d700d700a4008d0076006500550058005c00'
        '49003600001a35414e3c2b3d4f01010100000001010164646455464646321e64'
        '320018302a2424243c3c3c3025405c5c5cb400b400b400d800fc00bd007e007e'
        '007e001414140c040c1515157968585b5e6a77634fd800cf00c600c600c600b0'
        '009b00b900d8005850494b4d4f52463bbf00c900d400d600d800d600d400d400'
        'd400141414191f293333331b1b1b212720191919cd00cf00d100d100d100de00'
        'eb00f200f900b400b400b400b400b400b400b400b400b400'
    ),  # 26 ZK Drums
    '0033': bytes.fromhex(
        '8b00b400dd00dd00dd00a2006800500039008a0093009d008000630072008100'
        '4c00180015202b374352616c7702020202020202020264584c4c4c4c4c4c4c44'
        '3e38414a5764686c322d29292929292929b400b400b400ec0024012401240124'
        '012401141414141414141414727272727272727272e300e300e300e300e300e3'
        '00e300e300e300444444444444444444b400b400b400b400b400b400b400b400'
        'b4003a3a3a3a3a3a3a3a3a1e1f20202020202020d100e300f500f500f500f500'
        'f500f500f500b400be00c900ce00d400d400d400d400d400'
    ),  # 27 ZK Master
    '0034': bytes.fromhex(
        'dd00dd00dd00dd00dd00dd00dd00dd00dd001b001b001b001b001b001b001b00'
        '1b001b006464646464646464640202020202020202026464646464646464641c'
        '1c1c1c1c1c1c1c1c626262626262626262680168016801680168016801680168'
        '0168013c3c3c3c3c3c3c3c3c787878787878787878b400b400b400b400b400b4'
        '00b400b400b400262c323e4a545f687168016801680168016801680168016801'
        '68013a3a3a3a3a3a3a3a3a1c1c1c1c1c1c1c1c1cb400b400b400b400b400b400'
        'b400b400b400b400b400b400b400b400b400b400b400b400'
    ),  # 28 ZK Filter
}


def preset_body(code):
    """Return the factory snapshot body for a preset code, or None."""
    return SWEETSPOT_BODY.get(code)


def preset_index(code):
    """Return the index of a preset code in presets(), or None."""
    codes = [c for c, _ in presets()]
    return codes.index(code) if code in codes else None


# Neutral flat defaults for a blank user preset (ids 83..99).
BLANK_DEFAULTS = {
    83: 184,   # CompAttack      4.122ms
    84: 159,   # CompRelease     92.0ms
    85: 30,    # CompRatio       2.50
    86: 1,     # CompKnee        medium
    87: 100,   # CompThreshold   -19dB (nominal)
    88: 70,    # CompMakeup      +6.3dB (01 Basic snap 1)
    89: 30,    # CompSideChFreq  90.0Hz
    90: 180,   # CompSideChGain  0.0dB
    91: 12,    # CompSideChQ     1.00
    92: 112,   # EQHighFreq      10.0kHz
    93: 180,   # EQHighGain      0.0dB
    94: 71,    # EQMidFreq       1.00kHz
    95: 180,   # EQMidGain       0.0dB
    96: 12,    # EQMidQ          1.00
    97: 32,    # EQLowFreq       100.0Hz
    98: 180,   # EQLowGain       0.0dB
    99: 180,   # OutputLevel     0.0dB
}


def pack_body(values):
    """Pack {(id, snapshot): value} for ids 83..99 into a 216-byte snapshot body."""
    out = bytearray()
    for pid in MORPH_IDS:
        w = _width(pid)
        default = BLANK_DEFAULTS[pid]
        for snap in range(N_SNAP):
            val = values.get((pid, snap))
            if val is None:
                val = default
            if w == 1:
                out.append(max(0, min(255, int(val))))
            else:
                out += struct.pack('<H', max(0, min(65535, int(val))))
    return bytes(out)


def blank_body():
    """Return a clean 216-byte flat default snapshot body across all 9 snapshots."""
    return pack_body({})


# --------------------------------------------------- user Sweet Spot presets

USER_CODE_START = 1001
USER_NAME_MAX = 64


def config_path(filename):
    """Return local XDG config file path under ~/.config/ur22c-control/."""
    xdg = os.environ.get('XDG_CONFIG_HOME')
    base = xdg if xdg else os.path.expanduser('~/.config')
    return os.path.join(base, 'ur22c-control', filename)


def read_json_dict(path):
    """Read a JSON object from path; return {} if absent or unreadable."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json_file(path, payload):
    """Persist JSON via unique temp file, flush/fsync, and os.replace."""
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix='.tmp-', suffix='.json')
    try:
        try:
            fh = os.fdopen(fd, 'w', encoding='utf-8')
        except BaseException:
            os.close(fd)
            raise
        with fh:
            json.dump(payload, fh, indent=2)
            fh.write('\n')
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def user_presets_path():
    """Default XDG path for saved user Sweet Spot presets."""
    return config_path('sweetspot_presets.json')


def validate_preset_name(name):
    """Validate a user preset name for F_MorphingTable (ASCII/Latin-1)."""
    clean = (name or '').strip()
    if not clean:
        return None, 'preset name cannot be empty'
    if len(clean) > USER_NAME_MAX:
        return None, 'preset name must be at most %d characters' % USER_NAME_MAX
    try:
        raw = clean.encode('latin1')
    except UnicodeEncodeError:
        return None, 'preset name must use ASCII / Latin-1 characters'
    if len(raw) > NAME_W - 1:
        return None, 'preset name exceeds %d bytes' % (NAME_W - 1)
    return clean, None


def next_user_code(entries):
    """Allocate the next unused 4-digit preset code starting at 1001."""
    used = set(SWEETSPOT) | {e['code'] for e in entries if 'code' in e}
    for n in range(USER_CODE_START, 10000):
        code = '%04d' % n
        if code not in used:
            return code
    raise ValueError('no free 4-digit preset codes remaining')


def load_user_presets(path=None):
    """Load saved user presets from JSON; returns [] if absent or unreadable."""
    target = user_presets_path() if path is None else path
    if not target or not os.path.exists(target):
        return []
    try:
        with open(target, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []
    items = raw.get('presets', []) if isinstance(raw, dict) else []
    out = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get('code', '')).strip()
        name, err = validate_preset_name(item.get('name', ''))
        bhex = item.get('body_hex', '')
        if len(code) != 4 or not code.isdigit() or code in seen or err:
            continue
        try:
            body = bytes.fromhex(bhex)
        except (TypeError, ValueError):
            continue
        if len(body) != BODY_W:
            continue
        seen.add(code)
        out.append({'code': code, 'name': name, 'body': body})
    out.sort(key=lambda e: e['code'])
    return out


def save_user_presets(entries, path=None):
    """Persist user presets to JSON via temp file, fsync, and replace."""
    target = user_presets_path() if path is None else path
    if not target:
        return
    payload = {
        'version': 1,
        'presets': [
            {'code': e['code'], 'name': e['name'], 'body_hex': e['body'].hex()}
            for e in sorted(entries, key=lambda x: x['code'])
        ],
    }
    write_json_file(target, payload)
