"""Shared artefact selection helpers for CLI commands."""

import re
import click
from sqlalchemy import and_, case, func, or_, select
from arcology_shared.artefact_types import (
    RISCOS_VIEWABLE_FILETYPES,
    RISCOS_VIEWABLE_SUFFIXES,
    VIEWABLE_EXTENSIONS,
    VIEWABLE_FILENAMES,
)
from arcology_shared.enums import ArtefactType
from ..database import Artefact, Category, DocumentFont, ExtractedFile, Item, Partition, Platform, Tag
from ..extensions import db

_FORMAT_TYPES = (
    set(RISCOS_VIEWABLE_FILETYPES.values()) | set(RISCOS_VIEWABLE_SUFFIXES.values())
    | set(VIEWABLE_EXTENSIONS.values()) | set(VIEWABLE_FILENAMES.values())
)
CONTAINS_FORMATS = {kind.value: kind for kind in sorted(_FORMAT_TYPES, key=lambda kind: kind.value)}
CONTAINS_FORMATS.update({
    kind.value.removeprefix('acorn_').removeprefix('ms_'): kind
    for kind in tuple(CONTAINS_FORMATS.values())
})
CONTAINS_FORMATS['drawfile'] = ArtefactType.ACORN_DRAW


def _ascii_lower(column):
    # Format markers are ASCII. PostgreSQL lower() otherwise follows the
    # database collation, where e.g. Turkish uppercase I folds to dotless ı.
    if db.engine.dialect.name == 'postgresql':
        column = column.collate('C')
    return func.lower(column)


def _filename_format_cases(filename):
    for suffix, kind in RISCOS_VIEWABLE_SUFFIXES.items():
        yield filename.endswith(suffix, autoescape=True), kind.value
    for extension, kind in VIEWABLE_EXTENSIONS.items():
        yield func.ltrim(filename, '.').endswith(extension, autoescape=True), kind.value


def _format_artefacts(kind):
    filename = _ascii_lower(ExtractedFile.filename)
    filetype = _ascii_lower(ExtractedFile.risc_os_filetype)
    # Follow the conversion scan's precedence when metadata and the name
    # disagree. A DrawFile labelled Report.imp is still a DrawFile.
    detected = case(
        *((filetype == code, mapped.value) for code, mapped in RISCOS_VIEWABLE_FILETYPES.items()),
        *_filename_format_cases(filename),
        *((filename == name, mapped.value) for name, mapped in VIEWABLE_FILENAMES.items()),
        (ExtractedFile.unix_metadata['text_encoding'].as_string() == 'utf-8',
         ArtefactType.ACORN_TEXT.value),
    )
    extracted = (
        select(Partition.artefact_id)
        .join(ExtractedFile, ExtractedFile.partition_id == Partition.id)
        .where(
            ExtractedFile.is_directory.is_(False),
            or_(ExtractedFile.entry_type.is_(None), ExtractedFile.entry_type == 'regular'),
            detected == kind.value,
        )
    )
    standalone = select(Artefact.id).where(or_(
        Artefact.artefact_type == kind,
        and_(
            Artefact.artefact_type == ArtefactType.UNKNOWN,
            Artefact.type_overridden.is_(False),
            case(*_filename_format_cases(_ascii_lower(Artefact.original_filename))) == kind.value,
        ),
    ))
    return extracted.union(standalone)


def _owning_roots(matching_ids, name):
    """Walk from matching artefacts to their roots, deduplicating shared ancestors."""
    ancestry = (
        select(Artefact.id, Artefact.parent_artefact_id)
        .where(Artefact.id.in_(matching_ids))
        .cte(name, recursive=True)
    )
    ancestry = ancestry.union(
        select(Artefact.id, Artefact.parent_artefact_id)
        .join(ancestry, Artefact.id == ancestry.c.parent_artefact_id)
    )
    return select(ancestry.c.id).where(ancestry.c.parent_artefact_id.is_(None))


def build_artefact_query(item_uuid=None, tag_name=None, platform_name=None,
                         category_name=None, artefact_type_name=None,
                         select_all=False, root_only=True,
                         contains_format=None, uses_font=None):
    """Build an Artefact SQLAlchemy query from the standard filter options.

    Returns the query object.  Raises SystemExit(1) on invalid input.

    The caller is responsible for verifying that at least one filter or
    select_all=True was supplied before calling this function.

    Parameters
    ----------
    root_only : bool
        When True (default), restrict to root artefacts only
        (parent_artefact_id IS NULL).  Set to False to include derived
        artefacts as well.
    """
    if root_only:
        query = Artefact.query.filter(Artefact.parent_artefact_id.is_(None))
    else:
        query = Artefact.query

    if item_uuid or tag_name or platform_name or category_name:
        query = query.join(Item)

    if item_uuid:
        if re.fullmatch(r'[0-9a-f]{32}', item_uuid):
            query = query.filter(Item.uuid == item_uuid)
        elif len(item_uuid) >= 8 and re.fullmatch(r'[0-9a-f]{8}', item_uuid[:8]):
            query = query.filter(Item.uuid.startswith(item_uuid[:8]))
        else:
            click.echo(
                f"ERROR: '{item_uuid}' is not a valid item UUID or URL identifier.",
                err=True,
            )
            raise SystemExit(1)

    if tag_name:
        query = query.filter(Item.tags.any(Tag.name == tag_name))

    if platform_name:
        query = query.join(Platform).filter(Platform.name == platform_name)

    if category_name:
        query = query.join(Category).filter(Category.name == category_name)

    if artefact_type_name:
        try:
            at = ArtefactType[artefact_type_name]
        except KeyError:
            valid = ', '.join(t.name for t in ArtefactType)
            click.echo(
                f"ERROR: unknown artefact type '{artefact_type_name}'. "
                f"Valid types: {valid}",
                err=True,
            )
            raise SystemExit(1) from None
        query = query.filter(Artefact.artefact_type == at)

    if contains_format is not None:
        matches = _format_artefacts(contains_format)
        ids = _owning_roots(matches, 'format_ancestry') if root_only else matches
        query = query.filter(Artefact.id.in_(ids))

    if uses_font is not None:
        name = uses_font.casefold()
        # Fold the distinct stored spellings in Python so this also handles
        # Unicode on SQLite and databases with an ASCII-only collation.
        def matching_spellings(column):
            return [
                value for value in db.session.scalars(select(column).distinct())
                if value is not None and value.casefold() == name
            ]

        matches = select(DocumentFont.artefact_id).where(or_(
            DocumentFont.font_name.in_(matching_spellings(DocumentFont.font_name)),
            DocumentFont.family.in_(matching_spellings(DocumentFont.family)),
        ))
        ids = _owning_roots(matches, 'font_ancestry') if root_only else matches
        query = query.filter(Artefact.id.in_(ids))

    return query

# vim: ts=4 sw=4 et
