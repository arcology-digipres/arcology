"""
MS Word document → text conversion and detection wiring.

Exercises the dialect-independent, tool-free parts of Track 1 of the document
full-text plan:
  - word_to_text() on a synthetic .docx (stdlib OOXML path — no external tool),
    including paragraph / tab / line-break handling and the zip-bomb guard.
  - graceful failure of the legacy .doc path when antiword/catdoc are absent
    (they live only in the worker image, not the app-tests environment).
  - the detection wiring: .doc/.docx map to MS_WORD for direct upload
    (EXTENSION_MAP), extraction scan (viewable_artefact_type / classify_content),
    and queue MS_WORD → FORMAT_CONVERT.

The end-to-end indexing + content: search path is covered generically by
test_document_search.py (any FORMAT_CONVERT text output is indexed).

Run:
    python -m unittest ci.test_document_convert -v
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-document-convert-test-secret')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')

from worker.arcworker.tools import documents  # noqa: E402
from worker.arcworker.tools.documents import (  # noqa: E402
    _docx_xml_to_text,
    word_to_text,
)

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _docx_bytes(document_xml: str) -> bytes:
    """Build a minimal .docx (ZIP) carrying the given word/document.xml."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<Types/>')
        zf.writestr('word/document.xml', document_xml)
    return buf.getvalue()


def _write_tmp(data: bytes, suffix: str) -> Path:
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    p = Path(name)
    p.write_bytes(data)
    return p


class TestDocxToText(unittest.TestCase):

    def tearDown(self):
        for p in getattr(self, '_tmp', []):
            p.unlink(missing_ok=True)

    def _docx(self, document_xml: str) -> Path:
        p = _write_tmp(_docx_bytes(document_xml), '.docx')
        self._tmp = getattr(self, '_tmp', []) + [p]
        return p

    def test_paragraphs_tabs_and_breaks(self):
        xml = (
            f'<w:document {_W}><w:body>'
            '<w:p><w:r><w:t>Hello </w:t></w:r><w:r><w:t>world</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Col1</w:t><w:tab/><w:t>Col2</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>line1</w:t><w:br/><w:t>line2</w:t></w:r></w:p>'
            '</w:body></w:document>'
        )
        res = word_to_text(self._docx(xml))
        self.assertTrue(res['success'], res)
        self.assertEqual(res['tool'], 'docx')
        self.assertEqual(res['text'], 'Hello world\nCol1\tCol2\nline1\nline2')

    def test_empty_document(self):
        res = word_to_text(self._docx(f'<w:document {_W}><w:body/></w:document>'))
        self.assertTrue(res['success'], res)
        self.assertEqual(res['text'], '')

    def test_missing_document_xml(self):
        # A ZIP that is not a Word document (no word/document.xml).
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('hello.txt', 'not word')
        p = _write_tmp(buf.getvalue(), '.docx')
        self._tmp = getattr(self, '_tmp', []) + [p]
        res = word_to_text(p)
        self.assertFalse(res['success'])
        self.assertIn('document.xml', res['error'])

    def test_oversized_document_xml_rejected(self):
        # A member whose declared uncompressed size exceeds the cap is refused
        # up front (guarding against a zip bomb).  Patch the cap small rather
        # than build a 64 MiB payload.
        xml = f'<w:document {_W}><w:body>' + ('x' * 4096) + '</w:body></w:document>'
        p = self._docx(xml)
        with patch.object(documents, '_DOCX_XML_CAP', 64):
            res = word_to_text(p)
        self.assertFalse(res['success'])
        self.assertIn('too large', res['error'])

    def test_xml_linearisation_direct(self):
        xml = (
            f'<w:document {_W}><w:body>'
            '<w:p><w:r><w:t>a</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>b</w:t></w:r></w:p>'
            '</w:body></w:document>'
        ).encode()
        self.assertEqual(_docx_xml_to_text(xml), 'a\nb')


class TestDocPathGraceful(unittest.TestCase):

    def test_non_zip_doc_fails_without_crash(self):
        # A non-ZIP file routes to the legacy .doc path. Simulate missing tools
        # explicitly: some catdoc versions accept even malformed documents.
        p = _write_tmp(b'\xd0\xcf\x11\xe0garbage-not-a-real-doc', '.doc')
        try:
            with patch('worker.arcworker.tools.process.shutil.which', return_value=None):
                res = word_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)


class TestWordDetectionWiring(unittest.TestCase):

    def test_extension_map_direct_upload(self):
        from arcology_shared.artefact_types import detect_artefact_type
        from arcology_shared.enums import ArtefactType
        self.assertEqual(detect_artefact_type('report.doc'), ArtefactType.MS_WORD)
        self.assertEqual(detect_artefact_type('report.docx'), ArtefactType.MS_WORD)
        self.assertEqual(detect_artefact_type('REPORT.DOC'), ArtefactType.MS_WORD)

    def test_viewable_type_extraction_scan(self):
        from arcology_shared.artefact_types import viewable_artefact_type
        from arcology_shared.enums import ArtefactType
        self.assertEqual(viewable_artefact_type('memo.doc', None), ArtefactType.MS_WORD)
        self.assertEqual(viewable_artefact_type('memo.docx', None), ArtefactType.MS_WORD)

    def test_classified_convertible(self):
        from arcology_shared.content_categories import ContentCategory, classify_content
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('memo.doc', None))

    def test_queues_format_convert(self):
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        self.assertEqual(ANALYSIS_MAP[ArtefactType.MS_WORD], [AnalysisType.FORMAT_CONVERT])


class TestPdfWiring(unittest.TestCase):

    def test_pdf_conversion_graceful_without_tool(self):
        from worker.arcworker.tools.documents import pdf_to_text
        # pdftotext lives only in the worker image (absent here), or would reject
        # this garbage — either way a clean failure, never an exception.
        p = _write_tmp(b'%PDF-1.4 not really a pdf', '.pdf')
        try:
            res = pdf_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)

    def test_pdf_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import ArtefactType
        self.assertEqual(detect_artefact_type('manual.pdf'), ArtefactType.PDF)
        self.assertEqual(viewable_artefact_type('manual.pdf', None), ArtefactType.PDF)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('manual.pdf', None))

    def test_pdf_queues_format_convert(self):
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        self.assertIn(AnalysisType.FORMAT_CONVERT, ANALYSIS_MAP[ArtefactType.PDF])


class TestExcelWiring(unittest.TestCase):

    def test_xls_conversion_graceful_without_tool(self):
        from worker.arcworker.tools.documents import xls_to_text
        p = _write_tmp(b'\xd0\xcf\x11\xe0not-a-real-xls', '.xls')
        try:
            with patch('worker.arcworker.tools.process.shutil.which', return_value=None):
                res = xls_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)

    def test_xls_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        self.assertEqual(detect_artefact_type('accounts.xls'), ArtefactType.MS_EXCEL)
        self.assertEqual(viewable_artefact_type('accounts.xls', None), ArtefactType.MS_EXCEL)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('accounts.xls', None))
        self.assertEqual(ANALYSIS_MAP[ArtefactType.MS_EXCEL], [AnalysisType.FORMAT_CONVERT])


class TestPowerpointWiring(unittest.TestCase):

    def test_ppt_conversion_graceful_without_tool(self):
        from worker.arcworker.tools.documents import ppt_to_text
        p = _write_tmp(b'\xd0\xcf\x11\xe0not-a-real-ppt', '.ppt')
        try:
            with patch('worker.arcworker.tools.process.shutil.which', return_value=None):
                res = ppt_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)

    def test_ppt_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        self.assertEqual(detect_artefact_type('deck.ppt'), ArtefactType.MS_POWERPOINT)
        self.assertEqual(viewable_artefact_type('deck.ppt', None), ArtefactType.MS_POWERPOINT)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('deck.ppt', None))
        self.assertEqual(ANALYSIS_MAP[ArtefactType.MS_POWERPOINT], [AnalysisType.FORMAT_CONVERT])


class TestRtfWiring(unittest.TestCase):

    def test_rtf_conversion_graceful_without_tool(self):
        from worker.arcworker.tools.documents import rtf_to_text
        p = _write_tmp(rb'{\rtf1 hello}', '.rtf')
        try:
            res = rtf_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)

    def test_strip_unrtf_header(self):
        from worker.arcworker.tools.documents import _strip_unrtf_header
        raw = "### header line\n### fonts: 2\nActual body text\nmore text\n"
        self.assertEqual(_strip_unrtf_header(raw), "Actual body text\nmore text")

    def test_rtf_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        self.assertEqual(detect_artefact_type('letter.rtf'), ArtefactType.RTF)
        self.assertEqual(viewable_artefact_type('letter.rtf', None), ArtefactType.RTF)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('letter.rtf', None))
        self.assertEqual(ANALYSIS_MAP[ArtefactType.RTF], [AnalysisType.FORMAT_CONVERT])


class TestHtmlConvert(unittest.TestCase):
    """HTML uses the standard library, so its conversion runs here for real."""

    def _convert(self, html_bytes: bytes):
        from worker.arcworker.tools.documents import html_to_text
        p = _write_tmp(html_bytes, '.html')
        try:
            return html_to_text(p)
        finally:
            p.unlink(missing_ok=True)

    def test_extracts_text_and_drops_script_style(self):
        html = (b'<html><head><title>T</title><style>.x{color:red}</style></head>'
                b'<body><h1>Heading</h1><p>Hello &amp; welcome</p>'
                b'<script>var x = 1;</script><p>line two</p></body></html>')
        res = self._convert(html)
        self.assertTrue(res['success'], res)
        self.assertIn('Hello & welcome', res['text'])
        self.assertIn('Heading', res['text'])
        self.assertIn('line two', res['text'])
        self.assertNotIn('color:red', res['text'])
        self.assertNotIn('var x', res['text'])

    def test_paragraphs_become_separate_lines(self):
        res = self._convert(b'<p>alpha</p><p>beta</p>')
        self.assertEqual(res['text'], 'alpha\nbeta')

    def test_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        for name in ('page.html', 'page.htm'):
            self.assertEqual(detect_artefact_type(name), ArtefactType.HTML)
            self.assertEqual(viewable_artefact_type(name, None), ArtefactType.HTML)
            self.assertIn(ContentCategory.CONVERTIBLE, classify_content(name, None))
        self.assertEqual(ANALYSIS_MAP[ArtefactType.HTML], [AnalysisType.FORMAT_CONVERT])


class TestIlbmWiring(unittest.TestCase):
    # convert_ilbm() itself needs ImageMagick + the worker-only image stack
    # (scour), so it is exercised in the worker rather than here; the detection
    # wiring below is the dialect-independent part.

    def test_ilbm_detection_and_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP
        for name in ('art.iff', 'art.ilbm', 'art.lbm'):
            self.assertEqual(detect_artefact_type(name), ArtefactType.ILBM)
            self.assertEqual(viewable_artefact_type(name, None), ArtefactType.ILBM)
            self.assertIn(ContentCategory.CONVERTIBLE, classify_content(name, None))
        self.assertEqual(ANALYSIS_MAP[ArtefactType.ILBM], [AnalysisType.FORMAT_CONVERT])


class TestTechWriterWiring(unittest.TestCase):
    def test_detection_and_queue_wiring(self):
        from arcology_shared.artefact_types import detect_artefact_type, viewable_artefact_type
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP

        kind = ArtefactType.ACORN_TECHWRITER
        for name in ('Guide,D01', 'Guide.D01'):
            self.assertEqual(detect_artefact_type(name), kind)
            self.assertEqual(viewable_artefact_type(name, None), kind)
        self.assertEqual(viewable_artefact_type('Guide', 'D01'), kind)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('Guide', 'd01'))
        self.assertIsNone(viewable_artefact_type('Template', 'd00'))
        self.assertEqual(ANALYSIS_MAP[kind], [AnalysisType.FORMAT_CONVERT])

    def _convert(self, stdout, stderr, returncode=0):
        def tool_output(_cmd, *, stdout_file, stderr_file, **_kwargs):
            stdout_file.write(stdout)
            stderr_file.write(stderr)
            return subprocess.CompletedProcess([], returncode)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'Guide,d01'
            path.touch()
            with patch.object(documents, 'run_tool', side_effect=tool_output) as tool:
                result = documents.riscos_techwriter_to_text(path)
            cmd = tool.call_args.args[0]
            self.assertEqual(cmd[:1], ['prlimit'])
            self.assertIn(f'--as={documents._WRITER_MAX_MEMORY}', cmd)
            self.assertIn(f'--fsize={documents._WRITER_MAX_OUTPUT}', cmd)
            self.assertEqual(cmd[-3:], ['tw2text', '--', str(path)])
            self.assertEqual(tool.call_args.kwargs['timeout'], 30)
            self.assertEqual(tool.call_args.kwargs['write_dirs'], ())
        return result

    def test_converter_keeps_diagnostics_out_of_text(self):
        result = self._convert('Writer’s guide'.encode(), b'Incomplete style\n')
        self.assertEqual(result['text'], 'Writer’s guide')
        self.assertEqual(result['warnings'], ['Incomplete style'])

    def test_converter_reports_nonzero_exit(self):
        result = self._convert(b'partial output', b'Invalid document\n', returncode=1)
        self.assertFalse(result['success'])
        self.assertNotIn('text', result)
        self.assertIn('Invalid document', result['error'])
        self.assertEqual(result['warnings'], ['Invalid document'])

    def test_converter_reports_output_limit(self):
        with patch.object(documents, '_WRITER_MAX_OUTPUT', 32):
            result = self._convert(b'a' * 32, b'File too large\n', returncode=1)
        self.assertFalse(result['success'])
        self.assertNotIn('text', result)
        self.assertEqual(result['error'], 'Writer output exceeded the conversion limit')


class TestOneWordPlusWiring(unittest.TestCase):
    def test_detection_and_queue_wiring(self):
        from arcology_shared.artefact_types import detect_artefact_type, viewable_artefact_type
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP

        kind = ArtefactType.ACORN_1WP
        for name in ('Guide,AF8', 'Guide.AF8'):
            self.assertEqual(detect_artefact_type(name), kind)
            self.assertEqual(viewable_artefact_type(name, None), kind)
        self.assertEqual(viewable_artefact_type('Guide', 'AF8'), kind)
        self.assertIn(ContentCategory.CONVERTIBLE, classify_content('Guide', 'af8'))
        self.assertIsNone(viewable_artefact_type('Printer config', 'd0b'))
        self.assertIsNone(viewable_artefact_type('Dictionary', 'd0c'))
        self.assertEqual(ANALYSIS_MAP[kind], [AnalysisType.FORMAT_CONVERT])

    def test_conversion_emits_a_searchable_text_preview(self):
        from types import SimpleNamespace
        from arcology_shared.enums import ArtefactType
        from worker.arcworker.analyses.images import _convert_file_to_outputs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'Guide,af8'
            path.write_bytes(
                b'\x1f06601030305800\n\x1f1\x1fA header\x1f\n'
                b'\x1f9[....]011\n\x1b\x81Printer\x1eguide\x1b\x80\n'
                b'\x1f80003000021WP_pics.Testcard\nIt\x91s ready.\n',
            )
            worker = SimpleNamespace(save_output_file=lambda path, name, **kwargs: name)
            outputs, error, warnings = _convert_file_to_outputs(
                worker, path, ArtefactType.ACORN_1WP, root, None, 'analysis',
            )
            self.assertIsNone(error)
            self.assertEqual(warnings, [])
            out, = outputs
            self.assertEqual(out['type'], 'text')
            self.assertEqual(out['name'], 'Guide')
            self.assertEqual(out['text'], 'A header\n\nPrinter guide\nIt’s ready.')
            self.assertEqual((root / out['filename']).read_text(encoding='utf-8'), out['text'])

            path.write_bytes(b'Draw\x00\x00')
            outputs, error, _ = _convert_file_to_outputs(
                worker, path, ArtefactType.ACORN_1WP, root, None, 'analysis',
            )
            self.assertIsNone(outputs)
            self.assertIn('page setup record', error)


class TestImpressionWiring(unittest.TestCase):
    """RISC OS Impression detection + conversion wiring."""

    def test_detection_and_queue_wiring(self):
        from arcology_shared.artefact_types import (
            detect_artefact_type,
            viewable_artefact_type,
        )
        from arcology_shared.content_categories import ContentCategory, classify_content
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.services.artefact_types import ANALYSIS_MAP

        self.assertEqual(detect_artefact_type('manual.imp'), ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(detect_artefact_type('DOCUMENT.BC5'), ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(detect_artefact_type('DOCUMENT,BC5'), ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(
            viewable_artefact_type('Doc,bc5', None), ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(
            viewable_artefact_type('!DOCDATA', None), ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(
            viewable_artefact_type('!DocData,d87', 'd87'), ArtefactType.ACORN_IMPRESSION)
        self.assertIn(
            ContentCategory.CONVERTIBLE,
            classify_content('!DocData', None),
        )
        self.assertEqual(
            ANALYSIS_MAP[ArtefactType.ACORN_IMPRESSION], [AnalysisType.FORMAT_CONVERT])

    def test_converter_graceful_on_invalid_input(self):
        from worker.arcworker.tools.documents import riscos_impression_to_text
        p = _write_tmp(b'not an impression document', '.imp')
        try:
            res = riscos_impression_to_text(p)
            self.assertFalse(res['success'])
            self.assertIsInstance(res.get('error'), str)
        finally:
            p.unlink(missing_ok=True)

    def test_docdata_entry_resolves_to_parent_directory(self):
        from worker.arcworker.tools.documents import _impression_source_path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / 'Docs'
            (doc / 'Chapter1').mkdir(parents=True)
            header = doc / '!DocData,D87'
            header.write_bytes(b'header')
            self.assertEqual(_impression_source_path(header), doc)
            # A standalone uploaded header must not expose its enclosing dir.
            loose = root / '!DocData,D87'
            loose.write_bytes(b'header')
            self.assertEqual(_impression_source_path(loose), loose)
            single = root / 'MyDoc,bc5'
            single.write_bytes(b'doc')
            self.assertEqual(_impression_source_path(single), single)

    def test_impression_companion_files_are_skipped(self):
        from worker.arcworker.analyses.images import _is_impression_companion
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / 'Doc'
            chapter = doc / 'Chapter1'
            chapter.mkdir(parents=True)
            (doc / '!DocData,D87').write_bytes(b'header')
            text_file = chapter / 'Text,D88'
            text_file.write_bytes(b'chunk')
            story_file = chapter / 'Story1,AFF'
            story_file.write_bytes(b'draw')
            other = root / 'Other' / 'Story1,AFF'
            other.parent.mkdir()
            other.write_bytes(b'draw')
            self.assertTrue(_is_impression_companion(text_file))
            self.assertTrue(_is_impression_companion(story_file))
            self.assertFalse(_is_impression_companion(other))
            # Path-string check holds for S3 db paths too.
            self.assertTrue(_is_impression_companion(Path('Doc/Chapter1/Story2,AFF')))
            self.assertFalse(_is_impression_companion(Path('Doc/Story2,AFF')))

    def test_unrelated_chapter_story_is_not_skipped(self):
        from types import SimpleNamespace
        from worker.arcworker.analyses.images import (
            _impression_companion_root,
            _impression_root_has_header,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / 'Book'
            chapter = doc / 'Chapter1'
            chapter.mkdir(parents=True)
            story = chapter / 'Story1,AFF'
            story.write_bytes(b'draw')
            scan = SimpleNamespace(partition_uuid=None)
            worker = SimpleNamespace()
            root_db, depth = _impression_companion_root(Path('Book/Chapter1/Story1'))
            self.assertEqual((root_db, depth), ('Book', 2))
            self.assertFalse(_impression_root_has_header(
                worker, scan, root_db, story, depth, {}))
            # Adding a sibling !DocData marks it as a real Impression tree.
            (doc / '!DocData,D87').write_bytes(b'header')
            self.assertTrue(_impression_root_has_header(
                worker, scan, root_db, story, depth, {}))
            # An S3-flattened file must not be matched against an unrelated
            # Chapter1 tree that happens to be its work-dir parent.
            flat_parent = root / 'WorkParent'
            (flat_parent / 'Chapter1').mkdir(parents=True)
            (flat_parent / '!DocData,D87').write_bytes(b'header')
            flat_work = flat_parent / 'work'
            flat_work.mkdir()
            flat_file = flat_work / 'Story1,AFF'
            flat_file.write_bytes(b'draw')
            self.assertFalse(_impression_root_has_header(
                worker, scan, 'Book', flat_file, 2, {}))

    def test_prefetch_directory_mode_tree_from_object_storage(self):
        from types import SimpleNamespace
        from worker.arcworker.analyses.images import _prepare_impression_input

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            extracted = root / 'stored'
            chapter = extracted / 'Chapter1'
            chapter.mkdir(parents=True)
            (extracted / '!DocData,D87').write_bytes(b'header')
            (chapter / 'Text,D88').write_bytes(b'chunk')
            (chapter / 'Story1,AFF').write_bytes(b'draw')

            class FakeStorage:
                def get_tree(self, prefix, dest):
                    self.prefix = prefix
                    dest.mkdir(parents=True, exist_ok=True)
                    for src in extracted.rglob('*'):
                        if src.is_file():
                            target = dest / src.relative_to(extracted)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(src.read_bytes())
                    return 3

            worker = SimpleNamespace(storage=FakeStorage())
            work = root / 'work'
            work.mkdir()
            flat_header = work / '!DocData,D87'
            flat_header.write_bytes(b'header')
            result = _prepare_impression_input(
                worker, flat_header, 'Doc/!DocData', 'extract1', '',
                work, 0,
            )
            self.assertEqual(result.parent.name, 'Doc')
            self.assertEqual(result.parent.parent.parent, work)
            self.assertEqual(worker.storage.prefix, 'outputs/extract1/Doc')
            self.assertTrue((result.parent / 'Chapter1' / 'Text,D88').exists())

    def test_prefetch_resolves_compacted_s3_keys(self):
        from types import SimpleNamespace
        from arcology_shared.storage import compact_storage_key
        from worker.arcworker.analyses.images import _prepare_impression_input

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            long_root = f'{"A" * 240}/{"B" * 240}'
            stored = {
                compact_storage_key('outputs/extract1',
                                    f'{long_root}/!DocData,D87'): b'header',
                compact_storage_key('outputs/extract1',
                                    f'{long_root}/Chapter1/TEXT,D88'): b'chunk',
                compact_storage_key('outputs/extract1',
                                    f'{long_root}/Chapter1/STORY7,AFF'): b'draw',
            }
            self.assertTrue(all('__arcology_longpaths__' in key for key in stored))

            class FakeAPI:
                def __init__(self):
                    self.params = None

                def get_partition_files(self, partition_uuid, **params):
                    self.params = params
                    return [
                        {'path': f'{long_root}/!DocData', 'filename': '!DocData',
                         'risc_os_filetype': 'd87'},
                        {'path': f'{long_root}/Chapter1/TEXT', 'filename': 'TEXT',
                         'risc_os_filetype': 'd88'},
                        {'path': f'{long_root}/Chapter1/STORY7', 'filename': 'STORY7',
                         'risc_os_filetype': 'aff'},
                        {'path': f'{long_root}/Other.txt', 'filename': 'Other.txt'},
                    ]

            class FakeStorage:
                def get(self, key, dest):
                    if key not in stored:
                        raise FileNotFoundError(key)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(stored[key])

            worker = SimpleNamespace(storage=FakeStorage(), api=FakeAPI())
            work = root / 'work'
            work.mkdir()
            flat_header = work / '!DocData,D87'
            flat_header.write_bytes(b'header')
            result = _prepare_impression_input(
                worker, flat_header, f'{long_root}/!DocData', 'extract1', '',
                work, 0, partition_uuid='partition-1',
            )
            self.assertEqual(result.parent.name, 'B' * 240)
            self.assertEqual(worker.api.params.get('path_prefix'), long_root)
            self.assertTrue((result.parent / 'Chapter1' / 'TEXT').is_file())
            self.assertTrue((result.parent / 'Chapter1' / 'STORY7').is_file())
            self.assertFalse((result.parent / 'Other.txt').exists())

    def test_prefetch_expands_single_file_compressors_at_original_paths(self):
        from types import SimpleNamespace
        from arcology_shared.storage import LocalStorage
        from worker.arcworker.analyses.images import _prepare_impression_input

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = LocalStorage(root / 'uploads', root / 'outputs')
            header = storage.outputs_dir / 'extract' / 'Book' / '!DocData,FCA'
            chapter = header.parent / 'Chapter2'
            chapter.mkdir(parents=True)
            header.write_bytes(b'compressed header')
            (chapter / 'Text,D96').write_bytes(b'compressed text')
            (chapter / 'Story1,AFF').write_bytes(b'picture')

            def extract(path, output, **limits):
                self.assertEqual(limits['timeout'], 30)
                self.assertGreater(limits['max_file_bytes'], 0)
                name, _filetype = path.name.rsplit(',', 1)
                output.mkdir()
                (output / f'{name},d88').write_bytes(path.read_bytes().removeprefix(b'compressed '))
                return {'success': True}

            files = [
                {'path': 'Book/!DocData', 'risc_os_filetype': 'fca'},
                {'path': 'Book/!DocData/!DocData', 'risc_os_filetype': 'd87'},
                {'path': 'Book/Chapter2/Text', 'risc_os_filetype': 'd96'},
                {'path': 'Book/Chapter2/Text/Text', 'risc_os_filetype': 'd88'},
                {'path': 'Book/Chapter2/Story1', 'risc_os_filetype': 'aff'},
            ]
            api = SimpleNamespace(get_partition_files=lambda *_args, **_kwargs: files)
            object_storage = SimpleNamespace(get=storage.get)
            flat_header = root / '!DocData,fca'
            flat_header.write_bytes(header.read_bytes())

            with patch('worker.arcworker.analyses.images.extract_riscosarc', side_effect=extract):
                for index, (backend, source) in enumerate(((storage, header), (object_storage, flat_header))):
                    with self.subTest(backend=type(backend).__name__):
                        worker = SimpleNamespace(api=api, storage=backend)
                        result = _prepare_impression_input(
                            worker, source, 'Book/!DocData', 'extract', '', root, index,
                            partition_uuid='partition-1',
                        )
                        self.assertEqual(result.read_bytes(), b'header')
                        self.assertEqual((result.parent / 'Chapter2/Text').read_bytes(), b'text')
                        self.assertEqual((result.parent / 'Chapter2/Story1').read_bytes(), b'picture')
                        self.assertFalse((result / '!DocData').exists())
            self.assertEqual(header.read_bytes(), b'compressed header')


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
