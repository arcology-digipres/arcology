import json
import click
from flask import current_app
from arcology_shared.artefact_types import detect_artefact_type
from arcology_shared.enums import ArtefactType
from ..database import (
    ANALYSIS_PRIORITY_TIERS,
    Analysis,
    AnalysisStatus,
    Artefact,
)
from ..extensions import db
from ..services.artefact_lifecycle import (
    bulk_delete_artefact_dependents,
    bulk_delete_artefacts,
    cleanup_analysis_outputs,
    delete_artefact_files,
    get_all_derived_artefact_ids,
    queue_deferred_reanalysis,
)
from ..services.artefact_storage import get_output_folder
from ._selection import CONTAINS_FORMATS, build_artefact_query

# CLI priority names -> stored priority value, derived from the single source in
# database.py.  The CLI is an operator tool, so it is not subject to the
# per-user can_prioritise_analyses gate the web UI enforces; any tier is allowed.
_CLI_PRIORITIES = {label.lower(): value for value, label in ANALYSIS_PRIORITY_TIERS}


@click.command('reanalyse')
@click.option('--analysis', 'analysis_uuid', default=None,
              help='UUID of a single analysis to retry (resets only that analysis and its output)')
@click.option('--item', 'item_uuid', default=None,
              help='UUID of a single item (reanalyse only its artefacts)')
@click.option('--tag', 'tag_name', default=None,
              help='Only artefacts whose item has this tag')
@click.option('--platform', 'platform_name', default=None,
              help='Only artefacts whose item belongs to this platform')
@click.option('--category', 'category_name', default=None,
              help='Only artefacts whose item belongs to this category')
@click.option('--artefact-type', 'artefact_type_name', default=None,
              help='Only artefacts of this type (e.g. SCP, HFE, IMG)')
@click.option('--contains-format', type=click.Choice(CONTAINS_FORMATS, case_sensitive=False),
              help='Select roots containing this source format, including standalone documents')
@click.option('--uses-font', metavar='NAME',
              help='Select roots with a recorded font name or family (case-insensitive)')
@click.option('--all', 'select_all', is_flag=True, default=False,
              help='Reanalyse every artefact in the database')
@click.option('--priority', 'priority_name',
              type=click.Choice(list(_CLI_PRIORITIES), case_sensitive=False),
              default='normal', show_default=True,
              help='Queue priority for the requeued jobs (operator tool: not gated)')
@click.option('--dry-run', is_flag=True, default=False,
              help='Show what would be requeued without making changes')
def reanalyse(analysis_uuid, item_uuid, tag_name, platform_name, category_name,
              artefact_type_name, contains_format, uses_font, select_all, priority_name,
              dry_run):
    """Re-queue analysis for artefacts in the database.

    Use --analysis <uuid> to retry a single analysis without disturbing other
    completed work on the same artefact (this clears that analysis immediately).

    All other options re-queue the entire artefact (all analyses, derived
    artefacts, partitions and extracted files).  This is *deferred*: the
    existing results stay visible until a worker starts the re-analysis, at
    which point they are cleared and rebuilt.  Combine with --priority low so a
    bulk re-analysis only runs when workers have nothing else to do.

    At least one filter or --all is required for artefact-level reanalysis.
    Filters (--item, --tag, --platform, --category, --artefact-type,
    --contains-format, --uses-font) can be combined; they are ANDed together.

    Examples:

      flask reanalyse --analysis abc123def456
      flask reanalyse --all --dry-run
      flask reanalyse --artefact-type SCP
      flask reanalyse --contains-format impression --dry-run
      flask reanalyse --uses-font "Homerton" --priority low
      flask reanalyse --platform "Acorn Archimedes" --tag "needs-review"
      flask reanalyse --item abc123def456
      flask reanalyse --artefact-type SCP --priority high
    """
    priority = _CLI_PRIORITIES[priority_name.lower()]
    # -----------------------------------------------------------------------
    # Single analysis retry
    # -----------------------------------------------------------------------
    if analysis_uuid:
        analysis = Analysis.query.filter_by(uuid=analysis_uuid).first()
        if not analysis:
            click.echo(f"ERROR: analysis '{analysis_uuid}' not found.", err=True)
            raise SystemExit(1)

        artefact = analysis.artefact
        if artefact is None:
            click.echo("ERROR: this is a system job (no artefact) — it cannot be "
                       "retried via reanalyse. Use cancel-analysis to remove it.",
                       err=True)
            raise SystemExit(1)
        analysis_type = analysis.analysis_type
        hints = analysis.hints

        click.echo(
            f"{'[DRY RUN] ' if dry_run else ''}Retrying analysis {analysis_uuid} "
            f"({analysis_type.name}) on artefact {artefact.uuid} ({artefact.label})."
        )

        # Collect produced artefacts (direct + nested descendants via CTE).
        produced_direct = Artefact.query.filter_by(derived_from_analysis_id=analysis.id).all()
        all_produced_ids = []
        for pa in produced_direct:
            all_produced_ids.append(pa.id)
            all_produced_ids.extend(get_all_derived_artefact_ids(pa))

        if all_produced_ids:
            click.echo(f"  Will delete {len(all_produced_ids)} produced artefact(s).")

        if dry_run:
            return

        # Collect output paths before deletion.
        output_files = []
        output_dirs = []
        if analysis.output_path:
            output_dirs.append(analysis.output_path)
        if analysis.details:
            try:
                details = json.loads(analysis.details)
                if isinstance(details.get('outputs'), list):
                    for out in details['outputs']:
                        if 'filename' in out:
                            output_files.append(out['filename'])
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

        # Delete storage files for all produced artefacts before DB cleanup.
        deleting_ids: set = set(all_produced_ids)
        processed_blobs: set = set()
        for pa in produced_direct:
            delete_artefact_files(pa, deleting_ids=deleting_ids, processed_blobs=processed_blobs)

        if all_produced_ids:
            # Null FK back-references before deleting analyses on produced artefacts.
            Artefact.query.filter(Artefact.id.in_(all_produced_ids)).update(
                {Artefact.derived_from_analysis_id: None}, synchronize_session=False)
            bulk_delete_artefact_dependents(all_produced_ids)
            bulk_delete_artefacts(all_produced_ids)

        db.session.delete(analysis)

        # Queue a fresh analysis of the same type/hints.
        new_analysis = Analysis(
            artefact_id=artefact.id,
            analysis_type=analysis_type,
            status=AnalysisStatus.PENDING,
            hints=hints,
            priority=priority,
        )
        db.session.add(new_analysis)
        db.session.commit()

        # Clean up output files from the old analysis.
        output_folder = get_output_folder()
        cache_dir = ''  # no cache to clear for a single analysis
        cleanup_analysis_outputs(
            output_folder, output_files, output_dirs, cache_dir, current_app.logger,
        )

        click.echo(f"Done. Analysis requeued as {new_analysis.uuid}.")
        return

    # -----------------------------------------------------------------------
    # Artefact-level reanalysis (existing behaviour)
    # -----------------------------------------------------------------------
    has_filter = any([
        item_uuid, tag_name, platform_name, category_name, artefact_type_name,
        contains_format, uses_font,
    ])

    if not has_filter and not select_all:
        click.echo("ERROR: specify --analysis <uuid>, at least one filter (--item, --tag, "
                    "--platform, --category, --artefact-type, --contains-format, --uses-font), "
                    "or use --all to reanalyse everything.", err=True)
        raise SystemExit(1)

    format_type = CONTAINS_FORMATS[contains_format] if contains_format else None
    if uses_font is not None:
        uses_font = uses_font.strip()
        if not uses_font:
            raise click.BadParameter('Enter a font name or family.', param_hint='--uses-font')

    # Build query: root artefacts only (derived are cleaned up by reset)
    query = build_artefact_query(
        item_uuid=item_uuid,
        tag_name=tag_name,
        platform_name=platform_name,
        category_name=category_name,
        artefact_type_name=artefact_type_name,
        select_all=select_all,
        root_only=True,
        contains_format=format_type,
        uses_font=uses_font,
    )

    artefacts = query.all()

    if not artefacts:
        click.echo("No matching artefacts found.")
        return

    click.echo(f"{'[DRY RUN] ' if dry_run else ''}Found {len(artefacts)} artefact(s) to reanalyse.")

    if dry_run:
        for a in artefacts:
            click.echo(f"  {a.uuid}  {a.artefact_type.name:20s}  {a.label}")
        return

    processed = 0

    for i, artefact in enumerate(artefacts, 1):
        click.echo(f"  [{i}/{len(artefacts)}] {artefact.uuid}  {artefact.label}")
        # Deferred reset: queue a trigger job instead of clearing results now, so
        # the existing analysis results stay visible until a worker picks the
        # re-analysis up (see queue_deferred_reanalysis).  The destructive reset
        # and replacement-queueing happen at claim time, and the trigger job then
        # cleans up the previous run's outputs on the worker — no local daemon
        # thread (which only handled local storage and died on restart).
        detected_type = None
        if (format_type is not None and artefact.artefact_type == ArtefactType.UNKNOWN
                and not artefact.type_overridden
                and detect_artefact_type(artefact.original_filename) == format_type):
            detected_type = format_type
        queue_deferred_reanalysis(
            artefact, priority=priority, detected_type=detected_type,
        )
        processed += 1

    click.echo(f"Done. {processed} artefact(s) queued for re-analysis "
               f"(existing results remain visible until a worker starts each one).")

# vim: ts=4 sw=4 et
