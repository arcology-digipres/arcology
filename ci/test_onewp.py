"""Regression tests for the standalone 1st Word Plus converter."""

import unittest
from contextlib import redirect_stderr
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from arcology_shared.onewp import MAX_DOCUMENT_BYTES, convert_text, sprite_reference_paths
from worker.arcworker.onewp import _find_sprite, convert_document, main

_SETUP = b'\x1f06601030305800\n'


class TestOneWordPlus(unittest.TestCase):
    def test_release_2_sample_links_native_footnotes_to_their_bodies(self):
        data = (Path(__file__).parent / 'fixtures' / '1WpDoc,af8').read_bytes()
        html, warnings = convert_document(data, 'Release 2 fixture', lambda name, origin: name.encode())
        self.assertEqual(warnings, [])
        self.assertEqual(html.count('<figure data-sprite-column='), 2)
        self.assertLess(html.index('data-sprite-column="23"'), html.index('data-sprite-column="7"'))
        self.assertGreater(html.index('data-sprite-column="23"'), html.index('<div class="page-break">'))
        for n in range(1, 4):
            self.assertIn(f'href="#footnote-{n}" role="doc-noteref"', html)
            self.assertIn(f'id="footnote-{n}" role="doc-footnote"', html)
        self.assertLess(html.index('NOTE TWO ONLY'), html.index('<div class="page-break">'))
        self.assertGreater(html.index('NOTE THREE ONLY'), html.index('<div class="page-break">'))
        self.assertNotIn('000700000002', html)

        text, warnings = convert_text(data)
        self.assertEqual(warnings, [])
        self.assertIn('REF ONE[1]', text)
        self.assertIn('REF TWO[2]', text)
        self.assertIn('REF THREE[3]', text)
        self.assertIn('NOTE ONE START\n   NOTE ONE END', text)
        self.assertIn('NOTE THREE ONLY', text)

    def test_native_footnote_separator_between_body_and_note_block(self):
        data = (Path(__file__).parent / 'fixtures' / '1WpDocFN,af8').read_bytes()
        html, warnings = convert_document(data, 'Footnote format fixture', lambda name, origin: name.encode())
        self.assertEqual(warnings, [])
        separator = ('<hr class="footnote-separator" style="--onewp-note-rule: 17ch; '
                     '--onewp-note-above: 2; --onewp-note-below: 3">')
        self.assertEqual(html.count(separator), 2)
        self.assertLess(html.index(separator), html.index('NOTE ONE START'))
        self.assertGreater(html.rindex(separator), html.index('REF THREE'))
        self.assertLess(html.rindex(separator), html.index('NOTE THREE ONLY'))

        disabled = data.replace(b'\x1fF0230017', b'\x1fF0030017')
        html, _ = convert_document(disabled, 'No rule', lambda name, origin: name.encode())
        self.assertNotIn('<hr class="footnote-separator"', html)

    def test_picture_records_after_conditional_page_breaks(self):
        data = (Path(__file__).parent / 'fixtures' / '1WpDoc2,af8').read_bytes()
        pictures = []

        def load_picture(name, origin):
            pictures.append(name)
            return b'png'

        html, warnings = convert_document(data, 'Release 2 picture fixture', load_picture)
        self.assertEqual(warnings, [])
        self.assertEqual(pictures, [
            'PPJSite.!PPJunior.Sprites',
            'PPJSite.!PPJunior.Sprites22',
            'ADFS::1WP_Prog.$.!1stWord+.!Sprites',
            'PPJSite.!PPJunior.!Sprites',
            'ADFS::1WP_Prog.$.!1stWord+.1wp_sprite',
            'ADFS::1WP_Prog.$.!1stWord+.1wp_sprite',
        ])
        self.assertIn('data-sprite-column="19"', html)
        self.assertIn('data-sprite-column="12"', html)
        text, warnings = convert_text(data)
        self.assertEqual(warnings, [])
        self.assertNotIn('PPJSite', text)
        self.assertIn('REF TWO[2]', text)
        self.assertIn('NOTE THREE ONLY', text)
    def test_sprite_paths_are_rebased_as_document_moves_deeper(self):
        expected = [
            'PenDTP/!PenDTP/!Sprites22',
            'foo/Tools', 'foo/bar/Tools22', 'foo/bar/baz/Sprites',
            'PPJSite/!PPJunior/Sprites', 'PPJSite/!PPJunior/Sprites22', 'PPJSite/!PPJunior/!Sprites',
        ]
        for filename, location in (
            ('1WpDoc3,af8', PurePosixPath('1WpDoc3')),
            ('1WpDoc4,af8', PurePosixPath('foo/1WpDoc4')),
            ('1WpDoc5,af8', PurePosixPath('foo/bar/1WpDoc5')),
        ):
            with self.subTest(filename=filename):
                resolved = []

                def load_picture(name, origin, *, document=location, collected=resolved):
                    paths = sprite_reference_paths(name, document, origin=origin)
                    collected.extend(path.as_posix() for path in paths)
                    return b'png'

                data = (Path(__file__).parent / 'fixtures' / filename).read_bytes()
                _, warnings = convert_document(data, filename, load_picture)
                self.assertEqual(warnings, [])
                self.assertEqual(resolved, expected)
        self.assertEqual(sprite_reference_paths('Tools', PurePosixPath('foo/Doc'), origin=3), ())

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
        self.assertLess(html.index('<div class="page-break"></div>'), html.index('Page two'))
        self.assertIn('Footnote body unavailable">[2]</sup>.', html)
        self.assertIn('Finished.', html)
        self.assertNotIn(']011', html)
        self.assertNotIn('printer code', html)
        self.assertEqual(len(warnings), 2)

    def test_exports_the_ruler_settings_in_untitled(self):
        class Rulers(HTMLParser):
            def __init__(self):
                super().__init__()
                self.records = []

            def handle_starttag(self, tag, attrs):
                settings = dict(attrs)
                if tag == 'div' and settings.get('class') == 'ruler':
                    self.records.append(settings)

        data = (Path(__file__).parent / 'fixtures' / 'untitled,af8').read_bytes()
        html, warnings = convert_document(data, 'Untitled')
        self.assertEqual(warnings, [])
        parsed = Rulers()
        parsed.feed(html)
        self.assertEqual(
            [(r['data-pitch'], r['data-ruler-length'], r['data-justify'],
              r['data-tab-leader'], r['data-line-spacing']) for r in parsed.records],
            [
                ('pica', '65', 'off', 'spaces', '1'),
                ('expanded', '39', 'off', 'spaces', '1'),
                ('pica', '65', 'off', 'spaces', '1'),
                ('pica', '65', 'on', 'spaces', '1'),
                ('pica', '65', 'off', 'dots', '1'),
                ('pica', '62', 'off', 'spaces', '2'),
            ],
        )
        self.assertTrue(parsed.records[0]['data-tab-stops'].startswith('6,11,16,'))
        self.assertTrue(parsed.records[2]['data-tab-stops'].startswith('7,13,19,'))
        self.assertIn('--onewp-line-spacing: 2;', parsed.records[-1]['style'])

    def test_print_font_advances_follow_all_four_printer_pitches(self):
        try:
            from weasyprint import HTML
        except (ImportError, OSError):
            self.skipTest('WeasyPrint is an optional PDF dependency')

        glyphs = 'M0W1' * 9
        columns = (80, 96, 137, 48)
        edge_lines = [('0123456789' * 14)[:width] for width in columns]
        data = _SETUP + b''.join(
            b'\x1f9[' + b'.' * (width - 2) + b']' + f'{pitch}01\n{glyphs}\n{edge}\n'.encode()
            for pitch, (width, edge) in enumerate(zip(columns, edge_lines, strict=True))
        )
        html, warnings = convert_document(data, 'Pitch proof')
        self.assertEqual(warnings, [])

        document = HTML(string=html).render()
        # WeasyPrint calculates the ruler transform matrices while drawing.
        document.write_pdf()
        page, = document.pages
        self.assertEqual((page.width, page.height), (8.5 * 96, 11 * 96))
        rulers = [
            box for box in page._page_box.descendants()
            if box.__class__.__name__ == 'BlockBox' and box.element is not None
            and box.element.get('class') == 'ruler'
        ]
        self.assertEqual(len(rulers), 4)
        for ruler, expected, edge in zip(rulers, (10, 12, 17.16, 6), edge_lines, strict=True):
            line = next(box for box in ruler.children if box.__class__.__name__ == 'LineBox')
            run = next(box for box in ruler.descendants() if getattr(box, 'text', '') == glyphs)
            scale = ruler.transformation_matrix[0][0] if ruler.transformation_matrix is not None else 1
            cpi = len(glyphs) * 96 / (run.width * scale)
            self.assertAlmostEqual(cpi, expected, delta=0.015)
            self.assertAlmostEqual(line.height, 16)  # 96 CSS pixels per inch at six lines per inch
            self.assertIn(edge, [getattr(box, 'text', '') for box in ruler.descendants()])

    def test_picture_record_renders_in_document_order(self):
        data = _SETUP + b'Before\n\x1f80003000021WP_pics.Testcard\nAfter\n'
        html, warnings = convert_document(data, 'Example', lambda name, origin: name.encode())
        self.assertLess(html.index('Before'), html.index('<figure data-sprite-column='))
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
            qualified = 'ADFS::1WP_Prog.$.1WP_pics.Testcard'
            self.assertEqual(_find_sprite(qualified, source, root, volume='1wp_prog'), sprite)
            self.assertIsNone(_find_sprite(qualified, source, root, volume='OtherDisc'))
            self.assertIsNone(_find_sprite('ADFS::1WP_Prog.$.^.Testcard', source, root, volume='1WP_Prog'))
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

    def test_cli_rejects_oversized_documents(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / 'large,af8'
            output = Path(temp) / 'large.html'
            with source.open('wb') as stream:
                stream.write(_SETUP)
                stream.truncate(MAX_DOCUMENT_BYTES + 1)
            with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as result:
                main([str(source), str(output)])
            self.assertEqual(result.exception.code, 1)
            self.assertIn('exceeds the', errors.getvalue())
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
