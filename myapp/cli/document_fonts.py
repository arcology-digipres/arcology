import json
import click
from ..services.document_fonts import collect_document_font_report


def _terminal_text(value: str) -> str:
    """Keep untrusted names and converter labels on a single printable row."""
    return repr(value)[1:-1]


@click.command('document-fonts')
@click.option('--format', 'format_filter', default=None,
              help='Filter by source format (e.g. impression, drawfile).')
@click.option('--font', 'font_filter', default=None,
              help='Filter by font-name substring.')
@click.option('--missing', 'missing_only', is_flag=True, default=False,
              help='Show only fonts absent from the current font manifest.')
@click.option('--font-dir', 'font_dirs', multiple=True,
              type=click.Path(exists=True, file_okay=True, dir_okay=True, path_type=None),
              help='Font directory/mapping file for availability checks (repeatable). '
                   'Defaults to RISCOS_IMPRESSION_FONT_DIR, /usr/share/fonts/arcology '
                   'and worker/build/fonts when present.')
@click.option('--json', 'as_json', is_flag=True, default=False,
              help='Emit the report as JSON instead of a table.')
def document_fonts(format_filter, font_filter, missing_only, font_dirs, as_json):
    """Report fonts referenced by converted documents, and which are missing.

    Reads the normalised ``document_fonts`` table (populated from Impression
    and DrawFile FORMAT_CONVERT results). "Missing" is derived at query time
    using each converter's lookup rules against the current worker font files.
    Adding a mapped or bundled font changes the report for existing documents.

    Examples:

      docker compose exec web flask document-fonts
      docker compose exec web flask document-fonts --missing
      docker compose exec web flask document-fonts --format drawfile
      docker compose exec web flask document-fonts --json
    """
    report = collect_document_font_report(
        format_filter=format_filter,
        font_filter=font_filter,
        font_dirs=font_dirs or None,
    )
    fonts = report['fonts']
    if missing_only:
        if not report['manifest_found']:
            raise click.ClickException(
                'No font manifest found (no mapping/font files in the search '
                'paths). Pass --font-dir pointing at the worker font directory.'
            )
        if any(entry['available'] is None for entry in fonts):
            click.echo('WARNING: availability is unknown for some fonts.', err=True)
        fonts = [entry for entry in fonts if entry['available'] is False]

    if as_json:
        click.echo(json.dumps({
            'manifest_found': report['manifest_found'],
            'fonts': fonts,
        }, indent=2))
        return

    if not report['manifest_found']:
        click.echo(
            'WARNING: no font manifest found; availability/missing could not be '
            'determined. Pass --font-dir (e.g. worker/build/fonts) to enable it.',
            err=True,
        )
    if not fonts:
        click.echo('No font usage recorded.'
                   if not missing_only else 'No missing fonts found.')
        return

    header = ['Font', 'Format', 'Documents', 'Occurrences']
    if report['manifest_found']:
        header.append('Available')
    rows = []
    for entry in fonts:
        available = '?' if entry['available'] is None else (
            'yes' if entry['available'] else 'NO')
        row = [
            _terminal_text(entry['font_name']),
            _terminal_text(','.join(entry['formats'])) or '-',
            str(entry['documents']),
            str(entry['occurrences']),
        ]
        if report['manifest_found']:
            row.append(available)
        rows.append(row)

    widths = [
        max(len(header[i]), max(len(row[i]) for row in rows))
        for i in range(len(header))
    ]
    click.echo('  '.join(header[i].ljust(widths[i]) for i in range(len(header))))
    click.echo('  '.join('-' * width for width in widths))
    for row in rows:
        click.echo('  '.join(row[i].ljust(widths[i]) for i in range(len(header))))
    click.echo(f"\n{len(rows)} font(s), "
               f"{sum(entry['documents'] for entry in fonts)} document reference(s).")

# vim: ts=4 sw=4 et
