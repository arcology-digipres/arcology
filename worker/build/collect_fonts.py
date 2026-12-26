"""Collect faces from local font trees and an allowlist of RISC OS CDs."""

import hashlib
import json
import re
import struct
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from arcology_shared.fontconfig import DRAWFILE_MAPPING_FILENAME

# Bound each font member before asking 7-Zip to extract it into memory.
# The same limit applies to local font files so both sources behave alike.
MAX_FONT_BYTES = 4 * 1024 * 1024


def sevenzip(*args):
    return subprocess.run(
        ['7z', *args], check=True, capture_output=True, timeout=90,
    ).stdout


class Disc:
    # The manifest describes only selected members. Keep an index so we can
    # extract them individually without expanding the rest of the disc.
    def __init__(self, image):
        self.image = image
        listing = sevenzip('l', '-slt', '-sccUTF-8', '--', str(image))
        # The separator marks the end of the archive-level metadata in -slt.
        files = listing.decode('utf-8').partition('----------')[2]
        self.members = {}
        for entry in files.strip().split('\n\n'):
            fields = dict(line.split(' = ', 1) for line in entry.splitlines() if ' = ' in line)
            name, size = fields.get('Path'), fields.get('Size', '')
            if name and size.isdecimal() and 0 < int(size) <= MAX_FONT_BYTES:
                # Match manifest names case-insensitively, but give 7-Zip the
                # original spelling when extracting the exact member.
                self.members[name.casefold()] = (name, int(size))

    def read(self, name):
        member = self.members.get(name.casefold())
        if member is None:
            return None
        actual, size = member
        # -spd disables wildcard interpretation in paths such as those with brackets.
        data = sevenzip('x', '-so', '-spd', '--', str(self.image), actual)
        if len(data) != size:
            raise ValueError(f'{actual} has an unexpected size')
        return data

    def matches(self, identity):
        # Hash allowlisted filesystem members so filename changes and padding
        # after the filesystem do not change a disc's identity.
        return all(
            (data := self.read(name)) is not None
            and hashlib.sha256(data).hexdigest() == digest
            for name, digest in identity.items()
        )


class NativeTree:
    # Local trees use the same read() interface and conversion specs as discs.
    def __init__(self, root):
        self.root = root

    def read(self, name):
        path = self.root / name
        if path.is_file() and 0 < path.stat().st_size <= MAX_FONT_BYTES:
            return path.read_bytes()
        return None

    def fonts(self):
        for directory in sorted({path.parent for path in self.root.rglob('*')
                                 if path.name.casefold().startswith('intmetric')}):
            # Extracted RISC OS files can have a ,xxx filetype suffix. Keep the
            # real path for reads and strip the suffix for matching siblings.
            entries = {path.name.partition(',')[0].casefold(): path.relative_to(self.root).as_posix()
                       for path in sorted(directory.iterdir()) if path.is_file()}
            # Numbered variants pair IntMetricN with OutlinesN and BaseN.
            for suffix in ('', *map(str, range(10))):
                metrics = entries.get(f'intmetric{suffix}' if suffix else 'intmetrics')
                outlines = entries.get(f'outlines{suffix}')
                if not metrics or not outlines or not (data := self.read(metrics)):
                    continue
                # The first 40 bytes of IntMetrics hold the full face name.
                # The enclosing folders can reflect how the archive was extracted.
                name = data[:40].split(b'\0', 1)[0].decode('latin-1').strip()
                if not name or not name.isprintable() or '/' in name or '\\' in name:
                    continue
                spec = {'native': [metrics, outlines]}
                # These collected faces need the RISC OS Latin-1 slot fix.
                if name.casefold() in {'jotter', 'jotter.oblique'}:
                    spec['encoding'] = 'latin1'
                if suffix:
                    base = entries.get(f'base{suffix}')
                    if base is None:
                        # An application can put encodings beside its font tree.
                        # Search nearest-first and stay inside the supplied tree.
                        for ancestor in (directory, *directory.parents):
                            if not ancestor.is_relative_to(self.root):
                                break
                            base = next((path.relative_to(self.root).as_posix()
                                         for path in sorted(ancestor.glob('*/[Bb][Aa][Ss][Ee]' + suffix + '*'))
                                         if path.parent.name.casefold() == 'encodings' and path.is_file()
                                         and path.name.partition(',')[0].casefold() == f'base{suffix}'), None)
                            if base is not None:
                                break
                    if base is None:
                        print(f'{name}: missing Base{suffix} for the numbered outlines', file=sys.stderr)
                        continue
                    spec['base'] = base
                yield name, spec


def convert_native(disc, spec, dest):
    metrics, outlines = (disc.read(name) for name in spec['native'])
    # Some RISC OS outline files are aliases pointing at another font.
    if not metrics or not outlines or not outlines.startswith(b'FONT'):
        return False
    # acorn2sfd finds inputs by conventional filenames. Stage a single face
    # and its encoding so its output cannot be confused with another face.
    with TemporaryDirectory(prefix='arcology-native-font-') as tmp:
        directory = Path(tmp)
        suffix = ''
        if 'base' in spec:
            # Keep the suffix shared by IntMetricN, OutlinesN and BaseN.
            suffix = Path(spec['native'][1]).name.partition(',')[0][-1]
            if not (encoding := disc.read(spec['base'])):
                return False
            (directory / f'Base{suffix}').write_bytes(encoding)
        (directory / (f'IntMetric{suffix}' if suffix else 'IntMetrics')).write_bytes(metrics)
        (directory / f'Outlines{suffix}').write_bytes(outlines)
        subprocess.run(['acorn2sfd', str(directory)], cwd=directory, check=True, timeout=30)
        files = list(directory.glob('*.sfd'))
        if len(files) != 1:
            return False
        # FontForge runs our export script because encoding corrections and
        # contour direction changes must happen before it writes OpenType.
        subprocess.run(
            ['fontforge', '-quiet', '-lang=py', '-script',
             str(Path(__file__).with_name('export_native_font.py')),
             str(files[0]), str(dest), spec.get('encoding', '')],
            check=True, timeout=30,
        )
    return dest.is_file()


def write_preconverted(data, destination):
    """Check the whole SFNT table directory before offering a face to the renderers."""
    if len(data) < 12 or data[:4] not in (b'\x00\x01\x00\x00', b'OTTO', b'true'):
        raise ValueError('invalid font header')
    # An SFNT starts with a 12-byte header, then one 16-byte record per table.
    # Table offsets are relative to the start of the file. A clipped download
    # can retain the signature and directory while losing table contents.
    count = struct.unpack_from('>H', data, 4)[0]
    directory_end = 12 + 16 * count
    if directory_end > len(data):
        raise ValueError('truncated font table directory')
    tags = set()
    for tag, _, offset, length in struct.iter_unpack('>4sIII', data[12:directory_end]):
        if offset + length > len(data) or (length and offset < directory_end):
            raise ValueError(f'invalid location of font table {tag!r}')
        tags.add(tag)
    if not {b'cmap', b'head', b'hhea', b'hmtx', b'maxp', b'name'} <= tags:
        raise ValueError('missing font tables')
    destination.write_bytes(data)
    # Bounds checks cover truncation. A renderer-facing probe also checks
    # that Fontconfig can open the result and identify its family.
    probe = subprocess.run(
        ['fc-scan', '--format', '%{family}', str(destination)],
        capture_output=True, check=True, timeout=30,
    )
    if not probe.stdout.strip():
        raise ValueError('Fontconfig could not identify the face')


def impression_mapping(mappings, preferred_names, found):
    # The pinned Impression resolver strips punctuation and spaces. Assign
    # each lookup key once so a later spelling cannot override it by accident.
    groups = {}
    for name in (*preferred_names, *sorted(mappings, key=str.casefold)):
        if name not in mappings:
            continue
        key = re.sub(r'[^a-z0-9]', '', name.lower())
        if key:
            groups.setdefault(key, {})[name] = mappings[name]

    result = {}
    for group in groups.values():
        canonical, *others = group
        paths = group[canonical]
        exact_names = [name for name in group if name.casefold() in found]
        if any(group[name][0] != paths[0] for name in others):
            names = ', '.join(others)
            first = exact_names[0] if exact_names else canonical
            print(f'Impression shares one lookup key for {canonical} and {names}. '
                  f'Trying {first} first.', file=sys.stderr)
        exact = [found[name.casefold()] for name in exact_names]
        fallbacks = [path for candidates in group.values() for path in candidates]
        result[canonical] = list(dict.fromkeys(exact + fallbacks))
    return result


def collect(input_dir, defaults, catalogue, output, alternatives=None, aliases=None):
    # A disc can be supplied under any filename. Keep recognised copies in
    # filename order so a readable copy can replace a damaged one.
    received = {}
    for image in sorted(input_dir.iterdir()):
        if image.suffix.casefold() != '.iso' or not image.is_file():
            continue
        try:
            disc = Disc(image)
            title = next((title for title, spec in catalogue.items() if disc.matches(spec['identity'])), None)
        except (subprocess.SubprocessError, ValueError) as exc:
            print(f'Skipping {image.name}: {exc}', file=sys.stderr)
            continue
        if title is None:
            print(f'Unrecognized font disc: {image.name}', file=sys.stderr)
        else:
            received.setdefault(title, []).append(disc)

    output.mkdir(parents=True, exist_ok=True)
    faces = output / 'catalogue'
    faces.mkdir(exist_ok=True)
    # Use casefolded keys for lookup but keep the original names in the JSON.
    # Copy file lists because collection prepends candidates in place.
    mappings = {name.casefold(): (name, [*paths]) for name, paths in defaults.items()}
    found = {}
    native = NativeTree(input_dir / 'native')
    opentype = NativeTree(input_dir / 'opentype')
    # Preconverted local files are named for the face they should satisfy.
    # Their internal family names can reflect the original font instead.
    ready_faces = [(font.stem, {'opentype': font.relative_to(opentype.root).as_posix()})
                   for font in sorted(opentype.root.rglob('*'))
                   if font.is_file() and font.suffix.casefold() in {'.otf', '.ttf'}]
    inputs = [('local preconverted fonts', opentype, ready_faces),
              ('local native fonts', native, list(native.fonts()))]
    inputs.extend((f'{title} ({disc.image.name})', disc, spec['fonts'].items())
                  for title, spec in catalogue.items() for disc in received.get(title, ()))
    # Prefer preconverted faces across both input types. Within a format,
    # prefer local copies, then use the order of the discs in the manifest.
    for kind in ('opentype', 'native'):
        for title, disc, fonts in inputs:
            for name, source in fonts:
                key = name.casefold()
                if key in found or kind not in source:
                    continue
                suffix = Path(source[kind]).suffix.lower() if kind == 'opentype' else '.otf'
                # A stable filename avoids depending on RISC OS punctuation
                # or on the layout of the source archive.
                dest = faces / (hashlib.sha256(key.encode()).hexdigest()[:20] + suffix)
                try:
                    if kind == 'opentype':
                        data = disc.read(source[kind])
                        if data is None:
                            continue
                        write_preconverted(data, dest)
                    elif not convert_native(disc, source, dest):
                        continue
                # Record a face only after it succeeds. Remove failed output
                # so the next copy can supply the same name and destination.
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    dest.unlink(missing_ok=True)
                    print(f'{title}: could not collect {name}: {exc}', file=sys.stderr)
                    continue
                found[key] = dest.relative_to(output).as_posix()
                mappings.setdefault(key, (name, []))[1].insert(0, found[key])
    # Snapshot the direct candidates before expanding try_faces. A target
    # contributes its exact collected font and file fallbacks. Looking up its
    # own alternates would introduce recursive rules and order dependence.
    direct_faces = {key: tuple(paths) for key, (_, paths) in mappings.items()}
    for name, targets in (alternatives or {}).items():
        key = name.casefold()
        candidates = [path for face in targets for path in direct_faces.get(face.casefold(), ())]
        if candidates:
            paths = mappings.setdefault(key, (name, []))[1]
            exact = [found[key]] if key in found else []
            # Keep the request's exact font first. Deduplicate paths while
            # preserving the order in which they should be tried.
            paths[:] = dict.fromkeys(exact + candidates + paths)
    # Aliases share the canonical face's complete list, including the
    # alternates just resolved. An exact font for the alias still comes first.
    for name, target in (aliases or {}).items():
        key = name.casefold()
        _, candidates = mappings.get(target.casefold(), (target, []))
        if candidates:
            paths = mappings.setdefault(key, (name, []))[1]
            paths[:] = dict.fromkeys(paths + candidates)
    # DrawFile can distinguish the exact names. Impression needs one
    # ordered candidate list per normalized key. Both share the font files.
    drawfile = dict(mappings.values())
    preferred = (mappings[name.casefold()][0] for name in (*defaults, *(alternatives or {}), *(aliases or {}))
                 if name.casefold() in mappings)
    impression = impression_mapping(drawfile, preferred, found)
    for filename, mapping in ((DRAWFILE_MAPPING_FILENAME, drawfile), ('font-mapping.json', impression)):
        (output / filename).write_text(
            json.dumps(mapping, indent=2, ensure_ascii=False) + '\n', encoding='utf-8',
        )
    print(f'Collected {len(found)} font faces from {len(received)} recognized disc titles')


def font_rules(config):
    # Check the editable YAML before collecting. The three indexes mirror
    # the separate file, alternate and alias passes in collect().
    if not isinstance(config, dict):
        raise ValueError('font mapping must be a mapping keyed by face name')
    defaults, alternatives, aliases, seen = {}, {}, {}, set()
    for name, rule in config.items():
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError(f'invalid font face name: {name!r}')
        if not isinstance(rule, dict) or not rule or rule.keys() - {'files', 'try_faces', 'aliases'}:
            raise ValueError(f'{name}: expected files, try_faces, or aliases')
        for field, values in rule.items():
            if not isinstance(values, list) or not values or any(
                not isinstance(value, str) or not value.strip() or value != value.strip()
                for value in values
            ):
                raise ValueError(f'{name}: {field} must contain a list of nonempty strings')
        # Canonical names and aliases share one case-insensitive namespace.
        # Reject collisions before either can silently shadow the other.
        for entry in (name, *rule.get('aliases', ())):
            if entry.casefold() in seen:
                raise ValueError(f'duplicate font face or alias: {entry}')
            seen.add(entry.casefold())
        if 'files' in rule:
            defaults[name] = rule['files']
        if 'try_faces' in rule:
            alternatives[name] = rule['try_faces']
        aliases.update(dict.fromkeys(rule.get('aliases', ()), name))
    return defaults, alternatives, aliases


def load_font_yaml(source):
    # YAML is a build input. Importing the collector for tests or importing
    # runtime font helpers does not need to initialise the parser.
    import yaml

    class FontMappingLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            # SafeLoader otherwise silently keeps the last value for a duplicate key.
            result = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key in result:
                    raise yaml.constructor.ConstructorError(
                        None, None, f'invalid or duplicate key: {key!r}', key_node.start_mark,
                    )
                result[key] = self.construct_object(value_node, deep=deep)
            return result

    return yaml.load(source, Loader=FontMappingLoader)


if __name__ == '__main__':
    input_dir, mapping, catalogue, output = map(Path, sys.argv[1:])
    with mapping.open(encoding='utf-8') as source:
        defaults, alternatives, aliases = font_rules(load_font_yaml(source))
    with catalogue.open(encoding='utf-8') as source:
        discs = load_font_yaml(source)
    collect(input_dir, defaults, discs, output, alternatives, aliases)
