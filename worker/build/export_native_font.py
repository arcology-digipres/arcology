"""FontForge script for exporting an Acorn outline as OpenType."""

import sys
import fontforge
from arcology_shared.riscos_text import decode_riscos_latin1

source, destination, encoding = sys.argv[1:]
font = fontforge.open(source)
if encoding == 'latin1':
    for code in range(0x80, 0xa0):
        glyph_name = f'uni{code:04X}'
        unicode_char = decode_riscos_latin1(bytes((code,)))
        if glyph_name in font and ord(unicode_char) not in font:
            glyph = font[glyph_name]
            glyph.unicode = ord(unicode_char)
            glyph.glyphname = fontforge.nameFromUnicode(ord(unicode_char))
font.selection.all()
font.correctDirection()
font.generate(destination)
