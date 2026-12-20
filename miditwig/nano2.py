# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""KORG nanoKONTROL2 MIDI Implementation rev. 1.00, 2010-12-14.
https://cdn.korg.com/us/support/download/files/aeb2862daf0cb7db826d8c62f51ec28d.txt
"""

# Sections 1-3 and 2-2: KORG ID, global channel, project, sub-ID and EOX.
def _header(ch):
    if type(ch) is not int or not 0 <= ch <= 15:
        raise ValueError("invalid MIDI channel")
    return bytes((0xf0, 0x42, 0x40 | ch, 0, 1, 0x13, 0))


def _valid(msg):
    return (isinstance(msg, bytes) and len(msg) >= 8 and msg[-1] == 0xf7
            and msg.startswith(_header(msg[2] & 15)))


def request(ch):
    return _header(ch) + b"\x1f\x10\x00\xf7"  # 3-1 (1)


def write(ch):
    return _header(ch) + b"\x1f\x11\x00\xf7"  # 3-1 (2)


# 3-1 (5): variable dump, extended length, two digits, 389 = function + 388.
_DUMP = b"\x7f\x7f\x02\x03\x05\x40"
_SIZE = 339  # Note 1, Table 1


def _scene(scene):
    if not isinstance(scene, bytes) or len(scene) != _SIZE:
        raise ValueError("expected a 339-byte scene")


def dump(ch, scene):
    _scene(scene)
    out = bytearray(_header(ch) + _DUMP)
    # Note 2: bit i of the prefix is the high bit of byte i.
    for i in range(0, _SIZE, 7):
        group = scene[i:i+7]
        out.append(sum((v >> 7) << j for j, v in enumerate(group)))
        out.extend(v & 127 for v in group)
    return bytes(out) + b"\xf7"


def decode(msg):
    if not _valid(msg) or msg[7:13] != _DUMP or len(msg) != 13 + 388 + 1:
        raise ValueError("invalid nanoKONTROL2 scene dump")
    data = msg[13:-1]
    if max(data) >= 128 or data[-4] >= 8:  # Note 1: only three trailing bytes
        raise ValueError("invalid scene packing")
    scene = bytearray()
    for i in range(0, len(data), 8):
        scene.extend(v | (((data[i] >> j) & 1) << 7) for j, v in enumerate(data[i+1:i+8]))
    return bytes(scene)


def led_external(scene):
    _scene(scene)
    # Table 1, Common parameters, byte 2: Internal 0, External 1.
    if scene[2] not in (0, 1):
        raise ValueError("invalid LED mode")
    return scene[:2] + b"\x01" + scene[3:]


def reply(msg, step=None):
    """3-1 (6)..(9): "ack" / "nak" for a load (step="load": 23/24) or write (step="write": 21/22), else None."""
    codes = {"load": {0x23: "ack", 0x24: "nak"}, "write": {0x21: "ack", 0x22: "nak"}}
    if _valid(msg) and len(msg) == 11 and msg[7] == 0x5f and msg[9] == 0:
        return (codes[step] if step else {**codes["load"], **codes["write"]}).get(msg[8])
    return None
