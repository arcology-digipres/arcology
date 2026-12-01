"""Arcology - Download serving service

Shared serving tails for artefact downloads, extracted-file downloads, and
analysis output files.  The web blueprint and the REST API apply their own
restriction/visibility enforcement (flash + redirect vs JSON 403) and then
delegate the actual serving — presigned-URL redirect in S3 mode, traversal-
checked send_file in local mode — to these helpers, so the two stacks cannot
drift apart.

Each helper returns a Flask response, or None when the underlying file does
not exist; callers translate None into their own 404 shape.
"""

import json
import mimetypes
import os
from flask import current_app, redirect, send_file
from sqlalchemy import Text, literal
# Imported for its import-time side effect: arcology_shared/storage.py is the
# canonical spot (per CLAUDE.md) that registers media Content-Types via
# mimetypes.add_type, and nothing else imports it eagerly (artefact_storage
# imports it lazily), so this guarantees those types are registered before we
# serve any local file with mimetypes.guess_type().
from arcology_shared import storage as _storage  # noqa: F401
from arcology_shared.hints import HintKey
from arcology_shared.storage import LocalStorage
from arcology_shared.transcode_paths import CONTENT_ADDRESSED_MEDIA_PREFIX
from ..database import (
    Analysis,
    AnalysisType,
    Artefact,
    ConversionOutputSource,
    ExtractedFile,
    ExtractedFileRestriction,
    MediaFile,
    Partition,
    ReplayMovie,
)
from ..extensions import db
from ..visibility import can_download_despite_restrictions, can_view_artefact, output_blocked_for
from .artefact_storage import (
    get_artefact_path,
    get_artefact_storage_key,
    resolve_extracted_file_path,
)
from .conversion_outputs import conversion_output_sources, output_filename_digest
from .restrictions import file_restrictions_by_path

# Length of a UUID hex string as used in output paths.
UUID_HEX_LEN = 32


def _safe_inline_mimetype(filename):
    """Return a Content-Type safe to serve inline for *filename*, else None.

    Inline serving (no ``Content-Disposition: attachment``) renders the bytes
    in the browser on the application origin.  User-uploaded content must
    therefore only ever be served inline when its type genuinely cannot execute
    script: audio, video, and *raster* images.  Everything else — notably
    ``text/html`` and ``image/svg+xml`` (both scriptable) — returns None so the
    caller falls back to an attachment download.  Combined with the global
    ``X-Content-Type-Options: nosniff`` header, this prevents an uploaded
    ``.html``/``.svg`` artefact from becoming stored XSS via the stream routes.
    """
    mime, _ = mimetypes.guess_type(filename or '')
    if not mime:
        return None
    # SVG is an image/* type but carries script; never serve it inline.
    if mime == 'image/svg+xml':
        return None
    if mime.startswith(('audio/', 'video/', 'image/')):
        return mime
    return None


def is_safe_output_path(filename) -> bool:
    """Reject output paths that could authorise as one artefact but serve another.

    ``output_access_decision`` derives the owning artefact from the UUID in the
    *second path component* of the raw filename, while ``serve_output_file``
    serves the ``realpath`` of that filename (confined only to the outputs
    root).  A ``..`` segment collapses at serve time to a different artefact's
    directory, so the two would key on different artefacts — an authorisation
    bypass across every analysis output.  Requiring every path segment to be a
    plain name (no empty / ``.`` / ``..`` segment, i.e. no traversal and no
    leading-slash absolute path) keeps the authorised path and the served path
    identical.  Applied by BOTH ``output_access_decision`` and
    ``serve_output_file`` so neither can be reached with an unsafe path.
    """
    if not filename:
        return False
    return not any(seg in ('', '.', '..') for seg in filename.split('/'))


def serve_artefact_file(artefact, inline=False):
    """Serve an artefact's stored file.

    S3 mode: redirect to a pre-signed URL.  Local mode: send_file (None when
    the file is missing on disk).  Callers must have already enforced
    visibility and download restrictions.

    With ``inline=True`` the file is served for in-page playback rather than as
    an attachment download (no Content-Disposition: attachment, explicit
    Content-Type) — used by the media player for browser-playable artefacts.
    Only genuinely non-scriptable media types (audio/video/raster image) are
    ever served inline; any other type falls back to an attachment download so
    an uploaded HTML/SVG file cannot execute script on the app origin.
    """
    storage = current_app.storage
    key = get_artefact_storage_key(artefact)

    inline_mime = _safe_inline_mimetype(artefact.original_filename) if inline else None
    serve_inline = inline_mime is not None

    # For inline media, presign WITHOUT a filename so no Content-Disposition:
    # attachment is set (it would force a download instead of in-page playback);
    # the presigned URL still carries the right Content-Type from the key.
    # Otherwise presign WITH the filename so the object downloads as an
    # attachment rather than rendering inline.
    url = storage.presigned_url(key, filename=None if serve_inline else artefact.original_filename)
    if url:
        return redirect(url)

    full_path = get_artefact_path(artefact)
    if not os.path.exists(full_path):
        return None
    if serve_inline:
        return send_file(full_path, mimetype=inline_mime)
    return send_file(
        full_path,
        as_attachment=True,
        download_name=artefact.original_filename,
    )


def serve_extracted_file(ef, inline=False):
    """Serve an extracted file.

    Resolves the file's on-disk location via the extraction outputs (handles
    S3 by downloading to a temp file).  Returns None when the file cannot be
    found.  Callers must have already enforced visibility and restrictions.

    With ``inline=True`` the file is served for in-page playback (explicit
    Content-Type, no attachment disposition, byte-range support via send_file)
    rather than as a download — used by the media player for browser-playable
    extracted media.  As with ``serve_artefact_file``, only non-scriptable
    media types are served inline; anything else downloads as an attachment.
    """
    if not ef.has_file_content:
        return None
    file_path = resolve_extracted_file_path(ef)
    if not file_path:
        return None
    inline_mime = _safe_inline_mimetype(ef.filename) if inline else None
    if inline_mime is not None:
        return send_file(file_path, mimetype=inline_mime)
    return send_file(file_path, as_attachment=True, download_name=ef.display_filename)


def resolve_output_artefact(filename, *, owner_cache=None):
    """Resolve the artefact that owns an analysis output path.

    Output paths follow ``{item_part}/{artefact_uuid}_{slug}/{file...}`` —
    the artefact UUID is the part of the second path component before the
    first underscore.  This is the single place that layout assumption is
    encoded; both the web and API output routes use it to enforce artefact
    visibility before serving.

    Returns the Artefact, or None when the path does not match the layout or
    no such artefact exists.
    """
    path_parts = filename.split('/', 2)
    if len(path_parts) < 2:
        return None
    uuid_candidate = path_parts[1].split('_', 1)[0]
    if len(uuid_candidate) != UUID_HEX_LEN:
        return None
    if owner_cache is None:
        return Artefact.query.filter_by(uuid=uuid_candidate).first()
    if uuid_candidate not in owner_cache:
        owner_cache[uuid_candidate] = Artefact.query.filter_by(uuid=uuid_candidate).first()
    return owner_cache[uuid_candidate]


# Content-addressed, shared transcode outputs (see the worker's
# transcode_output_subdir): keyed on the source media's hash, not on any one
# artefact, so they live under this prefix instead of outputs/{item}/{artefact}/.
# The prefix is defined once in arcology_shared so the worker (writer) and the
# web app (this resolver) cannot drift.
CONTENT_ADDRESSED_OUTPUT_PREFIX = CONTENT_ADDRESSED_MEDIA_PREFIX


def resolve_output_artefacts(filename, *, owner_cache=None):
    """Return every artefact entitled to view the output at *filename* (0+).

    Legacy per-artefact outputs embed the owning artefact's UUID in the path and
    resolve to that single artefact.  Content-addressed transcode outputs
    (``media/{sha256}/{ver}/...``) are shared by every artefact that holds
    byte-identical source media, so they are reverse-looked-up via the
    ReplayMovie / MediaFile rows referencing them and may have several owners.
    """
    if (filename or '').startswith(CONTENT_ADDRESSED_OUTPUT_PREFIX):
        owner_ids: set[int] = set()
        for model in (ReplayMovie, MediaFile):
            owner_ids.update(db.session.scalars(
                db.select(model.artefact_id).where(db.or_(
                    model.mp4_output_path == filename,
                    model.poster_path == filename,
                ))
            ).all())
        if not owner_ids:
            return []
        return list(db.session.scalars(
            db.select(Artefact).where(Artefact.id.in_(owner_ids))
        ).all())
    artefact = resolve_output_artefact(filename, owner_cache=owner_cache)
    return [artefact] if artefact is not None else []


def _output_file_restrictions(artefact, filenames):
    """Map requested outputs to their source-file and enclosing-archive restrictions."""
    sources = {}
    document_directories = {}
    indexed_sources = (
        db.select(ConversionOutputSource.filename, ConversionOutputSource.source_file, literal(None, Text))
        .join(Analysis)
        .where(
            Analysis.artefact_id == artefact.id,
            Analysis.output_sources_indexed.is_(True),
            ConversionOutputSource.filename_digest.in_({output_filename_digest(name) for name in filenames}),
            ConversionOutputSource.filename.in_(filenames),
        )
    )
    # Both representations must share one statement snapshot. An index rebuild
    # can change which representation owns an analysis while requests run.
    legacy_sources = (
        db.select(literal(None, Text), literal(None, Text), Analysis.details).where(
            Analysis.artefact_id == artefact.id,
            Analysis.analysis_type == AnalysisType.FORMAT_CONVERT,
            Analysis.output_sources_indexed.is_(False),
            Analysis.details.is_not(None),
        )
    )
    for filename, source, raw in db.session.execute(indexed_sources.union_all(legacy_sources)):
        if filename is not None:
            sources.setdefault(filename, set()).add(source)
            continue
        try:
            details = json.loads(raw or '{}')
        except (ValueError, TypeError):
            continue
        for filename, source in conversion_output_sources(details):
            if filename in filenames:
                sources.setdefault(filename, set()).add(source)
        if not isinstance(details, dict):
            continue
        partition_uuid = details.get(HintKey.PARTITION_UUID)
        for out in details.get('outputs', []) or []:
            if not isinstance(out, dict) or out.get('type') != 'document_pdf':
                continue
            filename = out.get('filename')
            source = out.get('source_file')
            if filename not in filenames or not isinstance(source, str) or not source:
                continue
            sources[filename].update(p for p in out.get('source_dependencies') or [] if isinstance(p, str))
            if out.get('source_directory') and partition_uuid:
                document_directories.setdefault(filename, set()).add((partition_uuid, source.rpartition('/')[0]))
    for model in (ReplayMovie, MediaFile):
        rows = db.session.execute(
            db.select(model.file_path, model.mp4_output_path, model.poster_path)
            .where(model.artefact_id == artefact.id, model.file_path.is_not(None),
                   db.or_(model.mp4_output_path.in_(filenames), model.poster_path.in_(filenames)))
        ).all()
        for source, movie, poster in rows:
            for path in (movie, poster):
                if path in filenames:
                    sources.setdefault(path, set()).add(source)
    restrictions = file_restrictions_by_path(
        artefact, {p for paths in sources.values() for p in paths})
    result = {
        output: [r for p in sources.get(output, ()) for r in restrictions[p]]
        for output in filenames
    }
    if document_directories:
        # Directory-mode Impression also reads chapter/story companions beside
        # !DocData. Apply their restrictions to the generated document.
        rows = db.session.execute(
            db.select(Partition.uuid, ExtractedFile.path, ExtractedFileRestriction)
            .select_from(ExtractedFileRestriction).join(ExtractedFile).join(Partition)
            .where(Partition.artefact_id == artefact.id)
        ).all()
        for filename, directories in document_directories.items():
            result[filename].extend(
                restriction for volume, path, restriction in rows
                if any(volume == partition_uuid and (
                    not directory or path == directory or path.startswith(directory + '/')
                ) for partition_uuid, directory in directories)
            )
    return result


def output_access_decision(filename, user, *, sees_all=False, restriction_cache=None,
                           owner_cache=None, candidate_filenames=()):
    """Authorisation decision for serving the output at *filename*.

    Returns ``'not_found'`` (no entitled artefact is viewable — 404; a private
    artefact's outputs must be indistinguishable from nonexistent),
    ``'restricted'`` (viewable but every entitled artefact is download-restricted
    for this user — 403), or ``'ok'`` (serve).

    A content-addressed transcode output is shared by every artefact holding the
    identical source media, so the user may read those identical bytes if ANY
    one entitled artefact is viewable and not restricted for them — that artefact
    is a legitimate, unrestricted route to the same content. Both the owning
    artefact and the specific source file must allow access, including file
    restrictions inherited from enclosing archives. The optional cache is
    request-local and avoids rebuilding source maps for each viewer output.
    The optional owner cache resolves UUIDs in legacy paths once per request.
    """
    # A traversing path would authorise against a different artefact than it
    # serves (see is_safe_output_path); treat it as nonexistent.
    if not is_safe_output_path(filename):
        return 'not_found'
    viewable = [
        a for a in resolve_output_artefacts(filename, owner_cache=owner_cache)
        if can_view_artefact(a, user, sees_all=sees_all)
    ]
    if not viewable:
        return 'not_found'
    cache = restriction_cache if restriction_cache is not None else {}
    for artefact in viewable:
        if output_blocked_for(user, artefact):
            continue
        cached = cache.setdefault(artefact.id, {})
        if filename not in cached:
            requested = ({filename} | set(candidate_filenames)) - cached.keys()
            cached.update(_output_file_restrictions(artefact, requested))
        if can_download_despite_restrictions(
            user, cached[filename], artefact,
        ):
            return 'ok'
    return 'restricted'


def serve_output_file(filename, *, download_name=None):
    """Serve an analysis output file (visualisation, extracted text, ...).

    S3 mode: redirect to a pre-signed URL.  Local mode: traversal-checked
    send_file with an explicit mimetype (S3-compatible backends and browsers
    both need the Content-Type set — see the storage gotchas in CLAUDE.md).
    Returns None when the file is outside the output folder or missing.
    Callers must have already enforced artefact visibility via
    resolve_output_artefact().
    """

    # Defence in depth: never serve a traversing path even if a caller reaches
    # this without going through output_access_decision (which also rejects it).
    if not is_safe_output_path(filename):
        return None

    storage = current_app.storage
    key = storage.storage_key('outputs', filename)

    url = storage.presigned_url(key, filename=download_name) if download_name else storage.presigned_url(key)
    if url:
        return redirect(url)

    if isinstance(storage, LocalStorage):
        local_path = str(storage.local_path(key))
        output_dir = str(storage.outputs_dir)
        real_path = os.path.realpath(local_path)
        if not real_path.startswith(os.path.realpath(output_dir) + os.sep):
            return None
        if not os.path.exists(real_path):
            return None
        mime, _ = mimetypes.guess_type(real_path)
        return send_file(real_path, mimetype=mime or 'application/octet-stream',
                         as_attachment=download_name is not None, download_name=download_name)

    return None

# vim: ts=4 sw=4 et
