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
                '{"Plantin.Bold": ["missing.TTF", "corrupt.TTF", "PlantinMTProRg.TTF"], '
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


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
