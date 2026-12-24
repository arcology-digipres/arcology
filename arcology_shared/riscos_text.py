"""Codec for the RISC OS Latin1 alphabet."""

# ---------------------------------------------------------------------------
# RISC OS Latin1 character set
# ---------------------------------------------------------------------------
#
# RISC OS Latin1 is the default 8-bit alphabet used on Acorn computers.  It
# agrees with ISO 8859-1 (and therefore Unicode) for bytes 0x00–0x7F (ASCII)
# and 0xA0–0xFF (Latin-1 Supplement).  The C1 range 0x80–0x9F diverges: where
# ISO 8859-1 defines control codes, RISC OS assigns printable characters.
#
# Notable entries:
#   0x81/0x82  Ŵŵ   — Welsh capital/small W with circumflex
#   0x85/0x86  Ŷŷ   — Welsh capital/small Y with circumflex
#   0x83  ◰ (U+25F0) — Window-resize icon; no direct Unicode equivalent, this
#                      is the nearest geometric approximation (Wikipedia)
#   0x84  🯀 (U+1FBC0) — Window-close icon; encoded in the Unicode "Symbols for
#                       Legacy Computing" block (added Unicode 13.0, 2020)
#   0x87  (U+E087)   — RISC OS "87 glyph" (subscript-8 superscript-7 ligature,
#                      not proposed for Unicode); mapped to a Private Use Area
#                      code point to preserve bijectivity
#   0x88–0x8B        — Scroll-bar bubble arrows; approximated with standard
#                      Unicode directional arrows
#
# The mapping is bijective: every code point in the table is distinct and lies
# outside both the ASCII range (U+0000–U+007F) and the Latin-1 Supplement
# (U+00A0–U+00FF), so no collision can arise between the three ranges.
#
# References:
#   https://en.wikipedia.org/wiki/RISC_OS_character_set
#   https://github.com/gerph/python-codecs-riscos

_RISCOS_C1: dict[int, str] = {
    0x80: '\u20ac',      # €   Euro Sign
    0x81: '\u0174',      # Ŵ   Latin Capital Letter W with Circumflex (Welsh)
    0x82: '\u0175',      # ŵ   Latin Small Letter W with Circumflex (Welsh)
    0x83: '\u25f0',      # ◰   White Square with Upper Left Quadrant (resize icon)
    0x84: '\U0001fbc0',  # 🯀  White Heavy Saltire with Rounded Corners (close icon)
    0x85: '\u0176',      # Ŷ   Latin Capital Letter Y with Circumflex (Welsh)
    0x86: '\u0177',      # ŷ   Latin Small Letter Y with Circumflex (Welsh)
    0x87: '\ue087',      # (PUA) RISC OS "87 glyph" — no Unicode equivalent
    0x88: '\u2190',      # ←   Leftwards Arrow (left scroll bubble)
    0x89: '\u2192',      # →   Rightwards Arrow (right scroll bubble)
    0x8a: '\u2191',      # ↑   Upwards Arrow (up scroll bubble)
    0x8b: '\u2193',      # ↓   Downwards Arrow (down scroll bubble)
    0x8c: '\u2026',      # …   Horizontal Ellipsis
    0x8d: '\u2122',      # ™   Trade Mark Sign
    0x8e: '\u2030',      # ‰   Per Mille Sign
    0x8f: '\u2022',      # •   Bullet
    0x90: '\u2018',      # '   Left Single Quotation Mark
    0x91: '\u2019',      # '   Right Single Quotation Mark
    0x92: '\u2039',      # ‹   Single Left-Pointing Angle Quotation Mark
    0x93: '\u203a',      # ›   Single Right-Pointing Angle Quotation Mark
    0x94: '\u201c',      # "   Left Double Quotation Mark
    0x95: '\u201d',      # "   Right Double Quotation Mark
    0x96: '\u201e',      # „   Double Low-9 Quotation Mark
    0x97: '\u2013',      # –   En Dash
    0x98: '\u2014',      # —   Em Dash
    0x99: '\u2212',      # −   Minus Sign (distinct from HYPHEN-MINUS U+002D)
    0x9a: '\u0152',      # Œ   Latin Capital Ligature OE
    0x9b: '\u0153',      # œ   Latin Small Ligature OE
    0x9c: '\u2020',      # †   Dagger
    0x9d: '\u2021',      # ‡   Double Dagger
    0x9e: '\ufb01',      # ﬁ   Latin Small Ligature FI
    0x9f: '\ufb02',      # ﬂ   Latin Small Ligature FL
}

# Inverse: Unicode character → RISC OS byte, for encoding back to RISC OS Latin1.
_RISCOS_C1_INVERSE: dict[str, int] = {v: k for k, v in _RISCOS_C1.items()}


def decode_riscos_latin1(data: bytes) -> str:
    """
    Decode a byte string using the RISC OS Latin1 character set.

    Bytes 0x00–0x7F and 0xA0–0xFF map to the same Unicode code point (identical
    to ISO 8859-1).  Bytes 0x80–0x9F are remapped via _RISCOS_C1.

    This function always succeeds: every possible byte value has a defined
    Unicode mapping.
    """
    chars = []
    for b in data:
        if b < 0x80 or b >= 0xa0:
            # ASCII range and Latin-1 Supplement: code point equals byte value
            chars.append(chr(b))
        else:
            chars.append(_RISCOS_C1[b])
    return ''.join(chars)


def encode_riscos_latin1(text: str) -> bytes:
    """
    Encode a Unicode string back to RISC OS Latin1 bytes.

    Raises UnicodeEncodeError for any character that has no representation in
    the RISC OS Latin1 character set.
    """
    result = bytearray()
    for i, ch in enumerate(text):
        cp = ord(ch)
        if cp < 0x80 or (0xa0 <= cp <= 0xff):
            result.append(cp)
        elif ch in _RISCOS_C1_INVERSE:
            result.append(_RISCOS_C1_INVERSE[ch])
        else:
            raise UnicodeEncodeError(
                'riscos-latin1', text, i, i + 1,
                f'character {ch!r} (U+{cp:04X}) is not representable in RISC OS Latin1'
            )
    return bytes(result)
