"""Regression tests for the standalone 1st Word Plus converter."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from worker.arcworker.onewp import _find_sprite, convert_document, main

_SETUP = b'\x1f06601030305800\n'


class TestOneWordPlus(unittest.TestCase):
    def test_text_styles_controls_and_html_escaping(self):
        data = _SETUP + (
            b'\x1f1\x1fIt\x91s a header\x1f\n'
            b'\x1f2\x1f#\x1f\n'
            b'\x1fF0110000\n\x1f9[....]011\n'
            b'Main\x1e\x1b\x89<&>\x1b\x80\x0c\x1f9   [....]011\n'
            b'Page two\x18\x00\x0a\x02.\n'
            b'\x1b\xc0hidden\nprinter code\x1b\x00Finished.'
        )
        html, warnings = convert_document(data, '<Document>')
        self.assertIn('<title>&lt;Document&gt;</title>', html)
        self.assertIn('It’s a header', html)
        self.assertIn('Main <u><strong>&lt;&amp;&gt;</strong></u>', html)
        self.assertIn('<div class="page-break"></div>Page two', html)
        self.assertIn('Footnote body unavailable">[2]</sup>.', html)
        self.assertIn('Finished.', html)
        self.assertNotIn(']011', html)
        self.assertNotIn('printer code', html)
        self.assertEqual(len(warnings), 2)

    def test_picture_record_renders_in_document_order(self):
        data = _SETUP + b'Before\n\x1f80003000021WP_pics.Testcard\nAfter\n'
        html, warnings = convert_document(data, 'Example', lambda name: name.encode())
        self.assertLess(html.index('Before'), html.index('<figure>'))
        self.assertLess(html.index('</figure>'), html.index('After'))
        self.assertIn('data:image/png;base64,MVdQX3BpY3MuVGVzdGNhcmQ=', html)
        self.assertEqual(warnings, [])
        html, warnings = convert_document(data, 'Example')
        self.assertIn('Sprite unavailable: 1WP_pics.Testcard', html)
        self.assertEqual(len(warnings), 1)

    def test_lookup_resolves_disc_paths_inside_root(self):
        with TemporaryDirectory() as workspace:
            temp = Path(workspace).resolve()
            root = temp / 'Disc'
            images = root / '1WP_pics'
            images.mkdir(parents=True)
            sprite = images / 'Testcard,ff9'
            sprite.touch()
            source = root / '1WP_docs' / 'Printtest,af8'
            source.parent.mkdir()
            self.assertEqual(_find_sprite('1wp_pics.TESTCARD', source, root), sprite)
            self.assertEqual(_find_sprite('^.1WP_pics.Testcard', source, root), sprite)
            self.assertIsNone(_find_sprite('^.^.testcard', source, root))
            outside = temp / 'outside'
            outside.touch()
            (images / 'link,ff9').symlink_to(outside)
            self.assertIsNone(_find_sprite('1WP_pics.link', source, root))

    def test_cli_html_and_wrong_filetype(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / 'example,af8'
            output = Path(temp) / 'example.html'
            source.write_bytes(_SETUP + b'Example text\n')
            self.assertEqual(main([str(source), str(output)]), 0)
            self.assertIn('Example text', output.read_text(encoding='utf-8'))
        with self.assertRaisesRegex(ValueError, 'page setup record'):
            convert_document(b'Draw\x00\x00', 'Mistyped Draw file')


if __name__ == '__main__':
    unittest.main()
