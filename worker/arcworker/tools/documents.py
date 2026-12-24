"""
Document → plain-text extraction (Track 1 of the document full-text plan).

Converts word-processor / DTP documents to UTF-8 plain text so their content
can be full-text indexed (search_documents) and shown in the text viewer.  Each
converter returns a standard :func:`tool_result` dict carrying the extracted
``text`` on success.

Currently supported:
  - Microsoft Word ``.doc``  (legacy OLE binary, Word 2-2003) via ``antiword``,
    falling back to ``catdoc``.
  - Microsoft Word ``.docx`` (OOXML) via the standard library.
  - PDF via ``pdftotext`` (poppler).

See ``doc/plans/DOCUMENT_FULLTEXT_PLAN.md``.
"""

import html.parser
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from functools import partial
from pathlib import Path
from arcology_shared.onewp import MAX_DOCUMENT_BYTES
from arcology_shared.onewp import convert_text as extract_onewp_text
from ..config import log
from .base import (
    FileTooLargeError,
    exception_result,
    read_file_capped,
    run_tool,
    run_tool_with_output,
    tool_result,
)

# Bound on the decompressed ``word/document.xml`` we will parse from a .docx.
# A .docx is a ZIP, so an unbounded read of its markup would be a zip-bomb
# vector; this cap is far above any genuine Word document's markup size.
_DOCX_XML_CAP = 64 * 1024 * 1024

# WordprocessingML namespace (OOXML main part).
_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'

# Per-conversion subprocess timeout (antiword/catdoc are fast; this only guards
# against a pathological input wedging the tool).
_WORD_TOOL_TIMEOUT = 120

# PDFs can be large; give their extraction a longer bound than the Word tools.
_DOC_TOOL_TIMEOUT = 300


def _text_from_tool(attempts, *, tool, error, postprocess=None):
    """Run the first available command that emits UTF-8 text to stdout.

    ``attempts`` is a list of argv lists tried in order: a missing binary
    (``FileNotFoundError``) or a non-zero exit falls through to the next.  On
    success the stdout is decoded UTF-8 (errors replaced) and, if given, run
    through ``postprocess(text) -> text``.  Returns the standard
    ``tool_result`` — success carries ``text``; total failure carries ``error``.
    """
    last_output = None
    for cmd in attempts:
        try:
            result, output = run_tool_with_output(cmd, timeout=_DOC_TOOL_TIMEOUT, write_dirs=())
        except FileNotFoundError:
            log.debug("%s not available for text extraction", cmd[0])
            continue
        last_output = output
        if result.returncode == 0:
            text = result.stdout.decode('utf-8', errors='replace')
            if postprocess is not None:
                text = postprocess(text)
            return tool_result(True, tool=cmd[0], text=text, process_output=output)
    return tool_result(False, tool=tool, error=error, process_output=last_output)


def pdf_to_text(path: Path) -> dict:
    """Extract text from a PDF via ``pdftotext`` (poppler).

    ``-nopgbrk`` drops form-feed page breaks; ``-enc UTF-8`` forces UTF-8 out.
    Image-only (scanned) PDFs legitimately yield little or no text — that's a
    successful conversion with empty output, not an error (OCR is out of scope).
    """
    return _text_from_tool(
        [['pdftotext', '-q', '-nopgbrk', '-enc', 'UTF-8', str(path), '-']],
        tool='pdftotext',
        error='PDF text extraction failed (pdftotext unavailable or errored)')


def xls_to_text(path: Path) -> dict:
    """Extract text from a legacy binary Excel ``.xls`` via ``xls2csv`` (catdoc).

    Emits the cell contents as CSV on stdout (``-d utf-8`` output charset) —
    linear text that is fine for full-text search and a basic view.
    """
    return _text_from_tool(
        [['xls2csv', '-d', 'utf-8', str(path)]],
        tool='xls2csv',
        error='Excel .xls text extraction failed (xls2csv/catdoc unavailable or errored)')


def ppt_to_text(path: Path) -> dict:
    """Extract text from a legacy binary PowerPoint ``.ppt`` via ``catppt`` (catdoc).

    ``-d utf-8`` selects the UTF-8 output charset.  Emits the slides' text.
    """
    return _text_from_tool(
        [['catppt', '-d', 'utf-8', str(path)]],
        tool='catppt',
        error='PowerPoint .ppt text extraction failed (catppt/catdoc unavailable or errored)')


def _strip_unrtf_header(text: str) -> str:
    """Drop unrtf's ``###``-prefixed informational lines, leaving the body."""
    body = '\n'.join(ln for ln in text.splitlines() if not ln.startswith('###'))
    return body.strip('\n')


def rtf_to_text(path: Path) -> dict:
    """Extract text from an RTF document via ``unrtf --text``.

    ``--nopict`` skips embedded pictures; unrtf prefixes a few ``###`` comment
    lines which :func:`_strip_unrtf_header` removes.
    """
    return _text_from_tool(
        [['unrtf', '--text', '--nopict', str(path)]],
        tool='unrtf',
        error='RTF text extraction failed (unrtf unavailable or errored)',
        postprocess=_strip_unrtf_header)


# Tags that introduce a line break in the extracted text, and tags whose
# contents are not human-readable body text.
_HTML_BREAK_TAGS = frozenset({
    'p', 'br', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'table', 'ul', 'ol', 'blockquote', 'section', 'article', 'header',
    'footer', 'pre', 'hr',
})
_HTML_SKIP_TAGS = frozenset({'script', 'style'})


class _HTMLTextExtractor(html.parser.HTMLParser):
    """Collect readable text from HTML, dropping script/style and marking breaks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HTML_SKIP_TAGS:
            self._skip += 1
        elif tag in _HTML_BREAK_TAGS:
            self._parts.append('\n')

    def handle_startendtag(self, tag, attrs):
        if tag in _HTML_BREAK_TAGS:
            self._parts.append('\n')

    def handle_endtag(self, tag):
        if tag in _HTML_SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _HTML_BREAK_TAGS:
            self._parts.append('\n')

    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)

    def get_text(self) -> str:
        lines = [ln.strip() for ln in ''.join(self._parts).splitlines()]
        return '\n'.join(ln for ln in lines if ln)


def html_to_text(path: Path) -> dict:
    """Extract readable text from an HTML document using the standard library.

    Drops ``<script>`` / ``<style>`` content and inserts line breaks at block
    tags; entities are decoded.  No external tool.  Decoded as UTF-8 (errors
    replaced) — good enough for search across the messy encodings of old pages.
    """
    try:
        raw = read_file_capped(path)
    except FileTooLargeError as exc:
        return tool_result(False, tool='html', error=str(exc))
    extractor = _HTMLTextExtractor()
    try:
        extractor.feed(raw.decode('utf-8', errors='replace'))
        extractor.close()
    except Exception:
        return exception_result('html', 'HTML text extraction failed')
    return tool_result(True, tool='html', text=extractor.get_text())


# Upper bound on an Impression document's on-disk size (single file or
# directory-mode companion tree) accepted for in-process conversion.
_IMPRESSION_MAX_BYTES = 512 * 1024 * 1024


# Chapter/Master chapter subdirectories of a directory-mode Impression tree.
# Used only to recognise a complete extracted document before handing the
# parent directory to the library (a lone uploaded !DocData must not cause the
# whole uploads directory to be scanned).
_IMPRESSION_CHAPTER_DIR_RE = re.compile(r'^(?:masterchap|chapter\d+)$', re.IGNORECASE)
# A RISC OS comma filetype suffix is comma followed by 1-3 hex digits (see
# parse_acorn_filename); a comma elsewhere is an ordinary filename character.
_RISCOS_COMMA_SUFFIX_RE = re.compile(r',[0-9a-fA-F]{1,3}$')


def _riscos_base(name: str) -> str:
    """Strip a valid RISC OS comma filetype suffix from *name*."""
    return _RISCOS_COMMA_SUFFIX_RE.sub('', name)


def _impression_source_path(path: Path) -> Path:
    """Return the path riscos-impression should open for *path*.

    Directory-mode Impression documents are an application-style tree whose
    entry point is the ``!DocData`` header file; riscos-impression expects the
    containing directory instead.  Verify that the parent really holds chapter
    subdirectories so a standalone uploaded header file does not point the
    decoder at its enclosing storage directory.  Single-file documents are
    passed through unchanged.
    """
    if _riscos_base(path.name).casefold() == '!docdata':
        parent = path.parent
        try:
            for entry in parent.iterdir():
                if not entry.is_dir():
                    continue
                if _IMPRESSION_CHAPTER_DIR_RE.match(_riscos_base(entry.name)):
                    return parent
        except OSError:
            pass
    return path


def _collect_impression_used_fonts(document, converter, text_entry_type) -> list[str]:
    """Return the distinct text-font names used by an Impression document.

    Mirrors ``riscos-impression``'s own ``Converter.log_missing_fonts()`` style
    walk: only fonts on actual text-run styles are collected (unused style-table
    entries are ignored), and standard PDF base-font filtering is deliberately
    *not* applied — this is a factual list of fonts referenced by the document,
    independent of what is installed on the worker.
    """
    fonts: set[str] = set()
    for entry in getattr(document, 'dictionary', ()):
        if getattr(entry, 'type', None) is not text_entry_type:
            continue
        try:
            story = document.story(entry)
        except TimeoutError:
            raise
        except Exception as exc:
            raise OSError('could not read an Impression story') from exc
        for paragraph in getattr(story, 'paragraphs', ()):
            for item in getattr(paragraph, 'items', ()):
                slots = getattr(item, 'style_slots', None)
                if slots is None:
                    continue
                try:
                    style = converter.resolve_style(slots)
                except TimeoutError:
                    raise
                except Exception as exc:
                    raise OSError('could not resolve an Impression text style') from exc
                name = getattr(style, 'font_style_name', None)
                if name:
                    fonts.add(name.strip())
    fonts.discard('')
    return sorted(fonts)


def riscos_impression_to_text(path: Path, *, defer_font_scan: bool = False) -> dict:
    """Extract readable text from a RISC OS Impression document as Markdown.

    Uses the optional pure-Python ``riscos-impression`` package (MIT).  Handles
    both single-file (``&BC5``) documents and directory-mode ``!DocData``
    trees (passing the parent directory to the library).  Conversion warnings
    from the package's own log are returned in the result's ``warnings`` list,
    and the document's referenced text fonts are returned in ``fonts_used``.
    The worker can request a deferred scan to give it a separate deadline.
    """
    try:
        from riscos_impression.io.reader import load_document
        from riscos_impression.log import LogLevel
        from riscos_impression.model.dictionary import DictionaryEntryType
        from riscos_impression.output.markdown import MarkdownConverter
    except ImportError:
        return tool_result(
            False, tool='riscos-impression',
            error='riscos-impression package is not installed')

    source = _impression_source_path(Path(path))
    try:
        if source.is_dir():
            total = sum(
                entry.stat().st_size for entry in source.rglob('*')
                if entry.is_file()
            )
        else:
            total = source.stat().st_size
        if total > _IMPRESSION_MAX_BYTES:
            return tool_result(
                False, tool='riscos-impression',
                error=f'Impression document too large ({total} bytes)')
        document = load_document(source)
        converter = MarkdownConverter(document)
        with tempfile.TemporaryDirectory(prefix='riscos-impression-') as tmp:
            out_path = Path(tmp) / 'document.md'
            converter.convert(out_path)
            text = out_path.read_text(encoding='utf-8')
        warnings = []
        for entry in converter.log.entries:
            if entry.level is LogLevel.INFO:
                continue
            location = f' ({entry.location})' if entry.location else ''
            warnings.append(f'[{entry.area}] {entry.message}{location}')
        scan_fonts = partial(_collect_impression_used_fonts, document, converter, DictionaryEntryType.TEXT)
        result = tool_result(True, tool='riscos-impression', text=text, warnings=warnings)
        if defer_font_scan:
            result['scan_fonts'] = scan_fonts
        else:
            try:
                result['fonts_used'] = scan_fonts()
            except OSError as exc:
                result['font_scan_incomplete'] = True
                warnings.append(f'Impression font scan incomplete: {exc}')
        return result
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001 - untrusted document decoder
        return exception_result('riscos-impression', 'Impression conversion failed')


# A small input can expand through repeated references in the document tree.
# Limit the helper's allocation and each stream before the worker reads it.
_WRITER_MAX_INPUT = 64 * 1024 * 1024
_WRITER_MAX_MEMORY = 512 * 1024 * 1024
_WRITER_MAX_OUTPUT = 16 * 1024 * 1024
_WRITER_DIAGNOSTIC_BYTES = 16 * 1024


def riscos_techwriter_to_text(path: Path) -> dict:
    """Extract UTF-8 text from an EasiWriter / TechWriter document."""
    tool = 'tw2text'
    try:
        size = path.stat().st_size
        if size > _WRITER_MAX_INPUT:
            return tool_result(False, tool=tool, error=f'Writer document too large ({size} bytes)')
        cmd = [
            'prlimit', f'--as={_WRITER_MAX_MEMORY}', f'--fsize={_WRITER_MAX_OUTPUT}',
            '--', tool, '--', str(path),
        ]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as stderr:
            result = run_tool(cmd, timeout=30, write_dirs=(), stdout_file=output, stderr_file=stderr)
            output_size = output.seek(0, 2)
            stderr_size = stderr.seek(0, 2)
            if result.returncode:
                stderr.seek(max(0, stderr_size - _WRITER_DIAGNOSTIC_BYTES))
                lines = stderr.read(_WRITER_DIAGNOSTIC_BYTES).decode('utf-8', errors='replace').splitlines()
                warnings = [lines[-1][:500]] if lines else []
                error = 'Writer text extraction failed'
                if max(output_size, stderr_size) >= _WRITER_MAX_OUTPUT:
                    error = 'Writer output exceeded the conversion limit'
                elif warnings:
                    error = f'{error}: {warnings[0]}'
                return tool_result(False, tool=tool, error=error, warnings=warnings)

            output.seek(0)
            text = output.read(_WRITER_MAX_OUTPUT).decode('utf-8', errors='replace')
            stderr.seek(0)
            lines = stderr.read(_WRITER_DIAGNOSTIC_BYTES).decode('utf-8', errors='replace').splitlines()
    except FileNotFoundError as exc:
        return tool_result(False, tool=tool, error=str(exc))
    except subprocess.TimeoutExpired:
        return tool_result(False, tool=tool, error='Writer text extraction timed out')
    except OSError:
        return exception_result(tool, 'Could not run Writer text extraction')

    warnings = [line[:500] for line in dict.fromkeys(lines[:20])]
    if len(lines) > 20 or stderr_size > _WRITER_DIAGNOSTIC_BYTES:
        warnings.append('Additional Writer diagnostics omitted')
    return tool_result(True, tool=tool, text=text, warnings=warnings)


def riscos_onewp_to_text(path: Path) -> dict:
    """Extract text from a 1st Word Plus document for viewing and indexing."""
    try:
        # Native documents are small and contain no embedded picture payload.
        data = read_file_capped(path, max_bytes=MAX_DOCUMENT_BYTES)
        text, warnings = extract_onewp_text(data)
    except (FileTooLargeError, ValueError) as exc:
        return tool_result(False, tool='onewp', error=str(exc))
    except OSError:
        return exception_result('onewp', 'Could not read 1st Word Plus document')
    return tool_result(True, tool='onewp', text=text, warnings=warnings)


def word_to_text(path: Path) -> dict:
    """Extract plain text from a Microsoft Word document (.doc or .docx).

    Dispatches on the container rather than the extension: a .docx is a ZIP
    (OOXML) parsed in-process; anything else is treated as a legacy binary
    .doc and handed to antiword / catdoc.  Returns
    ``tool_result(success, tool=..., text=...)``.
    """
    if zipfile.is_zipfile(path):
        return _docx_to_text(path)
    return _doc_to_text(path)


def _doc_to_text(path: Path) -> dict:
    """Legacy binary .doc → text via antiword (catdoc fallback).

    ``antiword -w 0`` disables line wrapping; ``-m UTF-8.txt`` selects the
    UTF-8 output mapping.  If antiword is absent or fails, catdoc is tried.
    """
    attempts = (
        ['antiword', '-w', '0', '-m', 'UTF-8.txt', str(path)],
        ['catdoc', '-d', 'utf-8', str(path)],
    )
    last_output = None
    for cmd in attempts:
        try:
            result, output = run_tool_with_output(cmd, timeout=_WORD_TOOL_TIMEOUT, write_dirs=())
        except FileNotFoundError:
            # Tool not installed — fall through to the next candidate.
            log.debug("%s not available for .doc conversion", cmd[0])
            continue
        last_output = output
        if result.returncode == 0:
            text = result.stdout.decode('utf-8', errors='replace')
            return tool_result(True, tool=cmd[0], text=text, process_output=output)
    return tool_result(
        False, tool='antiword',
        error='Word .doc conversion failed (antiword/catdoc unavailable or errored)',
        process_output=last_output,
    )


def _docx_to_text(path: Path) -> dict:
    """OOXML .docx → text using the standard library (no external tool)."""
    try:
        with zipfile.ZipFile(path) as zf:
            try:
                info = zf.getinfo('word/document.xml')
            except KeyError:
                return tool_result(
                    False, tool='docx',
                    error='Not a Word .docx (no word/document.xml)')
            if info.file_size > _DOCX_XML_CAP:
                return tool_result(
                    False, tool='docx',
                    error=f'word/document.xml too large ({info.file_size} bytes)')
            with zf.open('word/document.xml') as f:
                # Read one byte past the cap so a member whose header understated
                # its size is still caught rather than silently truncated.
                xml_bytes = f.read(_DOCX_XML_CAP + 1)
        if len(xml_bytes) > _DOCX_XML_CAP:
            return tool_result(False, tool='docx',
                               error='word/document.xml exceeds size cap')
        return tool_result(True, tool='docx', text=_docx_xml_to_text(xml_bytes))
    except (zipfile.BadZipFile, ET.ParseError, OSError):
        return exception_result('docx', '.docx extraction failed')


def _docx_xml_to_text(xml_bytes: bytes) -> str:
    """Linearise WordprocessingML markup to plain text.

    One line per paragraph (``w:p``); text comes from ``w:t`` runs, with
    ``w:tab`` → tab and ``w:br`` / ``w:cr`` → newline.  Table cells contain
    their own paragraphs and so are captured in document order (structure is
    dropped — linear text is all FTS and the text viewer need).
    """
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for p in root.iter(f'{_W}p'):
        buf: list[str] = []
        for node in p.iter():
            tag = node.tag
            if tag == f'{_W}t':
                buf.append(node.text or '')
            elif tag == f'{_W}tab':
                buf.append('\t')
            elif tag in (f'{_W}br', f'{_W}cr'):
                buf.append('\n')
        paragraphs.append(''.join(buf))
    return '\n'.join(paragraphs).strip('\n')

# vim: ts=4 sw=4 et
