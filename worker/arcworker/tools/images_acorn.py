"""
Acorn/RISC OS image conversion tools.

Provides wrappers for converting Acorn Sprite and Draw files to portable formats.
"""

import io
import json
import re
import traceback as _tb
from functools import cache
from itertools import count
from pathlib import Path
from arcology_shared.fontconfig import drawfile_face_family, drawfile_face_name
from ..config import log
from ..utils.text import decode_riscos_latin1
from .base import open_sector_reader, read_file_capped, tool_result


def _safe_sprite_name(name: str, index: int) -> str:
    """Return a filesystem-safe version of a sprite name."""
    safe = re.sub(r'[^\w\-]', '_', name)
    if not safe or safe.strip('_') == '':
        safe = f'sprite{index:02d}'
    return safe[:64]


def _sprite_to_pil_image(sprite: dict):
    """Convert one spritefile-library sprite dict into a PIL Image.

    Handles colour-mode conversion and non-square-pixel correction (e.g. Mode 13
    / Mode 15: xdpi=90, ydpi=45) so the result displays with the right aspect
    ratio.  Shared by :func:`convert_sprite` and
    :func:`convert_replay_poster_sprite`.  Importing PIL is the caller's job.
    """
    from PIL import Image

    img = Image.frombytes(
        sprite['mode'],
        (sprite['width'], sprite['height']),
        bytes(sprite['image']),
    )
    if img.mode not in ('RGB', 'RGBA'):
        img = img.convert('RGBA')

    # Correct non-square pixels.  Physical pixel size = 1/dpi inches; when X and
    # Y DPI differ the pixels are rectangular, so scale to make them square.
    xdpi = sprite.get('dpi x', 0)
    ydpi = sprite.get('dpi y', 0)
    if xdpi > 0 and ydpi > 0 and xdpi != ydpi:
        if xdpi > ydpi:
            # Y pixels are taller than wide — stretch height.
            new_h = round(img.height * xdpi / ydpi)
            img = img.resize((img.width, new_h), Image.NEAREST)
        else:
            # X pixels are wider than tall — stretch width.
            new_w = round(img.width * ydpi / xdpi)
            img = img.resize((new_w, img.height), Image.NEAREST)
    return img


def convert_replay_poster_sprite(
    data: bytes, sprite_offset: int, sprite_size: int, output_path: Path,
) -> dict:
    """Extract an Acorn Replay / ARMovie embedded poster sprite to a PNG.

    The poster is stored as a complete standard RISC OS spritefile (12-byte area
    header + one sprite) located at ``sprite_offset`` for ``sprite_size`` bytes
    within the ARMovie file — exactly the layout the ``spritefile`` library
    reads.  The first (only) sprite is rendered to ``output_path`` as PNG.

    Args:
        data: The full ARMovie file bytes.
        sprite_offset: Byte offset of the embedded spritefile (header line 19).
        sprite_size: Length in bytes of the embedded spritefile (header line 20).
        output_path: Destination ``.png`` path for the poster image.

    Returns:
        Standard tool-result dict: ``success`` and ``poster_path`` on success,
        ``error`` otherwise.  Never raises.
    """
    if not sprite_size or sprite_size <= 0 or sprite_offset is None or sprite_offset < 0:
        return tool_result(False, tool='spritefile', error='No embedded poster sprite', poster_path=None)
    if sprite_offset + sprite_size > len(data):
        return tool_result(
            False, tool='spritefile',
            error=f'Poster sprite extent ({sprite_offset}+{sprite_size}) exceeds file size ({len(data)})',
            poster_path=None,
        )

    try:
        import spritefile
        from PIL import Image  # noqa: F401  (ensures the dependency is present)
    except ImportError as e:
        return tool_result(False, tool='spritefile', error=f'Missing dependency: {e}', poster_path=None)

    blob = data[sprite_offset:sprite_offset + sprite_size]

    try:
        with io.BytesIO(blob) as fh:
            sf = spritefile.spritefile(file=fh)
        for w in getattr(sf, 'warnings', []):
            log.warning('spritefile warning in Replay poster: %s', w)
        sprite_list = list(sf.sprites.items())
    except Exception as e:
        log.warning('Failed to read Replay poster sprite: %s\n%s', e, _tb.format_exc().rstrip())
        return tool_result(False, tool='spritefile', error=f'Failed to read poster sprite: {e}', poster_path=None)

    if not sprite_list:
        return tool_result(False, tool='spritefile', error='Poster spritefile contained no sprites', poster_path=None)

    _name, sprite = sprite_list[0]
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        img = _sprite_to_pil_image(sprite)
        img.save(str(output_path), 'PNG')
    except Exception as e:
        log.warning('Failed to convert Replay poster sprite: %s', e)
        return tool_result(False, tool='spritefile', error=f'Failed to convert poster sprite: {e}', poster_path=None)

    return tool_result(True, tool='spritefile', poster_path=str(output_path))


def convert_sprite(input_path: Path, output_dir: Path, analysis_uuid: str) -> dict:
    """
    Convert an Acorn Sprite file to PNG images using the spritefile library.

    Args:
        input_path: Path to the .spr sprite file
        output_dir: Directory to write output PNGs into
        analysis_uuid: UUID string used to prefix output filenames

    Returns:
        Dict with keys:
            success (bool)
            sprites (list of {'name': str, 'path': Path})
            error (str | None)
    """
    try:
        import spritefile
        from PIL import Image  # noqa: F401  (ensures the dependency is present)
    except ImportError as e:
        return tool_result(
            False, tool='spritefile', error=f'Missing dependency: {e}', sprites=[],
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    sprites = []
    error = None

    try:
        raw = read_file_capped(input_path)
    except OSError as e:
        # Includes FileTooLargeError: a sprite file is small, so refuse to slurp
        # an over-size (corrupt/hostile) file into RAM.
        return tool_result(False, tool='spritefile', error=f'Cannot read file: {e}', sprites=[])

    try:
        with io.BytesIO(raw) as fh:
            sf = spritefile.spritefile(file=fh)
        lib_warnings = list(getattr(sf, 'warnings', []))
        for w in lib_warnings:
            log.warning('spritefile warning in %s: %s', input_path.name, w)
        sprite_list = list(sf.sprites.items())  # [(name, sprite_dict), ...]
    except Exception as e:
        log.warning('Failed to open sprite file: %s\n%s', e, _tb.format_exc().rstrip())
        return tool_result(
            False, tool='spritefile',
            error=f'Failed to open sprite file: {e}', sprites=[], warnings=[],
        )

    if not sprite_list:
        return tool_result(
            False, tool='spritefile', error='No sprites found in file', sprites=[], warnings=lib_warnings,
        )

    for idx, (name, sprite) in enumerate(sprite_list):
        try:
            name = name or f'sprite{idx:02d}'
            safe_name = _safe_sprite_name(name, idx)
            out_filename = f'{analysis_uuid}_{idx:02d}_{safe_name}.png'
            out_path = output_dir / out_filename

            img = _sprite_to_pil_image(sprite)
            img.save(str(out_path), 'PNG')

            sprites.append({'name': name, 'path': out_path})
            log.debug(f'Saved sprite "{name}" → {out_path}')
        except Exception as e:
            log.warning(f'Failed to convert sprite {idx} ("{name}"): {e}')
            error = str(e)

    success = len(sprites) > 0
    return tool_result(
        success,
        tool='spritefile',
        error=(error if not success else None),
        sprites=sprites,
        warnings=lib_warnings,
    )


# DrawFile object type IDs (low byte; DrawPlus stores flags in high bits).
_DRAW_OBJ_FONT_TABLE = 0
_DRAW_OBJ_TEXT = 1
_DRAW_OBJ_GROUP = 6
_DRAW_OBJ_TAGGED = 7
_DRAW_OBJ_TEXT_AREA = 9
_DRAW_OBJ_TRANSFORMED_TEXT = 12
_DRAW_MAX_DEPTH = 32
_DRAW_MAX_OBJECTS = 200_000
_DRAW_FONT_TABLE_CAP = 65536


def _draw_bytes(buf, start: int, end: int) -> bytes:
    """Return bytes from *buf* bounded to [start, end), as a real bytes object."""
    end = min(end, len(buf))
    if start >= end:
        return b''
    chunk = buf[start:end]
    return chunk if isinstance(chunk, bytes) else bytes(chunk)


def _draw_u32(buf, offset: int, end: int) -> int | None:
    if offset < 0 or offset + 4 > end:
        return None
    raw = _draw_bytes(buf, offset, offset + 4)
    if len(raw) < 4:
        return None
    return int.from_bytes(raw, 'little')


class DrawFontScanError(OSError):
    """A Draw font inventory could not visit the whole document."""


class DrawFontScanLimitError(DrawFontScanError):
    """A Draw font inventory exhausted a resource limit."""


def _walk_drawfile_objects(buf, start: int, end: int, *, exit_on_zero: bool,
                           object_counter, depth: int = 0):
    """Yield ``(position, type_id, size)`` for DrawFile objects in [start, end).

    Descends into Group, Tagged and Text-area children using the same child
    offsets drawfile-render uses.  Bounds-checked so corrupt/truncated files
    terminate cleanly rather than raising or scanning past an object.
    """
    if depth > _DRAW_MAX_DEPTH:
        raise DrawFontScanLimitError('nested DrawFile object limit reached')
    pos = start
    while pos + 8 <= end:
        header = _draw_bytes(buf, pos, pos + 8)
        if len(header) < 8:
            raise DrawFontScanError('truncated DrawFile object header')
        type_word = int.from_bytes(header[:4], 'little')
        type_id = type_word & 0xFF
        if type_id == 0 and exit_on_zero:
            return
        size = int.from_bytes(header[4:8], 'little')
        if size < 8 or pos + size > end:
            raise DrawFontScanError('invalid DrawFile object size')
        if next(object_counter) > _DRAW_MAX_OBJECTS:
            raise DrawFontScanLimitError('DrawFile object count limit reached')
        yield pos, type_id, size

        child_start = None
        child_end = pos + size
        if type_id in (_DRAW_OBJ_GROUP, _DRAW_OBJ_TAGGED, _DRAW_OBJ_TEXT_AREA):
            payload_start = pos + 24  # 8-byte header + 16-byte bbox
            if type_id == _DRAW_OBJ_GROUP:
                child_start = payload_start + 12  # 12-byte group name
            elif type_id == _DRAW_OBJ_TAGGED:
                child_start = payload_start + 4  # 4-byte tag id
                child_size = _draw_u32(buf, child_start + 4, child_end)
                if child_size is None or child_size < 8 or child_start + child_size > child_end:
                    raise DrawFontScanError('invalid tagged DrawFile object size')
                child_end = child_start + child_size
            else:
                child_start = payload_start
            if child_start < child_end:
                yield from _walk_drawfile_objects(
                    buf, child_start, child_end, exit_on_zero=True,
                    object_counter=object_counter, depth=depth + 1)
        pos += size
    if pos != end and any(_draw_bytes(buf, pos, end)):
        raise DrawFontScanError('truncated DrawFile object')


def _parse_drawfile_font_table(buf, start: int, end: int,
                               font_table: dict[int, str]) -> None:
    payload_start = start + 8  # font tables have no bounding box
    payload_end = min(end, payload_start + _DRAW_FONT_TABLE_CAP)
    raw = _draw_bytes(buf, payload_start, payload_end)
    pos = 0
    while pos < len(raw):
        font_id = raw[pos]
        if font_id == 0:
            return
        pos += 1
        nul = raw.find(b'\x00', pos)
        if nul < 0:
            if payload_end < end:
                break
            raise DrawFontScanError('unterminated DrawFile font name')
        name = decode_riscos_latin1(raw[pos:nul]).strip()
        if name:
            font_table[font_id] = name
        pos = nul + 1
    if payload_end < end:
        raise DrawFontScanLimitError('DrawFile font table size limit reached')


def _drawfile_text_font_id(buf, pos: int, type_id: int, size: int) -> int | None:
    """Return the font-table ID referenced by a non-empty text object."""
    end = pos + size
    payload = pos + 24  # object header + bbox
    if type_id == _DRAW_OBJ_TEXT:
        font_offset = payload + 8
        text_offset = payload + 28
    elif type_id == _DRAW_OBJ_TRANSFORMED_TEXT:
        font_offset = payload + 36
        text_offset = payload + 56
    else:
        return None
    # Check the terminator without loading a potentially large text object
    # into memory or treating a truncated inventory as complete.
    visible = False
    while text_offset < end:
        chunk_end = min(end, text_offset + 4096)
        raw = _draw_bytes(buf, text_offset, chunk_end)
        text, terminator, _ = raw.partition(b'\x00')
        visible = visible or bool(text.strip())
        if terminator:
            return _draw_u32(buf, font_offset, end) if visible else None
        if not raw:
            break
        text_offset = chunk_end
    raise DrawFontScanError('unterminated DrawFile text object')


_DRAW_AREA_FONT_DEFINITION = re.compile(rb'[ \t]*([0-9]{1,2})[ \t]*([^\s/\\]+)')
_DRAW_AREA_DIGITS = b'0123456789'


def _draw_text_area_bytes(buf, start: int, end: int):
    """Yield the text bytes up to NUL, keeping only one chunk in memory."""
    while start < end:
        chunk_end = min(end, start + 4096)
        chunk = _draw_bytes(buf, start, chunk_end)
        text, terminator, _ = chunk.partition(b'\x00')
        yield from text
        if terminator:
            return
        if not chunk:
            break
        start = chunk_end
    raise DrawFontScanError('unterminated DrawFile text area')


def _draw_text_area_used_faces(stream) -> set[str]:
    """Track local Draw text-area font definitions and numeric font switches."""
    faces: dict[int, str] = {}
    active = None
    used: set[str] = set()
    byte = next(stream, None)
    while byte is not None:
        if byte != ord('\\'):
            if active and byte not in b' \t\n\r\v\f':
                used.add(active)
            byte = next(stream, None)
            continue

        command = next(stream, None)
        byte = next(stream, None)
        if command is None:
            break
        if command == ord('\\'):
            if active:
                used.add(active)
        elif command in _DRAW_AREA_DIGITS:
            number = command - ord('0')
            if byte is not None and byte in _DRAW_AREA_DIGITS:
                number = number * 10 + byte - ord('0')
                byte = next(stream, None)
            active = faces.get(number)
            if byte == ord('/'):
                byte = next(stream, None)
        elif command == ord(';'):
            # Comments end only at a newline, even if they contain slashes.
            while byte is not None and byte != ord('\n'):
                byte = next(stream, None)
        elif command == ord('A') or (command == ord('U') and byte == ord('.')):
            while byte is not None and byte in b' \t':
                byte = next(stream, None)
            if byte is not None:
                byte = next(stream, None)
            if byte == ord('/'):
                byte = next(stream, None)
        elif command == ord('V'):
            while byte is not None and byte in b' \t':
                byte = next(stream, None)
            if byte in (ord('-'), ord('+')):
                byte = next(stream, None)
            while byte is not None and byte in _DRAW_AREA_DIGITS:
                byte = next(stream, None)
            if byte == ord('.'):
                byte = next(stream, None)
                while byte is not None and byte in _DRAW_AREA_DIGITS:
                    byte = next(stream, None)
            if byte == ord('/'):
                byte = next(stream, None)
        elif command not in b'-\n':
            argument = bytearray()
            while byte is not None and byte not in b'/\n\\':
                if command == ord('F') and len(argument) < _DRAW_FONT_TABLE_CAP:
                    argument.append(byte)
                byte = next(stream, None)
            if command == ord('F'):
                definition = _DRAW_AREA_FONT_DEFINITION.match(argument)
                if definition:
                    faces[int(definition[1])] = decode_riscos_latin1(definition[2])
            if byte in (ord('/'), ord('\n')):
                byte = next(stream, None)
    return used


def _drawfile_text_area_fonts(buf, pos: int, size: int) -> set[str]:
    end = pos + size
    cursor = pos + 24
    # Text column objects precede a zero word and four more words of metadata.
    while _draw_u32(buf, cursor, end) == 10:
        column_size = _draw_u32(buf, cursor + 4, end)
        if column_size != 24:
            raise DrawFontScanError('invalid DrawFile text column size')
        cursor += column_size
    if _draw_u32(buf, cursor, end) != 0 or cursor + 20 > end:
        raise DrawFontScanError('truncated DrawFile text area')
    return _draw_text_area_used_faces(_draw_text_area_bytes(buf, cursor + 20, end))


def _drawfile_used_fonts_from_buffer(buf) -> list[str]:
    """Extract used font names from a DrawFile buffer (bytes or SectorReader)."""
    if len(buf) < 40 or _draw_bytes(buf, 0, 4) != b'Draw':
        return []
    font_table: dict[int, str] = {}
    used_ids: set[int] = set()
    names: set[str] = set()
    for pos, type_id, size in _walk_drawfile_objects(
            buf, 40, len(buf), exit_on_zero=False, object_counter=count(1)):
        if type_id == _DRAW_OBJ_FONT_TABLE:
            _parse_drawfile_font_table(buf, pos, pos + size, font_table)
        elif type_id in (_DRAW_OBJ_TEXT, _DRAW_OBJ_TRANSFORMED_TEXT):
            font_id = _drawfile_text_font_id(buf, pos, type_id, size)
            if font_id is not None:
                used_ids.add(font_id)
        elif type_id == _DRAW_OBJ_TEXT_AREA:
            names.update(_drawfile_text_area_fonts(buf, pos, size))
    names.update(font_table[fid] for fid in used_ids if fid in font_table)
    return sorted(names)


def drawfile_used_fonts(path: Path) -> list[str]:
    """Return the distinct font names used by text in a DrawFile.

    Uses bounded random-access reads (the file can carry large embedded sprite/
    JPEG objects). Structural truncation and read errors are reported so the
    caller can distinguish an incomplete scan.
    """
    try:
        with open_sector_reader(Path(path)) as buf:
            return _drawfile_used_fonts_from_buffer(buf)
    except (ValueError, IndexError):
        return []


@cache
def _mapped_drawfile_faces() -> frozenset[str]:
    # Read the verified scan inventory once per worker process. An absent
    # inventory leaves the renderer's normal family lookup available.
    try:
        path = Path('/etc/fonts/arcology-drawfile-faces.json')
        return frozenset(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError, TypeError):
        return frozenset()


def convert_draw(input_path: Path, output_dir: Path, analysis_uuid: str) -> dict:
    """
    Convert an Acorn Draw file to SVG using drawfile_render.

    The tool is installed as a plain script at /opt/drawfile_render/render_drawfile.py
    (not a pip package).  SVG is produced by importing DrawFileRender directly.
    PYTHONPATH includes /opt/drawfile_render so the import works in Docker.

    Args:
        input_path: Path to the .aff/.draw file
        output_dir: Directory to write output files into
        analysis_uuid: UUID string used to prefix output filenames

    Returns:
        Dict with keys:
            success (bool)
            svg_path (Path | None)
            error (str | None)
            process_output (dict)
    """
    _DRAWFILE_RENDER_DIR = '/opt/drawfile_render'

    output_dir.mkdir(parents=True, exist_ok=True)
    output_base = str(output_dir / f'{analysis_uuid}_draw')
    svg_candidate = Path(output_base + '.svg')
    process_output: dict = {}

    try:
        import sys as _sys
        if _DRAWFILE_RENDER_DIR not in _sys.path:
            _sys.path.insert(0, _DRAWFILE_RENDER_DIR)
        from render_drawfile import DrawFileRender

        class MappedDrawFileRender(DrawFileRender):
            def _map_riscos_font(self, riscos_name: str) -> dict:
                face = drawfile_face_name(riscos_name)
                if face.casefold() in _mapped_drawfile_faces():
                    # The alias selects an already styled font file. Passing
                    # style flags here could make Cairo synthesise the style again.
                    return {'family': drawfile_face_family(face), 'bold': False, 'italic': False}
                return super()._map_riscos_font(face)

        df = MappedDrawFileRender(filename=str(input_path))
        df.render_to_context(filename=output_base, img_format='svg')
    except Exception as e:
        log.warning(f'SVG generation failed for {input_path}: {e}')
        return tool_result(
            False, tool='drawfile_render', error=str(e),
            process_output=process_output, svg_path=None,
        )

    if not svg_candidate.exists():
        log.warning(f'drawfile_render produced no SVG output for {input_path}')
        return tool_result(
            False, tool='drawfile_render',
            error='drawfile_render produced no output',
            process_output=process_output, svg_path=None,
        )

    return tool_result(
        True, tool='drawfile_render',
        process_output=process_output, svg_path=svg_candidate,
    )

# vim: ts=4 sw=4 et
