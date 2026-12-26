"""Document font usage indexing and reporting.

``FORMAT_CONVERT`` workers report the factual list of fonts each converted
document/source file references (Impression text styles, DrawFile text
objects) as ``fonts_used`` in the analysis details JSON.  This service:

  * mirrors those lists into the normalised ``document_fonts`` table for
    system-wide queries/filtering;
  * derives a missing-font report by comparing used names with the current
    font files using the rules for each converter;
  * provides a table-wide rebuild helper for the admin CLI.

Availability is deliberately evaluated at report time, not recorded on the
usage row: adding a mapped/bundled font and rebuilding the worker changes the
missing-font result without re-converting historical documents.
"""

import json
import os
from functools import cache
from pathlib import Path
from sqlalchemy import or_
from arcology_shared.enums import AnalysisType
from arcology_shared.fontconfig import (
    MAPPING_FILENAMES,
    collect_aliases,
    drawfile_face_family,
    drawfile_face_name,
    font_families,
    fontconfig_available,
    fontconfig_family_key,
)
from arcology_shared.hints import HintKey
from ..database import (
    Analysis,
    AnalysisStatus,
    DocumentFont,
    Partition,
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
# missing-font check.
_STANDARD_PDF_FONTS = (
    'Helvetica', 'Helvetica-Bold', 'Helvetica-Oblique',
    'Helvetica-BoldOblique', 'Times-Roman', 'Times-Bold',
    'Times-Italic', 'Times-BoldItalic', 'Courier',
    'Courier-Bold', 'Courier-Oblique', 'Courier-BoldOblique',
    'Symbol', 'ZapfDingbats',
)

_FONT_EXTENSIONS = ('.ttf', '.otf', '.ttc', '.otc')
_MAX_FONT_NAME = DocumentFont.__table__.c.font_name.type.length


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

    Non-dict details and invalid names are skipped. The raw analysis details
    retain names that cannot be indexed in the bounded database columns.
    """
    if not isinstance(details, dict):
        return
    outputs = details.get('outputs')
    found_output_usage = False
    if isinstance(outputs, list):
        for out in outputs:
            if not isinstance(out, dict) or out.get('font_scan_incomplete'):
                continue
            fonts = out.get('fonts_used')
            if not isinstance(fonts, list):
                continue
            source_file = out.get('source_file') or None
            converter = normalise_converter(out.get('tool'))
            found_output_usage |= bool(fonts)
            for font in fonts:
                if not isinstance(font, str):
                    continue
                name = font.strip()
                if not name or len(name) > _MAX_FONT_NAME or '\x00' in name:
                    continue
                yield source_file, converter, name

    if found_output_usage or details.get('mode') == 'extraction_scan':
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
        if name and len(name) <= _MAX_FONT_NAME and '\x00' not in name:
            yield None, converter, name


def _detail_paths(details: dict) -> set[str | None]:
    """Return source paths this FORMAT_CONVERT details blob owns."""
    if not isinstance(details, dict):
        return set()
    paths: set[str | None] = set()
    outputs = details.get('outputs')
    if isinstance(outputs, list):
        for out in outputs:
            if not isinstance(out, dict) or out.get('font_scan_incomplete'):
                continue
            converter = normalise_converter(out.get('tool'))
            if converter in _FONT_FORMAT_BY_TOOL.values() and not isinstance(out.get('fonts_used'), list):
                # Older workers could emit a preview without scanning fonts.
                continue
            paths.add(out.get('source_file') or None)
    # A failed conversion or incomplete scan has no new usage to replace.
    # Top-level usage is a legacy fallback for direct conversions only.
    if not paths and not outputs and details.get('mode') != 'extraction_scan':
        if isinstance(details.get('fonts_used'), list):
            paths.add(None)
    return paths


def handle_document_fonts(analysis: Analysis, details: dict,
                          full_rebuild: bool = False) -> None:
    """Replace ``document_fonts`` rows for the paths this analysis owns.

    A conversion batch owns only the paths it touched within one partition.
    Older workers supplied the partition in analysis hints instead of details.
    Direct conversions use a null partition.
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

    partition_id = None
    if any(path is not None for path in paths):
        partition_uuid = details.get(HintKey.PARTITION_UUID)
        if not partition_uuid and analysis.hints:
            try:
                hints = json.loads(analysis.hints)
            except (TypeError, ValueError):
                hints = None
            if isinstance(hints, dict):
                partition_uuid = hints.get(HintKey.PARTITION_UUID)
        if isinstance(partition_uuid, str):
            partition_id = db.session.query(Partition.id).filter_by(
                uuid=partition_uuid, artefact_id=art_id,
            ).scalar()
            if partition_id is None:
                # A stale result for a removed or unrelated partition must
                # not replace any current rows.
                return

    conds = []
    if None in paths:
        conds.append(DocumentFont.file_path.is_(None))
    non_null = sorted(p for p in paths if p is not None)
    if non_null:
        conds.append(DocumentFont.file_path.in_(non_null))
    if conds:
        DocumentFont.query.filter(
            DocumentFont.artefact_id == art_id,
            DocumentFont.partition_id == partition_id,
            or_(*conds),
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
            partition_id=partition_id,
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
        .order_by(Analysis.completed_at.asc().nulls_first(), Analysis.id)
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


def _font_root_files(root: Path):
    """Walk the worker's font tree, including linked directories, once per inode."""
    seen = set()
    for directory, subdirs, files in os.walk(root, followlinks=True):
        path = Path(directory)
        try:
            info = path.stat()
        except OSError:
            subdirs.clear()
            continue
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            subdirs.clear()
            continue
        seen.add(identity)
        subdirs.sort()
        yield from (path / name for name in files)


def _font_resources(roots: list[Path]) -> tuple[list[Path], bool]:
    files = set()
    has_mapping = False
    for root in roots:
        if root.is_file():
            if root.suffix.lower() == '.json':
                has_mapping = True
                paths = _font_root_files(root.parent)
            else:
                paths = [root]
        elif root.is_dir():
            paths = _font_root_files(root)
            has_mapping |= any((root / name).is_file() for name in MAPPING_FILENAMES)
        else:
            continue
        files.update(path for path in paths
                     if path.suffix.lower() in _FONT_EXTENSIONS and path.is_file())
    return sorted(files), has_mapping or bool(files)


def _drawfile_families(roots: list[Path]) -> set[str] | None:
    if not fontconfig_available():
        return None

    # DrawFile passes the family before the first dot to Cairo. A generic
    # fallback family does not make the requested family available.
    scan = cache(font_families)

    def first_family(path):
        families = scan(path)
        return families[0] if families else None

    paths = [
        root.parent if root.is_file() and root.suffix.lower() == '.json' else root
        for root in roots if root.exists()
    ]
    font_files = {
        path for root in paths for path in (_font_root_files(root) if root.is_dir() else (root,))
        if path.is_file() and path.suffix.lower() != '.json'
    }
    installed = {fontconfig_family_key(family) for path in font_files for family in scan(path)}
    aliases = {
        fontconfig_family_key(alias)
        for root in roots
        for alias, target in collect_aliases(root, family_for=first_family, search_roots=roots).items()
        if fontconfig_family_key(target) in installed
    }
    return installed | aliases


def _impression_availability(requests, roots):
    from riscos_impression.output import extra_fonts

    standard = {name.lower() for name in _STANDARD_PDF_FONTS}
    env_key = 'RISCOS_IMPRESSION_FONT_DIR'
    previous = os.environ.get(env_key)
    # The pinned resolver takes its roots from the environment. This report
    # runs synchronously in the admin CLI.
    os.environ[env_key] = os.pathsep.join(map(str, roots))
    try:
        return {
            (converter, name, weight, slant): name.lower() in standard or extra_fonts.find_font(
                name, bold=weight in {'semibold', 'bold', 'extrabold', 'black'},
                italic=slant in {'italic', 'oblique'},
            ) is not None
            for converter, name, weight, slant in requests
        }
    except (OSError, RuntimeError, ValueError):
        # The resolver can reject local configuration. Standard PDF fonts
        # are still known, but availability of external faces is unknown.
        # A failed load has already marked these roots as cached.
        extra_fonts._LOADED_KEY = None
        return {request: True if request[1].lower() in standard else None for request in requests}
    finally:
        if previous is None:
            os.environ.pop(env_key, None)
        else:
            os.environ[env_key] = previous


def _worker_font_inventory(path: str) -> tuple[set[str] | None, bool, set[str] | None]:
    try:
        inventory = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None, False, None
    if not isinstance(inventory, dict):
        return None, False, None

    # Treat the two resolver inventories independently during rolling updates.
    # A missing list means unknown. An empty list is a valid inventory.
    def names_for(key):
        names = inventory.get(key)
        return set(names) if isinstance(names, list) and all(isinstance(name, str) for name in names) else None

    return names_for('drawfile_families'), inventory.get('uses_shared_fonts') is True, names_for('impression_aliases')


def _worker_impression_availability(requests, aliases):
    from riscos_impression.output.ttf_font import _norm_name

    # The worker publishes normalized lookup keys. Match the styled names
    # the Impression resolver can try and account for built-in PDF fonts.
    standard = {name.lower() for name in _STANDARD_PDF_FONTS}
    result = {}
    for request in requests:
        _, name, weight, slant = request
        base = _norm_name(name)
        candidates = {base}
        if slant in {'italic', 'oblique'}:
            candidates.update({base + 'italic', base + 'oblique'})
        if weight in {'semibold', 'bold', 'extrabold', 'black'}:
            candidates.update({base + 'bold', base + 'bolditalic'})
            if slant in {'italic', 'oblique'}:
                candidates.add(base + 'boldoblique')
        result[request] = name.lower() in standard or bool(candidates & aliases)
    return result


def _font_availability(rows, roots, manifest_found, draw_families, worker_families, worker_impression):
    """Resolve each distinct requested face for the converter that used it."""
    requests = {(row.converter, row.font_name, row.weight, row.slant) for row in rows}
    available = dict.fromkeys(requests)
    drawfile = {request for request in requests if request[0] == 'drawfile'}
    if drawfile:
        families = worker_families if worker_families is not None else draw_families
        if families is not None:
            # Fontconfig compares family names case-insensitively and ignores
            # spaces, so DejaVuSans and DejaVu Sans refer to the same family.
            normalised = {fontconfig_family_key(family) for family in families}
            # The renderer first checks its exact face inventory, which
            # preserves spaces. Fontconfig's blank-insensitive comparison
            # applies only after the renderer has selected a family.
            exact_families = {family.casefold() for family in families}
            for request in drawfile:
                family = fontconfig_family_key(drawfile_face_name(request[1]).split('.', 1)[0])
                # A full-face scan alias can exist even when the renderer's
                # usual family-prefix fallback cannot resolve the name.
                exact = drawfile_face_family(request[1]).casefold()
                if exact in exact_families or family in normalised:
                    available[request] = True
                elif worker_families is not None:
                    available[request] = False

    impression = {request for request in requests if request[0] == 'impression'}
    # A worker snapshot reflects its bundled fonts. Older workers can still
    # be checked against a manifest when both containers use shared fonts.
    if impression and worker_impression is not None:
        available.update(_worker_impression_availability(impression, worker_impression))
    elif impression and manifest_found:
        available.update(_impression_availability(impression, roots))
    return available


def collect_document_font_report(*, format_filter: str | None = None,
                                 font_filter: str | None = None,
                                 font_dirs=None) -> dict:
    """Return grouped font usage plus converter-specific availability."""
    roots = [Path(p) for p in font_dirs] if font_dirs else default_font_roots()
    _, manifest_found = _font_resources(roots)
    query = DocumentFont.query
    if format_filter:
        query = query.filter(DocumentFont.converter == normalise_converter(format_filter))

    rows = query.with_entities(
        DocumentFont.font_name,
        DocumentFont.family,
        DocumentFont.weight,
        DocumentFont.slant,
        DocumentFont.converter,
        DocumentFont.artefact_id,
        DocumentFont.partition_id,
        DocumentFont.file_path,
    ).all()
    if font_filter:
        substring = font_filter.casefold()
        rows = [row for row in rows if substring in row.font_name.casefold()]
    worker_families = None
    worker_impression = None
    inventory_path = os.environ.get('ARCOLOGY_DRAWFILE_FONT_INVENTORY')
    if inventory_path and not font_dirs:
        worker_families, uses_shared_fonts, worker_impression = _worker_font_inventory(inventory_path)
        # The web container cannot inspect the fonts bundled in the worker.
        manifest_found = manifest_found and uses_shared_fonts

    draw_families = None
    if worker_families is None and (font_dirs or not inventory_path) and any(
        row.converter == 'drawfile' for row in rows
    ):
        draw_families = _drawfile_families(roots)
    availability = _font_availability(rows, roots, manifest_found, draw_families, worker_families, worker_impression)

    grouped = {}
    for name, family, weight, slant, converter, artefact_id, partition_id, file_path in rows:
        available = availability[converter, name, weight, slant]
        key = (name, family, weight, slant, available)
        entry = grouped.setdefault(key, {
            'font_name': name,
            'family': family,
            'weight': weight,
            'slant': slant,
            'available': available,
            'formats': set(),
            'documents': set(),
            'occurrences': 0,
        })
        if converter:
            entry['formats'].add(converter)
        entry['documents'].add((artefact_id, partition_id, file_path))
        entry['occurrences'] += 1

    fonts = []
    for entry in grouped.values():
        entry['formats'] = sorted(entry['formats'])
        entry['documents'] = len(entry['documents'])
        fonts.append(entry)
    fonts.sort(key=lambda entry: (entry['font_name'], entry['formats']))
    return {
        'manifest_found': (manifest_found or worker_families is not None
                           or worker_impression is not None or bool(draw_families)),
        'fonts': fonts,
    }

# vim: ts=4 sw=4 et
