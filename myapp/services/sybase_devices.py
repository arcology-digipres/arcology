"""Resolve Sybase catalog device declarations to visible, analysed raw slices."""

import json
import re
from sqlalchemy import func
from ..database import Analysis, AnalysisStatus, AnalysisType, Artefact, Item
from ..extensions import db
from ..visibility import artefact_visibility_clause
from .restrictions import analysis_details_blocked_for

_RAW_DEVICE_SLICE = re.compile(r'/dev/(?:rdsk|dsk)/[^/]+s([0-9a-f])', re.IGNORECASE)


def _matching_source(declaration, sources):
    """Match the first physical extent and size, leaving ambiguous matches open."""
    path = _RAW_DEVICE_SLICE.fullmatch(declaration.get('path') or '')
    starts = [a for a in declaration.get('allocations', []) if a.get('device_page') == 0]
    if not path or len(starts) != 1:
        return None
    allocation = starts[0]
    slot = int(path[1], 16)
    matches = [
        source for source in sources
        if source['slice'] == slot and source['pages'] == declaration.get('pages')
        and source['role'] == allocation.get('role')
        and source['database_id'] == allocation.get('database_id')
        and source['start_page'] == allocation.get('start_page')
    ]
    return matches[0] if len(matches) == 1 else None


def sybase_device_report(artefact, partition_details, user):
    """Report this disk's devices and link verified siblings at request time."""
    if not partition_details or not any(p.get('sybase') for p in partition_details.get('partitions', [])):
        return []

    latest = (
        db.select(func.max(Analysis.id)).join(Artefact, Analysis.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .where(Artefact.item_id == artefact.item_id, artefact_visibility_clause(user),
               Analysis.analysis_type == AnalysisType.PARTITION_DETECT,
               Analysis.status == AnalysisStatus.COMPLETED, Analysis.success.is_(True))
        .group_by(Analysis.artefact_id)
    )
    sources = []
    for analysis in db.session.scalars(db.select(Analysis).where(Analysis.id.in_(latest))):
        try:
            details = json.loads(analysis.details or '{}')
            partitions = details.get('partitions', [])
            devices = [part for part in partitions if isinstance(part.get('sybase'), dict)
                       and isinstance(part.get('vtoc_slice'), int)]
        except (ValueError, TypeError, AttributeError):
            continue
        if not devices or analysis_details_blocked_for(user, analysis):
            continue
        for part in devices:
            sources.append({
                **part['sybase'],
                'slice': part['vtoc_slice'],
                'analysis_id': analysis.id,
                'analysis_uuid': analysis.uuid,
            })

    if not sources:
        return []

    children = {
        child.uuid: child for child in db.session.scalars(
            db.select(Artefact).join(Item, Artefact.item_id == Item.id).where(
                Artefact.item_id == artefact.item_id, artefact_visibility_clause(user),
                Artefact.uuid.in_([source.get(key) for source in sources
                                   for key in ('raw_artefact_uuid', 'schema_artefact_uuid')
                                   if source.get(key)]),
            )
        )
    }
    visible = []
    for source in sources:
        raw = children.get(source.get('raw_artefact_uuid'))
        if raw is None or raw.derived_from_analysis_id != source['analysis_id']:
            continue
        schema = children.get(source.get('schema_artefact_uuid'))
        source['raw'] = raw
        source['schema'] = schema if schema and schema.derived_from_analysis_id == source['analysis_id'] else None
        visible.append(source)

    report = [source for source in visible if source['analysis_uuid'] == partition_details['_analysis_uuid']]
    for source in report:
        source['related'] = [
            {**declaration, 'source': _matching_source(declaration, visible)}
            for declaration in source.get('devices', []) if declaration.get('number') != 0
        ]
    return report


# vim: ts=4 sw=4 et
