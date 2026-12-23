"""
Unit tests for worker/build/configure_fonts.py.

Verifies that build-time fontconfig aliases translate RISC OS family prefixes
from font-mapping.json to the mapped font's internal family name, and that
standard fonts whose family already matches are not given redundant aliases.

Run:
    python -m unittest ci.test_font_config -v
"""

import importlib.util
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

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
        from unittest.mock import patch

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


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
