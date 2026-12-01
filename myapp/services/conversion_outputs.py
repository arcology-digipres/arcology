"""Index converted output filenames for file-level authorization."""

from hashlib import sha256
from sqlalchemy import delete, insert
from ..database import ConversionOutputSource
from ..extensions import db


def output_filename_digest(filename: str) -> str:
    return sha256(filename.encode('utf-8')).hexdigest()


def conversion_output_sources(details):
    if not isinstance(details, dict) or not isinstance(details.get('outputs', []), list):
        return
    for output in details.get('outputs', []):
        if not isinstance(output, dict):
            continue
        source = output.get('source_file')
        if not isinstance(source, str) or not source:
            continue
        for key in ('filename', 'svg_filename'):
            filename = output.get(key)
            if isinstance(filename, str) and filename:
                yield filename, source


def replace_conversion_output_sources(analysis, details):
    db.session.execute(delete(ConversionOutputSource).where(ConversionOutputSource.analysis_id == analysis.id))
    # The index stores file paths only. Keep PDFs with companion-file
    # restrictions on the JSON path, which also retains directory metadata.
    if any(isinstance(output, dict) and output.get('type') == 'document_pdf'
           and (output.get('source_dependencies') or output.get('source_directory'))
           for output in details.get('outputs') or []):
        analysis.output_sources_indexed = False
        return
    links = list(dict.fromkeys(conversion_output_sources(details)))
    if links:
        db.session.execute(insert(ConversionOutputSource), [
            {'analysis_id': analysis.id, 'ordinal': ordinal, 'filename': filename,
             'filename_digest': output_filename_digest(filename), 'source_file': source}
            for ordinal, (filename, source) in enumerate(links)
        ])
    analysis.output_sources_indexed = True
