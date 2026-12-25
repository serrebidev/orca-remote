"""ASCII → US Computer Braille cell byte table.

NVDA Remote's `display` message carries raw braille cell bytes (one
per cell, each byte's low 8 bits encoding the 8 dots). The host has
the rendered braille TEXT (from braille.py via the braille_emitted
hook), so we need a text→cell mapping before we can send.

This table is the 8-dot North American Braille Computer Code (NABCC,
as in brltty's en-nabcc table) for printable ASCII 0x20..0x7e.
It's lossy for non-Latin scripts but legible for English, which
covers the practical Orca-host → NVDA-master use case. Anything
not in the table is mapped to an empty cell.

If the future calls for richer translation (UEB Grade 2, language
tables, Unicode braille block passthrough), a liblouis-backed
translator can replace this module without touching the wire layer.

Cell-byte dot encoding (X11 / Unicode braille / BRF agreement):
    bit 0 = dot 1, bit 1 = dot 2, bit 2 = dot 3,
    bit 3 = dot 4, bit 4 = dot 5, bit 5 = dot 6,
    bit 6 = dot 7, bit 7 = dot 8
"""

from __future__ import annotations


# Map of printable ASCII -> cell byte (dots). Sourced from the
# North American Braille Computer Code.
_ASCII_TO_CELL: dict[str, int] = {
    " ": 0x00,
    "!": 0x2e,  # dots 2346
    '"': 0x10,  # dots 5
    "#": 0x3c,  # dots 3456
    "$": 0x2b,  # dots 1246
    "%": 0x29,  # dots 146
    "&": 0x2f,  # dots 12346
    "'": 0x04,  # dots 3
    "(": 0x37,  # dots 12356
    ")": 0x3e,  # dots 23456
    "*": 0x21,  # dots 16
    "+": 0x2c,  # dots 346
    ",": 0x20,  # dots 6
    "-": 0x24,  # dots 36
    ".": 0x28,  # dots 46
    "/": 0x0c,  # dots 34
    "0": 0x34,  # dots 356
    "1": 0x02,  # dots 2
    "2": 0x06,  # dots 23
    "3": 0x12,  # dots 25
    "4": 0x32,  # dots 256
    "5": 0x22,  # dots 26
    "6": 0x16,  # dots 235
    "7": 0x36,  # dots 2356
    "8": 0x26,  # dots 236
    "9": 0x14,  # dots 35
    ":": 0x31,  # dots 156
    ";": 0x30,  # dots 56
    "<": 0x23,  # dots 126
    "=": 0x3f,  # dots 123456
    ">": 0x1c,  # dots 345
    "?": 0x39,  # dots 1456
    "@": 0x48,  # dots 47
    "A": 0x41,  # dots 17
    "B": 0x43,  # dots 127
    "C": 0x49,  # dots 147
    "D": 0x59,  # dots 1457
    "E": 0x51,  # dots 157
    "F": 0x4b,  # dots 1247
    "G": 0x5b,  # dots 12457
    "H": 0x53,  # dots 1257
    "I": 0x4a,  # dots 247
    "J": 0x5a,  # dots 2457
    "K": 0x45,  # dots 137
    "L": 0x47,  # dots 1237
    "M": 0x4d,  # dots 1347
    "N": 0x5d,  # dots 13457
    "O": 0x55,  # dots 1357
    "P": 0x4f,  # dots 12347
    "Q": 0x5f,  # dots 123457
    "R": 0x57,  # dots 12357
    "S": 0x4e,  # dots 2347
    "T": 0x5e,  # dots 23457
    "U": 0x65,  # dots 1367
    "V": 0x67,  # dots 12367
    "W": 0x7a,  # dots 24567
    "X": 0x6d,  # dots 13467
    "Y": 0x7d,  # dots 134567
    "Z": 0x75,  # dots 13567
    "[": 0x6a,  # dots 2467
    "\\": 0x73,  # dots 12567
    "]": 0x7b,  # dots 124567
    "^": 0x58,  # dots 457
    "_": 0x38,  # dots 456
    "`": 0x08,  # dots 4
    "a": 0x01,  # dots 1
    "b": 0x03,  # dots 12
    "c": 0x09,  # dots 14
    "d": 0x19,  # dots 145
    "e": 0x11,  # dots 15
    "f": 0x0b,  # dots 124
    "g": 0x1b,  # dots 1245
    "h": 0x13,  # dots 125
    "i": 0x0a,  # dots 24
    "j": 0x1a,  # dots 245
    "k": 0x05,  # dots 13
    "l": 0x07,  # dots 123
    "m": 0x0d,  # dots 134
    "n": 0x1d,  # dots 1345
    "o": 0x15,  # dots 135
    "p": 0x0f,  # dots 1234
    "q": 0x1f,  # dots 12345
    "r": 0x17,  # dots 1235
    "s": 0x0e,  # dots 234
    "t": 0x1e,  # dots 2345
    "u": 0x25,  # dots 136
    "v": 0x27,  # dots 1236
    "w": 0x3a,  # dots 2456
    "x": 0x2d,  # dots 1346
    "y": 0x3d,  # dots 13456
    "z": 0x35,  # dots 1356
    "{": 0x2a,  # dots 246
    "|": 0x33,  # dots 1256
    "}": 0x3b,  # dots 12456
    "~": 0x18,  # dots 45
}


def text_to_cells(text: str) -> list[int]:
    """Translate a text string to a list of braille cell bytes.

    Unicode braille block characters (U+2800..U+28FF) pass through
    as their low byte (which IS the dot pattern by the standard).
    Printable ASCII is looked up in the US computer braille table.
    Tab, newline, and anything else not in either set becomes an
    empty cell (0x00).
    """

    cells: list[int] = []
    for ch in text:
        code = ord(ch)
        if 0x2800 <= code <= 0x28ff:
            cells.append(code & 0xff)
        else:
            cells.append(_ASCII_TO_CELL.get(ch, 0x00))
    return cells
