"""Install fontconfig aliases for the worker's shared RISC OS fonts."""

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
    fontconfig_family_key,
    write_config,
)

DEFAULT_FONT_DIR = Path('/usr/share/fonts/arcology')
DEFAULT_OUTPUT = Path('/etc/fonts/conf.d/99-arcology-riscos-fonts.conf')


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


def has_usable_fonts(font_dir: Path) -> bool:
    probe = subprocess.run(
        ['fc-scan', str(font_dir)], stdout=subprocess.DEVNULL, check=False,
    )
    if probe.returncode == 0:
        return True
    if not any((font_dir / name).is_file() for name in MAPPING_FILENAMES):
        return False

    # This probe runs in a short-lived process and can use the same resolver
    # as the worker, including font files referenced by absolute mappings.
    from riscos_impression.output.extra_fonts import all_fonts
    os.environ['RISCOS_IMPRESSION_FONT_DIR'] = str(font_dir)
    return bool(all_fonts())


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == '--has-fonts':
        return 0 if has_usable_fonts(Path(args[1])) else 1
    font_dir = Path(args[0]) if args else DEFAULT_FONT_DIR
    output_path = Path(args[1]) if len(args) > 1 else DEFAULT_OUTPUT
    aliases = collect_aliases(font_dir)
    write_config(aliases, output_path)
    inventory_path = os.environ.get('ARCOLOGY_DRAWFILE_FONT_INVENTORY')
    if inventory_path:
        subprocess.run(['fc-cache', '-f', str(font_dir)], check=True)
        installed = installed_font_families()
        families = installed | configured_font_aliases(installed)
        inventory = Path(inventory_path)
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=inventory.parent,
                                delete=False) as temp:
            published = Path(temp.name)
            try:
                json.dump({
                    'drawfile_families': sorted(families),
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
