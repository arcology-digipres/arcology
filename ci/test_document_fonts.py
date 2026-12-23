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
        entry_bad = Entry(text_type)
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
            entry_bad: RuntimeError('unreadable story'),
        }

        def story(entry):
            value = stories[entry]
            if isinstance(value, Exception):
                raise value
            return value

        document = SimpleNamespace(
            dictionary=[entry_used, entry_other, entry_bad],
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

    def test_drawfile_used_fonts_malformed_returns_empty(self):
        from worker.arcworker.tools.images_acorn import drawfile_used_fonts
        with tempfile.TemporaryDirectory() as tmp:
            for name, data in (
                ('notdraw', b'not a drawfile'),
                ('truncated', b'Draw' + b'\x00' * 36 + b'\x01\x00\x00\x00'),
            ):
                path = Path(tmp) / name
                path.write_bytes(data)
                self.assertEqual(drawfile_used_fonts(path), [])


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
        )
        DocumentFont.query.delete()
        Analysis.query.delete()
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

        # A successful conversion of path 'a' with no fonts clears its stale row.
        handle_document_fonts(analysis, {'outputs': [
            {'tool': 'builtin', 'source_file': 'a'},
        ]})
        self.db.session.commit()
        rows = {
            (row.file_path, row.font_name)
            for row in DocumentFont.query.filter_by(artefact_id=art.id)
        }
        self.assertEqual(rows, {('b', 'Font.Two')})

    def test_live_completion_hook_populates_document_fonts(self):
        from myapp.database import DocumentFont
        from myapp.services.search_index import populate_search_index_from_analysis
        _item, art = self._item_artefact()
        analysis = _mk_analysis(self.db, art.id)
        analysis.details = json.dumps({
            'mode': 'extraction_scan',
            'outputs': [{
                'type': 'text', 'tool': 'riscos-impression',
                'source_file': 'Docs/Book', 'text': 'body',
                'fonts_used': ['Trinity.Medium'],
            }],
            'fonts_used': ['Trinity.Medium'],
        })
        populate_search_index_from_analysis(analysis)
        self.db.session.commit()
        rows = DocumentFont.query.filter_by(artefact_id=art.id).all()
        self.assertEqual([row.font_name for row in rows], ['Trinity.Medium'])

    def test_rebuild_document_fonts(self):
        from myapp.database import DocumentFont
        from myapp.services.document_fonts import rebuild_document_fonts
        _item, art = self._item_artefact()
        for fonts in (['Font.A'], ['Font.B', 'Font.A']):
            analysis = _mk_analysis(self.db, art.id)
            analysis.details = json.dumps({
                'outputs': [{
                    'tool': 'drawfile_render', 'source_file': f'f{len(fonts)}',
                    'fonts_used': fonts,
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
                 'fonts_used': ['Trinity.Medium', 'Missing.Font']},
                {'tool': 'drawfile_render', 'source_file': 'Art/Pic',
                 'fonts_used': ['Trinity.Medium']},
            ],
        })
        self.db.session.commit()
        return item, art

    def test_report_and_missing_filter_json(self):
        self._seed()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Trinity.Medium.otf').write_bytes(b'font')
            (root / 'font-mapping.json').write_text(
                json.dumps({'Trinity.Medium': ['Trinity.Medium.otf']}),
                encoding='utf-8',
            )
            runner = self.app.test_cli_runner()
            result = runner.invoke(
                args=['document-fonts', '--font-dir', str(root), '--json'])
            self.assertEqual(result.exit_code, 0, result.output)
            report = json.loads(result.output)
            self.assertTrue(report['manifest_found'])
            by_name = {entry['font_name']: entry for entry in report['fonts']}
            self.assertTrue(by_name['Trinity.Medium']['available'])
            self.assertEqual(by_name['Trinity.Medium']['documents'], 1)
            self.assertEqual(by_name['Trinity.Medium']['occurrences'], 2)
            self.assertEqual(
                by_name['Trinity.Medium']['formats'], ['drawfile', 'impression'])
            self.assertFalse(by_name['Missing.Font']['available'])

            result = runner.invoke(args=[
                'document-fonts', '--font-dir', str(root), '--missing', '--json'])
            self.assertEqual(result.exit_code, 0, result.output)
            missing = json.loads(result.output)['fonts']
            self.assertEqual([entry['font_name'] for entry in missing],
                             ['Missing.Font'])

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
