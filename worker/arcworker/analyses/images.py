"""
Format-conversion handler.

Renders RISC OS Sprite, DrawFile and Text artefacts, documents (MS Word, PDF,
…) and bitmap images into web-viewable outputs.  Two operating modes:

  Mode 1 — Direct artefact (artefact_type is ACORN_SPRITE/DRAW/TEXT, IMAGE, or a
           document-text type in _DOCUMENT_TEXT_CONVERTERS): convert the
           artefact's own file.
  Mode 2 — Extraction scan (hints contain ``extraction_path``): walk the
           extraction output directory and convert every viewable file
           found.
"""

import json
import re
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from arcology_shared.archive_formats import RISCOS_SINGLE_FILE_COMPRESSORS
from arcology_shared.artefact_types import (
    RISCOS_VIEWABLE_SUFFIXES,
    VIEWABLE_EXTENSIONS,
    viewable_artefact_type,
)
from arcology_shared.enums import AnalysisType, ArtefactType
from arcology_shared.hints import MAX_CONVERSION_FILE_IDS, HintKey
from arcology_shared.storage import LocalStorage, compact_storage_key
from ..config import log
from ..tools import (
    convert_draw,
    convert_sprite,
    html_to_text,
    parse_acorn_filename,
    pdf_to_text,
    ppt_to_text,
    read_file_capped,
    riscos_impression_to_text,
    riscos_onewp_to_text,
    riscos_techwriter_to_text,
    rtf_to_text,
    word_to_text,
    xls_to_text,
)
from ..tools.archives import extract_riscosarc
from ..tools.document_pdf import render_document_pdf
from ..tools.documents import _IMPRESSION_MAX_BYTES, _impression_source_path, _riscos_base
from ..tools.images_acorn import drawfile_used_fonts
from ..utils.paths import artefact_output_subdir
from ._common import analysis_handler, iter_resolved_files, scan_partition_files
from .onewp import append_onewp_pdf, onewp_sprite_catalogue, onewp_sprite_loader

# Per-file timeout (seconds) for pure-Python conversion calls (spritefile,
# DrawFileRender, PIL).  These libraries have no internal timeout; a
# malformed input can cause a library to spin at 100 % CPU indefinitely.
# SIGALRM is Unix-only but the worker always runs on Linux in Docker.
_PER_FILE_CONVERT_TIMEOUT = 120
_FONT_SCAN_TIMEOUT = 5

# Cap on the converted text carried in FORMAT_CONVERT details for full-text
# indexing.  Retro text files are tiny, but this bounds the details payload (and
# the search_documents row) for a pathological input.  Truncation is flagged so
# the indexer / UI can note it rather than silently losing content.
_INDEX_TEXT_CAP = 200_000
_INDEX_BATCH_BYTES = 8 * 1024 * 1024
# A non-BMP character can become two JSON unicode escapes; each backslash
# is escaped again when the details string is placed in the API JSON body.
_INDEX_MAX_ENCODED_BYTES = 14 * _INDEX_TEXT_CAP

# Artefact types converted to plain text via an external/stdlib converter that
# returns a ``tool_result`` with a ``text`` field.  All are dispatched by one
# branch in _convert_file_to_outputs_inner and routed through _text_output(), so
# adding a text format is one entry here plus its detection wiring.
_DOCUMENT_TEXT_CONVERTERS = {
    ArtefactType.MS_WORD: word_to_text,
    ArtefactType.PDF: pdf_to_text,
    ArtefactType.ACORN_IMPRESSION: riscos_impression_to_text,
    ArtefactType.ACORN_TECHWRITER: riscos_techwriter_to_text,
    ArtefactType.ACORN_1WP: riscos_onewp_to_text,
    ArtefactType.MS_EXCEL: xls_to_text,
    ArtefactType.MS_POWERPOINT: ppt_to_text,
    ArtefactType.RTF: rtf_to_text,
    ArtefactType.HTML: html_to_text,
}


def _conversion_batches(files):
    """Group files by count and maximum encoded excerpt size."""
    batch = []
    index_bytes = 0
    for file in files:
        file_type = file['_viewable_type']
        cost = 0
        if file_type in _DOCUMENT_TEXT_CONVERTERS or file_type == ArtefactType.ACORN_TEXT:
            cost = _INDEX_MAX_ENCODED_BYTES
            file_size = file.get('file_size')
            if file_type == ArtefactType.ACORN_TEXT and isinstance(file_size, int) and file_size >= 0:
                encoding = (file.get('unix_metadata') or {}).get('text_encoding')
                # Escaped UTF-8 costs at most four request bytes per input byte.
                # Latin-1 can turn each input byte into a whole unicode escape.
                factor = 4 if encoding == 'utf-8' else 7
                cost = min(cost, file_size * factor)
        if len(batch) == MAX_CONVERSION_FILE_IDS or index_bytes + cost > _INDEX_BATCH_BYTES:
            yield batch
            batch = []
            index_bytes = 0
        batch.append(file)
        index_bytes += cost
    if batch:
        yield batch


class _ConversionDeadlineExceeded(BaseException):
    """Escape third-party decoders that catch and discard ordinary errors."""


@contextmanager
def _conversion_timeout(seconds: int, label: str = ''):
    """Raise TimeoutError if the block does not complete within `seconds`."""
    def _handler(signum, frame):
        raise _ConversionDeadlineExceeded(
            f"Conversion timed out after {seconds}s"
            + (f' ({label})' if label else '')
        )
    old_handler = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)


def _collect_output_font_usage(out, scan_fonts, warnings, input_path, label):
    """Record font usage without spending the preview's conversion budget."""
    try:
        with _conversion_timeout(_FONT_SCAN_TIMEOUT, input_path.name):
            fonts_used = scan_fonts()
    except (_ConversionDeadlineExceeded, OSError) as exc:
        out['font_scan_incomplete'] = True
        if isinstance(exc, (_ConversionDeadlineExceeded, TimeoutError)):
            warnings.append(f'{label} font scan timed out.')
        else:
            warnings.append(f'{label} font scan incomplete: {exc}')
    else:
        out['fonts_used'] = fonts_used


def _text_output(self, text: str, *, name: str, work_dir: Path,
                 output_subdir: str | None, analysis_uuid: str,
                 file_index: int, tool: str, slug: str = 'text') -> dict:
    """Write `text` as a UTF-8 ``.txt`` output and build its FORMAT_CONVERT dict.

    The single home for the text-output contract shared by every text-producing
    converter (ACORN_TEXT today, MS Word and the DTP formats next): the saved
    ``.txt`` holds the full text (viewable in the browser), while the returned
    dict carries a capped copy (`text` + `text_truncated`) for full-text
    indexing into ``search_documents``.  Routing a new format's plain text
    through here makes it searchable *and* viewable without re-deriving the cap.
    """
    out_filename = f'{analysis_uuid}_{file_index}_{slug}.txt'
    out_path = work_dir / out_filename
    out_path.write_text(text, encoding='utf-8')
    saved = self.save_output_file(out_path, out_filename, subdir=output_subdir)
    return {
        'type': 'text',
        'filename': saved,
        'name': name,
        'description': name,
        'tool': tool,
        # Capped copy of the converted text for full-text indexing
        # (search_documents).  The full text remains in the saved output.
        'text': text[:_INDEX_TEXT_CAP],
        'text_truncated': len(text) > _INDEX_TEXT_CAP,
    }

# Viewable-file lookup tables now live in arcology_shared (the single source the
# content classifier also reads); aliased here under their original names so the
# worker-class attribute bindings (AnalysisWorker._RISCOS_VIEWABLE_SUFFIXES, …)
# and this module's exports keep working unchanged.
_RISCOS_VIEWABLE_SUFFIXES = RISCOS_VIEWABLE_SUFFIXES
_EXT_VIEWABLE = VIEWABLE_EXTENSIONS


def _convert_file_to_outputs(
    self,
    input_path: Path,
    artefact_type: 'ArtefactType',
    work_dir: Path,
    output_subdir: str | None,
    analysis_uuid: str,
    file_index: int = 0,
    *, text_encoding: str | None = None,
) -> tuple[list[dict] | None, str | None, list[str]]:
    """
    Convert a single viewable file and return ``(outputs, error, warnings)``.

    On success: ``(list_of_output_dicts, None, warnings)``.
    On failure: ``(None, error_message, warnings)`` — caller should call
    ``fail_analysis`` (Mode 1) or record the failure and continue (Mode 2).
    ``warnings`` collects non-fatal conversion warnings in both cases.

    ``file_index`` is used to make temporary subdirectory names unique when
    converting multiple files within one analysis run.
    """
    try:
        return _convert_file_to_outputs_inner(
            self, input_path, artefact_type, work_dir, output_subdir,
            analysis_uuid, file_index, text_encoding=text_encoding,
        )
    except (_ConversionDeadlineExceeded, TimeoutError) as exc:
        log.warning("Conversion timed out for %s (%s): %s", input_path, artefact_type.value, exc)
        return None, str(exc), []


def _convert_file_to_outputs_inner(
    self,
    input_path: Path,
    artefact_type: 'ArtefactType',
    work_dir: Path,
    output_subdir: str | None,
    analysis_uuid: str,
    file_index: int = 0,
    *, text_encoding: str | None = None,
) -> tuple[list[dict] | None, str | None, list[str]]:
    outputs = []
    warnings: list[str] = []

    if artefact_type == ArtefactType.ACORN_SPRITE:
        tmp_out = work_dir / f'sprites_{file_index}'
        with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, input_path.name):
            result = convert_sprite(input_path, tmp_out, analysis_uuid)
        warnings.extend(result.get('warnings', []))
        if not result['success']:
            log.warning(f"Sprite conversion failed for {input_path}: {result.get('error')}")
            return None, result.get('error') or 'Conversion failed', warnings
        for sprite in result['sprites']:
            # Include file_index in the saved name so that sprites from
            # different source files within the same analysis run don't
            # overwrite each other.  sprite['path'].name is already
            # f'{analysis_uuid}_{idx:02d}_{safe_name}.png'; insert
            # file_index after the uuid prefix.
            orig_stem = sprite['path'].stem  # '{uuid}_{idx}_{name}'
            rest = orig_stem[len(analysis_uuid) + 1:]  # '{idx}_{name}'
            unique_name = f'{analysis_uuid}_{file_index}_{rest}.png'
            saved = self.save_output_file(
                sprite['path'],
                unique_name,
                subdir=output_subdir,
            )
            outputs.append({
                'type': 'image',
                'filename': saved,
                'name': sprite['name'],
                'description': sprite['name'],
                'tool': 'spritefile',
            })

    elif artefact_type == ArtefactType.ACORN_DRAW:
        true_name, _ = parse_acorn_filename(input_path.name)
        tmp_out = work_dir / f'draw_{file_index}'
        with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, input_path.name):
            result = convert_draw(input_path, tmp_out, analysis_uuid)
        warnings.extend(result.get('warnings', []))
        if not result['success']:
            return None, result.get('error') or 'Conversion failed', warnings
        # Include file_index so multiple Draw files in the same archive
        # each get a unique output filename rather than overwriting each other.
        saved_svg = self.save_output_file(
            result['svg_path'],
            f'{analysis_uuid}_{file_index}_draw.svg',
            subdir=output_subdir,
        )
        out = {
            'type': 'image',
            'filename': saved_svg,
            'name': true_name,
            'description': true_name,
            'tool': 'drawfile_render',
        }
        _collect_output_font_usage(
            out, lambda: drawfile_used_fonts(input_path), warnings, input_path, 'DrawFile',
        )
        outputs.append(out)

    elif artefact_type == ArtefactType.ACORN_TEXT:
        true_name, _ = parse_acorn_filename(input_path.name)
        try:
            raw = read_file_capped(input_path)
            # Honour detected UTF-8; otherwise Latin-1 covers Acorn/DOS bytes.
            # Normalise line endings to LF.
            encoding = 'utf-8' if text_encoding == 'utf-8' else 'latin-1'
            text = raw.decode(encoding).replace('\r\n', '\n').replace('\r', '\n')
            outputs.append(_text_output(
                self, text, name=true_name, work_dir=work_dir,
                output_subdir=output_subdir, analysis_uuid=analysis_uuid,
                file_index=file_index, tool='builtin',
            ))
        except Exception as e:
            log.warning(f"Text conversion failed for {input_path}: {e}")
            return None, str(e), warnings

    elif artefact_type in _DOCUMENT_TEXT_CONVERTERS:
        true_name, _ = parse_acorn_filename(input_path.name)
        if (artefact_type == ArtefactType.ACORN_IMPRESSION
                and true_name.casefold() == '!docdata'):
            true_name = input_path.parent.name
        converter = _DOCUMENT_TEXT_CONVERTERS[artefact_type]
        with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, input_path.name):
            if artefact_type == ArtefactType.ACORN_IMPRESSION:
                result = converter(input_path, defer_font_scan=True)
            else:
                result = converter(input_path)
        warnings.extend(result.get('warnings', []))
        if not result['success']:
            log.warning(f"{artefact_type.value} conversion failed for {input_path}: {result.get('error')}")
            return None, result.get('error') or 'Conversion failed', warnings
        # Converters emit UTF-8; normalise line endings.  Skip a blank result
        # (e.g. an image-only scanned PDF) rather than emit an empty .txt.
        text = (result.get('text') or '').replace('\r\n', '\n').replace('\r', '\n')
        if text.strip():
            out = _text_output(
                self, text, name=true_name, work_dir=work_dir,
                output_subdir=output_subdir, analysis_uuid=analysis_uuid,
                file_index=file_index, tool=result.get('tool', artefact_type.value),
            )
            if isinstance(result.get('fonts_used'), list):
                out['fonts_used'] = result['fonts_used']
            if scan_fonts := result.get('scan_fonts'):
                _collect_output_font_usage(out, scan_fonts, warnings, input_path, 'Impression')
            outputs.append(out)

        if artefact_type in (ArtefactType.ACORN_IMPRESSION, ArtefactType.ACORN_TECHWRITER):
            impression = artefact_type == ArtefactType.ACORN_IMPRESSION
            source = _impression_source_path(input_path) if impression else input_path
            pdf_name = f'{analysis_uuid}_{file_index}_document.pdf'
            pdf_path = work_dir / pdf_name
            try:
                render_document_pdf(source, pdf_path, impression=impression)
                saved = self.save_output_file(pdf_path, pdf_name, subdir=output_subdir)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                warnings.append(f'PDF export failed: {exc}')
            else:
                outputs.append({'type': 'document_pdf', 'filename': saved, 'name': f'{true_name}.pdf',
                                'source_directory': source.is_dir()})

    elif artefact_type == ArtefactType.IMAGE:
        from ..tools.images_common import convert_image  # numpy/scour: worker-only
        true_name, _ = parse_acorn_filename(input_path.name)
        tmp_out = work_dir / f'image_{file_index}'
        with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, input_path.name):
            result = convert_image(input_path, tmp_out, analysis_uuid)
        if not result['success']:
            log.warning(f"Image conversion failed for {input_path}: {result.get('error')}")
            return None, result.get('error') or 'Conversion failed', warnings
        ext = Path(result['output_path']).suffix
        saved = self.save_output_file(
            Path(result['output_path']),
            f'{analysis_uuid}_{file_index}_image{ext}',
            subdir=output_subdir,
        )
        outputs.append({
            'type': 'image',
            'filename': saved,
            'name': true_name,
            'description': true_name,
            'tool': result['tool'],
        })

    elif artefact_type == ArtefactType.ILBM:
        from ..tools.images_common import convert_ilbm  # ImageMagick: worker-only
        true_name, _ = parse_acorn_filename(input_path.name)
        tmp_out = work_dir / f'ilbm_{file_index}'
        with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, input_path.name):
            result = convert_ilbm(input_path, tmp_out, analysis_uuid)
        if not result['success']:
            log.warning(f"ILBM conversion failed for {input_path}: {result.get('error')}")
            return None, result.get('error') or 'Conversion failed', warnings
        saved = self.save_output_file(
            Path(result['output_path']),
            f'{analysis_uuid}_{file_index}_ilbm.png',
            subdir=output_subdir,
        )
        outputs.append({
            'type': 'image',
            'filename': saved,
            'name': true_name,
            'description': true_name,
            'tool': result['tool'],
        })

    return outputs, None, warnings


# Directory-mode Impression chapter subdirectories.  Companion files live at
# <doc>/<ChapterN|MasterChap>/Text and .../StoryN (RISC OS filetype suffixes
# optional); the chapter directory is opened through its !DocData header.
_IMPRESSION_CHAPTER_DIR_RE = re.compile(r'^(?:masterchap|chapter\d+)$', re.IGNORECASE)
_IMPRESSION_COMPANION_RE = re.compile(r'^(?:text|story\d+)$', re.IGNORECASE)


def _is_impression_header(name: str) -> bool:
    return _riscos_base(name).casefold() == '!docdata'


def _impression_companion_root(path: Path) -> tuple[str, int] | None:
    """Return ``(document_root_db_path, depth)`` for an Impression companion.

    The companion must be a Text/StoryN file beneath a ChapterN/MasterChap
    directory.  *depth* is the number of path components below the document
    root (used to locate the corresponding local directory in local mode).  A
    shape match alone does not prove the tree is an Impression document; the
    caller checks for the ``!DocData`` header before skipping the file.
    """
    parts = Path(path).parts
    if not parts or not _IMPRESSION_COMPANION_RE.match(_riscos_base(parts[-1])):
        return None
    for index in range(len(parts) - 2, -1, -1):
        if _IMPRESSION_CHAPTER_DIR_RE.match(_riscos_base(parts[index])):
            root_parts = parts[:index]
            root = Path(*root_parts).as_posix() if root_parts else ''
            return root, len(parts) - index
    return None


def _is_impression_companion(path: Path) -> bool:
    """True if *path* has the path shape of a directory-mode Impression
    ChapterN/Text or StoryN companion (see :func:`_impression_companion_root`)."""
    return _impression_companion_root(path) is not None


def _local_impression_root_has_header(file_path: Path, depth: int) -> bool | None:
    """Check a local extracted tree for ``!DocData`` at the document root.

    Returns None when *file_path* is not a materialised extraction tree (the
    S3 batch path flattens downloads into work_dir), asking the caller to fall
    back to partition metadata.
    """
    try:
        root = file_path.parents[depth - 1]
        relative = file_path.relative_to(root)
        if len(relative.parts) != depth:
            return None
        chapter_dir = root / relative.parts[0]
        if not (_IMPRESSION_CHAPTER_DIR_RE.match(_riscos_base(relative.parts[0]))
                and chapter_dir.is_dir()):
            return None
        entries = list(root.iterdir())
    except (IndexError, OSError, ValueError):
        return None
    return any(entry.is_file() and _is_impression_header(entry.name) for entry in entries)


def _api_impression_root_has_header(worker, scan, root_db_path: str) -> bool:
    """Check partition metadata for a !DocData header at *root_db_path*."""
    partition_uuid = getattr(scan, 'partition_uuid', None)
    if not partition_uuid:
        return False
    params = {'show_known': 'true'}
    if root_db_path:
        params['path_prefix'] = root_db_path
    else:
        params['extraction_depth'] = 0
    try:
        files = worker.api.get_partition_files(partition_uuid, **params)
    except RuntimeError as exc:
        # Never silently suppress a DrawFile because the header lookup failed.
        log.warning("Could not check Impression document root %r: %s", root_db_path, exc)
        return False
    root_parent = root_db_path or ''
    for file_data in files:
        if file_data.get('is_directory'):
            continue
        name = file_data.get('filename') or Path(file_data.get('path', '')).name
        if not _is_impression_header(name):
            continue
        parent = Path(file_data.get('path', '')).parent.as_posix()
        if parent == '.':
            parent = ''
        if parent == root_parent:
            return True
    return False


def _impression_root_has_header(worker, scan, root_db_path: str,
                                file_path: Path, depth: int,
                                cache: dict[str, bool]) -> bool:
    if root_db_path in cache:
        return cache[root_db_path]
    local = _local_impression_root_has_header(file_path, depth)
    if local is not None:
        result = local
    else:
        result = _api_impression_root_has_header(worker, scan, root_db_path)
    cache[root_db_path] = result
    return result


def _strip_extraction_prefix(db_path: str, path_prefix: str) -> str:
    if path_prefix and db_path.startswith(path_prefix + '/'):
        return db_path[len(path_prefix) + 1:]
    return db_path


def _impression_tree_entry_in_scope(relative: Path) -> bool:
    """Only the !DocData header and files under ChapterN/MasterChap belong to
    a directory-mode Impression document; skip unrelated siblings."""
    parts = relative.parts
    if not parts:
        return False
    if len(parts) == 1:
        return _is_impression_header(parts[0])
    return (len(parts) == 2
            and _IMPRESSION_CHAPTER_DIR_RE.fullmatch(_riscos_base(parts[0])) is not None
            and _IMPRESSION_COMPANION_RE.fullmatch(_riscos_base(parts[1])) is not None)


def _download_impression_file(worker, base_prefix: str, relative_paths: list[str],
                              risc_os_filetype: str | None, target: Path) -> bool:
    """Download one extracted Impression file into *target*.

    Try RISC OS comma-suffix variants (and the path-prefix fallback) through
    ``compact_storage_key`` so long/compacted object keys resolve exactly as
    the single-file extraction resolver does.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    for relative in relative_paths:
        rel = relative.lstrip('/')
        names = []
        ft = (risc_os_filetype or '').lower()
        if ft:
            names.append(f'{rel},{ft}')
            names.append(f'{rel},{ft.upper()}')
        names.append(rel)
        for name in names:
            key = (f'{base_prefix}/{name}' if isinstance(worker.storage, LocalStorage)
                   else compact_storage_key(base_prefix, name))
            try:
                worker.storage.get(key, target)
                return True
            except FileNotFoundError:
                target.unlink(missing_ok=True)
    return False


def _materialise_impression_component(worker, base_prefix: str, relative_paths: list[str],
                                      filetype: str, target: Path) -> bool:
    if filetype not in RISCOS_SINGLE_FILE_COMPRESSORS:
        return _download_impression_file(worker, base_prefix, relative_paths, filetype, target)

    # Squash and CFS expand one file at its original name. Use the compressed
    # original directly so conversion can run before its separate archive job.
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='impression-component-', dir=target.parent) as tmp:
        scratch = Path(tmp)
        compressed = scratch / f'{target.name},{filetype}'
        if not _download_impression_file(worker, base_prefix, relative_paths, filetype, compressed):
            raise FileNotFoundError(f'Compressed Impression component {target.name} was not found')
        expanded = scratch / 'expanded'
        result = extract_riscosarc(compressed, expanded, timeout=30, max_file_bytes=_IMPRESSION_MAX_BYTES)
        if not result['success']:
            raise ValueError(f'Could not decompress {target.name}: {result["error"]}')
        members = list(expanded.iterdir())
        if (len(members) != 1 or not members[0].is_file()
                or _riscos_base(members[0].name).casefold() != _riscos_base(target.name).casefold()):
            raise ValueError(f'Expected one same-name file when decompressing {target.name}')
        members[0].replace(target)
    return True


def _fetch_impression_tree_from_api(worker, file_path: Path, db_path: str,
                                    extraction_path: str, path_prefix: str,
                                    partition_uuid: str | None, dest: Path) -> Path | None:
    """Download a directory-mode document tree from partition metadata + storage.

    Unlike ``get_tree(doc_prefix)`` this resolves each file through
    ``compact_storage_key``, so paths compacted to ``__arcology_longpaths__``
    are still fetched into their logical layout.
    """
    api = getattr(worker, 'api', None)
    if not api or not partition_uuid:
        return None
    root_db_path = Path(db_path).parent.as_posix()
    if root_db_path == '.':
        root_db_path = ''
    params = {'show_known': 'true'}
    if root_db_path:
        params['path_prefix'] = root_db_path
    else:
        params['extraction_depth'] = 0
    try:
        files = api.get_partition_files(partition_uuid, **params)
    except RuntimeError as exc:
        log.warning("Could not list Impression document tree %r: %s", root_db_path, exc)
        return None
    if not files:
        return None

    components = []
    for file_data in files:
        if file_data.get('is_directory') or file_data.get('entry_type') not in (None, 'regular'):
            continue
        full_path = file_data.get('path') or ''
        try:
            relative = (Path(full_path).relative_to(root_db_path)
                        if root_db_path else Path(full_path))
        except ValueError:
            continue
        if relative.is_absolute() or '..' in relative.parts:
            continue
        if not _impression_tree_entry_in_scope(relative):
            continue
        filetype = (file_data.get('risc_os_filetype') or '').lower()
        components.append((full_path, relative, filetype))

    if (isinstance(worker.storage, LocalStorage)
            and _impression_source_path(file_path) != file_path
            and not any(ft in RISCOS_SINGLE_FILE_COMPRESSORS for _, _, ft in components)):
        return file_path

    if isinstance(worker.storage, LocalStorage) and Path(extraction_path).is_absolute():
        extraction_path = (
            Path(extraction_path).resolve().relative_to(worker.storage.outputs_dir.resolve()).as_posix()
        )
    base_prefix = 'outputs/' + extraction_path.strip('/')
    found_header = False
    for full_path, relative, filetype in components:
        disk_path = _strip_extraction_prefix(full_path, path_prefix)
        relative_paths = [disk_path]
        if disk_path != full_path:
            relative_paths.append(full_path)
        target = dest / relative
        if _materialise_impression_component(worker, base_prefix, relative_paths, filetype, target):
            if len(relative.parts) == 1 and _is_impression_header(relative.name):
                found_header = True
        else:
            log.warning("Could not fetch Impression file %s from storage", full_path)
    if not found_header:
        return None
    for entry in dest.iterdir():
        if entry.is_file() and _is_impression_header(entry.name):
            return entry
    return None


def _prepare_impression_input(worker, file_path: Path, db_path: str,
                              extraction_path: str | None, path_prefix: str,
                              work_dir: Path, file_index: int,
                              *, partition_uuid: str | None = None) -> Path:
    """Materialise a directory-mode Impression document for conversion.

    Local storage already has the extracted tree on disk next to the
    ``!DocData`` header.  In S3 mode the batch scaffold downloads only the
    matched files (flattened into ``work_dir``), so the chapter/story companions
    are absent; fetch the document's directory subtree from storage and point
    the converter at the downloaded header.  Single-file documents and
    already-complete local trees pass through unchanged.
    """
    if not _is_impression_header(Path(db_path).name) or not extraction_path:
        return file_path
    local = isinstance(worker.storage, LocalStorage)
    if not local and _impression_source_path(file_path) != file_path:
        return file_path

    disk_path = _strip_extraction_prefix(db_path, path_prefix)
    rel_dir = Path(disk_path).parent.as_posix()
    if rel_dir == '.':
        rel_dir = ''
    doc_name = Path(disk_path).parent.name or 'impression'
    dest = work_dir / f'impression_tree_{file_index}' / doc_name

    fetched = _fetch_impression_tree_from_api(
        worker, file_path, db_path, extraction_path, path_prefix,
        partition_uuid, dest,
    )
    if fetched is not None:
        return fetched
    if local:
        return file_path

    base_prefix = 'outputs/' + extraction_path.strip('/')
    prefixes = [base_prefix + ('/' + rel_dir if rel_dir else '')]
    if disk_path != db_path:
        full_dir = Path(db_path).parent.as_posix()
        if full_dir and full_dir != '.' and full_dir != rel_dir:
            prefixes.append(base_prefix + '/' + full_dir)

    for prefix in prefixes:
        try:
            if worker.storage.get_tree(prefix, dest):
                for entry in dest.iterdir():
                    if entry.is_file() and _is_impression_header(entry.name):
                        return entry
        except OSError as exc:
            log.warning("Could not fetch Impression document tree at %s: %s", prefix, exc)
    return file_path


def _detect_viewable_type(self, path: Path) -> 'ArtefactType | None':
    """Return the ArtefactType for a viewable file, or None if not viewable."""
    name_lower = path.name.lower()
    for suffix, atype in self._RISCOS_VIEWABLE_SUFFIXES.items():
        if name_lower.endswith(suffix):
            return atype
    return self._EXT_VIEWABLE.get(path.suffix.lower())


@analysis_handler("format conversion", AnalysisType.FORMAT_CONVERT)
def process_format_convert(self, analysis: dict, artefact: dict, work_dir: Path):
    """
    Process FORMAT_CONVERT analysis.  Supports two modes:

    Mode 1 — Direct artefact (artefact_type is ACORN_SPRITE/DRAW/TEXT, IMAGE, or
      a document-text type in _DOCUMENT_TEXT_CONVERTERS): Convert the artefact's
      own file.  Used for directly-uploaded Acorn files and documents; triggered
      via ANALYSIS_MAP.

    Mode 2 — Extraction scan (hints contain 'extraction_path'):
      Scan the extraction output directory for every viewable file, convert
      each one, and store outputs with a 'source_file' field matching
      ExtractedFile.path (display path, Acorn filetype suffix stripped).
      Queued automatically by queue_partition_follow_ups() after every
      FILE_EXTRACTION and ARCHIVE_EXTRACT.
    """
    analysis_id = analysis['id']
    analysis_uuid = analysis['uuid']
    artefact_type_str = artefact.get('artefact_type', '')

    output_subdir = artefact_output_subdir(artefact)

    _direct_types = (
        ArtefactType.ACORN_SPRITE.value,
        ArtefactType.ACORN_DRAW.value,
        ArtefactType.ACORN_TEXT.value,
        ArtefactType.IMAGE.value,
        ArtefactType.ILBM.value,
        *(t.value for t in _DOCUMENT_TEXT_CONVERTERS),
    )

    # --- Mode 1: Direct artefact conversion ---
    if artefact_type_str in _direct_types:
        input_path = self.get_input_path(artefact, work_dir)
        artefact_type = ArtefactType(artefact_type_str)
        outputs, error, file_warnings = self._convert_file_to_outputs(
            input_path, artefact_type, work_dir, output_subdir, analysis_uuid,
        )
        if outputs is None:
            self.fail_analysis(
                analysis_id,
                f'Conversion failed for {artefact_type_str}: {error or "unknown error"}',
            )
            return
        if artefact_type == ArtefactType.ACORN_1WP:
            title, _ = parse_acorn_filename(artefact.get('original_filename') or input_path.name)
            append_onewp_pdf(self, input_path, title, work_dir, output_subdir, analysis_uuid, 0,
                             outputs, file_warnings)
        details = {
            'artefact_type': artefact_type_str,
            'outputs': outputs,
            'warnings': file_warnings,
        }
        fonts_used = sorted({
            font for out in outputs for font in out.get('fonts_used', [])
        })
        if fonts_used:
            details['fonts_used'] = fonts_used
        self.complete_analysis(
            analysis_id,
            summary=f'Converted {len(outputs)} output(s) for {artefact_type_str}',
            details=json.dumps(details),
        )
        return

    # --- Mode 2: Extraction scan ---
    # Determine viewable type from DB metadata (filetype hex, then extension) —
    # the shared classifier's predicate, so file selection here cannot drift from
    # classify_content's CONVERTIBLE category.  Returns None for non-viewable files.
    def _viewable_type_from_db(file_data: dict) -> 'ArtefactType | None':
        return viewable_artefact_type(
            file_data.get('filename', ''), file_data.get('risc_os_filetype'),
            text_encoding=(file_data.get('unix_metadata') or {}).get('text_encoding'))

    # Discover viewable files via the shared batch scaffold.  The select
    # predicate annotates each selected DB record with its viewable type, which
    # the conversion loop reads back off file_data rather than re-deriving.
    def _select(file_data: dict) -> bool:
        if file_data.get('entry_type') not in (None, 'regular'):
            return False
        vt = _viewable_type_from_db(file_data)
        if vt is not None:
            file_data['_viewable_type'] = vt
            return True
        return False

    hints = json.loads(analysis.get('hints') or '{}')
    file_ids = hints.get(HintKey.CONVERSION_FILE_IDS)
    if file_ids is not None and (
        not isinstance(file_ids, list) or not 1 <= len(file_ids) <= MAX_CONVERSION_FILE_IDS
        or any(type(fid) is not int or not 0 < fid < 2**63 for fid in file_ids)
    ):
        raise ValueError('Invalid conversion file IDs')
    scan = scan_partition_files(self, analysis, artefact, select_files=_select, file_ids=file_ids)
    if scan is None:
        self.fail_analysis(
            analysis_id,
            f'FORMAT_CONVERT not supported for artefact type {artefact_type_str!r} '
            f'and no extraction_path hint provided',
        )
        return

    batches = list(_conversion_batches(scan.files))
    if len(batches) > 1:
        if file_ids is not None:
            raise ValueError('Conversion batch exceeds the index payload budget')
        for batch in batches:
            self.api.queue_analysis(
                artefact['uuid'], AnalysisType.FORMAT_CONVERT.value,
                hints={
                    **hints,
                    HintKey.EXTRACTION_PATH: scan.extraction_path,
                    HintKey.CONVERSION_PARENT_UUID: analysis_uuid,
                    HintKey.CONVERSION_FILE_IDS: [file['id'] for file in batch],
                },
            )
        self.complete_analysis(
            analysis_id,
            summary=f'Queued {len(batches)} conversion batches for {len(scan.files)} viewable files',
        )
        return

    all_outputs = []
    failed_conversions = []
    file_index = 0

    # Seed header lookup from the current batch, then lazily query partition
    # metadata for later conversion batches that contain only companions.
    impression_roots: dict[str, bool] = {}
    onewp_sprites = None
    for file_data in scan.files:
        name = file_data.get('filename') or Path(file_data.get('path', '')).name
        if _is_impression_header(name):
            root = Path(file_data.get('path', '')).parent.as_posix()
            impression_roots['' if root == '.' else root] = True

    def _missing(file_data, db_path):
        log.warning(f"Viewable file not found: {db_path}")

    for file_data, file_path, db_path in iter_resolved_files(
            self, scan.files, scan.extraction_path, work_dir,
            path_prefix=scan.path_prefix, on_missing=_missing):
        viewable_type = file_data.get('_viewable_type') or _viewable_type_from_db(file_data)
        if viewable_type is None:
            log.warning(f"Skipping {db_path} — no viewable type in metadata")
            continue

        # Directory-mode Impression companion files (ChapterN/Text, StoryN)
        # are opened via their !DocData parent; don't convert them separately,
        # but only when the tree really is an Impression document (a plain
        # archive with ChapterN/StoryN DrawFiles must still convert them).
        if viewable_type != ArtefactType.ACORN_IMPRESSION:
            companion = _impression_companion_root(db_path)
            if companion is not None:
                root_db_path, depth = companion
                if _impression_root_has_header(
                        self, scan, root_db_path, file_path, depth, impression_roots):
                    continue

        conversion_path = file_path
        if viewable_type == ArtefactType.ACORN_IMPRESSION:
            if (_is_impression_header(Path(scan.path_prefix).name)
                    and db_path.casefold() == f'{scan.path_prefix}/{Path(scan.path_prefix).name}'.casefold()
                    and file_data.get('parent_file_id')):
                parent = self.api.get(f"/files/{file_data['parent_file_id']}")
                if ((parent or {}).get('risc_os_filetype') or '').lower() in RISCOS_SINGLE_FILE_COMPRESSORS:
                    continue  # the enclosing scan handles the whole document
            try:
                conversion_path = _prepare_impression_input(
                    self, file_path, db_path, scan.extraction_path,
                    scan.path_prefix, work_dir, file_index,
                    partition_uuid=scan.partition_uuid,
                )
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                failed_conversions.append({
                    'source_file': db_path, 'error': str(exc), 'warnings': [],
                })
                file_index += 1
                continue

        # display_path is the DB path (already matches ExtractedFile.path)
        display_path = db_path

        file_outputs, file_error, file_warnings = self._convert_file_to_outputs(
            conversion_path, viewable_type, work_dir, output_subdir, analysis_uuid, file_index,
            text_encoding=(file_data.get('unix_metadata') or {}).get('text_encoding'),
        )
        file_index += 1
        if file_outputs is None:
            log.warning(f"Skipping {file_path} — conversion failed: {file_error}")
            failed_conversions.append({
                'source_file': display_path,
                'error': file_error or 'Conversion failed',
                'warnings': file_warnings,
            })
            continue
        if viewable_type == ArtefactType.ACORN_1WP:
            dependencies = set()
            try:
                if onewp_sprites is None:
                    onewp_sprites = onewp_sprite_catalogue(self, scan)
                load_sprite = onewp_sprite_loader(self, scan, file_data, onewp_sprites, work_dir, dependencies)
            except (RuntimeError, ValueError) as exc:
                file_warnings.append(f'Could not resolve 1st Word Plus Sprites: {exc}')
            else:
                title, _ = parse_acorn_filename(file_data['filename'])
                try:
                    with _conversion_timeout(_PER_FILE_CONVERT_TIMEOUT, file_path.name):
                        append_onewp_pdf(self, file_path, title, work_dir, output_subdir, analysis_uuid, file_index - 1,
                                         file_outputs, file_warnings, load_sprite=load_sprite, dependencies=dependencies)
                except _ConversionDeadlineExceeded as exc:
                    file_warnings.append(str(exc))
        for out in file_outputs:
            out['source_file'] = display_path
            if out.get('type') == 'document_pdf':
                out['source_file_id'] = file_data['id']
                if out.get('tool') == 'onewp':
                    out['source_file_uuid'] = file_data.get('uuid')
            if file_warnings:
                out['warnings'] = file_warnings
        all_outputs.extend(file_outputs)

    failed_suffix = f' ({len(failed_conversions)} failed)' if failed_conversions else ''
    details = {
        'mode': 'extraction_scan',
        HintKey.PARTITION_UUID: scan.partition_uuid,
        'outputs': all_outputs,
        'failed_conversions': failed_conversions,
    }
    fonts_used = sorted({
        font for out in all_outputs for font in out.get('fonts_used', [])
    })
    if fonts_used:
        details['fonts_used'] = fonts_used
    self.complete_analysis(
        analysis_id,
        summary=f'Converted {len(all_outputs)} output(s) from {file_index} viewable file(s){failed_suffix}',
        details=json.dumps(details),
    )
# vim: ts=4 sw=4 et
