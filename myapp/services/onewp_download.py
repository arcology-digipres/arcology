"""Build a downloadable PDF copy of an extracted 1st Word Plus document."""

import json
import re
import subprocess
from io import BytesIO
from pathlib import Path, PurePosixPath
from flask import abort, current_app, make_response, render_template, request, send_file
from flask_login import current_user
from sqlalchemy import func, or_
from arcology_shared.artefact_types import viewable_artefact_type
from arcology_shared.enums import AnalysisStatus, AnalysisType, ArtefactType
from arcology_shared.hints import HintKey
from arcology_shared.onewp import MAX_DOCUMENT_BYTES, convert_document, sprite_reference_paths
from arcology_shared.onewp_pdf import render_download_pdf
from ..database import Analysis, ExtractedFile
from ..visibility import can_download_despite_restrictions
from .artefact_storage import resolve_extracted_file_path, safe_original_filename
from .downloads import output_access_decision
from .restrictions import collect_all_file_restrictions, collect_ancestor_file_restrictions

_PNG_HEADER = b'\x89PNG\r\n\x1a\n'
_MAX_PICTURE_BYTES = 8 * 1024 * 1024
_MAX_PICTURE_REFERENCES = 32


class SpriteConfirmationRequired(Exception):
    """The PDF includes a restricted Sprite that the requester may download."""


def is_onewp_file(file) -> bool:
    return file.has_file_content and (
        viewable_artefact_type(file.filename, file.risc_os_filetype) is ArtefactType.ACORN_1WP
    )


def _sprite_outputs(partition) -> dict[str, str]:
    """Find PNGs already produced by the Sprite worker for this partition."""
    rows = (
        Analysis.query.with_entities(Analysis.details, Analysis.hints)
        .filter_by(artefact_id=partition.artefact_id, analysis_type=AnalysisType.FORMAT_CONVERT,
                   status=AnalysisStatus.COMPLETED, success=True)
        .filter(Analysis.details.contains('spritefile', autoescape=True))
        .filter(or_(Analysis.details.contains(partition.uuid), Analysis.hints.contains(partition.uuid)))
        .order_by(Analysis.id.desc())
    )
    result = {}
    for raw_details, raw_hints in rows:
        try:
            details = json.loads(raw_details or '{}')
            hints = json.loads(raw_hints or '{}')
        except (ValueError, TypeError):
            continue
        if not isinstance(details, dict) or not isinstance(hints, dict):
            continue
        if (details.get(HintKey.PARTITION_UUID) or hints.get(HintKey.PARTITION_UUID)) != partition.uuid:
            continue
        outputs = details.get('outputs')
        if not isinstance(outputs, list):
            continue
        for output in outputs:
            if not isinstance(output, dict):
                continue
            source = output.get('source_file')
            filename = output.get('filename')
            if (output.get('type') == 'image' and output.get('tool') == 'spritefile'
                    and isinstance(source, str) and isinstance(filename, str) and filename.endswith('.png')):
                result.setdefault(source, filename)
    return result


def _sprite_loader(document):
    """Return a reader confined to this partition and the enclosing archive."""
    prefix = PurePosixPath(document.parent_file.path) if document.parent_file_id else PurePosixPath('.')
    source = PurePosixPath(document.path)
    if not source.is_relative_to(prefix):
        # Inconsistent archive metadata leaves no safe root for picture lookup.
        return None
    source = source.relative_to(prefix)
    volume = None if document.parent_file_id else document.partition.label
    outputs = None
    restriction_cache = {}
    remaining_bytes = _MAX_PICTURE_BYTES
    pictures = {}

    def resolve(reference, origin):
        nonlocal outputs
        for relative in sprite_reference_paths(reference, source, origin=origin, volume=volume):
            expected = (prefix / relative).as_posix().lower()
            matches = (ExtractedFile.query.filter_by(partition_id=document.partition_id,
                                                    parent_file_id=document.parent_file_id)
                       .filter(func.lower(ExtractedFile.path).in_([expected, expected + ',ff9'])).limit(2).all())
            if not matches:
                continue
            if len(matches) != 1:
                return None
            sprite = matches[0]
            if not sprite.has_file_content or viewable_artefact_type(
                    sprite.filename, sprite.risc_os_filetype) is not ArtefactType.ACORN_SPRITE:
                return None
            restrictions = collect_all_file_restrictions(sprite) + collect_ancestor_file_restrictions(sprite)
            if restrictions:
                if not can_download_despite_restrictions(current_user, restrictions, document.partition.artefact):
                    abort(403, description='This PDF references a Sprite with download restrictions.')
                if not request.args.get('confirm_bypass'):
                    raise SpriteConfirmationRequired
            if remaining_bytes <= 0:
                return None
            if outputs is None:
                outputs = _sprite_outputs(document.partition)
            filename = outputs.get(sprite.path)
            if not filename:
                return None
            decision = output_access_decision(filename, current_user, restriction_cache=restriction_cache)
            if decision == 'restricted':
                abort(403, description='This PDF references a Sprite with download restrictions.')
            if decision != 'ok':
                return None
            storage = current_app.storage
            try:
                with storage.open_read(storage.storage_key('outputs', filename)) as stream:
                    data = stream.read(remaining_bytes + 1)
            except OSError:
                return None
            if len(data) <= remaining_bytes and data.startswith(_PNG_HEADER):
                return data
            return None
        return None

    def load(reference, origin):
        nonlocal remaining_bytes
        key = (reference, origin)
        if key not in pictures:
            if len(pictures) >= _MAX_PICTURE_REFERENCES:
                raise ValueError('This document has too many distinct Sprite references for PDF export.')
            pictures[key] = resolve(reference, origin)
        data = pictures[key]
        if data is not None and len(data) <= remaining_bytes:
            remaining_bytes -= len(data)
            return data
        return None

    return load


def serve_onewp_pdf(file):
    """Convert after the caller has enforced the original download's access rules."""
    if not is_onewp_file(file):
        abort(404)
    if file.file_size is not None and file.file_size > MAX_DOCUMENT_BYTES:
        abort(413, description='1st Word Plus document exceeds the PDF conversion limit')
    path = resolve_extracted_file_path(file)
    if not path:
        abort(404, description='Extracted file not found on disk')
    try:
        with Path(path).open('rb') as stream:
            data = stream.read(MAX_DOCUMENT_BYTES + 1)
    except FileNotFoundError:
        abort(404, description='Extracted file not found on disk')
    if len(data) > MAX_DOCUMENT_BYTES:
        abort(413, description='1st Word Plus document exceeds the PDF conversion limit')

    name = safe_original_filename(re.sub(r'[,.]af8$', '', file.display_filename, flags=re.IGNORECASE))
    try:
        html, _warnings = convert_document(data, name, _sprite_loader(file))
    except SpriteConfirmationRequired:
        response = make_response(render_template('artefacts/confirm_document_pdf.html', file=file), 403)
        response.cache_control.no_store = True
        return response
    except ValueError as exc:
        abort(422, description=str(exc))
    try:
        pdf = render_download_pdf(html)
    except (OSError, ValueError, subprocess.SubprocessError):
        current_app.logger.exception('Could not render 1st Word Plus PDF for file %s', file.uuid)
        abort(503, description='The 1st Word Plus PDF could not be generated.')
    response = send_file(BytesIO(pdf), mimetype='application/pdf', as_attachment=True, download_name=f'{name}.pdf')
    response.cache_control.no_store = True
    return response
