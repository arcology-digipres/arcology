"""Document font usage extraction, storage, derived missing-font report, CLI.

Covers:
  - Impression used-font style walk (unused styles ignored, deduped).
  - DrawFile font-table + text-object parsing (nested groups/transformed text,
    bounded/malformed input).
  - ``DocumentFont`` indexing from FORMAT_CONVERT details (direct + extraction
    scan), scoped replacement/idempotency, live completion hook, whole-table
    rebuild, and re-analysis reset cleanup.
  - ``flask document-fonts`` report + derived availability against a font
    manifest, including ``--missing`` and JSON output.

Run:
    SQLALCHEMY_DATABASE_URI=sqlite:///:memory: SECRET_KEY=test WORKER_API_KEY=test \\
        python -m unittest ci.test_document_fonts -v
"""

import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-document-fonts-test-secret')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')


# ---------------------------------------------------------------------------
# Synthetic DrawFile builder
# ---------------------------------------------------------------------------

def _draw_object(type_id: int, body: bytes) -> bytes:
    return struct.pack('<II', type_id, 8 + len(body)) + body


def _draw_font_table(entries: list[tuple[int, str]]) -> bytes:
    payload = b''.join(bytes([fid]) + name.encode('ascii') + b'\x00'
                       for fid, name in entries)
    return _draw_object(0, payload)


def _draw_text_object(font_id: int, text: str, *, transformed: bool = False) -> bytes:
    bbox = b'\x00' * 16
    if transformed:
        fields = bytearray(56)
        struct.pack_into('<I', fields, 36, font_id)
        body = bbox + bytes(fields) + text.encode('ascii') + b'\x00'
        return _draw_object(12, body)
    fields = struct.pack('<IIIIIII', 0, 0, font_id, 1600, 1600, 0, 0)
    body = bbox + fields + text.encode('ascii') + b'\x00'
    return _draw_object(1, body)


def _draw_group(children: bytes) -> bytes:
    bbox = b'\x00' * 16
    return _draw_object(6, bbox + (b'Group' + b'\x00' * 7) + children)


def _drawfile_bytes(*objects: bytes) -> bytes:
    return b'Draw' + b'\x00' * 36 + b''.join(objects)


def _mk_analysis(db, artefact_id):
    from arcology_shared.enums import AnalysisType
    from myapp.database import Analysis, AnalysisStatus
    analysis = Analysis(
        artefact_id=artefact_id,
        analysis_type=AnalysisType.FORMAT_CONVERT,
        status=AnalysisStatus.COMPLETED,
        success=True,
    )
    db.session.add(analysis)
    db.session.flush()
    return analysis


class TestWorkerFontExtraction(unittest.TestCase):

    def test_impression_used_fonts_walks_used_styles_only(self):
        from worker.arcworker.tools.documents import _collect_impression_used_fonts

        class Entry:
            def __init__(self, entry_type):
                self.type = entry_type

        text_type = object()
        entry_used = Entry(text_type)
        entry_other = Entry(object())
        styles = {
            1: SimpleNamespace(font_style_name='Trinity.Medium'),
            2: SimpleNamespace(font_style_name='Plantin.Bold'),
            3: SimpleNamespace(font_style_name='Plantin.Bold'),
            4: SimpleNamespace(font_style_name=''),
        }
        stories = {
            entry_used: SimpleNamespace(paragraphs=[
                SimpleNamespace(items=[
                    SimpleNamespace(style_slots=(1,)),
                    SimpleNamespace(style_slots=(2,)),
                    SimpleNamespace(),  # non-run item without style_slots
                ]),
            ]),
            entry_other: SimpleNamespace(paragraphs=[
                SimpleNamespace(items=[SimpleNamespace(style_slots=(3,))]),
            ]),
        }

        def story(entry):
            value = stories[entry]
            if isinstance(value, Exception):
                raise value
            return value

        document = SimpleNamespace(
            dictionary=[entry_used, entry_other],
            story=story,
        )
        converter = SimpleNamespace(
            resolve_style=lambda slots: styles[slots[0]],
        )
        # Second item's duplicate style + blank name + non-text entries ignored.
        self.assertEqual(
            _collect_impression_used_fonts(document, converter, text_type),
            ['Plantin.Bold', 'Trinity.Medium'],
        )

    def test_impression_incomplete_story_or_style_scan_raises(self):
        from unittest.mock import Mock
        from worker.arcworker.tools.documents import _collect_impression_used_fonts

        text_type = object()
        entry = SimpleNamespace(type=text_type)
        document = SimpleNamespace(dictionary=[entry], story=Mock(side_effect=ValueError))
        with self.assertRaisesRegex(OSError, 'could not read an Impression story'):
            _collect_impression_used_fonts(document, None, text_type)

        document.story = Mock(return_value=SimpleNamespace(paragraphs=[
            SimpleNamespace(items=[SimpleNamespace(style_slots=(1,))]),
        ]))
        converter = SimpleNamespace(resolve_style=Mock(side_effect=ValueError))
        with self.assertRaisesRegex(OSError, 'could not resolve an Impression text style'):
            _collect_impression_used_fonts(document, converter, text_type)

    def test_impression_font_scan_does_not_swallow_conversion_deadline(self):
        import signal
        from worker.arcworker.analyses.images import _conversion_timeout, _ConversionDeadlineExceeded
        from worker.arcworker.tools.documents import _collect_impression_used_fonts

        text_type = object()
        entry = SimpleNamespace(type=text_type)
        document = SimpleNamespace(
            dictionary=[entry], story=lambda entry: signal.raise_signal(signal.SIGALRM),
        )
        with self.assertRaises(_ConversionDeadlineExceeded), _conversion_timeout(60):
            _collect_impression_used_fonts(document, None, text_type)

    def test_impression_font_scan_timeout_keeps_text_preview(self):
        from unittest.mock import Mock, patch
        from arcology_shared.enums import ArtefactType
        from worker.arcworker.analyses.images import _convert_file_to_outputs

        worker = SimpleNamespace(save_output_file=lambda path, name, **kwargs: name)
        scan = Mock(side_effect=TimeoutError)
        convert = Mock(return_value={
            'success': True, 'text': 'Impression preview', 'scan_fonts': scan,
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.dict('worker.arcworker.analyses.images._DOCUMENT_TEXT_CONVERTERS',
                           {ArtefactType.ACORN_IMPRESSION: convert}),
                patch('worker.arcworker.analyses.images.render_document_pdf') as render_pdf,
            ):
                outputs, error, warnings = _convert_file_to_outputs(
                    worker, root / 'source,bc5', ArtefactType.ACORN_IMPRESSION, root, None, 'test',
                )
        convert.assert_called_once_with(root / 'source,bc5', defer_font_scan=True)
        render_pdf.assert_called_once_with(root / 'source,bc5', root / 'test_0_document.pdf', impression=True)
        scan.assert_called_once_with()
        self.assertIsNone(error)
        self.assertEqual(warnings, ['Impression font scan timed out.'])
        preview, pdf = outputs
        self.assertEqual(pdf['type'], 'document_pdf')
        self.assertEqual(preview['text'], 'Impression preview')
        self.assertTrue(preview['font_scan_incomplete'])

    def test_drawfile_used_fonts_top_level_nested_and_transformed(self):
        from worker.arcworker.tools.images_acorn import drawfile_used_fonts

        data = _drawfile_bytes(
            _draw_font_table([
                (1, 'Trinity.Medium'),
                (2, 'Unused.Font'),
                (3, 'Nested.Font'),
                (4, 'Homerton.Medium'),
            ]),
            _draw_text_object(1, 'hello'),
            _draw_text_object(2, '   '),  # used only in a blank text object
            _draw_group(_draw_text_object(3, 'nested')),
            _draw_text_object(4, 'transformed', transformed=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'draw,AFF'
            path.write_bytes(data)
            self.assertEqual(
                drawfile_used_fonts(path),
                ['Homerton.Medium', 'Nested.Font', 'Trinity.Medium'],
            )

    def test_drawfile_text_area_font_switches(self):
        from worker.arcworker.tools.images_acorn import _drawfile_used_fonts_from_buffer

        text = (
            b'\\!1/\\F0 Trinity.Medium 12/\\F12 Homerton.Bold 12/'
            b'\\F1 Unused.Font 12/\\0/first\\12/second\\1/   \x00'
        )
        area = _draw_object(9, bytes(16) + _draw_object(10, bytes(16)) + bytes(20) + text)
        self.assertEqual(_drawfile_used_fonts_from_buffer(_drawfile_bytes(area)),
                         ['Homerton.Bold', 'Trinity.Medium'])

    def test_drawfile_text_area_preserves_text_after_fixed_controls(self):
        from worker.arcworker.tools.images_acorn import _draw_text_area_used_faces

        text = (
            b'\\F0 Break.Font 12/\\F1 Align.Font 12/\\F2 Underline.Font 12/'
            b'\\F3 Move.Font 12/\\F4 Comment.Font 12/'
            b'\\0/\\\nfirst\\1/\\ADsecond\\2/\\U.third\\3/\\V-1.5fourth'
            b'\\4/\\; pretend text / \\0/fake\n'
        )
        self.assertEqual(_draw_text_area_used_faces(iter(text)), {
            'Break.Font', 'Align.Font', 'Underline.Font', 'Move.Font',
        })

    def test_drawfile_text_area_switch_beyond_one_mib_and_across_chunk_boundary(self):
        from worker.arcworker.tools.images_acorn import _drawfile_used_fonts_from_buffer

        padding = b' ' * (1024 * 1024 + 4095)
        text = padding + b'\\F12 Late.Font 12/\\12/Late text\x00'
        area = _draw_object(9, bytes(16) + _draw_object(10, bytes(16)) + bytes(20) + text)
        self.assertEqual(_drawfile_used_fonts_from_buffer(_drawfile_bytes(area)), ['Late.Font'])

    def test_drawfile_text_after_a_chunk_of_whitespace(self):
        from worker.arcworker.tools.images_acorn import _drawfile_used_fonts_from_buffer

        data = _drawfile_bytes(
            _draw_font_table([(1, 'Visible.Font'), (2, 'Blank.Font')]),
            _draw_text_object(1, ' ' * 4096 + 'visible', transformed=True),
            _draw_text_object(2, ' ' * 8192),
        )
        self.assertEqual(_drawfile_used_fonts_from_buffer(data), ['Visible.Font'])

    def test_drawfile_ignores_tag_metadata_after_the_enclosed_object(self):
        from worker.arcworker.tools.images_acorn import _drawfile_used_fonts_from_buffer

        tagged = _draw_object(7, bytes(20) + _draw_text_object(1, 'actual text')
                              + _draw_text_object(2, 'tag metadata'))
        data = _drawfile_bytes(_draw_font_table([(1, 'Actual.Font'), (2, 'False.Font')]), tagged)
        self.assertEqual(_drawfile_used_fonts_from_buffer(data), ['Actual.Font'])

    def test_drawfile_font_scan_timeout_keeps_the_preview(self):
        from unittest.mock import patch
        from arcology_shared.enums import ArtefactType
        from worker.arcworker.analyses.images import _convert_file_to_outputs

        worker = SimpleNamespace(save_output_file=lambda path, name, **kwargs: name)
        for error_type, warning in (
            (TimeoutError, 'DrawFile font scan timed out.'),
            (OSError, 'DrawFile font scan incomplete: test failure'),
        ):
            with self.subTest(error_type=error_type), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with patch('worker.arcworker.analyses.images.convert_draw', return_value={
                    'success': True, 'svg_path': root / 'rendered.svg',
                }), patch(
                    'worker.arcworker.tools.images_acorn.open_sector_reader',
                    side_effect=error_type('test failure'),
                ):
                    outputs, error, warnings = _convert_file_to_outputs(
                        worker, root / 'source.draw', ArtefactType.ACORN_DRAW, root, None, 'test',
                    )
                self.assertIsNone(error)
                self.assertEqual(warnings, [warning])
                [preview] = outputs
                self.assertEqual(preview['filename'], 'test_0_draw.svg')
                self.assertTrue(preview['font_scan_incomplete'])

    def test_drawfile_object_limits_are_reported_as_incomplete(self):
        from unittest.mock import patch
        from worker.arcworker.tools.images_acorn import (
            DrawFontScanLimitError,
            _drawfile_used_fonts_from_buffer,
        )

        text = _draw_text_object(1, 'text')
        data = _drawfile_bytes(_draw_font_table([(1, 'Actual.Font')]), _draw_group(text))
        with patch('worker.arcworker.tools.images_acorn._DRAW_MAX_DEPTH', 0):
            with self.assertRaises(DrawFontScanLimitError):
                _drawfile_used_fonts_from_buffer(data)
        with patch('worker.arcworker.tools.images_acorn._DRAW_MAX_OBJECTS', 1):
            with self.assertRaises(DrawFontScanLimitError):
                _drawfile_used_fonts_from_buffer(data)

    def test_drawfile_object_limit_counts_across_groups(self):
        from unittest.mock import patch
        from worker.arcworker.tools.images_acorn import (
            DrawFontScanLimitError,
            _drawfile_used_fonts_from_buffer,
        )

        group = _draw_group(_draw_text_object(1, 'text'))
        data = _drawfile_bytes(group, group)
        with patch('worker.arcworker.tools.images_acorn._DRAW_MAX_OBJECTS', 3):
            with self.assertRaises(DrawFontScanLimitError):
                _drawfile_used_fonts_from_buffer(data)

    def test_drawfile_text_requires_a_terminator_within_its_object(self):
        from worker.arcworker.tools.images_acorn import DrawFontScanError, _drawfile_used_fonts_from_buffer

        area = _draw_object(9, bytes(36) + b'\\F0 Test.Face 12/\\0/Text')
        text = _draw_text_object(1, 'Text')
        text_without_nul = text[:4] + struct.pack('<I', len(text) - 1) + text[8:-1]
        for obj in (area, text_without_nul):
            with self.subTest(type_id=obj[0]), self.assertRaises(DrawFontScanError):
                _drawfile_used_fonts_from_buffer(_drawfile_bytes(obj))

    def test_drawfile_used_fonts_rejects_a_partial_inventory(self):
        from worker.arcworker.tools.images_acorn import DrawFontScanError, drawfile_used_fonts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'draw'
            path.write_bytes(b'not a drawfile')
            self.assertEqual(drawfile_used_fonts(path), [])
            valid_prefix = _drawfile_bytes(_draw_font_table([(1, 'Actual.Font')]),
                                           _draw_text_object(1, 'actual text'))
            path.write_bytes(valid_prefix + struct.pack('<II', 1, 100))
            with self.assertRaises(DrawFontScanError):
                drawfile_used_fonts(path)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from myapp.app import create_app
        from myapp.extensions import db as _db
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.db = _db
        with cls.app.app_context():
            _db.create_all()

    def setUp(self):
        self.ctx = self.app.app_context()
        self.ctx.push()
        self._clear()

    def tearDown(self):
        self.db.session.rollback()
        self.ctx.pop()

    def _clear(self):
        from myapp.database import (
            Analysis,
            Artefact,
            DocumentFont,
            Item,
            Partition,
        )
        DocumentFont.query.delete()
        Analysis.query.delete()
        Partition.query.delete()
        Artefact.query.delete()
        Item.query.delete()
        self.db.session.commit()

    def _item_artefact(self, label='doc'):
        from arcology_shared.enums import ArtefactType
        from myapp.database import Artefact, Item
        item = Item(name='Font Item')
        self.db.session.add(item)
        self.db.session.flush()
        art = Artefact(
            item_id=item.id, label=label, artefact_type=ArtefactType.ACORN_IMPRESSION,
            original_filename=label, storage_path=label,
        )
        self.db.session.add(art)
        self.db.session.flush()
        return item, art


class TestDocumentFontStorage(_Base):

    def test_handle_direct_and_extraction_usage(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import handle_document_fonts
        _item, art = self._item_artefact()
        analysis = _mk_analysis(self.db, art.id)
        handle_document_fonts(analysis, {
            'mode': 'extraction_scan',
            'outputs': [
                {'type': 'text', 'tool': 'riscos-impression',
                 'source_file': 'Docs/Book',
                 'fonts_used': ['Trinity.Medium', 'Plantin.Bold']},
                {'type': 'image', 'tool': 'drawfile_render',
                 'source_file': 'Art/Picture',
                 'fonts_used': ['Homerton.Medium']},
                {'type': 'text', 'tool': 'builtin', 'source_file': 'ReadMe'},
            ],
        })
        self.db.session.commit()
        rows = DocumentFont.query.filter_by(artefact_id=art.id).all()
        by_name = {row.font_name: row for row in rows}
        self.assertEqual(set(by_name), {
            'Trinity.Medium', 'Plantin.Bold', 'Homerton.Medium'})
        self.assertEqual(by_name['Trinity.Medium'].converter, 'impression')
        self.assertEqual(by_name['Trinity.Medium'].file_path, 'Docs/Book')
        self.assertEqual(by_name['Trinity.Medium'].family, 'Trinity')
        self.assertEqual(by_name['Trinity.Medium'].weight, 'medium')
        self.assertEqual(by_name['Plantin.Bold'].weight, 'bold')
        self.assertEqual(by_name['Homerton.Medium'].converter, 'drawfile')
        self.assertEqual(by_name['Homerton.Medium'].file_path, 'Art/Picture')

    def test_scoped_replacement_and_stale_cleanup(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import handle_document_fonts
        _item, art = self._item_artefact()
        analysis = _mk_analysis(self.db, art.id)
        details = {'outputs': [
            {'tool': 'riscos-impression', 'source_file': 'a',
             'fonts_used': ['Font.One']},
            {'tool': 'drawfile_render', 'source_file': 'b',
             'fonts_used': ['Font.Two']},
        ]}
        handle_document_fonts(analysis, details)
        self.db.session.commit()
        handle_document_fonts(analysis, details)  # idempotent re-run
        self.db.session.commit()
        self.assertEqual(DocumentFont.query.filter_by(artefact_id=art.id).count(), 2)

        # Re-run touching only path 'a' with new font; path 'b' must survive.
        handle_document_fonts(analysis, {'outputs': [
            {'tool': 'riscos-impression', 'source_file': 'a',
             'fonts_used': ['Font.Three']},
        ]})
        self.db.session.commit()
        rows = {
            (row.file_path, row.font_name)
            for row in DocumentFont.query.filter_by(artefact_id=art.id)
        }
        self.assertEqual(rows, {('a', 'Font.Three'), ('b', 'Font.Two')})

        # A failed retry or incomplete font scan carries no replacement data.
        for retry in (
            {'failed_conversions': [{'source_file': 'a'}]},
            {'outputs': [{'source_file': 'a', 'font_scan_incomplete': True}]},
            {'outputs': [{'source_file': 'a', 'tool': 'riscos-impression'}]},
        ):
            handle_document_fonts(analysis, {'mode': 'extraction_scan', **retry})
            self.db.session.commit()
            self.assertEqual({
                (row.file_path, row.font_name) for row in DocumentFont.query
            }, {('a', 'Font.Three'), ('b', 'Font.Two')})

        # A successful conversion of path 'a' with no fonts clears its stale row.
        handle_document_fonts(analysis, {'outputs': [
            {'tool': 'riscos-impression', 'source_file': 'a', 'fonts_used': []},
        ]})
        self.db.session.commit()
        rows = {
            (row.file_path, row.font_name)
            for row in DocumentFont.query.filter_by(artefact_id=art.id)
        }
        self.assertEqual(rows, {('b', 'Font.Two')})

    def test_partition_path_collisions_are_scoped_in_live_index_and_rebuild(self):
        from arcology_shared.hints import HintKey
        from myapp.database import DocumentFont, FilesystemType, Partition
        from myapp.services.document_fonts import (
            collect_document_font_report,
            handle_document_fonts,
            rebuild_document_fonts,
        )

        _, artefact = self._item_artefact()
        left, right = [
            Partition(artefact_id=artefact.id, partition_index=index,
                      filesystem=FilesystemType.ADFS)
            for index in range(2)
        ]
        self.db.session.add_all([left, right])
        self.db.session.flush()

        def convert(partition, fonts, *, legacy=False):
            analysis = _mk_analysis(self.db, artefact.id)
            details = {'outputs': [{
                'tool': 'riscos-impression', 'source_file': 'Docs/Report',
                'fonts_used': fonts,
            }]}
            if legacy:
                analysis.hints = json.dumps({HintKey.PARTITION_UUID: partition.uuid})
            else:
                details[HintKey.PARTITION_UUID] = partition.uuid
            analysis.details = json.dumps(details)
            handle_document_fonts(analysis, details)
            self.db.session.flush()

        convert(left, ['Shared.Font', 'Left.Old'], legacy=True)
        convert(right, ['Shared.Font', 'Right.Font'])
        convert(left, ['Shared.Font', 'Left.New'])

        expected = {
            (left.id, 'Shared.Font'), (left.id, 'Left.New'),
            (right.id, 'Shared.Font'), (right.id, 'Right.Font'),
        }
        self.assertEqual({(row.partition_id, row.font_name) for row in DocumentFont.query}, expected)
        rebuild_document_fonts()
        self.assertEqual({(row.partition_id, row.font_name) for row in DocumentFont.query}, expected)
        with tempfile.TemporaryDirectory() as empty:
            report = collect_document_font_report(font_filter='Shared.Font', font_dirs=[empty])
        [entry] = report['fonts']
        self.assertEqual(entry['documents'], 2)
        self.assertEqual(entry['occurrences'], 2)

    def test_live_completion_hook_populates_document_fonts(self):
        from myapp.database import DocumentFont, SearchDocument
        from myapp.services.search_index import populate_search_index_from_analysis
        _item, art = self._item_artefact()
        analysis = _mk_analysis(self.db, art.id)
        analysis.details = json.dumps({
            'mode': 'extraction_scan',
            'outputs': [{
                'type': 'text', 'tool': 'riscos-impression',
                'source_file': 'Docs/Book', 'text': 'body',
                'fonts_used': ['Trinity.Medium', 'X' * 256, 'bad\x00name'],
            }],
            'fonts_used': ['Trinity.Medium', 'X' * 256, 'bad\x00name'],
        })
        populate_search_index_from_analysis(analysis)
        self.db.session.commit()
        rows = DocumentFont.query.filter_by(artefact_id=art.id).all()
        self.assertEqual([row.font_name for row in rows], ['Trinity.Medium'])
        self.assertEqual(SearchDocument.query.filter_by(
            artefact_id=art.id, file_path='Docs/Book',
        ).one().content, 'body')

    def test_rebuild_document_fonts(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import rebuild_document_fonts
        _item, art = self._item_artefact()
        for fonts in (['Font.A'], ['Font.B', 'Font.A']):
            analysis = _mk_analysis(self.db, art.id)
            analysis.details = json.dumps({
                'outputs': [{
                    'tool': 'drawfile_render', 'source_file': f'f{len(fonts)}',
                    'fonts_used': [*fonts, 'X' * 256],
                }],
            })
        self.db.session.commit()
        counts = rebuild_document_fonts()
        self.db.session.commit()
        self.assertEqual(counts, {'analyses': 2, 'with_fonts': 2})
        self.assertEqual(
            sorted(row.font_name for row in DocumentFont.query),
            ['Font.A', 'Font.A', 'Font.B'],
        )

    def test_reanalysis_reset_clears_document_fonts(self):
        from myapp.database import DocumentFont
        from myapp.services.artefact_lifecycle import reset_artefact_for_reanalysis
        _item, art = self._item_artefact()
        self.db.session.add(DocumentFont(
            artefact_id=art.id, file_path='Docs/Book', converter='impression',
            font_name='Trinity.Medium'))
        self.db.session.commit()
        reset_artefact_for_reanalysis(art)
        self.db.session.commit()
        self.assertEqual(DocumentFont.query.filter_by(artefact_id=art.id).count(), 0)


class TestDocumentFontsCLI(_Base):

    def _seed(self):
        from myapp.services.document_fonts import handle_document_fonts
        item, art = self._item_artefact()
        analysis = _mk_analysis(self.db, art.id)
        handle_document_fonts(analysis, {
            'outputs': [
                {'tool': 'riscos-impression', 'source_file': 'Docs/Book',
                 'fonts_used': ['Trinity.Medium', 'Trinity.Unmapped', 'Missing.Font', 'Bad.Face', 'DejaVu Sans']},
                {'tool': 'drawfile_render', 'source_file': 'Art/Pic',
                 'fonts_used': ['Trinity.Medium', 'Trinity.Unmapped']},
            ],
        })
        self.db.session.commit()
        return item, art

    def test_report_and_missing_filter_json(self):
        self._seed()
        fixture = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
        if not fixture.is_file() or shutil.which('fc-scan') is None:
            self.skipTest('Requires the DejaVu Sans test font and fontconfig')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copyfile(fixture, root / 'renamed.ttf')
            (root / 'bad.otf').write_bytes(b'not a font')
            (root / 'font-mapping.json').write_text(
                json.dumps({'Trinity.Medium': 'renamed.ttf', 'Bad.Face': 'bad.otf'}),
                encoding='utf-8',
            )
            runner = self.app.test_cli_runner()
            args = ['document-fonts', '--font-dir', str(root), '--json']
            result = runner.invoke(args=args)
            self.assertEqual(result.exit_code, 0, result.output)
            report = json.loads(result.output)
            self.assertTrue(report['manifest_found'])
            by_name_and_format = {
                (entry['font_name'], tuple(entry['formats'])): entry
                for entry in report['fonts']
            }
            trinity = by_name_and_format['Trinity.Medium', ('drawfile', 'impression')]
            self.assertTrue(trinity['available'])
            self.assertEqual(trinity['documents'], 2)
            self.assertEqual(trinity['occurrences'], 2)
            self.assertTrue(by_name_and_format['DejaVu Sans', ('impression',)]['available'])
            self.assertTrue(by_name_and_format['Trinity.Unmapped', ('drawfile',)]['available'])
            self.assertFalse(by_name_and_format['Trinity.Unmapped', ('impression',)]['available'])

            result = runner.invoke(args=[*args, '--missing'])
            self.assertEqual(result.exit_code, 0, result.output)
            missing = json.loads(result.output)['fonts']
            self.assertEqual(
                [(entry['font_name'], entry['formats']) for entry in missing],
                [('Bad.Face', ['impression']), ('Missing.Font', ['impression']),
                 ('Trinity.Unmapped', ['impression'])],
            )

    def test_drawfile_report_uses_worker_inventory_for_system_families(self):
        from unittest.mock import patch
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import collect_document_font_report

        _, artefact = self._item_artefact()
        self.db.session.add_all([
            DocumentFont(artefact_id=artefact.id, converter='drawfile', font_name=name)
            for name in ('WorkerSystem.Bold', r'\FWorkerSystem.Bold\ELatin1',
                         'Unavailable.Font', 'Zapf.Chancery', 'Zapf. Chancery', 'Zapf.Dingbats')
        ])
        self.db.session.commit()
        with tempfile.TemporaryDirectory() as tmp:
            inventory = Path(tmp) / 'drawfile.json'
            inventory.write_text(json.dumps({
                'drawfile_families': ['worker system', 'arcology face zapf.chancery'],
                'uses_shared_fonts': False,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'ARCOLOGY_DRAWFILE_FONT_INVENTORY': str(inventory)}):
                report = collect_document_font_report()
                self.assertTrue(report['manifest_found'])
                self.assertEqual({row['font_name']: row['available'] for row in report['fonts']},
                                 {'WorkerSystem.Bold': True, 'Unavailable.Font': False,
                                  r'\FWorkerSystem.Bold\ELatin1': True,
                                  'Zapf.Chancery': True, 'Zapf. Chancery': False, 'Zapf.Dingbats': False})
                offline = collect_document_font_report(font_dirs=[tmp])
                self.assertTrue(all(row['available'] is None for row in offline['fonts']))

    def test_impression_availability_uses_only_the_active_font_tree(self):
        from unittest.mock import patch
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import collect_document_font_report

        _, artefact = self._item_artefact()
        self.db.session.add(DocumentFont(
            artefact_id=artefact.id, converter='impression', font_name='Test.Font',
        ))
        self.db.session.commit()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'unusable.otf').write_bytes(b'not a font')
            inventory = root / 'inventory.json'
            inventory.write_text(json.dumps({
                'drawfile_families': ['worker system'], 'uses_shared_fonts': False,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'ARCOLOGY_DRAWFILE_FONT_INVENTORY': str(inventory)}), patch(
                'myapp.services.document_fonts.default_font_roots', return_value=[root],
            ):
                self.assertIsNone(collect_document_font_report()['fonts'][0]['available'])
                self.assertFalse(collect_document_font_report(font_dirs=[root])['fonts'][0]['available'])
                inventory.write_text(json.dumps({
                    'drawfile_families': ['worker system'], 'uses_shared_fonts': False,
                    'impression_aliases': ['testfont'],
                }), encoding='utf-8')
                self.assertTrue(collect_document_font_report()['fonts'][0]['available'])

    def test_impression_report_treats_invalid_font_mapping_as_unknown(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import collect_document_font_report

        _, artefact = self._item_artefact()
        self.db.session.add_all([
            DocumentFont(artefact_id=artefact.id, converter='impression', font_name=name)
            for name in ('External.Font', 'Helvetica')
        ])
        self.db.session.commit()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'font-mapping.json').write_text(
                '{"External.Font": "~arcology-missing-user-for-font-tests/font.ttf"}', encoding='utf-8',
            )
            for _ in range(2):
                report = collect_document_font_report(font_dirs=[root])
                self.assertEqual({row['font_name']: row['available'] for row in report['fonts']},
                                 {'External.Font': None, 'Helvetica': True})

    def test_terminal_report_escapes_controls_without_changing_json(self):
        from myapp.database import DocumentFont

        _, artefact = self._item_artefact()
        name = 'Élan\nNext\x1b[2J'
        self.db.session.add(DocumentFont(artefact_id=artefact.id, font_name=name))
        self.db.session.commit()
        runner = self.app.test_cli_runner()
        with tempfile.TemporaryDirectory() as tmp:
            args = ['document-fonts', '--font-dir', tmp]
            table = runner.invoke(args=args)
            self.assertEqual(table.exit_code, 0, table.output)
            self.assertIn(r'Élan\nNext\x1b[2J', table.output)
            self.assertNotIn('\x1b', table.output)
            structured = runner.invoke(args=[*args, '--json'])
            self.assertEqual(structured.exit_code, 0, structured.output)
            self.assertEqual(json.loads(structured.output)['fonts'][0]['font_name'], name)

    def test_report_font_filter_is_literal_and_casefolded(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import collect_document_font_report

        _, artefact = self._item_artefact()
        self.db.session.add_all([
            DocumentFont(artefact_id=artefact.id, font_name='Élan_100%'),
            DocumentFont(artefact_id=artefact.id, font_name='ÉlanX1000'),
        ])
        self.db.session.commit()
        with tempfile.TemporaryDirectory() as tmp:
            report = collect_document_font_report(font_filter='éLAN_100%', font_dirs=[tmp])
        self.assertEqual([row['font_name'] for row in report['fonts']], ['Élan_100%'])

    def test_drawfile_mapping_file_and_collection_inventory(self):

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            collection = root / 'collection.ttc'
            collection.touch()
            mapping = root / 'font-mapping.json'
            with tempfile.NamedTemporaryFile(suffix='.otf') as external:
                mapping.write_text(json.dumps({
                    'Mapped.Bold': 'collection.ttc', 'Unavailable.Bold': external.name,
                }), encoding='utf-8')
                self._assert_drawfile_inventory(root, mapping, collection)

    def _assert_drawfile_inventory(self, root, mapping, collection):
        from unittest.mock import patch
        from myapp.services.document_fonts import _drawfile_families, _font_resources

        def scan(path):
            return ['Actual Family' if path in (collection, root) else 'External Family']

        with patch('myapp.services.document_fonts.fontconfig_available', return_value=True), patch(
            'myapp.services.document_fonts.font_families', side_effect=scan,
        ):
            for source in (root, mapping):
                files, found = _font_resources([source])
                self.assertTrue(found)
                self.assertEqual(files, [collection])
                self.assertEqual(
                    _drawfile_families([source]), {'actualfamily', 'mapped'},
                )

    def test_inventory_follows_font_directory_links_without_cycles(self):
        from myapp.services.document_fonts import _font_resources

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'mounted'
            root.mkdir()
            linked_fonts = Path(tmp) / 'linked-fonts'
            linked_fonts.mkdir()
            (linked_fonts / 'face.otf').touch()
            (linked_fonts / 'cycle').symlink_to(root, target_is_directory=True)
            (root / 'link').symlink_to(linked_fonts, target_is_directory=True)
            files, found = _font_resources([root])
            self.assertTrue(found)
            self.assertEqual(files, [root / 'link' / 'face.otf'])

    def test_missing_without_manifest_errors(self):
        self._seed()
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.app.test_cli_runner()
            result = runner.invoke(args=[
                'document-fonts', '--font-dir', tmp, '--missing'])
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn('No font manifest found', result.output)


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
