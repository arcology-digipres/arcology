"""Convert Acorn 1st Word Plus documents into self-contained HTML or PDF."""

import argparse
import base64
import re
import sys
from collections.abc import Callable
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from .utils.text import decode_riscos_latin1

_HEADER = re.compile(rb'\x1f[0-9]{14}\r?\n')
_PICTURE = re.compile(rb'[0-9]{9}([\x20-\x7e\x80-\xff]+)')
_TOKENS = re.compile(
    rb'(?:^|(?<=[\x0c\r]))\x1f[^\r\n]*(?:\r?\n|\r|$)'  # format record
    rb'|\x1b\xc0.*?(?:\x1b\x00|\Z)'   # literal printer commands
    rb'|\x1b.?|\x18.{0,3}|\x0b.?|\r\n'  # controls with operands
    rb'|[\x20-\x7e\x80-\xff]+|.', re.MULTILINE | re.DOTALL,
)
_STYLE_TAGS = ('strong', 'span class="light"', 'em', 'u', 'sup', 'sub')
_WHITESPACE = {9: '\t', 10: '\n', 13: '\n', 25: '-', 28: ' ', 29: ' ', 30: ' '}
_STYLE_SHEET = """
@page { margin: 18mm }
body { margin: 2rem auto; max-width: 90ch; padding: 0 1rem; color: #171717; }
.text { white-space: pre-wrap; overflow-wrap: anywhere; font: 0.94rem/1.45 monospace; }
.light { font-weight: 300; }
header, footer { margin-block: 1rem; }
figure { margin: 1rem 0; break-inside: avoid; white-space: normal; }
figure img { max-width: 100%; max-height: 220mm; object-fit: contain; }
.page-break { border-top: 1px solid #bbb; margin-block: 1em; }
@media print {
    body { margin: 0; padding: 0; }
    .text { font-size: 9pt; line-height: 1.2; }
    .page-break { break-before: page; border: 0; margin: 0; }
}
"""


def _styled_text(raw: bytes, style: int) -> str:
    text = escape(decode_riscos_latin1(raw))
    for bit, tag in enumerate(_STYLE_TAGS):
        if style & (1 << bit):
            text = f'<{tag}>{text}</{tag.split()[0]}>'
    return text


def _render_text(raw: bytes, record: Callable[[bytes], str], warnings: set[str], *, html: bool) -> str:
    parts = []
    style = 0
    for match in _TOKENS.finditer(raw):
        token = match[0]
        code = token[0]
        if code == 31:
            parts.append(record(token.rstrip(b'\r\n')))
        elif code == 27:
            if len(token) == 2 and 0x80 <= token[1] <= 0xbf:
                style = token[1] & 0x3f
            elif token.startswith(b'\x1b\xc0'):
                warnings.add('Omitted literal printer commands.')
            else:
                warnings.add('Encountered an unknown or truncated escape sequence.')
        elif code == 24:
            if len(token) == 4:
                reference = f'[{token[3]}]'
                parts.append(f'<sup title="Footnote body unavailable">{reference}</sup>' if html else reference)
                warnings.add('Footnote references are shown. The note body format is unverified.')
            else:
                warnings.add('Encountered a truncated footnote reference.')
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
    return ''.join(parts)


def _document_content(
    data: bytes, *, html: bool, picture: Callable[[str, set[str]], str] | None = None,
) -> tuple[str, str, str, list[str]]:
    header = _HEADER.match(data)
    if not header:
        raise ValueError('The file does not begin with a recognised 1st Word Plus page setup record.')

    warnings: set[str] = set()
    margins: dict[int, str] = {}

    def unknown_record(record: bytes) -> str:
        warnings.add(f'Omitted unrecognised format record {record[1:2].hex() or "(empty)"}.')
        return ''

    def handle_record(record: bytes) -> str:
        tag = record[1:2]
        if tag in (b'1', b'2'):
            # The fields are delimited by US. A bare # is the page number field.
            fields = [field for field in record[2:].split(b'\x1f') if field.strip() not in (b'', b'#')]
            margins[int(tag)] = ' '.join(_render_text(field, unknown_record, warnings, html=html)
                                         for field in fields)
        elif tag == b'8':
            match = _PICTURE.fullmatch(record[2:])
            if not match:
                warnings.add('Encountered a picture record with an unknown layout.')
                return '<p>Unrecognised Sprite reference</p>' if html else ''
            if picture:
                return picture(decode_riscos_latin1(match[1]), warnings)
        elif tag not in (b'F', b'9'):
            return unknown_record(record)
        return ''

    body = _render_text(data[header.end():], handle_record, warnings, html=html)
    return margins.get(1, ''), body, margins.get(2, ''), sorted(warnings)


def convert_text(data: bytes) -> tuple[str, list[str]]:
    """Extract document text without opening any of its referenced files."""
    header, body, footer, warnings = _document_content(data, html=False)
    return '\n\n'.join(part.strip('\n') for part in (header, body, footer) if part.strip()), warnings


def convert_document(
    data: bytes, title: str, load_picture: Callable[[str], bytes | None] | None = None,
) -> tuple[str, list[str]]:
    """Render a recognised 1WPDoc and return HTML and conversion warnings."""
    def render_picture(name: str, warnings: set[str]) -> str:
        caption = escape(name)
        png = load_picture(name) if load_picture else None
        if png is None:
            warnings.add(f'Could not render referenced Sprite {name!r}.')
            return f'<p>Sprite unavailable: {caption}</p>'
        uri = base64.b64encode(png).decode('ascii')
        return (f'<figure><img src="data:image/png;base64,{uri}" alt="{caption}">'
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


def _find_sprite(reference: str, source: Path, root: Path) -> Path | None:
    # RISC OS uses dots for directory separators and ^ for the parent.
    # The root is an explicit boundary for reading companion files.
    components = reference.split('.')
    ascents = 0
    while components and components[0] == '^':
        components.pop(0)
        ascents += 1
    if any(not part or part in ('^', '$', '@') or any(c in part for c in '/\\:') for part in components):
        return None
    if not components:
        return None

    candidates = [source.parent]
    if ascents:
        if ascents > len(source.parent.relative_to(root).parts):
            return None
        candidates = [source.parents[ascents]]
    elif source.parent != root:
        # The release disc example names a sibling directory from the disc root.
        candidates.append(root)

    for base in candidates:
        for index, part in enumerate(components):
            is_leaf = index == len(components) - 1
            names = {part.casefold(), f'{part},ff9'.casefold()} if is_leaf else {part.casefold()}
            try:
                matches = [child for child in base.iterdir() if child.name.casefold() in names]
                if len(matches) != 1:
                    break
                base = matches[0].resolve()
                if not base.is_relative_to(root):
                    break
                if is_leaf and base.is_file():
                    return base
            except (OSError, RuntimeError):
                break
    return None


def _load_sprite(reference: str, source: Path, root: Path) -> bytes | None:
    path = _find_sprite(reference, source, root)
    if path is None:
        return None
    from .tools.images_acorn import convert_sprite

    with TemporaryDirectory(prefix='onewp-sprite-') as temp_dir:
        result = convert_sprite(path, Path(temp_dir), 'onewp')
        if result['success']:
            return result['sprites'][0]['path'].read_bytes()
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='Acorn 1st Word Plus document (&AF8)')
    parser.add_argument('output', type=Path, help='Output filename ending in .html or .pdf')
    parser.add_argument('--sprite-root', type=Path, help='Root of extracted disc for resolving Sprite references')
    args = parser.parse_args(argv)
    output_format = args.output.suffix.lower()
    if output_format not in ('.html', '.pdf'):
        parser.error('output must end in .html or .pdf')

    source = args.source.resolve()
    root = args.sprite_root.resolve() if args.sprite_root else source.parent
    if not root.is_dir() or not source.is_relative_to(root):
        parser.error('the Sprite root must be a directory containing the document')
    if source == args.output.resolve():
        parser.error('source and output must be different files')
    try:
        html, warnings = convert_document(
            source.read_bytes(), source.name,
            lambda reference: _load_sprite(reference, source, root),
        )
        if output_format == '.pdf':
            try:
                from weasyprint import HTML
            except ImportError as exc:
                raise ValueError('PDF output requires WeasyPrint.') from exc
            args.output.write_bytes(HTML(string=html).write_pdf())
        else:
            args.output.write_text(html, encoding='utf-8')
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
    for warning in warnings:
        print(f'Warning: {warning}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
