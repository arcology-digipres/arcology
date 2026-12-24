"""Parse Acorn 1st Word Plus and render text or self-contained HTML."""

import base64
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from html import escape
from pathlib import PurePosixPath
from .riscos_text import decode_riscos_latin1

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
_HEADER = re.compile(rb'\x1f[0-9]{14}\r?\n')
_PICTURE = re.compile(rb'([0-9]{4})([0-9]{5})([\x20-\x7e\x80-\xff]+)')
_RULER = re.compile(rb'\x1f9( {0,160}\[[^\]\r\n]{0,160}\])([0-3])([0-9])([1-9])')
# Epson FX-80 spacing, with double-width Elite for 1WP's Expanded setting.
_PITCHES = (('pica', 10), ('elite', 12), ('condensed', 17.16), ('expanded', 6))
_NOTE_REFERENCE = re.compile(rb'\x18[0-9]{2,4},([0-9]{1,3})\x18')
_NOTE_RECORD = re.compile(rb'\x1fN([0-9]{3}):[0-9]{12}')
_NOTE_FORMAT = re.compile(rb'\x1fF[0-9]([0-9])([0-9])([0-9]{4})')
_ADFS_PICTURE_PATH = re.compile(r'ADFS::([^.]+)\.\$\.(.+)', re.IGNORECASE)
_TOKENS = re.compile(
    # A record can follow a hard break or a two-byte conditional break.
    rb'(?:^|(?<=[\x0c\r])|(?<=\x0b.))\x1f[^\r\n]*(?:\r?\n|\r|$)'
    rb'|\x1b\xc0.*?(?:\x1b\x00|\Z)'   # literal printer commands
    rb'|' + _NOTE_REFERENCE.pattern +
    rb'|\x1b.?|\x18.{0,3}|\x0b.?|\r\n'  # controls with operands
    rb'|[\x20-\x7e\x80-\xff]+|.', re.MULTILINE | re.DOTALL,
)
_STYLE_TAGS = ('strong', 'span class="light"', 'em', 'u', 'sup', 'sub')
_WHITESPACE = {9: '\t', 10: '\n', 13: '\n', 25: '-', 28: ' ', 29: ' ', 30: ' '}
_STYLE_SHEET = """
@page { size: Letter; margin: 0.5in 0.25in; }
body { margin: 2rem auto; max-width: 90ch; padding: 0 1rem; color: #171717; }
.text { --onewp-leading: 1.45; white-space: pre-wrap; overflow-wrap: anywhere; font: 0.94rem/1.45 monospace; }
.ruler { line-height: calc(var(--onewp-leading) * var(--onewp-line-spacing)); }
.light { font-weight: 300; }
header, footer { margin-block: 1rem; }
.footnote { margin: 0.75em 0; break-inside: avoid; }
.footnote + .footnote, .footnote-separator + .footnote { margin-top: 0; }
.footnote-separator {
    border: 0;
    border-top: 1px solid currentColor;
    width: var(--onewp-note-rule);
    max-width: 100%;
    margin: calc(1em * var(--onewp-leading) * var(--onewp-note-above)) 0
        calc(1em * var(--onewp-leading) * var(--onewp-note-below));
    break-after: avoid;
}
figure { margin: 1rem 0; break-inside: avoid; white-space: normal; }
figure[data-sprite-column] { margin-left: min(calc(var(--onewp-sprite-column) * 1ch), 65%); }
figure img { max-width: 100%; max-height: 220mm; object-fit: contain; }
.page-break { border-top: 1px solid #bbb; margin-block: 1em; }
@media print {
    body { margin: 0; padding: 0; }
    .text {
        --onewp-leading: 1;
        font: 12pt/12pt "Corpus", "Nimbus Mono PS", "Liberation Mono", "DejaVu Sans Mono", monospace;
        font-variant-ligatures: none;
        letter-spacing: calc(0.1in - 1ch);
    }
    /* Allow sub-point font rounding at the last printable column. */
    .ruler { width: calc(100% + 0.25pt); }
    .ruler:not([data-pitch="pica"]) {
        width: calc((100% + 0.25pt) * var(--onewp-pitch-inverse));
        transform: scaleX(var(--onewp-pitch-scale));
        transform-origin: left top;
    }
    figure[data-sprite-column] { margin-left: min(calc(var(--onewp-sprite-column) * 0.1in), 65%); }
    .ruler:not([data-pitch="pica"]) figure img {
        max-width: calc(100% * var(--onewp-pitch-scale));
        transform: scaleX(var(--onewp-pitch-inverse));
        transform-origin: left top;
    }
    .page-break { break-before: page; border: 0; margin: 0; }
}
"""


@dataclass
class _Footnote:
    number: int
    tokens: list[bytes] = field(default_factory=list)


def _tokens(raw: bytes) -> Iterable[bytes]:
    return (match[0] for match in _TOKENS.finditer(raw))


def _collect_notes(raw: bytes, warnings: set[str]) -> tuple[list[bytes | _Footnote], set[int]]:
    parts: list[bytes | _Footnote] = []
    footnotes: set[int] = set()
    active = None
    for token in _tokens(raw):
        if token.startswith(b'\x1fN') and (match := _NOTE_RECORD.fullmatch(token.rstrip(b'\r\n'))):
            number = int(match[1])
            if number in footnotes:
                warnings.add(f'Duplicate footnote number {number}.')
            active = _Footnote(number)
            parts.append(active)
            footnotes.add(number)
        elif token.rstrip(b'\r\n') == b'\x1fE' and active is not None:
            active = None
        elif active is None:
            parts.append(token)
        elif token == b'\x0c':
            warnings.add('A footnote block reached a page break without a terminator.')
            active = None
            parts.append(token)
        else:
            active.tokens.append(token)
    if active is not None:
        warnings.add('The last footnote block has no terminator.')
    return parts, footnotes


def _styled_text(raw: bytes, style: int) -> str:
    text = escape(decode_riscos_latin1(raw))
    for bit, tag in enumerate(_STYLE_TAGS):
        if style & (1 << bit):
            text = f'<{tag}>{text}</{tag.split()[0]}>'
    return text


def _ruler_start(record: bytes) -> str:
    """Render the verified fields of a normal body ruler as HTML metadata."""
    match = _RULER.fullmatch(record)
    if not match:
        return ''
    scale, pitch_code, flags, spacing_code = match.groups()
    pitch, cpi = _PITCHES[int(pitch_code)]
    spacing = int(spacing_code)
    leader = 'dots' if b':' in scale else 'spaces'
    tabs = ','.join(str(col) for col, byte in enumerate(scale, 1) if byte == 0x7f)
    justify = {b'0': 'off', b'1': 'on'}.get(flags)
    justify_attr = f' data-justify="{justify}"' if justify else ''
    return (
        f'<div class="ruler" data-pitch="{pitch}" data-cpi="{cpi:g}" data-left-column="{scale.index(b"[") + 1}"'
        f' data-ruler-length="{len(scale)}" data-tab-stops="{tabs}" data-tab-leader="{leader}"'
        f' data-ruler-flags="{int(flags)}"{justify_attr} data-line-spacing="{spacing}"'
        f' style="--onewp-line-spacing: {spacing}; --onewp-pitch-scale: {10 / cpi:.9f};'
        f' --onewp-pitch-inverse: {cpi / 10:g}">'
    )


def _footnote_separator(record: bytes) -> str:
    match = _NOTE_FORMAT.fullmatch(record)
    if not match:
        return ''
    above, below, length = map(int, match.groups())
    if above == 0 or not 1 <= length <= 160:
        return ''
    return (f'<hr class="footnote-separator" style="--onewp-note-rule: {length}ch; '
            f'--onewp-note-above: {above}; --onewp-note-below: {below}">')


def _render_text(
    tokens: Iterable[bytes | _Footnote], record: Callable[[bytes], str], warnings: set[str],
    *, html: bool, footnotes: set[int], body_rulers: bool = False, note_separator: str = '',
) -> str:
    parts = []
    style = 0
    ruler_open = False
    in_notes = False
    rendered_notes = set()
    for token in tokens:
        if isinstance(token, _Footnote):
            content = _render_text(token.tokens, record, warnings, html=html, footnotes=footnotes).rstrip('\n')
            number = token.number
            if html:
                if not in_notes:
                    parts.append(note_separator)
                anchor = f' id="footnote-{number}"' if number not in rendered_notes else ''
                parts.append(f'<aside class="footnote"{anchor} role="doc-footnote">'
                             f'<strong>[{number}]</strong>{content}</aside>')
            else:
                parts.append(f'\n[{number}] {content.lstrip()}\n')
            rendered_notes.add(number)
            in_notes = True
            continue
        in_notes = False
        code = token[0]
        if code == 31:
            line = token.rstrip(b'\r\n')
            if body_rulers and line.startswith(b'\x1f9'):
                if ruler_open:
                    parts.append('</div>')
                ruler = _ruler_start(line)
                ruler_open = bool(ruler)
                parts.append(ruler)
            else:
                parts.append(record(line))
        elif code == 27:
            if len(token) == 2 and 0x80 <= token[1] <= 0xbf:
                style = token[1] & 0x3f
            elif token.startswith(b'\x1b\xc0'):
                warnings.add('Omitted literal printer commands.')
            else:
                warnings.add('Encountered an unknown or truncated escape sequence.')
        elif code == 24:
            native = _NOTE_REFERENCE.fullmatch(token)
            if native:
                number = int(native[1])
            elif len(token) == 4:
                number = token[3]
            else:
                warnings.add('Encountered a truncated footnote reference.')
                continue
            if number not in footnotes:
                warnings.add(f'Footnote {number} has no note body.')
                parts.append(f'<sup title="Footnote body unavailable">[{number}]</sup>' if html else f'[{number}]')
            elif html:
                parts.append(f'<sup><a href="#footnote-{number}" role="doc-noteref">[{number}]</a></sup>')
            else:
                parts.append(f'[{number}]')
        elif code == 12:
            parts.append('<div class="page-break"></div>' if html else '\n')
        elif code == 11:
            # A conditional break depends on the original printer and paper.
            parts.append('\n')
        elif code in _WHITESPACE:
            parts.append(_WHITESPACE[code])
        elif code >= 32 and code != 127:
            parts.append(_styled_text(token, style) if html else decode_riscos_latin1(token))
        elif code != 127:
            warnings.add(f'Omitted unrecognised control byte 0x{code:02x}.')
    if ruler_open:
        parts.append('</div>')
    return ''.join(parts)


def _document_content(
    data: bytes, *, html: bool, picture: Callable[[str, int, int, set[str]], str] | None = None,
) -> tuple[str, str, str, list[str]]:
    header = _HEADER.match(data)
    if not header:
        raise ValueError('The file does not begin with a recognised 1st Word Plus page setup record.')

    warnings: set[str] = set()
    margins: dict[int, str] = {}
    tokens, footnotes = _collect_notes(data[header.end():], warnings)
    note_separator = ''
    if html and footnotes:
        note_format = next(
            (token for token in tokens if isinstance(token, bytes) and token.startswith(b'\x1fF')), b'',
        )
        note_separator = _footnote_separator(note_format.rstrip(b'\r\n'))

    def unknown_record(record: bytes) -> str:
        warnings.add(f'Omitted unrecognised format record {record[1:2].hex() or "(empty)"}.')
        return ''

    def handle_record(record: bytes) -> str:
        tag = record[1:2]
        if tag in (b'1', b'2'):
            # The fields are delimited by US. A bare # is the page number field.
            fields = [field for field in record[2:].split(b'\x1f') if field.strip() not in (b'', b'#')]
            margins[int(tag)] = ' '.join(_render_text(_tokens(field), unknown_record, warnings,
                                                      html=html, footnotes=footnotes)
                                         for field in fields)
        elif tag == b'8':
            match = _PICTURE.fullmatch(record[2:])
            if not match:
                warnings.add('Encountered a picture record with an unknown layout.')
                return '<p>Unrecognised Sprite reference</p>' if html else ''
            if picture:
                return picture(decode_riscos_latin1(match[3]), int(match[1]), int(match[2]), warnings)
        elif tag not in (b'F', b'9', b'R'):
            return unknown_record(record)
        return ''

    body = _render_text(tokens, handle_record, warnings, html=html, footnotes=footnotes,
                        body_rulers=html, note_separator=note_separator)
    return margins.get(1, ''), body, margins.get(2, ''), sorted(warnings)


def convert_text(data: bytes) -> tuple[str, list[str]]:
    """Extract document text without opening any of its referenced files."""
    header, body, footer, warnings = _document_content(data, html=False)
    return '\n\n'.join(part.strip('\n') for part in (header, body, footer) if part.strip()), warnings


def convert_document(
    data: bytes, title: str, load_picture: Callable[[str, int], bytes | None] | None = None,
) -> tuple[str, list[str]]:
    """Render a recognised 1WPDoc and return HTML and conversion warnings."""
    def render_picture(name: str, column: int, origin: int, warnings: set[str]) -> str:
        caption = escape(name)
        png = load_picture(name, origin) if load_picture else None
        if png is None:
            warnings.add(f'Could not render referenced Sprite {name!r}.')
            return f'<p>Sprite unavailable: {caption}</p>'
        uri = base64.b64encode(png).decode('ascii')
        return (f'<figure data-sprite-column="{column}" style="--onewp-sprite-column: {column}">'
                f'<img src="data:image/png;base64,{uri}" alt="{caption}">'
                f'<figcaption>{caption}</figcaption></figure>')

    header, body, footer, warnings = _document_content(data, html=True, picture=render_picture)
    top = f'<header class="text">{header}</header>' if header else ''
    bottom = f'<footer class="text">{footer}</footer>' if footer else ''
    html = (
        f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)}</title><style>{_STYLE_SHEET}</style></head>'
        f'<body>{top}<main class="text">{body}</main>{bottom}</body></html>\n'
    )
    return html, warnings


def sprite_reference_paths(
    reference: str, document: PurePosixPath, *, origin: int | None = None, volume: str | None = None,
) -> tuple[PurePosixPath, ...]:
    """Resolve a RISC OS picture name within a disc or archive's logical root."""
    qualified = _ADFS_PICTURE_PATH.fullmatch(reference)
    if qualified:
        if not volume or qualified[1].casefold() != volume.casefold():
            return ()
        reference = qualified[2]
    components = reference.split('.')
    ascents = 0
    while ascents < len(components) and components[ascents] == '^':
        ascents += 1
    parts = components[ascents:]
    if not parts or any(not part or part in ('^', '$', '@') or any(c in part for c in '/\\:') for part in parts):
        return ()

    if qualified:
        return () if ascents else (PurePosixPath(*parts),)

    if ascents or origin in (1, 2, 3):
        # A recorded origin counts from the document pathname. The first
        # step removes the filename, so one means the current directory.
        steps_up = ascents if ascents else origin - 1
        if steps_up >= len(document.parts):
            return ()
        return (document.parents[steps_up].joinpath(*parts),)

    relative = document.parent.joinpath(*parts)
    if document.parent == PurePosixPath('.'):
        return (relative,)
    return relative, PurePosixPath(*parts)
