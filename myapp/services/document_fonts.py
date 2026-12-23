"""Document font usage indexing and reporting.

``FORMAT_CONVERT`` workers report the factual list of fonts each converted
document/source file references (Impression text styles, DrawFile text
objects) as ``fonts_used`` in the analysis details JSON.  This service:

  * mirrors those lists into the normalised ``document_fonts`` table for
    system-wide queries/filtering;
  * derives a missing-font report by comparing used names with the current
    worker font manifest (``font-mapping.json`` keys + bundled font files +
    standard PDF base names);
  * provides a table-wide rebuild helper for the admin CLI.

Availability is deliberately evaluated at report time, not recorded on the
usage row: adding a mapped/bundled font and rebuilding the worker changes the
missing-font result without re-converting historical documents.
"""

import json
import os
import re
from pathlib import Path
from sqlalchemy import or_
from arcology_shared.enums import AnalysisType
from ..database import (
    Analysis,
    AnalysisStatus,
    DocumentFont,
)
from ..extensions import db

# Map worker tool names to the user-facing source format stored in rows.
_FONT_FORMAT_BY_TOOL = {
    'riscos-impression': 'impression',
    'drawfile_render': 'drawfile',
}

_WEIGHT_TOKENS = frozenset({
    'thin', 'extralight', 'light', 'regular', 'medium', 'semibold',
    'bold', 'extrabold', 'black',
})
_SLANT_TOKENS = {
    'italic': 'italic',
    'oblique': 'oblique',
}

# The 14 standard PDF base fonts excluded by riscos-impression's own
# missing-font check.  Normalised the same way as manifest names below.
_STANDARD_PDF_FONTS = (
    'Helvetica', 'Helvetica-Bold', 'Helvetica-Oblique',
    'Helvetica-BoldOblique', 'Times-Roman', 'Times-Bold',
    'Times-Italic', 'Times-BoldItalic', 'Courier',
    'Courier-Bold', 'Courier-Oblique', 'Courier-BoldOblique',
    'Symbol', 'ZapfDingbats',
)

_MAPPING_FILENAMES = ('font-mapping.json', 'fonts.json')
_FONT_EXTENSIONS = ('.ttf', '.otf')


def normalise_font_name(name: str) -> str:
    """Normalise a font name for availability matching."""
    return re.sub(r'[^a-z0-9]', '', (name or '').lower())


def parse_font_name(font_name: str) -> tuple[str | None, str | None, str | None]:
    """Return ``(family, weight, slant)`` parsed from a RISC OS font name.

    The raw ``font_name`` remains the authoritative stored value; these fields
    are only convenient grouping/filter facets.
    """
    name = (font_name or '').strip()
    if not name:
        return None, None, None
    parts = [part.strip() for part in name.split('.') if part.strip()]
    family = parts[0] if parts else name
    weight = None
    slant = None
    for part in parts[1:]:
        token = part.lower()
        if token in _SLANT_TOKENS and slant is None:
            slant = _SLANT_TOKENS[token]
        elif token in _WEIGHT_TOKENS and weight is None:
            weight = token
    return family or None, weight, slant


def normalise_converter(tool: str | None) -> str | None:
    """Map a converter tool name to a source-format label, if known."""
    if not tool:
        return None
    raw = str(tool).strip()
    mapped = _FONT_FORMAT_BY_TOOL.get(raw.lower())
    if mapped:
        return mapped
    lower = raw.lower()
    if 'impression' in lower:
        return 'impression'
    if 'drawfile' in lower:
        return 'drawfile'
    return raw[:64]


def iter_font_usages(details: dict):
    """Yield ``(source_file, converter, font_name)`` from analysis details.

    Handles both FORMAT_CONVERT modes:
      * extraction scan: per-output ``fonts_used`` + ``source_file``
      * direct artefact: per-output ``fonts_used`` (and top-level fallback)

    Non-dict details, malformed entries and blank names are skipped.
    """
    if not isinstance(details, dict):
        return
    outputs = details.get('outputs')
    found_output_usage = False
    if isinstance(outputs, list):
        for out in outputs:
            if not isinstance(out, dict):
                continue
            fonts = out.get('fonts_used')
            if not isinstance(fonts, list):
                continue
            source_file = out.get('source_file') or None
            converter = normalise_converter(out.get('tool'))
            for font in fonts:
                if not isinstance(font, str):
                    continue
                name = font.strip()
                if not name:
                    continue
                found_output_usage = True
                yield source_file, converter, name

    if found_output_usage:
        return

    # Direct-mode details (or hand-built fixtures) may carry only the
    # top-level union list.  Treat it as belonging to the direct artefact.
    fonts = details.get('fonts_used')
    if not isinstance(fonts, list):
        return
    converter = normalise_converter(details.get('converter') or details.get('tool'))
    if converter is None:
        atype = str(details.get('artefact_type') or '').lower()
        if 'impression' in atype:
            converter = 'impression'
        elif 'draw' in atype:
            converter = 'drawfile'
    for font in fonts:
        if not isinstance(font, str):
            continue
        name = font.strip()
        if name:
            yield None, converter, name


def _detail_paths(details: dict) -> set[str | None]:
    """Return source paths this FORMAT_CONVERT details blob owns."""
    if not isinstance(details, dict):
        return set()
    paths: set[str | None] = set()
    outputs = details.get('outputs')
    if isinstance(outputs, list):
        for out in outputs:
            if isinstance(out, dict):
                paths.add(out.get('source_file') or None)
    failed = details.get('failed_conversions')
    if isinstance(failed, list):
        for entry in failed:
            if isinstance(entry, dict):
                paths.add(entry.get('source_file') or None)
    if not paths and isinstance(details.get('fonts_used'), list):
        paths.add(None)
    return paths


def handle_document_fonts(analysis: Analysis, details: dict,
                          full_rebuild: bool = False) -> None:
    """Replace ``document_fonts`` rows for the paths this analysis owns.

    Scoped deletion mirrors ``handle_search_documents``: an artefact may have
    several FORMAT_CONVERT analyses (top-level + nested archives), so only the
    ``(artefact_id, file_path)`` paths present in this result are replaced.
    Imported/full rebuilds clear the whole table up front instead.
    """
    art_id = analysis.artefact_id
    if art_id is None or not isinstance(details, dict):
        return

    entries = list(iter_font_usages(details))
    paths = _detail_paths(details)
    if not paths:
        paths = {source_file for source_file, _converter, _font in entries}
    if not entries and not paths:
        return

    conds = []
    if None in paths:
        conds.append(DocumentFont.file_path.is_(None))
    non_null = sorted(p for p in paths if p is not None)
    if non_null:
        conds.append(DocumentFont.file_path.in_(non_null))
    if conds:
        DocumentFont.query.filter(
            DocumentFont.artefact_id == art_id, or_(*conds)
        ).delete(synchronize_session=False)

    seen = set()
    for source_file, converter, font_name in entries:
        key = (source_file, converter, font_name)
        if key in seen:
            continue
        seen.add(key)
        family, weight, slant = parse_font_name(font_name)
        db.session.add(DocumentFont(
            artefact_id=art_id,
            file_path=source_file,
            converter=converter,
            font_name=font_name,
            family=family,
            weight=weight,
            slant=slant,
        ))


def rebuild_document_fonts(echo=None) -> dict:
    """Rebuild the whole ``document_fonts`` table from completed analyses.

    Only FORMAT_CONVERT results carrying ``fonts_used`` contribute; older
    analyses converted before used-font extraction must be re-analysed to gain
    usage rows.  Returns counts of processed analyses and those with fonts.
    """
    if echo is None:
        echo = lambda _message: None  # noqa: E731

    DocumentFont.query.delete(synchronize_session=False)
    analyses = (
        Analysis.query
        .filter_by(
            analysis_type=AnalysisType.FORMAT_CONVERT,
            status=AnalysisStatus.COMPLETED,
            success=True,
        )
        .all()
    )
    processed = 0
    with_fonts = 0
    for analysis in analyses:
        if not analysis.details:
            continue
        try:
            details = json.loads(analysis.details)
        except (ValueError, TypeError):
            echo(f"  WARNING: could not parse details for analysis {analysis.uuid}")
            continue
        handle_document_fonts(analysis, details)
        processed += 1
        if any(iter_font_usages(details)):
            with_fonts += 1
    return {'analyses': processed, 'with_fonts': with_fonts}


# =============================================================================
# Font availability manifest / report
# =============================================================================

def default_font_roots() -> list[Path]:
    """Font directories searched when no explicit ``--font-dir`` is given."""
    roots: list[Path] = []
    env = os.environ.get('RISCOS_IMPRESSION_FONT_DIR', '')
    for part in env.split(os.pathsep):
        if part and Path(part) not in roots:
            roots.append(Path(part))
    # Worker image's shared font path (mounted/exists only where configured).
    shared = Path('/usr/share/fonts/arcology')
    if shared.exists() and shared not in roots:
        roots.append(shared)
    # Local repo checkout (developer/admin running flask on the host).
    repo_fonts = Path(__file__).resolve().parents[2] / 'worker' / 'build' / 'fonts'
    if repo_fonts.exists() and repo_fonts not in roots:
        roots.append(repo_fonts)
    return roots


def _mapping_candidate_exists(candidate: str, mapping_path: Path,
                              roots: list[Path]) -> bool:
    raw = Path(candidate).expanduser()
    if raw.is_absolute():
        return raw.is_file()
    paths = [mapping_path.parent / raw]
    paths.extend(root / raw for root in roots if root.is_dir())
    return any(path.is_file() for path in paths)


def _load_mapping_file(mapping_path: Path, roots: list[Path],
                       names: set[str]) -> bool:
    try:
        data = json.loads(mapping_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for riscos_name, candidates in data.items():
        if isinstance(candidates, str):
            candidates = [candidates]
        if not isinstance(candidates, list):
            continue
        if any(
            isinstance(candidate, str)
            and _mapping_candidate_exists(candidate, mapping_path, roots)
            for candidate in candidates
        ):
            key = normalise_font_name(str(riscos_name))
            if key:
                names.add(key)
    return True


def load_font_manifest(font_dirs=None) -> tuple[set[str], bool]:
    """Return ``(normalised_available_fonts, manifest_found)``.

    Reads ``font-mapping.json``/``fonts.json`` keys (whose candidate files
    actually exist), font filenames in the given roots, and the standard PDF
    base-font names.  ``manifest_found`` is False when no mapping file or font
    files were found at all (so callers should not claim everything missing).
    """
    roots = [Path(p) for p in font_dirs] if font_dirs else default_font_roots()
    names = {normalise_font_name(n) for n in _STANDARD_PDF_FONTS}
    manifest_found = False

    for root in roots:
        if root.is_file():
            suffix = root.suffix.lower()
            if suffix == '.json':
                if _load_mapping_file(root, roots, names):
                    manifest_found = True
            elif suffix in _FONT_EXTENSIONS:
                key = normalise_font_name(root.stem)
                if key:
                    names.add(key)
                manifest_found = True
        elif root.is_dir():
            for filename in _MAPPING_FILENAMES:
                mapping_path = root / filename
                if mapping_path.is_file():
                    if _load_mapping_file(mapping_path, roots, names):
                        manifest_found = True
            for path in root.rglob('*'):
                if path.is_file() and path.suffix.lower() in _FONT_EXTENSIONS:
                    key = normalise_font_name(path.stem)
                    if key:
                        names.add(key)
                    manifest_found = True
    return names, manifest_found


def collect_document_font_report(*, format_filter: str | None = None,
                                 font_filter: str | None = None,
                                 font_dirs=None) -> dict:
    """Return grouped font usage plus availability/missing flags."""
    manifest, manifest_found = load_font_manifest(font_dirs)
    query = DocumentFont.query
    if format_filter:
        query = query.filter(DocumentFont.converter == normalise_converter(format_filter))
    if font_filter:
        query = query.filter(DocumentFont.font_name.ilike(f'%{font_filter}%'))

    rows = query.with_entities(
        DocumentFont.font_name,
        DocumentFont.family,
        DocumentFont.weight,
        DocumentFont.slant,
        DocumentFont.converter,
        DocumentFont.artefact_id,
    ).all()

    grouped: dict[tuple[str, str | None, str | None, str | None], dict] = {}
    for font_name, family, weight, slant, converter, artefact_id in rows:
        key = (font_name, family, weight, slant)
        entry = grouped.setdefault(key, {
            'font_name': font_name,
            'family': family,
            'weight': weight,
            'slant': slant,
            'formats': set(),
            'artefact_ids': set(),
            'occurrences': 0,
        })
        if converter:
            entry['formats'].add(converter)
        entry['artefact_ids'].add(artefact_id)
        entry['occurrences'] += 1

    fonts = []
    for key in sorted(grouped):
        entry = grouped[key]
        available = normalise_font_name(entry['font_name']) in manifest
        fonts.append({
            'font_name': entry['font_name'],
            'family': entry['family'],
            'weight': entry['weight'],
            'slant': entry['slant'],
            'formats': sorted(entry['formats']),
            'documents': len(entry['artefact_ids']),
            'occurrences': entry['occurrences'],
            'available': available if manifest_found else None,
        })
    return {
        'manifest_found': manifest_found,
        'fonts': fonts,
    }

# vim: ts=4 sw=4 et
