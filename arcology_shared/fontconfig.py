"""Generate fontconfig aliases for RISC OS family names of mapped fonts.

The shared font directory is copied into the system font path so every
fontconfig-aware tool in the worker image can use the fonts.  RISC OS font
names (for example ``Plantin.Bold`` or ``Freestyle.Script``) name a family
without the internal font family name of many substitute files, so translate
the RISC OS family prefix from ``font-mapping.json`` to the first candidate
font's real family name and install the aliases in ``/etc/fonts/conf.d``.
"""

import ctypes as ct
import json
import os
import re
from collections.abc import Callable
from functools import cache
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

MAPPING_FILENAMES = ('font-mapping.json', 'fonts.json')
DRAWFILE_MAPPING_FILENAME = 'drawfile-font-mapping.json'


class _FcFontSet(ct.Structure):
    _fields_ = [('nfont', ct.c_int), ('sfont', ct.c_int),
                ('fonts', ct.POINTER(ct.c_void_p))]


@cache
def _fontconfig():
    try:
        library = ct.CDLL('libfontconfig.so.1')
    except OSError:
        return None
    library.FcConfigCreate.argtypes = []
    library.FcConfigCreate.restype = ct.c_void_p
    library.FcConfigDestroy.argtypes = [ct.c_void_p]
    library.FcConfigDestroy.restype = None
    library.FcConfigAppFontAddFile.argtypes = [ct.c_void_p, ct.c_char_p]
    library.FcConfigAppFontAddFile.restype = ct.c_int
    library.FcConfigGetFonts.argtypes = [ct.c_void_p, ct.c_int]
    library.FcConfigGetFonts.restype = ct.POINTER(_FcFontSet)
    library.FcPatternGetString.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_int, ct.POINTER(ct.c_char_p)]
    library.FcPatternGetString.restype = ct.c_int
    return library


def fontconfig_available() -> bool:
    return _fontconfig() is not None


def font_families(path: Path) -> list[str]:
    """Read family names from a font file in an isolated Fontconfig config."""
    library = _fontconfig()
    if library is None:
        return []
    config = library.FcConfigCreate()
    if not config:
        return []
    try:
        if not library.FcConfigAppFontAddFile(config, os.fsencode(path)):
            return []
        fonts = library.FcConfigGetFonts(config, 1)  # FcSetApplication
        if not fonts:
            return []
        families = []
        for index in range(fonts.contents.nfont):
            pattern = fonts.contents.fonts[index]
            value = ct.c_char_p()
            family_index = 0
            while library.FcPatternGetString(pattern, b'family', family_index, ct.byref(value)) == 0:
                families.append(value.value.decode('utf-8', errors='replace'))
                family_index += 1
        return families
    finally:
        library.FcConfigDestroy(config)


def fontconfig_family_key(name: str) -> str:
    """Compare family names with Fontconfig's case and blank insensitivity."""
    return name.strip().casefold().replace(' ', '')


def font_family(path: Path) -> str | None:
    families = font_families(path)
    return families[0] if families else None


def _candidate_paths(mapping_path: Path, candidate: str, search_roots) -> list[Path]:
    try:
        raw = Path(candidate).expanduser()
    except RuntimeError:
        return []
    if raw.is_absolute():
        return [raw]
    # Match riscos-impression's lookup order: relative to the mapping file
    # first, then look in all configured directories in root order.
    return [mapping_path.parent / raw, *(root / raw for root in search_roots if root.is_dir())]


def collect_aliases(
    font_dir: Path,
    family_for: Callable[[Path], str | None] = font_family,
    *, search_roots=None,
) -> dict[str, str]:
    """Return ``{RISC OS family prefix: candidate font family}`` mappings."""
    aliases: dict[str, str] = {}
    # DrawFile's legacy fallback uses the first dotted component. The
    # separate per-file rules below also support complete face names.
    for name, _, actual in mapped_font_faces(font_dir, family_for, search_roots=search_roots):
        family = name.split('.', 1)[0].strip()
        if family and actual.casefold() != family.casefold():
            aliases.setdefault(family, actual)
    return aliases


def mapped_font_faces(font_dir: Path, family_for=font_family, *, search_roots=None):
    """Yield each full name, its first usable file, and the file's family."""
    search_roots = (font_dir,) if search_roots is None else search_roots
    drawfile_mapping = font_dir / DRAWFILE_MAPPING_FILENAME
    if font_dir.is_file():
        mapping_paths = [font_dir]
    elif drawfile_mapping.is_file():
        # The generated DrawFile map preserves names that Impression's
        # punctuation-insensitive resolver treats as the same face.
        mapping_paths = [drawfile_mapping]
    else:
        mapping_paths = [font_dir / filename for filename in MAPPING_FILENAMES]
    for mapping_path in mapping_paths:
        if mapping_path.suffix.lower() != '.json' or not mapping_path.is_file():
            continue
        try:
            data = json.loads(mapping_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for riscos_name, candidates in data.items():
            name = riscos_name.strip()
            if not name:
                continue
            if isinstance(candidates, str):
                candidates = [candidates]
            if not isinstance(candidates, list):
                continue
            for candidate in candidates:
                if not isinstance(candidate, str):
                    continue
                actual = None
                for path in _candidate_paths(mapping_path, candidate, search_roots):
                    if not path.is_file():
                        continue
                    actual = family_for(path)
                    if actual is not None:
                        break
                if actual is None:
                    # Unreadable/corrupt candidate: try the next mapped path.
                    continue
                yield name, path, actual
                break


def drawfile_face_name(name: str) -> str:
    # Some font tables store a Font Manager selector with an encoding suffix.
    name = re.sub(r'^\\+F', '', name.strip())
    return re.split(r'\\+E', name, maxsplit=1)[0]


def drawfile_face_family(name: str) -> str:
    # Fontconfig ignores blanks in family names. Escape the face key so
    # two exact names that differ by a space can still use separate files.
    face = quote(drawfile_face_name(name).casefold())
    return f'Arcology face {face}'


def write_config(aliases: dict[str, str], output_path: Path, faces=None, extra_font_dir: Path | None = None) -> None:
    """Write a fontconfig alias fragment for *aliases*."""
    lines = [
        '<?xml version="1.0"?>',
        '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">',
        '<fontconfig>',
        '    <!-- Generated at build time from the local RISC OS font mappings. -->',
    ]
    # A generated directory lets Fontconfig discover selected external files.
    if extra_font_dir is not None:
        lines.append(f'    <dir>{escape(str(extra_font_dir))}</dir>')
    for family in sorted(aliases):
        actual = aliases[family]
        lines.extend([
            '    <alias binding="same">',
            f'        <family>{escape(family)}</family>',
            '        <prefer>',
            f'            <family>{escape(actual)}</family>',
            '        </prefer>',
            '    </alias>',
        ])
    # Attach the synthetic family to the font file at scan time. Substituting
    # its ordinary family could select a sibling such as the upright face.
    for name, candidate in sorted((faces or {}).items()):
        # The scan path may retain a managed symlink or resolve it.
        for path in sorted({candidate, candidate.resolve()}):
            lines.extend([
                '    <match target="scan">',
                f'        <test name="file"><string>{escape(str(path))}</string></test>',
                '        <edit name="family" mode="append" binding="strong">',
                f'            <string>{escape(drawfile_face_family(name))}</string>',
                '        </edit>',
                '    </match>',
            ])
    lines.append('</fontconfig>')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
