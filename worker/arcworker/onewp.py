"""Convert Acorn 1st Word Plus documents into self-contained HTML or PDF."""

import argparse
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from arcology_shared.onewp import MAX_DOCUMENT_BYTES, convert_document, sprite_reference_paths


def _find_sprite(
    reference: str, source: Path, root: Path, *, origin: int | None = None, volume: str | None = None,
) -> Path | None:
    document = PurePosixPath(source.relative_to(root).as_posix())
    for candidate in sprite_reference_paths(reference, document, origin=origin, volume=volume):
        base = root
        components = candidate.parts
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


def _load_sprite(reference: str, source: Path, root: Path, *, origin: int, volume: str | None) -> bytes | None:
    path = _find_sprite(reference, source, root, origin=origin, volume=volume)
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
    parser.add_argument('--sprite-volume', help='ADFS volume label to map to the Sprite root')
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
        with source.open('rb') as stream:
            data = stream.read(MAX_DOCUMENT_BYTES + 1)
        if len(data) > MAX_DOCUMENT_BYTES:
            raise ValueError('1st Word Plus document exceeds the conversion limit.')
        html, warnings = convert_document(
            data, source.name,
            lambda reference, origin: _load_sprite(reference, source, root, origin=origin, volume=args.sprite_volume),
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
