"""Generate fontconfig aliases for RISC OS family names of mapped fonts.

The shared font directory is copied into the system font path so every
fontconfig-aware tool in the worker image can use the fonts.  RISC OS font
names (for example ``Plantin.Bold`` or ``Freestyle.Script``) name a family
without the internal font family name of many substitute files, so translate
the RISC OS family prefix from ``font-mapping.json`` to the first candidate
font's real family name and install the aliases in ``/etc/fonts/conf.d``.
"""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape

MAPPING_FILENAMES = ('font-mapping.json', 'fonts.json')
DEFAULT_FONT_DIR = Path('/usr/share/fonts/arcology')
DEFAULT_OUTPUT = Path('/etc/fonts/conf.d/99-arcology-riscos-fonts.conf')


def font_family(path: Path) -> str | None:
    """Return the first fontconfig family reported for *path*, if available."""
    try:
        result = subprocess.run(
            ['fc-scan', '--format', '%{family}\n', str(path)],
            capture_output=True, check=True, text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    for line in result.stdout.splitlines():
        family = line.split(',', 1)[0].strip()
        if family:
            return family
    return None


def _candidate_paths(font_dir: Path, mapping_path: Path, candidate: str) -> list[Path]:
    raw = Path(candidate).expanduser()
    if raw.is_absolute():
        return [raw]
    # Match riscos-impression's lookup order: relative to the mapping file
    # first, then relative to the font root.
    return [mapping_path.parent / raw, font_dir / raw]


def collect_aliases(
    font_dir: Path,
    family_for: Callable[[Path], str | None] = font_family,
) -> dict[str, str]:
    """Return ``{RISC OS family prefix: candidate font family}`` mappings."""
    aliases: dict[str, str] = {}
    for filename in MAPPING_FILENAMES:
        mapping_path = font_dir / filename
        if not mapping_path.is_file():
            continue
        try:
            data = json.loads(mapping_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for riscos_name, candidates in data.items():
            # drawfile-render derives the family from the first dot-separated
            # component of a RISC OS font name (e.g. Freestyle.Script).
            family = str(riscos_name).split('.', 1)[0].strip()
            if not family:
                continue
            if isinstance(candidates, str):
                candidates = [candidates]
            if not isinstance(candidates, list):
                continue
            for candidate in candidates:
                if not isinstance(candidate, str):
                    continue
                actual = None
                for path in _candidate_paths(font_dir, mapping_path, candidate):
                    if not path.is_file():
                        continue
                    actual = family_for(path)
                    if actual is not None:
                        break
                if actual is None:
                    # Unreadable/corrupt candidate: try the next mapped path.
                    continue
                if actual.casefold() != family.casefold():
                    aliases.setdefault(family, actual)
                break
    return aliases


def write_config(aliases: dict[str, str], output_path: Path) -> None:
    """Write a fontconfig alias fragment for *aliases*."""
    lines = [
        '<?xml version="1.0"?>',
        '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">',
        '<fontconfig>',
        '    <!-- Generated at build time from the local RISC OS font mappings. -->',
    ]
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
    lines.append('</fontconfig>')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    font_dir = Path(args[0]) if args else DEFAULT_FONT_DIR
    output_path = Path(args[1]) if len(args) > 1 else DEFAULT_OUTPUT
    aliases = collect_aliases(font_dir)
    write_config(aliases, output_path)
    print(f'Configured {len(aliases)} RISC OS font family alias(es) in {output_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

# vim: ts=4 sw=4 et
