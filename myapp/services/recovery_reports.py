"""Attach current extraction outcomes to immutable recovery discovery evidence."""

from sqlalchemy import func
from ..database import Analysis, AnalysisType, Artefact, ExtractedFile, Partition
from ..extensions import db
from ..visibility import artefact_visibility_clause
from .restrictions import analysis_details_blocked_for


def recovery_sources(report, user):
    """Enrich visible recovered views with live job state and catalogue counts."""
    uuids = [v['artefact_uuid'] for v in report.get('views', []) if v.get('artefact_uuid')]
    if not uuids:
        return {}
    sources = {a.uuid: a for a in db.session.scalars(db.select(Artefact).join(Artefact.item).where(
        Artefact.uuid.in_(uuids), artefact_visibility_clause(user)))}
    ids = [a.id for a in sources.values()]
    latest = {}
    for job in db.session.scalars(db.select(Analysis).where(
            Analysis.artefact_id.in_(ids), Analysis.analysis_type == AnalysisType.FILE_EXTRACTION
    ).order_by(Analysis.id.desc())):
        latest.setdefault(job.artefact_id, job)
    counts = dict(db.session.execute(db.select(Partition.artefact_id, func.count(ExtractedFile.id))
        .outerjoin(ExtractedFile, ExtractedFile.partition_id == Partition.id)
        .where(Partition.artefact_id.in_(ids)).group_by(Partition.artefact_id)).all())
    for view in report.get('views', []):
        source = sources.get(view.get('artefact_uuid'))
        if source:
            job = latest.get(source.id)
            if job and analysis_details_blocked_for(user, job):
                view['extraction'] = {'status': 'restricted', 'files': None}
                continue
            view['extraction'] = {
                'status': job.status.value if job else 'not queued',
                'error': job.error_message if job else None,
                'summary': job.summary if job else None,
                'files': counts.get(source.id, 0),
            }
    return sources


# vim: ts=4 sw=4 et
