"""Install fontconfig aliases for the worker's shared RISC OS fonts."""

import hashlib
import json
import os
import subprocess
import sys
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from arcology_shared.fontconfig import (
    MAPPING_FILENAMES,
    collect_aliases,
    drawfile_face_family,
    drawfile_face_name,
    fontconfig_family_key,
    mapped_font_faces,
    write_config,
)

DEFAULT_FONT_DIR = Path('/usr/share/fonts/arcology')
DEFAULT_OUTPUT = Path('/etc/fonts/conf.d/99-arcology-riscos-fonts.conf')
DEFAULT_FACE_INVENTORY = Path('/etc/fonts/arcology-drawfile-faces.json')
DEFAULT_MAPPED_FONT_DIR = Path('/etc/fonts/arcology-mapped-fonts')


def installed_font_families() -> set[str]:
    """Return the families visible to the current fontconfig installation."""
    result = subprocess.run(
        ['fc-list', '--format', '%{family}\n'],
        capture_output=True, check=True, text=True,
    )
    return {family.strip().casefold() for line in result.stdout.splitlines()
            for family in line.split(',') if family.strip()}


GENERIC_FONT_FAMILIES = frozenset({'sans-serif', 'serif', 'monospace'})


def configured_font_aliases(installed: set[str]) -> set[str]:
    """Find explicitly configured aliases that match an installed family."""
    installed = {fontconfig_family_key(family) for family in installed}
    if not installed:
        return set()
    result = subprocess.run(['fc-conflist'], capture_output=True, check=True, text=True)
    rules: dict[str, set[str]] = {}
    for line in result.stdout.splitlines():
        if not line.startswith('+ '):
            continue
        path = line[2:].split(': ', 1)[0]
        try:
            config = ElementTree.parse(path)
        except (OSError, ElementTree.ParseError):
            continue
        for rule in config.findall('alias'):
            name = fontconfig_family_key(rule.findtext('family', ''))
            if name:
                rules.setdefault(name, set()).update(
                    fontconfig_family_key(family.text)
                    for group in ('prefer', 'accept', 'default')
                    for family in rule.findall(f'{group}/family') if family.text
                )
        for rule in config.findall('match'):
            if rule.get('target', 'pattern') != 'pattern':
                continue
            tests = rule.findall('test')
            if len(tests) != 1 or tests[0].get('name') != 'family' or tests[0].get('compare', 'eq') != 'eq':
                continue
            targets = {
                fontconfig_family_key(target.text)
                for target in rule.findall("edit[@name='family']/string") if target.text
            }
            for family in tests[0].findall('string'):
                if family.text and targets:
                    rules.setdefault(fontconfig_family_key(family.text), set()).update(targets)

    @cache
    def matched_families(family):
        match = subprocess.run(
            ['fc-match', '--format', '%{family}', '--', family],
            capture_output=True, check=True, text=True,
        )
        return {fontconfig_family_key(name) for name in match.stdout.split(',')}

    aliases = set(GENERIC_FONT_FAMILIES - installed)
    for family in rules.keys() - installed - aliases:
        reachable = set()
        remaining = list(rules[family])
        while remaining:
            target = remaining.pop()
            if target not in reachable:
                reachable.add(target)
                remaining.extend(rules.get(target, ()))
        for generic in reachable & GENERIC_FONT_FAMILIES:
            reachable.update(matched_families(generic))
        if reachable & installed and matched_families(family) & installed & reachable:
            aliases.add(family)
    return aliases


def configured_font_roots(font_dir: Path) -> list[Path]:
    roots = [Path(part) for part in os.environ.get('RISCOS_IMPRESSION_FONT_DIR', '').split(os.pathsep) if part]
    if font_dir not in roots:
        roots.append(font_dir)
    return roots


def has_usable_fonts(font_dir: Path) -> bool:
    probe = subprocess.run(
        ['fc-scan', str(font_dir)], stdout=subprocess.DEVNULL, check=False,
    )
    if probe.returncode == 0:
        return True
    roots = configured_font_roots(font_dir)
    if next(mapped_font_faces(font_dir, search_roots=roots), None) is not None:
        return True
    if not any((font_dir / name).is_file() for name in MAPPING_FILENAMES):
        return False

    # Check only mappings from the mount itself. Other roots may supply a
    # referenced file, but their own mappings must not keep an empty mount active.
    from riscos_impression.output.ttf_font import TrueTypeFont

    def impression_file(path):
        try:
            TrueTypeFont.from_file(path)
        except Exception:
            return None
        return path.name

    return any(
        next(mapped_font_faces(font_dir / name, impression_file, search_roots=roots), None) is not None
        for name in MAPPING_FILENAMES if (font_dir / name).is_file()
    )


def register_external_faces(faces, directory):
    """Register just the selected files outside Fontconfig's usual search paths."""
    listing = subprocess.run(
        ['fc-list', '--format', '%{file}\n'], capture_output=True, check=True, text=True,
    )
    # Exclude our managed links from this probe. An earlier startup may
    # already have registered them, but they still need scan rules.
    installed = {Path(name).resolve() for name in listing.stdout.splitlines()
                 if name and not Path(name).is_relative_to(directory)}
    directory.mkdir(parents=True, exist_ok=True)
    referenced = set()
    registered = {}
    for name, candidate in faces.items():
        target = candidate.resolve()
        # Use one stable link per file so several face names can share it.
        # Keep the suffix for Fontconfig's scanner.
        fingerprint = hashlib.sha256(os.fsencode(target)).hexdigest()
        link = directory / f'face-{fingerprint}{target.suffix}'
        # Reuse a managed link while it is selected. This also keeps the
        # generated scan rule stable across repeated configuration runs.
        if target in installed and not link.is_symlink():
            registered[name] = candidate
            continue
        if not link.is_symlink():
            link.symlink_to(target)
        referenced.add(link)
        registered[name] = link
    # Remove stale generated links after collecting the references from all
    # active mappings. Leave other files in the directory alone.
    for link in directory.glob('face-*'):
        if link.is_symlink() and link not in referenced:
            link.unlink()
    return registered, directory if referenced else None


def impression_font_aliases():
    from riscos_impression.output import extra_fonts

    # The pinned resolver can load a file through an explicit mapping without
    # making that file's internal names available for lookup. Calling
    # all_fonts() populates the actual lookup table before we snapshot it.
    try:
        extra_fonts.all_fonts()
    except (OSError, RuntimeError, ValueError) as exc:
        # An unreadable Impression inventory should not keep the worker
        # from starting. The resolver sets its cache key before loading.
        # Clear it so a later attempt cannot read an older lookup table.
        extra_fonts._LOADED_KEY = None
        print(f'Could not read Impression font inventory: {exc}', file=sys.stderr)
        return None
    return sorted(extra_fonts._BY_ALIAS)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == '--has-fonts':
        return 0 if has_usable_fonts(Path(args[1])) else 1
    font_dir = Path(args[0]) if args else DEFAULT_FONT_DIR
    output_path = Path(args[1]) if len(args) > 1 else DEFAULT_OUTPUT
    # Impression receives generated defaults first and local overrides last.
    # Use the same root order so later usable mappings win for DrawFile too.
    roots = configured_font_roots(font_dir) if font_dir == DEFAULT_FONT_DIR else [font_dir]
    aliases = collect_aliases(font_dir, search_roots=roots)
    faces = {drawfile_face_name(name).casefold(): path.absolute()
             for root in roots for name, path, _ in mapped_font_faces(root, search_roots=roots)}
    extra_font_dir = None
    # fc-cache scans a directory but does not add it to Fontconfig's
    # search paths. Register individual external candidates via a managed
    # directory so unrelated files beside those candidates stay out.
    if font_dir == DEFAULT_FONT_DIR:
        faces, extra_font_dir = register_external_faces(faces, DEFAULT_MAPPED_FONT_DIR)
    write_config(aliases, output_path, faces, extra_font_dir)
    if font_dir == DEFAULT_FONT_DIR:
        # Changing scan rules requires refreshing even when the same fonts
        # were previously cached by the base image.
        directories = {root for root in roots if root.is_dir()} | {path.parent for path in faces.values()}
        subprocess.run(['fc-cache', '-f', *map(str, sorted(directories))], check=True)
        installed = {fontconfig_family_key(name) for name in installed_font_families()}
        # Advertise only scanned aliases. DrawFile falls back to its normal
        # family lookup when a selected file did not register.
        exact = sorted(name for name in faces if fontconfig_family_key(drawfile_face_family(name)) in installed)
        DEFAULT_FACE_INVENTORY.write_text(json.dumps(exact), encoding='utf-8')
    inventory_path = os.environ.get('ARCOLOGY_DRAWFILE_FONT_INVENTORY')
    if inventory_path:
        if font_dir != DEFAULT_FONT_DIR:
            subprocess.run(['fc-cache', '-f', str(font_dir)], check=True)
        installed = installed_font_families()
        families = installed | configured_font_aliases(installed)
        inventory = Path(inventory_path)
        # The web process reads this manifest independently. Write next to
        # the final path so replace() publishes a complete inventory at once.
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=inventory.parent,
                                delete=False) as temp:
            published = Path(temp.name)
            try:
                json.dump({
                    'drawfile_families': sorted(families),
                    'impression_aliases': impression_font_aliases(),
                    'uses_shared_fonts': font_dir.resolve() == Path('/mnt/arcology-fonts'),
                }, temp)
                temp.flush()
                published.chmod(0o644)
                published.replace(inventory)
            finally:
                published.unlink(missing_ok=True)
    print(f'Configured {len(aliases)} RISC OS font family alias(es) in {output_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

# vim: ts=4 sw=4 et
