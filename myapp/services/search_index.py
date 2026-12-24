"""
Arcology - Search index population service

Translates completed analysis results into the structured search-index
tables that power the web search and the analysis detail views:

  ArtefactProtection   ← DISC_PROTECTION_DETECT
  ArtefactMastering    ← DISC_MASTERING_DETECT
  Partition.gnu_file_type ← PARTITION_DETECT
  RiscosModule         ← RISCOS_MODULE_PARSE
  SearchDocument       ← FORMAT_CONVERT (converted text, for content: search)
  DocumentFont         ← FORMAT_CONVERT (fonts referenced by converted documents)

The low-level per-type handlers are exposed individually so the
``rebuild-search-index`` CLI command can batch-process all historical
analyses without the per-transaction savepoint overhead.

The high-level ``populate_search_index_from_analysis()`` is called live
by the API when the worker reports a completed analysis; it uses a
savepoint so a DB error in index population never aborts the outer
transaction that records the analysis status.
"""

import json
from flask import current_app
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from arcology_shared.enums import AnalysisType
from arcology_shared.text_preview import text_preview_prefix
from ..database import (
    Analysis,
    AnalysisStatus,
    ArtefactMastering,
    ArtefactProtection,
    MediaFile,
    OutputBlob,
    Partition,
    ReplayMovie,
    RiscosModule,
    SearchDocument,
    StorageDirectory,
)
from ..extensions import db
from ..utils.blobs import get_or_create_blob
from ..utils.enum_display import enum_value
from .conversion_outputs import replace_conversion_output_sources
from .document_fonts import handle_document_fonts, rebuild_document_fonts

# Character cap on the converted text pulled into search_documents when reading
# a .txt output back from storage (the rebuild fallback below). Mirrors the
# worker's character cap _INDEX_TEXT_CAP in worker/arcworker/analyses/images.py,
# which bounds the copy inlined into the analysis details at conversion time.
_INDEX_TEXT_CAP = 200_000

# =============================================================================
# Per-type handler functions
# =============================================================================
# Each handler receives (analysis, details_dict) and performs the DB writes
# for one completed analysis.  They are side-effect-only (no return value);
# callers decide whether to flush/commit.
# =============================================================================

def handle_protection(analysis: Analysis, details: dict) -> None:
    """Rebuild ArtefactProtection rows from a DISC_PROTECTION_DETECT result."""
    ArtefactProtection.query.filter_by(artefact_id=analysis.artefact_id).delete()
    for ind in details.get('indicators', []):
        db.session.add(ArtefactProtection(
            artefact_id=analysis.artefact_id,
            protection_type=ind.get('type', 'unknown'),
            track=ind.get('track'),
            side=ind.get('side'),
            details=ind.get('sector_id') or ind.get('details'),
        ))


def handle_mastering(analysis: Analysis, details: dict) -> None:
    """Rebuild ArtefactMastering rows from a DISC_MASTERING_DETECT result."""
    ArtefactMastering.query.filter_by(artefact_id=analysis.artefact_id).delete()
    for ind in details.get('indicators', []):
        mtype = ind.get('type', 'unknown')
        if mtype == 'bcd_timestamp':
            mtype = 'formaster'
        db.session.add(ArtefactMastering(
            artefact_id=analysis.artefact_id,
            mastering_type=mtype,
            track=ind.get('track'),
            decoded=ind.get('decoded') or ind.get('data'),
        ))


def handle_partition_detect(analysis: Analysis, details: dict) -> None:
    """Update gnu_file_type on all partitions from a PARTITION_DETECT result."""
    gnu_file_type = details.get('file', {}).get('file_type')
    if gnu_file_type:
        Partition.query.filter_by(artefact_id=analysis.artefact_id).update(
            {'gnu_file_type': gnu_file_type}
        )


def handle_riscos_modules(analysis: Analysis, details: dict,
                           full_rebuild: bool = False) -> None:
    """Rebuild RiscosModule rows from a RISCOS_MODULE_PARSE result.

    ``full_rebuild=True`` deletes *all* modules for the artefact before
    reinserting (used by the rebuild CLI command which processes from a known-
    clean state).  The default (``False``) uses scoped deletion by path_prefix
    so that concurrent nested-archive jobs don't clobber each other's results.
    """
    path_prefix = details.get('path_prefix', '')

    if full_rebuild:
        RiscosModule.query.filter_by(artefact_id=analysis.artefact_id).delete()
    elif path_prefix:
        RiscosModule.query.filter(
            RiscosModule.artefact_id == analysis.artefact_id,
            RiscosModule.file_path.like(path_prefix + '/%'),
        ).delete(synchronize_session=False)
    elif details.get('modules'):
        # Only clear all when a top-level scan actually found modules
        # (disc image case). If 0 modules found with no prefix, preserve
        # rows from nested-archive scans to avoid a race where a re-analysis
        # top-level job runs before nested archives are re-extracted and
        # wipes all previously stored module data.
        RiscosModule.query.filter_by(artefact_id=analysis.artefact_id).delete()

    _title_max = RiscosModule.__table__.c.title_string.type.length
    _help_max = RiscosModule.__table__.c.help_title.type.length
    _path_max = RiscosModule.__table__.c.file_path.type.length

    for mod in details.get('modules', []):
        title = mod.get('title_string', '')
        if not title:
            continue
        help_title = mod.get('help_title')
        file_path = mod.get('file_path', '')
        if (len(title) > _title_max
                or (help_title and len(help_title) > _help_max)
                or len(file_path) > _path_max):
            current_app.logger.warning(
                "Skipping module with oversized string fields "
                f"(title={len(title)}, "
                f"help_title={len(help_title) if help_title is not None else 'None'}, "
                f"file_path={len(file_path)}): {file_path}"
            )
            continue
        commands = mod.get('commands', [])
        commands_json = json.dumps([c['name'] for c in commands]) if commands else None
        raw_swis = mod.get('swi_names')
        if raw_swis and len(raw_swis) > 1:
            swi_names_json = json.dumps([f"{raw_swis[0]}_{s}" for s in raw_swis[1:]])
        else:
            swi_names_json = None
        db.session.add(RiscosModule(
            artefact_id=analysis.artefact_id,
            title_string=title,
            help_title=help_title,
            version=mod.get('version'),
            date=mod.get('date'),
            swi_chunk=mod.get('swi_chunk'),
            file_path=file_path,
            module_hash=mod.get('hash'),
            commands=commands_json,
            swi_names=swi_names_json,
        ))


def handle_replay_movies(analysis: Analysis, details: dict,
                          full_rebuild: bool = False) -> None:
    """Rebuild ReplayMovie rows from a REPLAY_PROCESS result.

    REPLAY_PROCESS now parses *and* transcodes each ARMovie in one pass, so a
    movie entry carries both the searchable header metadata and (when the
    transcode succeeded) its MP4/poster output paths.  This handler therefore
    creates a fully-populated row in a single step — including linking the
    refcounted ``OutputBlob`` rows for the transcoded outputs, exactly as
    ``handle_media_transcode`` does — rather than the old two-phase
    create-then-update split.

    Same scoped-deletion semantics as ``handle_riscos_modules`` (see there for
    the path_prefix / full_rebuild race-avoidance rationale).
    """
    path_prefix = details.get('path_prefix', '')
    movies = details.get('movies', [])

    if full_rebuild:
        ReplayMovie.query.filter_by(artefact_id=analysis.artefact_id).delete()
    elif path_prefix:
        ReplayMovie.query.filter(
            ReplayMovie.artefact_id == analysis.artefact_id,
            ReplayMovie.file_path.like(path_prefix + '/%'),
        ).delete(synchronize_session=False)
    elif movies:
        ReplayMovie.query.filter_by(artefact_id=analysis.artefact_id).delete()

    _title_max = ReplayMovie.__table__.c.title.type.length
    _author_max = ReplayMovie.__table__.c.author.type.length
    _copyright_max = ReplayMovie.__table__.c.copyright.type.length
    _path_max = ReplayMovie.__table__.c.file_path.type.length
    _vlabel_max = ReplayMovie.__table__.c.video_label.type.length
    _mp4_max = ReplayMovie.__table__.c.mp4_output_path.type.length
    _poster_max = ReplayMovie.__table__.c.poster_path.type.length

    def _truncate(value, limit):
        if value is None:
            return None
        return value[:limit]

    blobs_by_path = _transcode_blobs_by_path(movies, _path_max)
    for mov in movies:
        file_path = mov.get('file_path', '')
        if file_path and len(file_path) > _path_max:
            current_app.logger.warning(
                f"Skipping ARMovie with oversized file_path ({len(file_path)}): {file_path}"
            )
            continue
        # Transcode outputs are present only for movies that transcoded
        # successfully; a parse-only/failed-transcode entry leaves them None.
        mp4_blob_id, poster_blob_id, mp4_path, poster_path = \
            _link_transcode_blobs(mov, blobs_by_path)
        # ARMovie titles may legitimately be empty — index the row regardless.
        db.session.add(ReplayMovie(
            artefact_id=analysis.artefact_id,
            file_path=file_path,
            title=_truncate(mov.get('title'), _title_max),
            author=_truncate(mov.get('author'), _author_max),
            copyright=_truncate(mov.get('copyright'), _copyright_max),
            video_format=mov.get('video_format'),
            video_label=_truncate(mov.get('video_label'), _vlabel_max),
            width=mov.get('width'),
            height=mov.get('height'),
            pixel_depth=mov.get('pixel_depth'),
            frame_rate=mov.get('frame_rate'),
            sound_format=mov.get('sound_format'),
            sound_rate=mov.get('sound_rate'),
            sound_channels=mov.get('sound_channels'),
            sound_precision=mov.get('sound_precision'),
            frames_per_chunk=mov.get('frames_per_chunk'),
            number_of_chunks=mov.get('number_of_chunks'),
            duration_seconds=mov.get('duration_seconds'),
            mp4_output_path=_truncate(mp4_path, _mp4_max),
            poster_path=_truncate(poster_path, _poster_max),
            mp4_output_blob_id=mp4_blob_id,
            poster_blob_id=poster_blob_id,
        ))


def _transcode_blobs_by_path(entries, file_path_limit):
    """Preload existing outputs for the entries the indexer will accept."""
    paths = set()
    for entry in entries:
        if not entry.get('input_sha256') or len(entry.get('file_path') or '') > file_path_limit:
            continue
        paths.update(path for path in (
            entry.get('mp4_output_path'), entry.get('poster_path')
        ) if path)

    paths = sorted(paths)
    blobs = {}
    for start in range(0, len(paths), 500):
        batch = paths[start:start + 500]
        blobs.update(
            (blob.storage_path, blob)
            for blob in db.session.scalars(
                db.select(OutputBlob).where(OutputBlob.storage_path.in_(batch))
            )
        )
    return blobs


def _link_transcode_blobs(
    entry: dict, blobs_by_path: dict[str, OutputBlob] | None = None,
) -> tuple[int | None, int | None, str | None, str | None]:
    """Return ``(mp4_blob_id, poster_blob_id, mp4_path, poster_path)``.

    Content-keyed media transcoding stores its MP4/poster under a shared,
    content-addressed path; these refcounting ``OutputBlob`` rows are what let
    the storage GC reclaim the bytes only once nothing references them.  On a
    cache hit the blob already exists and is found by its (unique) storage path;
    on a miss it is created from the worker-reported output hash.  Legacy entries
    that predate content-addressed transcoding carry no ``input_sha256`` and are
    left unlinked — they keep their artefact-scoped path string and per-prefix GC.

    The returned *paths* are the blob's CANONICAL ``storage_path`` whenever a blob
    is found or created.  ``get_or_create_blob`` deduplicates by
    ``(file_size, sha256)``, so a byte-identical output produced for a *different*
    source (e.g. two sound-only clips embedding the same title-card poster sprite)
    reuses the existing blob — whose ``storage_path`` differs from the file this
    worker just wrote.  Storing the canonical path keeps the row, owner-resolution
    (``resolve_output_artefacts``) and refcount GC mutually consistent; the
    duplicate file the worker wrote becomes an unreferenced orphan a periodic
    dedup sweep can reclaim, rather than a live path no blob accounts for.
    """
    mp4_path = entry.get('mp4_output_path')
    poster_path = entry.get('poster_path')
    if not entry.get('input_sha256'):
        return None, None, mp4_path, poster_path

    def _link(path, file_size, sha256):
        if not path:
            return None, path
        has_identity = file_size is not None and bool(sha256)
        blob = blobs_by_path.get(path) if blobs_by_path is not None else None
        if blob is None and (blobs_by_path is None or not has_identity):
            # Cache-hit entries may lack identity metadata. Recheck such
            # misses in case another analysis registered the path.
            blob = OutputBlob.query.filter_by(storage_path=path).first()
        if blob is None and has_identity:
            try:
                blob, created = get_or_create_blob(
                    StorageDirectory.OUTPUTS, path, file_size, sha256)
            except IntegrityError:
                # A concurrent writer may have registered this path with a
                # different hash after the batch lookup.
                blob = OutputBlob.query.filter_by(storage_path=path).first()
                if blob is None:
                    raise
            else:
                if blobs_by_path is not None and not created and blob.storage_path != path:
                    # Preserve exact-path precedence over a content match.
                    blob = OutputBlob.query.filter_by(storage_path=path).first() or blob
        if blob is None:
            return None, path
        if blobs_by_path is not None:
            blobs_by_path[blob.storage_path] = blob
        return blob.id, blob.storage_path

    mp4_id, mp4_path = _link(
        mp4_path, entry.get('mp4_file_size'), entry.get('mp4_sha256'))
    poster_id, poster_path = _link(
        poster_path, entry.get('poster_file_size'), entry.get('poster_sha256'))
    return mp4_id, poster_id, mp4_path, poster_path


def handle_media_transcode(analysis: Analysis, details: dict,
                           full_rebuild: bool = False) -> None:
    """Rebuild MediaFile rows from a MEDIA_TRANSCODE result.

    Like ``handle_replay_movies`` (and unlike the legacy two-phase Replay flow),
    a single analysis both creates the rows and attaches the transcoded outputs.
    MEDIA_TRANSCODE is the *only* analysis touching media_files, so this handler
    inserts the rows.  Same scoped-deletion semantics as ``handle_replay_movies``.

    Entries with no ``file_path`` come from a *direct* media upload (the
    artefact is itself the media); they are indexed with ``file_path = NULL`` so
    the viewer can offer an artefact-level player.  Native uploads transcode to
    nothing (``transcoded`` empty) and produce no rows — they stream directly.
    """
    path_prefix = details.get('path_prefix', '')
    transcoded = details.get('transcoded', [])

    if full_rebuild:
        MediaFile.query.filter_by(artefact_id=analysis.artefact_id).delete()
    elif path_prefix:
        MediaFile.query.filter(
            MediaFile.artefact_id == analysis.artefact_id,
            MediaFile.file_path.like(path_prefix + '/%'),
        ).delete(synchronize_session=False)
    elif transcoded:
        MediaFile.query.filter_by(artefact_id=analysis.artefact_id).delete()

    cols = MediaFile.__table__.c
    _path_max = cols.file_path.type.length
    _kind_max = cols.media_kind.type.length
    _container_max = cols.container_format.type.length
    _vcodec_max = cols.video_codec.type.length
    _acodec_max = cols.audio_codec.type.length
    _out_max = cols.mp4_output_path.type.length
    _poster_max = cols.poster_path.type.length

    def _truncate(value, limit):
        return value[:limit] if value else None

    blobs_by_path = _transcode_blobs_by_path(transcoded, _path_max)
    for entry in transcoded:
        file_path = entry.get('file_path')
        if file_path and len(file_path) > _path_max:
            current_app.logger.warning(
                f"Skipping media file with oversized file_path ({len(file_path)}): {file_path}"
            )
            continue
        mp4_blob_id, poster_blob_id, mp4_path, poster_path = \
            _link_transcode_blobs(entry, blobs_by_path)
        db.session.add(MediaFile(
            artefact_id=analysis.artefact_id,
            file_path=file_path,
            media_kind=_truncate(entry.get('media_kind'), _kind_max),
            container_format=_truncate(entry.get('container_format'), _container_max),
            video_codec=_truncate(entry.get('video_codec'), _vcodec_max),
            width=entry.get('width'),
            height=entry.get('height'),
            frame_rate=entry.get('frame_rate'),
            audio_codec=_truncate(entry.get('audio_codec'), _acodec_max),
            sample_rate=entry.get('sample_rate'),
            channels=entry.get('channels'),
            has_audio=entry.get('has_audio'),
            duration_seconds=entry.get('duration_seconds'),
            mp4_output_path=_truncate(mp4_path, _out_max),
            poster_path=_truncate(poster_path, _poster_max),
            mp4_output_blob_id=mp4_blob_id,
            poster_blob_id=poster_blob_id,
        ))


def _read_output_text(filename: str | None) -> tuple[str | None, bool]:
    """Read a converted ``.txt`` output back from storage, capped for indexing.

    Fallback for FORMAT_CONVERT results that predate the inlined ``text`` payload
    (added with document full-text search): their details carry only the saved
    output ``filename``, so ``rebuild-search-index`` reads the text from storage
    rather than silently skipping the document.  Returns ``(content, truncated)``;
    ``(None, False)`` when the output is absent or unreadable. The read is bounded
    by the maximum UTF-8 width of the
    capped text and one extra character to detect truncation.
    """
    if not filename:
        return None, False
    try:
        storage = current_app.storage
        key = storage.storage_key(StorageDirectory.OUTPUTS.value, filename)
        raw = storage.read_prefix(key, 4 * (_INDEX_TEXT_CAP + 1))
    except Exception:
        current_app.logger.warning(
            f"Could not read converted text output {filename!r} from storage "
            "for search indexing", exc_info=True)
        return None, False
    content = raw.decode('utf-8', errors='replace')
    return content[:_INDEX_TEXT_CAP], len(content) > _INDEX_TEXT_CAP


def _sanitize_index_text(content: str) -> str:
    """Return text that PostgreSQL can safely store in a TEXT column.

    PostgreSQL text values cannot contain U+0000.  FORMAT_CONVERT results can
    legitimately acquire NULs when a nominal text file contains binary data,
    and historical saved outputs may contain them too.  Replace each NUL with
    U+FFFD at the indexing boundary so one bad document cannot roll back all
    search-document rows from the analysis.
    """
    return content.replace('\x00', '\ufffd')


def compact_conversion_details(details: dict, *, verify_storage=False) -> bool:
    """Keep viewer metadata and a preview after the full excerpt is indexed."""
    changed = False
    for output in details.get('outputs', []):
        if output.get('type') != 'text' or 'text' not in output or not output.get('filename'):
            continue
        if verify_storage and _read_output_text(output['filename']) != (
            output['text'], bool(output.get('text_truncated')),
        ):
            continue
        excerpt = output.pop('text')
        if isinstance(excerpt, str):
            output.setdefault('text_preview_prefix', text_preview_prefix(excerpt))
            output.pop('text_preview', None)
        changed = True
    return changed


def handle_search_documents(analysis: Analysis, details: dict,
                            full_rebuild: bool = False) -> None:
    """Index converted text into ``search_documents`` from a FORMAT_CONVERT result.

    Each ``type: 'text'`` output carries a capped copy of the converted text
    (``text``) plus its ``source_file`` (the ``ExtractedFile.path`` for an
    extraction scan, absent for a direct text artefact).  Outputs from analyses
    that predate the inlined ``text`` payload have only a saved ``filename``; for
    those the text is read back from storage (:func:`_read_output_text`) so a
    rebuild indexes them too rather than skipping them.

    FORMAT_CONVERT carries no ``path_prefix``, so deletion is scoped to the exact
    ``(artefact_id, file_path)`` pairs this analysis owns.  That makes it
    idempotent and safe when several FORMAT_CONVERT analyses touch one artefact
    (top-level + nested archives) — each replaces only its own documents rather
    than clobbering the others.  ``full_rebuild`` is accepted for signature
    parity with the other handlers but is intentionally *not* a delete-all here
    (the rebuild CLI removes rows for retired outputs after processing).
    """
    art_id = analysis.artefact_id
    if art_id is None:
        return

    # Resolve each text output's content: prefer the inlined capped copy, else
    # read the saved .txt back from storage.  Only successfully-resolved outputs
    # are (re)written, so a missing/unreadable output never deletes an existing
    # indexed row.  Each entry is (source_file, content, truncated).
    resolved: list[tuple[str | None, str, bool]] = []
    for out in details.get('outputs', []):
        if out.get('type') != 'text':
            continue
        content = out.get('text')
        if isinstance(content, str):
            resolved.append(
                (out.get('source_file'), content, bool(out.get('text_truncated'))))
            continue
        content, truncated = _read_output_text(out.get('filename'))
        if content is not None:
            resolved.append((out.get('source_file'), content, truncated))

    if not resolved:
        return

    paths = {src for src, _, _ in resolved}

    # Scoped delete of the rows this analysis is about to (re)write.  A direct
    # artefact's document has file_path IS NULL, which needs its own predicate.
    conds = []
    if None in paths:
        conds.append(SearchDocument.file_path.is_(None))
    non_null = [p for p in paths if p is not None]
    if non_null:
        conds.append(SearchDocument.file_path.in_(non_null))
    if conds:
        SearchDocument.query.filter(
            SearchDocument.artefact_id == art_id, or_(*conds)
        ).delete(synchronize_session=False)

    for source_file, content, truncated in resolved:
        if not content:
            continue
        db.session.add(SearchDocument(
            artefact_id=art_id,
            file_path=source_file,
            content=_sanitize_index_text(content),
            truncated=truncated,
        ))


def handle_format_convert(analysis: Analysis, details: dict,
                          full_rebuild: bool = False) -> None:
    """Populate all FORMAT_CONVERT-derived tables.

    Currently: converted text (SearchDocument) and document font usage
    (DocumentFont).  Both are scoped per (artefact, source path).
    """
    handle_search_documents(analysis, details, full_rebuild=full_rebuild)
    handle_document_fonts(analysis, details, full_rebuild=full_rebuild)


# =============================================================================
# High-level entry point (used by the API on analysis completion)
# =============================================================================

_HANDLER_MAP = {
    AnalysisType.DISC_PROTECTION_DETECT: handle_protection,
    AnalysisType.DISC_MASTERING_DETECT:  handle_mastering,
    AnalysisType.PARTITION_DETECT:       handle_partition_detect,
    AnalysisType.RISCOS_MODULE_PARSE:    handle_riscos_modules,
    # Parses metadata AND attaches transcoded MP4/poster in one pass.
    AnalysisType.REPLAY_PROCESS:         handle_replay_movies,
    AnalysisType.MEDIA_TRANSCODE:        handle_media_transcode,
    # Indexes converted text + document font usage from FORMAT_CONVERT outputs.
    AnalysisType.FORMAT_CONVERT:         handle_format_convert,
}


# Namespace for the per-artefact advisory lock that serialises search-index
# writes.  Paired with the artefact id, it gives each artefact its own lock in
# PostgreSQL's advisory-lock space — distinct from the artefact *row* lock that
# request_analysis / produce_artefact take, so index population never queues
# behind (nor blocks) the heavily-contended job-creation path during extraction.
# Value is an arbitrary constant within signed int4 range.
_SEARCH_INDEX_LOCK_NAMESPACE = 0x53494458  # 'SIDX'


def populate_search_index_from_analysis(analysis: Analysis) -> None:
    """Update search-index tables from a completed analysis result (API path).

    Uses a savepoint so that a DB error during index population never aborts
    the outer transaction that records the analysis status.  Flushes the
    status update *before* opening the savepoint so a savepoint rollback
    cannot undo it.

    A transaction-scoped advisory lock keyed on the artefact id serialises
    concurrent completions of the same analysis type so they don't clobber each
    other's freshly-inserted rows.  Unlike the former ``SELECT … FOR UPDATE`` on
    the artefact row, an advisory lock lives in its own lock space: index
    population no longer contends with the artefact row lock that
    ``request_analysis`` / ``produce_artefact`` hold while creating follow-on and
    derived-artefact jobs, which under heavy extraction could stall this update
    past the worker's API timeout.  The lock is released automatically when the
    outer transaction commits.  (No-op on non-PostgreSQL backends, e.g. the
    SQLite test DB, which serialises writes globally.)
    """
    if not analysis.details:
        return
    handler = _HANDLER_MAP.get(analysis.analysis_type)
    if handler is None:
        return

    try:
        details = json.loads(analysis.details)
    except (ValueError, TypeError):
        current_app.logger.warning(
            f"Could not parse details JSON for analysis {analysis.uuid} "
            f"({enum_value(analysis.analysis_type)}) — skipping search index update"
        )
        return

    try:
        db.session.flush()
        with db.session.begin_nested():
            if (analysis.artefact_id is not None
                    and db.session.get_bind().dialect.name == 'postgresql'):
                db.session.execute(
                    text('SELECT pg_advisory_xact_lock(:ns, :aid)'),
                    {'ns': _SEARCH_INDEX_LOCK_NAMESPACE, 'aid': analysis.artefact_id},
                )
            handler(analysis, details)
            db.session.flush()
            if analysis.analysis_type == AnalysisType.FORMAT_CONVERT:
                replace_conversion_output_sources(analysis, details)
                if compact_conversion_details(details):
                    analysis.details = json.dumps(details)
    except Exception:
        try:
            import sentry_sdk
            sentry_sdk.capture_exception()
        except ImportError:
            pass
        except Exception:
            current_app.logger.warning("Could not report the search index error to Sentry",
                                       exc_info=True)
        current_app.logger.exception(
            f"Error populating search index for analysis {analysis.uuid} "
            f"({enum_value(analysis.analysis_type)})"
        )


# =============================================================================
# Batch rebuild helpers (used by the rebuild-search-index CLI command)
# =============================================================================

def rebuild_all(echo=None) -> dict:
    """Process all completed analyses and rebuild the full search index.

    ``echo`` is an optional callable(message) for progress output (e.g.
    ``click.echo``).  Returns a dict of counts by analysis type name.

    Callers are responsible for calling ``db.session.commit()`` afterwards.
    """
    if echo is None:
        echo = lambda _: None  # noqa: E731

    # Keep rows for current outputs that are temporarily unavailable. Only
    # sweep rows present when this rebuild started so later completions survive.
    initial_document_ids = set(db.session.scalars(db.select(SearchDocument.id)))
    last_existing_document = max(initial_document_ids, default=0)
    active_documents = set()

    counts = {}
    for analysis_type, handler in _HANDLER_MAP.items():
        query = Analysis.query.filter_by(
            analysis_type=analysis_type,
            status=AnalysisStatus.COMPLETED,
            success=True,
        )
        if analysis_type == AnalysisType.FORMAT_CONVERT:
            query = query.order_by(Analysis.completed_at.desc().nulls_last(), Analysis.id.desc())
        analyses = query.all()
        echo(f"Processing {len(analyses)} {analysis_type.name} analyses...")
        count = 0
        for analysis in analyses:
            if not analysis.details:
                continue
            try:
                details = json.loads(analysis.details)
            except (ValueError, TypeError):
                echo(f"  WARNING: could not parse details for analysis {analysis.uuid}")
                continue
            if analysis_type == AnalysisType.FORMAT_CONVERT:
                outputs = []
                for output in details.get('outputs', []):
                    if output.get('type') == 'text':
                        key = (analysis.artefact_id, output.get('source_file'))
                        if key not in active_documents:
                            active_documents.add(key)
                            outputs.append(output)

                # A retry may have changed this result since the catalogue
                # scan. Lock only the version whose metadata we will publish.
                unchanged = db.session.scalar(
                    db.select(Analysis.id)
                    .where(Analysis.id == analysis.id, Analysis.details == analysis.details,
                           Analysis.status == AnalysisStatus.COMPLETED, Analysis.success.is_(True))
                    .with_for_update(skip_locked=True)
                )
                if unchanged is None:
                    continue
                handle_search_documents(analysis, {'outputs': outputs}, full_rebuild=True)
                if not analysis.output_sources_indexed:
                    replace_conversion_output_sources(analysis, details)
                if compact_conversion_details(details, verify_storage=True):
                    analysis.details = json.dumps(details)
            # full_rebuild=True for the per-file handlers so the CLI's batch
            # pass doesn't need path-prefix logic (it rebuilds from scratch).
            elif analysis_type in (AnalysisType.RISCOS_MODULE_PARSE,
                                   AnalysisType.REPLAY_PROCESS,
                                   AnalysisType.MEDIA_TRANSCODE):
                handler(analysis, details, full_rebuild=True)
            else:
                handler(analysis, details)
            count += 1
        counts[analysis_type.name] = count

    last_id = 0
    while last_id < last_existing_document:
        batch = db.session.execute(
            db.select(SearchDocument.id, SearchDocument.artefact_id, SearchDocument.file_path)
            .where(SearchDocument.id > last_id, SearchDocument.id <= last_existing_document)
            .order_by(SearchDocument.id).limit(500)
        ).all()
        if not batch:
            break
        obsolete = [ident for ident, artefact_id, path in batch
                    if ident in initial_document_ids and (artefact_id, path) not in active_documents]
        if obsolete:
            db.session.execute(db.delete(SearchDocument).where(SearchDocument.id.in_(obsolete)))
        last_id = batch[-1].id

    rebuild_document_fonts(echo=echo)
    return counts

# vim: ts=4 sw=4 et
