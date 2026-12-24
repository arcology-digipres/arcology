"""Serve a worker-rendered 1st Word Plus PDF after checking its dependencies."""

import json
from flask import abort, make_response, render_template, request
from flask_login import current_user
from arcology_shared.artefact_types import viewable_artefact_type
from arcology_shared.enums import AnalysisStatus, AnalysisType, ArtefactType
from arcology_shared.hints import HintKey
from ..database import Analysis
from .downloads import output_access_decision, serve_output_file


def is_onewp_file(file) -> bool:
    return file.has_file_content and (
        viewable_artefact_type(file.filename, file.risc_os_filetype) is ArtefactType.ACORN_1WP
    )


def serve_onewp_pdf(file):
    if not is_onewp_file(file):
        abort(404)
    analyses = (
        Analysis.query.with_entities(Analysis.details)
        .filter_by(artefact_id=file.partition.artefact_id, analysis_type=AnalysisType.FORMAT_CONVERT,
                   status=AnalysisStatus.COMPLETED, success=True)
        .filter(Analysis.details.contains(file.partition.uuid))
        .order_by(Analysis.id.desc())
    )
    for (raw,) in analyses:
        try:
            details = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(details, dict) or details.get(HintKey.PARTITION_UUID) != file.partition.uuid:
            continue
        for output in details.get('outputs') or []:
            if (isinstance(output, dict) and output.get('type') == 'document_pdf'
                    and output.get('tool') == 'onewp' and output.get('source_file_id') == file.id):
                return _serve_pdf_output(file, output)
    abort(404, description='The 1st Word Plus PDF is available after document conversion.')


def _serve_pdf_output(file, output):
    filename = output['filename']
    restriction_cache = {}
    decision = output_access_decision(filename, current_user, restriction_cache=restriction_cache)
    if decision == 'restricted':
        abort(403, description='This PDF references a file with download restrictions.')
    if decision != 'ok':
        abort(404)
    restrictions = restriction_cache[file.partition.artefact_id].get(filename, ())
    if restrictions and not request.args.get('confirm_bypass'):
        response = make_response(render_template('artefacts/confirm_document_pdf.html', file=file), 403)
        response.cache_control.no_store = True
        return response
    response = serve_output_file(filename, download_name=output['name'])
    if response is None:
        abort(404)
    response.cache_control.no_store = True
    return response
