"""
Unit tests for worker/build/configure_fonts.py.

Verifies that build-time fontconfig aliases translate RISC OS family prefixes
from font-mapping.json to the mapped font's internal family name, and that
standard fonts whose family already matches are not given redundant aliases.

Run:
    python -m unittest ci.test_font_config -v
"""

import importlib.util
import json
import os
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch
from worker.build import collect_fonts

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_SPEC = importlib.util.spec_from_file_location(
    'configure_fonts',
    os.path.join(_REPO_ROOT, 'worker', 'build', 'configure_fonts.py'),
)
configure_fonts = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(configure_fonts)


class TestConfigureFonts(unittest.TestCase):

    def test_aliases_mapped_families_and_writes_valid_fontconfig(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fonts = root / 'fonts'
            std = fonts / 'riscos-free-fonts' / 'Fonts'
            std.mkdir(parents=True)
            (fonts / 'PlantinMTProRg.TTF').write_bytes(b'plantin')
            (fonts / 'corrupt.TTF').write_bytes(b'corrupt')
            (fonts / 'FREESCPT.TTF').write_bytes(b'freestyle')
            (std / 'Homerton.Medium.otf').write_bytes(b'homerton')
            (fonts / 'font-mapping.json').write_text(
                '{"Plantin.Bold": ["~arcology-no-such-user/Face.otf", "missing.TTF", "corrupt.TTF", "PlantinMTProRg.TTF"], '
                '"Freestyle.Script": ["corrupt.TTF", "FREESCPT.TTF"], '
                '"Homerton.Medium": ["riscos-free-fonts/Fonts/Homerton.Medium.otf"]}',
                encoding='utf-8',
            )
            families = {
                'PlantinMTProRg.TTF': 'Plantin MT Pro',
                'corrupt.TTF': None,
                'FREESCPT.TTF': 'Freestyle Script',
                'Homerton.Medium.otf': 'Homerton',
            }
            aliases = configure_fonts.collect_aliases(
                fonts, family_for=lambda path: families.get(path.name))
            self.assertEqual(aliases, {
                'Plantin': 'Plantin MT Pro',
                'Freestyle': 'Freestyle Script',
            })
            out = root / 'fonts.conf'
            configure_fonts.write_config(aliases, out)
            tree = ET.parse(out)
            root_el = tree.getroot()
            aliases_xml = {
                alias.findtext('family'): alias.find('prefer').findtext('family')
                for alias in root_el.findall('alias')
            }
            self.assertEqual(aliases_xml, {
                'Plantin': 'Plantin MT Pro',
                'Freestyle': 'Freestyle Script',
            })

    def test_inventory_includes_only_configured_aliases_with_installed_matches(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'fontconfig.conf'
            path.write_text(
                '<fontconfig>'
                '<alias><family>Requested</family><prefer><family>InstalledFace</family></prefer></alias>'
                '<alias><family>Missing</family><prefer><family>Absent</family></prefer></alias>'
                '<match target="pattern">'
                '<test name="family"><string>Conditional</string></test>'
                '<test name="lang"><string>ja</string></test>'
                '<edit name="family" mode="prepend"><string>sans-serif</string></edit>'
                '</match>'
                '</fontconfig>',
                encoding='utf-8',
            )

            def run(args, **kwargs):
                if args[0] == 'fc-conflist':
                    return SimpleNamespace(stdout=f'+ {path}: synthetic config')
                self.assertEqual(args[-1], 'requested')
                return SimpleNamespace(stdout='Installed Face')

            with patch.object(configure_fonts.subprocess, 'run', side_effect=run):
                self.assertEqual(configure_fonts.configured_font_aliases({'installed face'}), {
                    'requested', 'serif', 'sans-serif', 'monospace',
                })

    def test_collector_orders_exact_faces_then_alias_targets_then_fallbacks(self):
        def sfnt(marker):
            tags = (b'cmap', b'head', b'hhea', b'hmtx', b'maxp', b'name')
            offset = 12 + 16 * len(tags)
            records = [struct.pack('>4sIII', tag, 0, offset + i, 1) for i, tag in enumerate(tags)]
            return struct.pack('>4s4H', b'OTTO', len(tags), 0, 0, 0) + b''.join(records) + marker * len(tags)

        local_face = sfnt(b'L')
        disc_face = sfnt(b'D')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / 'inputs'
            local = inputs / 'opentype'
            local.mkdir(parents=True)
            (local / 'Both.otf').write_bytes(local_face)
            (local / 'Shared.otf').write_bytes(local_face)
            (local / 'DiscFirst.otf').write_bytes(local_face[:-1])
            native = inputs / 'native'
            native.mkdir()
            (native / 'IntMetrics').write_bytes(b'DiscFirst\0')
            (native / 'Outlines').write_bytes(b'FONT')
            (inputs / 'catalogue.iso').touch()
            catalogue = {'Disc': {'identity': {}, 'fonts': {
                'Both': {'opentype': 'both.otf'},
                'DiscFirst': {'opentype': 'disc.otf'},
            }}}
            defaults = {'Both': ['own.otf'], 'DiscFirst': ['disc-fallback.otf'],
                        'Alias': ['alias-fallback.otf']}
            alternates = {'Both': ['DiscFirst'], 'Alias': ['DiscFirst', 'Both'], 'OneHop': ['Alias']}
            output = root / 'output'
            with (
                patch.object(collect_fonts, 'Disc') as disc,
                patch.object(collect_fonts, 'convert_native') as convert,
                patch.object(collect_fonts.subprocess, 'run') as fontconfig,
            ):
                disc.return_value.matches.return_value = True
                disc.return_value.read.return_value = disc_face
                fontconfig.return_value.stdout = b'Test Font'
                collect_fonts.collect(inputs, defaults, catalogue, output, alternates, {'Shared': 'Both'})
            convert.assert_not_called()
            self.assertEqual(fontconfig.call_count, 3)
            mappings = json.loads((output / 'font-mapping.json').read_text())
            both, disc_first = mappings['Both'][0], mappings['DiscFirst'][0]
            self.assertEqual((output / both).read_bytes(), local_face)
            self.assertEqual((output / disc_first).read_bytes(), disc_face)
            self.assertEqual(mappings['Both'], [both, disc_first, 'disc-fallback.otf', 'own.otf'])
            self.assertEqual(mappings['Alias'],
                             [disc_first, 'disc-fallback.otf', both, 'own.otf', 'alias-fallback.otf'])
            self.assertEqual(mappings['OneHop'], ['alias-fallback.otf'])
            shared = mappings['Shared'][0]
            self.assertNotEqual(shared, both)
            self.assertEqual(mappings['Shared'], [shared, *mappings['Both']])

    def test_registers_a_font_outside_fontconfig_search_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / 'installed.otf'
            external = root / 'external.otf'
            directory = root / 'registered'
            with patch.object(configure_fonts.subprocess, 'run') as proc:
                proc.return_value.stdout = f'{installed}\n'
                faces, extra_dir = configure_fonts.register_external_faces(
                    {'known': installed, 'override': external}, directory,
                )
            self.assertEqual(faces['known'], installed)
            self.assertEqual(faces['override'].resolve(), external)
            self.assertEqual(list(directory.iterdir()), [faces['override']])
            self.assertEqual(extra_dir, directory)
            fragment = root / 'fonts.conf'
            configure_fonts.write_config({}, fragment, faces, extra_dir)
            self.assertEqual(ET.parse(fragment).getroot().findtext('dir'), str(directory))

    def test_loads_flat_yaml_and_preserves_order(self):
        data = collect_fonts.load_font_yaml("""
Trinity.Medium.Italic:
  aliases: [Trinity.Italic]
  files: [trinity.otf, nimbus.otf]
GillSans:
  try_faces: [Gill.Sans, Mem.Gill.Sans]
# References are for editors.
""")
        files, alternates, aliases = collect_fonts.font_rules(data)
        self.assertEqual(files, {'Trinity.Medium.Italic': ['trinity.otf', 'nimbus.otf']})
        self.assertEqual(alternates, {'GillSans': ['Gill.Sans', 'Mem.Gill.Sans']})
        self.assertEqual(aliases, {'Trinity.Italic': 'Trinity.Medium.Italic'})

    def test_yaml_rejects_duplicate_keys_and_inconsistent_rules(self):
        from yaml.constructor import ConstructorError

        for source, error in (
            ('Face: {files: [a]}\nFace: {files: [b]}', ConstructorError),
            ('Face: {files: [a], files: [b]}', ConstructorError),
            ('Face: {aliases: [Other]}\nother: {files: [b]}', ValueError),
            ('Face: {alias: [Other]}', ValueError),
            ('Face: {files: font.otf}', ValueError),
        ):
            with self.subTest(source=source), self.assertRaises(error):
                collect_fonts.font_rules(collect_fonts.load_font_yaml(source))

    def test_impression_inventory_excludes_internal_names_of_mapped_only_files(self):
        font = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
        if not font.is_file() or importlib.util.find_spec('riscos_impression') is None:
            self.skipTest('Requires the DejaVu Sans test font and Impression resolver')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'font-mapping.json').write_text(json.dumps({'Explicit.Face': str(font)}), encoding='utf-8')
            with patch.dict(os.environ, {'RISCOS_IMPRESSION_FONT_DIR': str(root)}):
                self.assertEqual(configure_fonts.impression_font_aliases(), ['explicitface'])


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
