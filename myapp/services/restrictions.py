"""Arcology - Restriction collection service

Pure query/collection helpers for artefact- and file-level download
restrictions, shared by the web download gates and the REST API.  The
web-specific enforcement wrappers (flash + redirect) live in the artefacts
blueprint; the JSON enforcement lives in the API blueprint — both consume
these collectors.

Moved verbatim from myapp/blueprints/artefacts.py.
"""

from sqlalchemy import Integer, String, and_, column, or_, select, values
from ..database import (
    Artefact,
    ArtefactRestriction,
    ExtractedFile,
    ExtractedFileRestriction,
    Partition,
    SearchDocument,
    UserArtefactBypass,
)
from ..extensions import db
from .artefact_lifecycle import get_all_derived_artefact_ids


def _inherited_restriction_types(seed, name, id_column, parent_column):
    """Propagate (id, restriction type) pairs down a derivation tree."""
    inherited = seed.cte(name, recursive=True)
    return inherited.union(
        select(id_column, inherited.c.restriction_type)
        .select_from(id_column.class_)
        .join(inherited, parent_column == inherited.c.id)
    )


def document_download_clause(user):
    """Restrict document matches before counting, paging, or generating snippets."""
    source_file = (
        select(1).select_from(ExtractedFile)
        .join(Partition, Partition.id == ExtractedFile.partition_id)
        .where(Partition.artefact_id == SearchDocument.artefact_id,
               ExtractedFile.path == SearchDocument.file_path)
    )
    # A missing source file means the document's download permissions can
    # no longer be checked. Direct artefact conversions have no source path.
    source_present = or_(SearchDocument.file_path.is_(None), source_file.exists())
    authenticated = bool(getattr(user, 'is_authenticated', False))
    if authenticated and user.is_admin:
        return source_present

    global_grants = {grant.restriction_type for grant in user.restriction_bypasses} if authenticated else set()
    artefact_restrictions = _inherited_restriction_types(
        select(ArtefactRestriction.artefact_id.label('id'), ArtefactRestriction.restriction_type)
        .where(ArtefactRestriction.restriction_type.not_in(global_grants)),
        'document_artefact_restrictions', Artefact.id, Artefact.parent_artefact_id,
    )
    file_restrictions = _inherited_restriction_types(
        select(ExtractedFileRestriction.extracted_file_id.label('id'), ExtractedFileRestriction.restriction_type)
        .where(ExtractedFileRestriction.restriction_type.not_in(global_grants)),
        'document_file_restrictions', ExtractedFile.id, ExtractedFile.parent_file_id,
    )
    blocked_artefacts = select(1).select_from(artefact_restrictions).where(
        artefact_restrictions.c.id == SearchDocument.artefact_id,
    )
    # A document records an artefact and path. Where partitions share that
    # path, apply the restrictions of every match, as the viewer does.
    blocked_files = source_file.join(file_restrictions, file_restrictions.c.id == ExtractedFile.id)
    if authenticated:
        grants = _inherited_restriction_types(
            select(UserArtefactBypass.artefact_id.label('id'), UserArtefactBypass.restriction_type)
            .where(UserArtefactBypass.user_id == user.id),
            'document_artefact_grants', Artefact.id, Artefact.parent_artefact_id,
        )
        blocked_artefacts = blocked_artefacts.outerjoin(
            grants, and_(grants.c.id == artefact_restrictions.c.id,
                         grants.c.restriction_type == artefact_restrictions.c.restriction_type)
        ).where(grants.c.id.is_(None))
        blocked_files = blocked_files.outerjoin(
            grants, and_(grants.c.id == Partition.artefact_id,
                         grants.c.restriction_type == file_restrictions.c.restriction_type)
        ).where(grants.c.id.is_(None))
    return and_(
        ~blocked_artefacts.exists(), ~blocked_files.exists(),
        source_present,
    )


def collect_ancestor_file_restrictions(ef):
    """Return all ExtractedFileRestriction objects on any ancestor of ef.

    Walks up the parent_file chain.  If an archive is restricted, every file
    inside it is also effectively restricted.
    """
    restrictions = []
    current = ef.parent_file
    while current is not None:
        restrictions.extend(current.restrictions)
        current = current.parent_file
    return restrictions


def collect_all_file_restrictions(ef):
    """Return all ExtractedFileRestriction objects on ef and every descendant.

    For non-archive files this is O(1).  For archives the child_files tree is
    walked recursively; SQLAlchemy loads each level on access via the backref.
    """
    restrictions = list(ef.restrictions)
    for child in ef.child_files:
        restrictions.extend(collect_all_file_restrictions(child))
    return restrictions


def file_restrictions_by_path(artefact, paths):
    """Restrictions on source files and their enclosing archives, scoped to an artefact.

    Paths alone are not unique: unrelated partitions/artefacts can contain the
    same name. Combine matches within the owning artefact conservatively.
    """
    return {
        path: restrictions for (_, path), restrictions in file_restrictions_by_sources(
            (artefact.id, path) for path in paths
        ).items()
    }


def file_restrictions_by_sources(sources):
    """Load source and enclosing-archive restrictions for (artefact ID, path) pairs."""
    result = {(artefact_id, path): [] for artefact_id, path in sources if path}
    keys = list(result)
    # Two bound values per source. Keep batches within SQLite's host parameter limit.
    for start in range(0, len(keys), 400):
        requested = (
            values(column('artefact_id', Integer), column('path', String))
            .data(keys[start:start + 400])
            .cte('requested_file_sources')
        )
        ancestry = (
            select(Partition.artefact_id, ExtractedFile.path, ExtractedFile.id, ExtractedFile.parent_file_id)
            .select_from(requested)
            .join(Partition, Partition.artefact_id == requested.c.artefact_id)
            .join(ExtractedFile, and_(ExtractedFile.partition_id == Partition.id,
                                     ExtractedFile.path == requested.c.path))
            .cte('source_file_ancestry', recursive=True)
        )
        # Carry the source path and owner through the walk so matching names
        # on other artefacts remain independent. UNION deduplicates shared
        # ancestors and terminates if a legacy parent chain contains a cycle.
        ancestry = ancestry.union(
            select(ancestry.c.artefact_id, ancestry.c.path, ExtractedFile.id, ExtractedFile.parent_file_id)
            .join(ancestry, ExtractedFile.id == ancestry.c.parent_file_id)
        )
        rows = db.session.execute(
            select(ancestry.c.artefact_id, ancestry.c.path, ExtractedFileRestriction)
            .select_from(ancestry)
            .join(ExtractedFileRestriction, ExtractedFileRestriction.extracted_file_id == ancestry.c.id)
        )
        for artefact_id, path, restriction in rows:
            result[artefact_id, path].append(restriction)
    return result


def artefact_contained_file_restrictions(artefact):
    """All ExtractedFileRestriction objects on the artefact's own extracted files.

    A single query over every partition of this artefact.  Shared by the web
    download gate and the REST API so both block downloading an artefact whose
    extracted contents are restricted.
    """
    return (
        ExtractedFileRestriction.query
        .join(ExtractedFile, ExtractedFileRestriction.extracted_file_id == ExtractedFile.id)
        .join(Partition, ExtractedFile.partition_id == Partition.id)
        .filter(Partition.artefact_id == artefact.id)
        .all()
    )


def analysis_details_blocked_for_artefact(user, artefact):
    """Withhold analysis payloads that can embed restricted source content.

    Details include inline text and tool logs, not just output links. Gate the
    whole payload conservatively when any contained file is restricted.
    """
    from ..visibility import can_download_despite_restrictions

    if artefact is None:
        return False
    restrictions = list(artefact.effective_restrictions)
    restrictions.extend(artefact_contained_file_restrictions(artefact))
    return not can_download_despite_restrictions(user, restrictions, artefact)


def analysis_details_blocked_for(user, analysis):
    """Check the artefact-level details gate for a single analysis."""
    return analysis_details_blocked_for_artefact(user, analysis.artefact)


def grantable_bypass_rtypes(artefact, all_artefact_ids=None):
    """RestrictionTypes a per-user bypass can be granted for on this artefact.

    Covers both artefact-level and file-level restrictions across this artefact
    *and any artefacts derived from it* — the artefact detail page surfaces
    restrictions from the whole derived tree, so the grant form must offer those
    types too.

    A grant is created against this artefact; download enforcement walks each
    restricted artefact/file up its derivation chain (Artefact.ancestor_ids), so
    a grant here cascades to cover restrictions anywhere in the tree below it.

    Pass *all_artefact_ids* (current artefact ID + its derived IDs) when the
    caller has already computed them, to avoid re-running the derived-IDs
    recursive CTE.
    """
    if all_artefact_ids is not None:
        all_ids = all_artefact_ids
    else:
        all_ids = [artefact.id] + get_all_derived_artefact_ids(artefact)
    art_rtypes = (
        db.session.query(ArtefactRestriction.restriction_type)
        .filter(ArtefactRestriction.artefact_id.in_(all_ids))
        .distinct()
    )
    types = {row[0] for row in art_rtypes}
    file_rtypes = (
        db.session.query(ExtractedFileRestriction.restriction_type)
        .join(ExtractedFile, ExtractedFileRestriction.extracted_file_id == ExtractedFile.id)
        .join(Partition, ExtractedFile.partition_id == Partition.id)
        .filter(Partition.artefact_id.in_(all_ids))
        .distinct()
    )
    types.update(row[0] for row in file_rtypes)
    return types

# vim: ts=4 sw=4 et
