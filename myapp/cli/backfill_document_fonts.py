import click
from ..extensions import db
from ..services.document_fonts import rebuild_document_fonts


@click.command('backfill-document-fonts')
def backfill_document_fonts():
    """Rebuild document_fonts from completed FORMAT_CONVERT analysis details.

    Run after deploying used-font extraction for analyses whose worker output
    already carries ``fonts_used``.  Documents converted before used-font
    extraction need a re-analysis first; this command then derives the
    normalised per-font rows without re-running conversions.

    Example:

      docker compose exec web flask backfill-document-fonts
    """
    counts = rebuild_document_fonts(echo=click.echo)
    db.session.commit()
    click.echo(
        f"Processed {counts['analyses']} FORMAT_CONVERT analyses; "
        f"{counts['with_fonts']} carried font usage."
    )

# vim: ts=4 sw=4 et
