"""
Arcology - Search service

The query engine behind the global search blueprint: the prefix-query parser
(:func:`parse_query`), the per-key sub-searches, and the result-bucket
assembler (:func:`_run_search`).  Kept separate from
``myapp/blueprints/search.py`` so the blueprint stays a thin routes +
presentation layer and the query logic can be unit-tested (and later extended
for full-text search) in isolation.

Visibility is enforced here, not by the caller: every sub-search applies
``artefact_visibility_clause`` / ``item_visibility_clause`` against
``current_user`` so no code path can accidentally return rows the user may not
see.
"""

import re
from flask_login import current_user
from markupsafe import Markup, escape
from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    distinct,
    false,
    func,
    literal,
    literal_column,
    or_,
)
from sqlalchemy.orm import selectinload
from ..database import (
    Artefact,
    ArtefactMastering,
    ArtefactProtection,
    ExtractedFile,
    FilesystemType,
    Item,
    Partition,
    ReplayMovie,
    RiscosModule,
    SearchDocument,
    Tag,
    artefact_tags,
)
from ..extensions import db
from ..riscos_filetypes import lookup_filetype_hex
from ..visibility import (
    artefact_visibility_clause,
    item_visibility_clause,
)
from .restrictions import document_download_clause

# =============================================================================
# Query parser
# =============================================================================

# Prefix aliases → canonical key
_ALIASES = {
    'file':       'filename',
    'filetype':   'type',
    'disc':       'label',
    'gnu':        'ident',
    'gnufile':    'ident',
    'filesystem': 'fs',
    'prot':       'protection',
    'contains':   'content',
    'fulltext':   'content',
    # Acorn Replay / ARMovie metadata keys (lower-cased by the parser)
    'replaytitle':       'replay_title',
    'replayauthor':      'replay_author',
    'replaycopyright':   'replay_copyright',
    'replayvideoformat': 'replay_vformat',
    'replayvideocodec':  'replay_vformat',   # synonym
    'replaycodec':       'replay_vformat',   # synonym
    'replaysoundformat': 'replay_sformat',
    'replaywidth':       'replay_width',
    'replayheight':      'replay_height',
    'replayframerate':   'replay_framerate',
    'replayduration':    'replay_duration',
}

# Reserved token key under which negated terms are collected.  A negation is a
# keyed term prefixed with '!' (e.g. '!type:Obey').  Stored as a nested
# {key: [values]} dict and only present when at least one negation is parsed.
NOT_KEY = '__not__'

# Canonical search keys recognised by the search engine (after alias resolution).
# Any key not in this set is silently ignored by all sub-searches; we surface
# such keys to the user as warnings so they can spot typos.
KNOWN_KEYS = frozenset({
    'md5', 'sha1', 'sha256',
    'filename', 'path', 'type', 'ext',
    'ident', 'label', 'fs',
    'protection', 'mastering',
    'module', 'command', 'swi',
    'tag',
    'text', 'content',
    'replay_title', 'replay_author', 'replay_copyright',
    'replay_vformat', 'replay_sformat',
    'replay_width', 'replay_height', 'replay_framerate', 'replay_duration',
})

# Regex: optional '!' negation prefix on keyed terms, quoted/bare value after a
# colon, or bare word.  Negation is only recognised on key:value forms — a bare
# word beginning with '!' (e.g. a RISC OS filename like '!Boot') is left intact.
_TOKEN_RE = re.compile(
    r'(!?)(\w+):"([^"]+)"'   # [!]key:"quoted value"
    r'|(!?)(\w+):(\S+)'      # [!]key:value
    r'|"([^"]+)"'            # "bare quoted phrase"
    r'|(\S+)',               # bare word
    re.UNICODE,
)

PER_PAGE = 50


def parse_query(raw: str) -> dict:
    """Parse a search query string into a dict of {key: [values]}.

    Keys: md5, sha1, sha256, filename, path, type, ext, ident,
          label, fs, protection, mastering, tag, text (bare words),
          replay_title, replay_author, replay_copyright, replay_vformat,
          replay_sformat, replay_width, replay_height, replay_framerate,
          replay_duration (Acorn Replay / ARMovie metadata).

    Keyed terms may be negated with a leading '!' (e.g. '!type:Obey').  Negated
    terms are collected under the reserved ``NOT_KEY`` as a nested
    {key: [values]} dict; this key is absent when no negations are present.
    """
    tokens: dict[str, list[str]] = {}
    negations: dict[str, list[str]] = {}

    for m in _TOKEN_RE.finditer(raw or ''):
        if m.group(2) is not None:    # [!]key:"quoted value"
            neg, key, val = m.group(1), m.group(2).lower(), m.group(3)
        elif m.group(5) is not None:  # [!]key:value
            neg, key, val = m.group(4), m.group(5).lower(), m.group(6)
        elif m.group(7) is not None:  # "bare quoted phrase"
            neg, key, val = '', 'text', m.group(7)
        else:                          # bare word
            neg, key, val = '', 'text', m.group(8)

        key = _ALIASES.get(key, key)
        target = negations if neg else tokens
        target.setdefault(key, []).append(val)

    if negations:
        tokens[NOT_KEY] = negations

    return tokens


def _neg(tokens: dict, key: str) -> list[str]:
    """Return the list of negated values for *key* (empty if none)."""
    return tokens.get(NOT_KEY, {}).get(key, [])


# =============================================================================
# Search logic
# =============================================================================


def _hash_filter(col, val, full_len: int):
    """Match a hash column: exact equality at full length, prefix ILIKE otherwise.

    A value shorter than *full_len* is treated as a prefix — e.g. md5:deadbeef
    (8 chars) matches any row whose md5 starts with 'deadbeef'.  Values at the
    full expected length use strict equality.
    """
    v = val.lower()
    if len(v) < full_len:
        return col.ilike(f'{v}%')
    return col == v


def _ilike(col, val):
    """Case-insensitive substring filter, with * as wildcard."""
    pattern = val.replace('*', '%')
    if '%' not in pattern:
        pattern = f'%{pattern}%'
    return col.ilike(pattern)


def _ilike_path(col, val):
    """Case-insensitive filter for filename/path fields.

    Without a wildcard: exact match (filename:!Run matches only '!Run').
    With a wildcard:    glob match (filename:!Run* matches '!RunImage' etc.).

    This is more intuitive for filesystem names than the default substring
    behaviour of _ilike(), which would make filename:!Run match !RunImage.
    """
    pattern = val.replace('*', '%')
    return col.ilike(pattern)


def _ilike_json(col, val):
    """Like _ilike but always wraps in %..% for JSON text column searches.

    JSON columns store lists as '["Foo", "Bar"]', so even a trailing-wildcard
    pattern like 'Desktop*' needs leading '%' to skip the '["' prefix.
    """
    pattern = val.replace('*', '%')
    if not pattern.startswith('%'):
        pattern = f'%{pattern}'
    if not pattern.endswith('%'):
        pattern = f'{pattern}%'
    return col.ilike(pattern)


def _ilike_json_exact(col, val):
    """Exact-element filter for JSON array columns, with * wildcard support.

    Without wildcards: matches the value as a complete JSON string element
    (e.g. val='Filer_Run' matches the element "Filer_Run" but not
    "Filer_RunApp").  With wildcards (*): falls back to substring search
    anchored to avoid matching outside the JSON brackets.
    """
    pattern = val.replace('*', '%')
    if '%' not in pattern:
        return col.ilike(f'%"{pattern}"%')
    if not pattern.startswith('%'):
        pattern = f'%{pattern}'
    if not pattern.endswith('%'):
        pattern = f'{pattern}%'
    return col.ilike(pattern)


def _negate(clause):
    """Null-safe negation: TRUE for rows where *clause* is not TRUE.

    A plain ``~clause`` drops rows where the underlying column is NULL, because
    a NULL comparison yields NULL (not TRUE), and ``NOT NULL`` is still NULL.
    That would wrongly exclude e.g. a file with no RISC OS filetype from a
    ``!type:Obey`` term.  A CASE routes both non-matching and NULL rows to the
    ELSE branch so they are kept.
    """
    return case((clause, False), else_=True)


def _negated_clauses(tokens: dict, builders: dict) -> list:
    """Build null-safe NOT clauses for any negated terms among *builders* keys.

    *builders* maps a token key to a callable turning one value into the same
    column expression used for the positive match; each negated value is wrapped
    in :func:`_negate` so matching rows are excluded.
    """
    out = []
    for key, builder in builders.items():
        for val in _neg(tokens, key):
            out.append(_negate(builder(val)))
    return out


def _numeric_filter(col, val: str, *, is_float: bool = False):
    """Build a numeric column filter supporting exact match or a range.

    Supported value forms (general — usable by any numeric search key):
      ``160``            exact match
      ``>=160`` / ``>160`` / ``<=300`` / ``<300``   comparison
      ``15..25``         inclusive range (15 ≤ col ≤ 25)
      ``15..``           lower bound only (col ≥ 15)
      ``..23``           upper bound only (col ≤ 23)

    An unparseable value yields a clause that matches nothing (rather than
    raising), so a malformed term simply returns no rows.
    """
    cast = float if is_float else int

    def _num(s):
        try:
            return cast(s)
        except (ValueError, TypeError):
            return None

    val = val.strip()

    # Range form: "lo..hi", "lo..", "..hi"
    if '..' in val:
        lo_s, hi_s = val.split('..', 1)
        clauses = []
        if lo_s != '':
            lo = _num(lo_s)
            if lo is None:
                return false()
            clauses.append(col >= lo)
        if hi_s != '':
            hi = _num(hi_s)
            if hi is None:
                return false()
            clauses.append(col <= hi)
        if not clauses:
            return false()
        return and_(*clauses)

    # Comparison operators
    for op_str, op in (('>=', '>='), ('<=', '<='), ('>', '>'), ('<', '<')):
        if val.startswith(op_str):
            n = _num(val[len(op_str):])
            if n is None:
                return false()
            if op == '>=':
                return col >= n
            if op == '<=':
                return col <= n
            if op == '>':
                return col > n
            return col < n

    # Bare value → exact match
    n = _num(val)
    if n is None:
        return false()
    return col == n


def _file_hashkey():
    """Group key collapsing byte-identical extracted files.

    Identical content shares the same md5/sha1/sha256, so
    ``COALESCE(sha256, sha1, md5)`` groups every physical copy of one file.  A
    file with no hash at all falls back to an ``id:<id>`` sentinel so it never
    merges with another unhashed file (the ``id:`` prefix cannot collide with a
    hex hash).
    """
    return func.coalesce(
        ExtractedFile.sha256,
        ExtractedFile.sha1,
        ExtractedFile.md5,
        literal('id:') + cast(ExtractedFile.id, String),
    )


def _resolve_riscos_type(val: str):
    """Return an ExtractedFile.risc_os_filetype filter for a type: term.

    Accepts either a 3-digit hex code (e.g. 'fea') or a human-readable RISC OS
    filetype name (e.g. 'Desktop').  Returns a SQLAlchemy column expression, or
    None if the value cannot be resolved to a known hex code.
    """
    hex_code = lookup_filetype_hex(val)
    if hex_code is not None:
        return ExtractedFile.risc_os_filetype == hex_code
    # Unknown name/code — match literally (may simply return no rows)
    return ExtractedFile.risc_os_filetype == val.lower()


def _dedup_by_artefact(rows):
    """Deduplicate query rows by artefact id (second element of each row)."""
    seen = set()
    deduped = []
    for row in rows:
        _, a, i = row
        if a.id not in seen:
            seen.add(a.id)
            deduped.append(row)
    return deduped


def _count_rows(query) -> int:
    """Total number of rows the (unordered) *query* would return."""
    return query.order_by(None).count()


def _count_distinct(query, col) -> int:
    """Number of distinct *col* values in the (unordered) *query*.

    Use for sub-searches whose result rows are later deduplicated on *col*
    (e.g. file buckets deduped by ExtractedFile.id, or artefact buckets deduped
    by Artefact.id), so the reported total matches what the user can page
    through rather than the inflated joined-row count.
    """
    return query.order_by(None).with_entities(func.count(distinct(col))).scalar() or 0


def _file_order():
    """Canonical sort for file-result rows: item → artefact → path (A→Z)."""
    return (
        func.lower(Item.name),
        func.lower(Artefact.label),
        func.lower(ExtractedFile.path),
    )


def _file_eager_options():
    """Eager-load the restriction collections the file-result rows render.

    ``file_download_icon`` reads ``artefact.restrictions`` and
    ``extracted_file.restrictions`` for every row; without this each rendered row
    lazy-loads both, i.e. ~2 extra queries per file (up to ~100 on a full page).
    """
    return (
        selectinload(Artefact.restrictions),
        selectinload(ExtractedFile.restrictions),
    )


def _paginate_file_query(q, page, per_page, dedupe=False):
    """Order, paginate and (optionally) consolidate a file-result query.

    *q* must select ``(ExtractedFile, Partition, Artefact, Item)`` and already
    carry its filters plus the visibility clause.  With *dedupe* set,
    byte-identical files collapse to one representative (see
    :func:`_dedupe_file_rows`); otherwise raw rows are returned.  Shared by every
    sub-search that feeds the file bucket (hash/name/path/type/ext, module,
    command, SWI, Replay).  Returns ``(rows, has_more, total)``.
    """
    if dedupe:
        return _dedupe_file_rows(q, page=page, per_page=per_page)
    total = _count_distinct(q, ExtractedFile.id)
    fetched = (
        q.options(*_file_eager_options())
        .order_by(*_file_order())
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    return fetched[:per_page], has_more, total


def _file_match_clause(tokens):
    """Combined ExtractedFile filter for the file-level keys, or None.

    Builds one clause ANDing each present file key (``md5``/``sha1``/``sha256``/
    ``filename``/``path``/``type``/``ext`` — values within a key ORed) together
    with any negated file terms.  Returns ``None`` when no positive file term is
    present.

    Shared by the standalone file search and by metadata sub-searches (e.g.
    Replay) that join ExtractedFile and want file terms such as ``type:`` to
    *refine* their results — intersecting — rather than union a separate,
    broader file-only result set.
    """
    per_key = {}
    for h in tokens.get('md5', []):
        per_key.setdefault('md5', []).append(_hash_filter(ExtractedFile.md5, h, 32))
    for h in tokens.get('sha1', []):
        per_key.setdefault('sha1', []).append(_hash_filter(ExtractedFile.sha1, h, 40))
    for h in tokens.get('sha256', []):
        per_key.setdefault('sha256', []).append(_hash_filter(ExtractedFile.sha256, h, 64))
    for v in tokens.get('filename', []):
        per_key.setdefault('filename', []).append(_ilike_path(ExtractedFile.filename, v))
    for v in tokens.get('path', []):
        per_key.setdefault('path', []).append(_ilike(ExtractedFile.path, v))
    for v in tokens.get('type', []):
        per_key.setdefault('type', []).append(_resolve_riscos_type(v))
    for v in tokens.get('ext', []):
        per_key.setdefault('ext', []).append(ExtractedFile.extension == v.lower())

    if not per_key:
        return None

    neg = _negated_clauses(tokens, {
        'md5':      lambda v: _hash_filter(ExtractedFile.md5, v, 32),
        'sha1':     lambda v: _hash_filter(ExtractedFile.sha1, v, 40),
        'sha256':   lambda v: _hash_filter(ExtractedFile.sha256, v, 64),
        'filename': lambda v: _ilike_path(ExtractedFile.filename, v),
        'path':     lambda v: _ilike(ExtractedFile.path, v),
        'type':     _resolve_riscos_type,
        'ext':      lambda v: ExtractedFile.extension == v.lower(),
    })
    return and_(*[or_(*clauses) for clauses in per_key.values()], *neg)


def _module_match_clause(tokens):
    """Combined RiscosModule filter for the module/command/swi keys, or None.

    Each key's values are ORed; different keys are ANDed so they *refine* one
    another (a file matching ``module:X command:Y`` must satisfy both).  A key's
    negations apply only when that key also carries a positive term — matching
    the orphaned-negation warning, so ``!swi:`` is inert without a positive
    ``swi:``.  Returns ``None`` when no module/command/swi term is present.
    """
    builders = {
        'module':  lambda v: or_(_ilike_path(RiscosModule.title_string, v),
                                 _ilike_path(RiscosModule.help_title, v)),
        'command': lambda v: and_(RiscosModule.commands.isnot(None),
                                  _ilike_json_exact(RiscosModule.commands, v)),
        'swi':     lambda v: and_(RiscosModule.swi_names.isnot(None),
                                  _ilike_json_exact(RiscosModule.swi_names, v)),
    }
    parts = []
    for key, builder in builders.items():
        values = tokens.get(key, [])
        if not values:
            continue
        parts.append(or_(*[builder(v) for v in values]))
        parts += [_negate(builder(v)) for v in _neg(tokens, key)]
    if not parts:
        return None
    return and_(*parts)


def _replay_match_clause(tokens):
    """Combined ReplayMovie filter for the Acorn Replay / ARMovie keys, or None.

    Text keys use substring match; numeric keys support exact-or-range via
    :func:`_numeric_filter`.  Different keys are ANDed (refine); multiple values
    for one key are ORed.  Returns ``None`` when no ``replay_*`` term is present.
    """
    text_keys = (
        ('replay_title', ReplayMovie.title),
        ('replay_author', ReplayMovie.author),
        ('replay_copyright', ReplayMovie.copyright),
    )
    int_keys = (
        ('replay_vformat', ReplayMovie.video_format),
        ('replay_sformat', ReplayMovie.sound_format),
        ('replay_width', ReplayMovie.width),
        ('replay_height', ReplayMovie.height),
    )
    float_keys = (
        ('replay_framerate', ReplayMovie.frame_rate),
        ('replay_duration', ReplayMovie.duration_seconds),
    )

    per_key = {}
    for key, col in text_keys:
        for v in tokens.get(key, []):
            per_key.setdefault(key, []).append(_ilike(col, v))
    for key, col in int_keys:
        for v in tokens.get(key, []):
            per_key.setdefault(key, []).append(_numeric_filter(col, v))
    for key, col in float_keys:
        for v in tokens.get(key, []):
            per_key.setdefault(key, []).append(_numeric_filter(col, v, is_float=True))

    if not per_key:
        return None
    return and_(*[or_(*clauses) for clauses in per_key.values()])


def _search_file_bucket(tokens, page=1, per_page=PER_PAGE, dedupe=False):
    """Search the file bucket, intersecting every file-producing key family.

    File-level keys (hash/name/path/type/ext), RISC OS module/command/swi, and
    Acorn Replay / ARMovie metadata all describe the *same* ExtractedFile row,
    so when more than one family is present they are ANDed — each additional
    term *refines* the result set rather than unioning a separate one.  For
    example ``type:ARMovie replayvideoformat:900`` finds ARMovie files whose
    Replay codec is 900, and ``module:ADFS swi:ADFS_DiscOp`` finds the module
    file satisfying both.

    Returns ``([], False, 0)`` when no file-producing term is present.  With
    *dedupe*, byte-identical files collapse to one representative (see
    :func:`_dedupe_file_rows`); the metadata joins never inflate the copy count
    because :func:`_dedupe_file_rows` de-duplicates on ExtractedFile.id first.
    """
    file_clause = _file_match_clause(tokens)
    module_clause = _module_match_clause(tokens)
    replay_clause = _replay_match_clause(tokens)

    if file_clause is None and module_clause is None and replay_clause is None:
        return [], False, 0

    q = (
        db.session.query(ExtractedFile, Partition, Artefact, Item)
        .join(Partition, ExtractedFile.partition_id == Partition.id)
        .join(Artefact, Partition.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
    )
    filters = []
    if file_clause is not None:
        filters.append(file_clause)
    if module_clause is not None:
        q = q.join(RiscosModule, and_(
            RiscosModule.artefact_id == Artefact.id,
            RiscosModule.file_path == ExtractedFile.path))
        filters.append(module_clause)
    if replay_clause is not None:
        q = q.join(ReplayMovie, and_(
            ReplayMovie.artefact_id == Artefact.id,
            ReplayMovie.file_path == ExtractedFile.path))
        filters.append(replay_clause)

    q = (
        q.filter(and_(*filters))
        .filter(ExtractedFile.is_directory == False)
        .filter(artefact_visibility_clause(current_user))
    )
    return _paginate_file_query(q, page, per_page, dedupe)


def _dedupe_file_rows(q, page=1, per_page=PER_PAGE):
    """Collapse a file-result query by content hash.

    *q* is a ``(ExtractedFile, Partition, Artefact, Item)`` query already
    filtered (including the visibility clause, so counts never leak private
    copies).  Returns ``(rows, has_more, total)`` where *total* is the number of
    distinct content groups and each representative ExtractedFile carries
    ``dupe_count`` / ``dupe_key`` attributes.
    """
    hashkey = _file_hashkey()
    o_item, o_art, o_path = _file_order()
    # Distinct (ef.id, hashkey, sort-cols) base.  DISTINCT collapses any JOIN
    # fan-out — a module/Replay query joins a metadata row per file and could
    # otherwise emit a file more than once — so the per-group COUNT is a true
    # copy count and ranking stays stable.
    base = (
        q.order_by(None)
        .with_entities(
            ExtractedFile.id.label('ef_id'),
            hashkey.label('hkey'),
            o_item.label('o_item'),
            o_art.label('o_art'),
            o_path.label('o_path'),
        )
        .distinct()
        .subquery()
    )
    total = db.session.query(func.count(distinct(base.c.hkey))).scalar() or 0

    # Rank rows within each content group and count the group size, then keep
    # only the first row of each group as its representative.
    ranked = (
        db.session.query(
            base.c.ef_id,
            base.c.hkey,
            func.count().over(partition_by=base.c.hkey).label('copies'),
            func.row_number().over(
                partition_by=base.c.hkey,
                order_by=(base.c.o_item, base.c.o_art, base.c.o_path),
            ).label('rn'),
            base.c.o_item,
            base.c.o_art,
            base.c.o_path,
        )
        .subquery()
    )
    reps = (
        db.session.query(ranked.c.ef_id, ranked.c.hkey, ranked.c.copies)
        .filter(ranked.c.rn == 1)
        .order_by(ranked.c.o_item, ranked.c.o_art, ranked.c.o_path)
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(reps) > per_page
    reps = reps[:per_page]
    if not reps:
        return [], has_more, total

    counts = {r.ef_id: r.copies for r in reps}
    keys = {r.ef_id: r.hkey for r in reps}
    loaded = {
        row[0].id: row
        for row in (
            db.session.query(ExtractedFile, Partition, Artefact, Item)
            .join(Partition, ExtractedFile.partition_id == Partition.id)
            .join(Artefact, Partition.artefact_id == Artefact.id)
            .join(Item, Artefact.item_id == Item.id)
            .options(*_file_eager_options())
            .filter(ExtractedFile.id.in_(list(counts)))
            # Re-assert visibility on the reload: the ids are already constrained
            # by the visibility-filtered base above, but keep the safety local
            # rather than dependent on the upstream subquery (CLAUDE.md).
            .filter(artefact_visibility_clause(current_user))
            .all()
        )
    }
    fetched = []
    for r in reps:  # preserve the paginated location order
        row = loaded.get(r.ef_id)
        if row is None:
            continue
        row[0].dupe_count = counts[r.ef_id]
        row[0].dupe_key = keys[r.ef_id]
        fetched.append(row)
    return fetched, has_more, total


def _search_partitions(tokens, page=1, per_page=PER_PAGE):
    """Search Partitions by label, ident, or filesystem type."""
    per_key = {}
    for v in tokens.get('label', []):
        per_key.setdefault('label', []).append(_ilike(Partition.label, v))
    for v in tokens.get('ident', []):
        per_key.setdefault('ident', []).append(_ilike(Partition.gnu_file_type, v))
    def _fs_clause(v):
        try:
            return Partition.filesystem == FilesystemType(v.lower())
        except ValueError:
            return _ilike(Partition.container_format, v)

    for v in tokens.get('fs', []):
        per_key.setdefault('fs', []).append(_fs_clause(v))

    if not per_key:
        return [], False, 0

    neg = _negated_clauses(tokens, {
        'label': lambda v: _ilike(Partition.label, v),
        'ident': lambda v: _ilike(Partition.gnu_file_type, v),
        'fs':    _fs_clause,
    })
    combined = and_(*[or_(*clauses) for clauses in per_key.values()], *neg)
    q = (
        db.session.query(Partition, Artefact, Item)
        .join(Artefact, Partition.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(combined)
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_rows(q)
    fetched = (
        q.order_by(func.lower(Item.name), func.lower(Artefact.label), Partition.partition_index)
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    return fetched[:per_page], has_more, total


def _search_protection(tokens, page=1, per_page=PER_PAGE):
    """Search ArtefactProtection by protection type."""
    values = [v.lower() for v in tokens.get('protection', [])]
    if not values:
        return [], False, 0

    filters = [ArtefactProtection.protection_type.in_(values)]
    neg_values = [v.lower() for v in _neg(tokens, 'protection')]
    if neg_values:
        filters.append(_negate(ArtefactProtection.protection_type.in_(neg_values)))

    q = (
        db.session.query(ArtefactProtection, Artefact, Item)
        .join(Artefact, ArtefactProtection.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(and_(*filters))
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_distinct(q, Artefact.id)
    fetched = (
        q.order_by(func.lower(Item.name), func.lower(Artefact.label))
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    deduped = _dedup_by_artefact(fetched[:per_page])
    return [
        {'type': 'protection', 'protection_type': p.protection_type, 'artefact': a, 'item': i}
        for p, a, i in deduped
    ], has_more, total


def _search_mastering(tokens, page=1, per_page=PER_PAGE):
    """Search ArtefactMastering by mastering type."""
    values = [v.lower() for v in tokens.get('mastering', [])]
    if not values:
        return [], False, 0

    filters = [ArtefactMastering.mastering_type.in_(values)]
    neg_values = [v.lower() for v in _neg(tokens, 'mastering')]
    if neg_values:
        filters.append(_negate(ArtefactMastering.mastering_type.in_(neg_values)))

    q = (
        db.session.query(ArtefactMastering, Artefact, Item)
        .join(Artefact, ArtefactMastering.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(and_(*filters))
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_distinct(q, Artefact.id)
    fetched = (
        q.order_by(func.lower(Item.name), func.lower(Artefact.label))
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    deduped = _dedup_by_artefact(fetched[:per_page])
    return [
        {'type': 'mastering', 'mastering_type': m.mastering_type, 'artefact': a, 'item': i}
        for m, a, i in deduped
    ], has_more, total


def _search_tags(tokens, page=1, per_page=PER_PAGE):
    """Search artefacts by tag name."""
    values = tokens.get('tag', [])
    if not values:
        return [], False, 0

    tag_filter = [or_(*[_ilike(Tag.name, v) for v in values])]
    tag_filter += [_negate(_ilike(Tag.name, v)) for v in _neg(tokens, 'tag')]

    q = (
        db.session.query(Artefact, Item, Tag.name)
        .join(Item, Artefact.item_id == Item.id)
        .join(artefact_tags, artefact_tags.c.artefact_id == Artefact.id)
        .join(Tag, artefact_tags.c.tag_id == Tag.id)
        .filter(and_(*tag_filter))
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_rows(q)
    fetched = (
        q.order_by(func.lower(Item.name), func.lower(Artefact.label))
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    return [
        {'type': 'tag', 'tag_name': tag_name, 'artefact': a, 'item': i}
        for a, i, tag_name in fetched[:per_page]
    ], has_more, total


def _search_artefact_hashes(tokens, page=1, per_page=PER_PAGE):
    """Search artefact-level hashes (md5, sha1, sha256)."""
    art_filters = []
    for h in tokens.get('md5', []):
        art_filters.append(_hash_filter(Artefact.md5, h, 32))
    for h in tokens.get('sha1', []):
        art_filters.append(_hash_filter(Artefact.sha1, h, 40))
    for h in tokens.get('sha256', []):
        art_filters.append(_hash_filter(Artefact.sha256, h, 64))

    if not art_filters:
        return [], False, 0

    hash_filter = [or_(*art_filters)]
    hash_filter += _negated_clauses(tokens, {
        'md5':    lambda v: _hash_filter(Artefact.md5, v, 32),
        'sha1':   lambda v: _hash_filter(Artefact.sha1, v, 40),
        'sha256': lambda v: _hash_filter(Artefact.sha256, v, 64),
    })

    q = (
        db.session.query(Artefact, Item)
        .join(Item, Artefact.item_id == Item.id)
        .filter(and_(*hash_filter))
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_rows(q)
    fetched = (
        q.order_by(func.lower(Item.name), func.lower(Artefact.label))
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    return [
        {'type': 'artefact_hash', 'artefact': a, 'item': i}
        for a, i in fetched[:per_page]
    ], has_more, total


# =============================================================================
# Full-text search (PostgreSQL) — ranking + snippets for the free-text buckets
# =============================================================================
# Matching itself stays on the trigram-backed ILIKE path (unchanged result set,
# and the only path SQLite has); on PostgreSQL the tsvector columns added by the
# FTS migration additionally drive ts_rank_cd ordering and ts_headline snippets.

# ts_headline delimiters: control chars that cannot occur in real text, so after
# HTML-escaping the snippet we can swap them for <mark> tags without any risk of
# the source text forging highlight markup (XSS-safe).
_HL_START = '\x02'
_HL_STOP = '\x03'
_HEADLINE_OPTS = (
    f'StartSel={_HL_START}, StopSel={_HL_STOP}, '
    'MaxWords=24, MinWords=6, ShortWord=2, MaxFragments=2'
)


def _fts_available() -> bool:
    """True on PostgreSQL, where the search_vector columns and FTS functions live."""
    try:
        return db.session.get_bind().dialect.name == 'postgresql'
    except Exception:
        return False


def _websearch_query_string(tokens: dict, key: str = 'text') -> str | None:
    """Reconstruct a ``websearch_to_tsquery`` string from the *key*'s tokens.

    Positive words are ANDed; a multi-word (quoted) value becomes a phrase; a
    negated value becomes ``-value``.  Returns ``None`` when there is no such
    term.  Embedded quotes are neutralised so the reconstructed string can't
    break out of a phrase (``websearch_to_tsquery`` itself never errors).
    """
    parts = []
    for v in tokens.get(key, []):
        v = v.replace('"', ' ').strip()
        if v:
            parts.append(f'"{v}"' if ' ' in v else v)
    for v in _neg(tokens, key):
        v = v.replace('"', ' ').strip()
        if v:
            parts.append(f'-"{v}"' if ' ' in v else f'-{v}')
    return ' '.join(parts) if parts else None


def _render_snippet(raw: str | None):
    """Turn a ts_headline result into safe highlighted Markup.

    The raw text (from user-controlled name/description) is HTML-escaped first;
    only our control-char delimiters are then swapped for ``<mark>`` tags, so no
    markup in the source can survive as live HTML.
    """
    if not raw:
        return None
    safe = str(escape(raw)).replace(_HL_START, '<mark>').replace(_HL_STOP, '</mark>')
    return Markup(safe)


def _rank_order(tsvector_sql: str, tsq):
    """ORDER BY clause list: ts_rank_cd desc — most relevant first."""
    return func.ts_rank_cd(literal_column(tsvector_sql), tsq).desc()


def _fts_match(tsvector_sql: str, tsq):
    """A ``tsvector @@ tsquery`` match predicate (PostgreSQL FTS)."""
    return literal_column(tsvector_sql).op('@@')(tsq)


def _attach_snippets(rows, id_attr, text_expr, tsq):
    """Attach a ``search_snippet`` (highlighted Markup) to each row.

    Runs one ts_headline query over just this page's ids, so the (relatively
    expensive) headline is computed only for rendered rows.  *rows* is a list of
    ORM objects exposing ``id``; *text_expr* is the SQL text to summarise.
    """
    if not rows:
        return
    ids = [r.id for r in rows]
    headline = func.ts_headline('english', text_expr, tsq, literal(_HEADLINE_OPTS))
    snippets = dict(
        db.session.query(id_attr, headline).filter(id_attr.in_(ids)).all()
    )
    for r in rows:
        r.search_snippet = _render_snippet(snippets.get(r.id))


def _attach_artefact_counts(items):
    """Annotate each Item with ``search_artefact_count`` — its *visible* artefacts.

    The items result tab shows an artefact count per row.  Reading
    ``item.artefacts | length`` in the template lazy-loads every artefact of
    every item (an N+1 that also counts private artefacts the viewer can't see);
    one grouped, visibility-filtered COUNT here replaces it.
    """
    if not items:
        return
    ids = [i.id for i in items]
    counts = dict(
        db.session.query(Artefact.item_id, func.count(Artefact.id))
        .join(Item, Artefact.item_id == Item.id)
        .filter(Artefact.item_id.in_(ids))
        .filter(artefact_visibility_clause(current_user))
        .group_by(Artefact.item_id)
        .all()
    )
    for item in items:
        item.search_artefact_count = counts.get(item.id, 0)


def _search_text_items(tokens, page=1, per_page=PER_PAGE):
    """Free-text search on item name/description.

    Multiple bare words are ANDed: every word must appear, though each may match
    in *either* the name or the description (so ``risc disc`` requires both
    words, not either).  Quote a phrase to match the literal adjacent string.
    """
    item_filter = []
    for v in tokens.get('text', []):
        pattern = f'%{v}%'
        item_filter.append(or_(
            Item.name.ilike(pattern), Item.description.ilike(pattern)))

    if not item_filter:
        return [], False, 0

    for v in _neg(tokens, 'text'):
        pattern = f'%{v}%'
        item_filter.append(_negate(or_(
            Item.name.ilike(pattern), Item.description.ilike(pattern))))

    q = (
        Item.query
        .filter(and_(*item_filter))
        .filter(item_visibility_clause(current_user))
    )
    total = _count_rows(q)

    # PostgreSQL: rank by FTS relevance (name weighted above description), with
    # name as the stable tie-break.  Elsewhere (SQLite), plain name order.
    order = [func.lower(Item.name)]
    tsq = None
    if _fts_available():
        qstr = _websearch_query_string(tokens)
        if qstr:
            tsq = func.websearch_to_tsquery('english', qstr)
            order = [_rank_order('items.search_vector', tsq), func.lower(Item.name)]

    fetched = (
        q.order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    page_items = fetched[:per_page]
    _attach_artefact_counts(page_items)
    if tsq is not None:
        _attach_snippets(
            page_items, Item.id,
            func.coalesce(Item.name, '') + literal(' ') + func.coalesce(Item.description, ''),
            tsq)
    return page_items, has_more, total


def _search_text_artefacts(tokens, page=1, per_page=PER_PAGE):
    """Free-text search on artefact label/description.

    Multiple bare words are ANDed: every word must appear, though each may match
    in *either* the label or the description (matching :func:`_search_text_items`).
    """
    art_filter = []
    for v in tokens.get('text', []):
        pattern = f'%{v}%'
        art_filter.append(or_(
            Artefact.label.ilike(pattern), Artefact.description.ilike(pattern)))

    if not art_filter:
        return [], False, 0

    for v in _neg(tokens, 'text'):
        pattern = f'%{v}%'
        art_filter.append(_negate(or_(
            Artefact.label.ilike(pattern), Artefact.description.ilike(pattern))))

    q = (
        db.session.query(Artefact, Item)
        .join(Item, Artefact.item_id == Item.id)
        .filter(and_(*art_filter))
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_rows(q)

    order = [func.lower(Item.name), func.lower(Artefact.label)]
    tsq = None
    if _fts_available():
        qstr = _websearch_query_string(tokens)
        if qstr:
            tsq = func.websearch_to_tsquery('english', qstr)
            order = [_rank_order('artefacts.search_vector', tsq),
                     func.lower(Item.name), func.lower(Artefact.label)]

    fetched = (
        q.order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page
    page_rows = fetched[:per_page]
    if tsq is not None:
        _attach_snippets(
            [a for a, _i in page_rows], Artefact.id,
            func.coalesce(Artefact.label, '') + literal(' ') + func.coalesce(Artefact.description, ''),
            tsq)
    return [
        {'type': 'artefact_text', 'artefact': a, 'item': i}
        for a, i in page_rows
    ], has_more, total


def _search_documents(tokens, page=1, per_page=PER_PAGE):
    """Full-text search of converted document content — the ``content:`` key.

    Matches ``search_documents`` (populated from FORMAT_CONVERT text outputs).

    Matching is dialect-specific:

    * **PostgreSQL** — full-text ``search_vector @@ websearch_to_tsquery(...)``,
      so a quoted ``content:"red foxes are"`` is a phrase match that tolerates
      whitespace/punctuation between the words, stems (``foxes`` ≈ ``fox``), and
      ignores stop words.  Results are FTS-ranked with a highlighted snippet.
    * **SQLite** (tests / lightweight dev) — substring ILIKE on ``content``, no
      snippet.  Stricter (a phrase must be a literal substring), but SQLite has
      no FTS; production runs PostgreSQL.

    Visibility and download permissions scope matches, counts, and snippets
    to documents the user may read.
    """
    values = tokens.get('content', [])
    if not values:
        return [], False, 0

    tsq = None
    qstr = _websearch_query_string(tokens, key='content') if _fts_available() else None
    if qstr:
        # PostgreSQL: lexeme / phrase / stemming match via the FTS query.
        tsq = func.websearch_to_tsquery('english', qstr)
        match_clause = _fts_match('search_documents.search_vector', tsq)
    else:
        # SQLite / no-FTS fallback: literal substring, words ANDed, negations excluded.
        doc_filter = [SearchDocument.content.ilike(f'%{v}%') for v in values]
        doc_filter += [
            _negate(SearchDocument.content.ilike(f'%{v}%'))
            for v in _neg(tokens, 'content')
        ]
        match_clause = and_(*doc_filter)

    q = (
        db.session.query(SearchDocument, Artefact, Item)
        .join(Artefact, SearchDocument.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(match_clause)
        .filter(artefact_visibility_clause(current_user))
        .filter(document_download_clause(current_user))
    )
    total = _count_rows(q)

    order = [func.lower(Item.name), func.lower(Artefact.label), SearchDocument.file_path]
    if tsq is not None:
        order = [_rank_order('search_documents.search_vector', tsq),
                 func.lower(Item.name), func.lower(Artefact.label)]

    fetched = (
        q.order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )
    has_more = len(fetched) > per_page

    allowed = [
        {'type': 'document', 'document': d, 'artefact': a, 'item': i}
        for d, a, i in fetched[:per_page]
    ]
    if tsq is not None:
        _attach_snippets(
            [r['document'] for r in allowed], SearchDocument.id,
            SearchDocument.content, tsq)
    return allowed, has_more, total


def _check_query_warnings(tokens: dict) -> list:
    """Return a list of safe Markup warning strings for questionable query constructs.

    Catches common mistakes that silently return wrong or empty results:
    - Negated key whose sub-search won't activate (no positive activator present)
    - Unknown RISC OS filetype name/code in a type: or !type: term
    - Wildcard in a hash search (hashes are matched exactly, not as patterns)
    - Hash value that is the wrong length or contains non-hex characters
    """
    warnings = []
    positive_keys = set(tokens) - {NOT_KEY}
    negated = tokens.get(NOT_KEY, {})

    # Search-function activation groups.  Each sub-search only runs when at
    # least one of its "activating" positive keys is present.  A negated key
    # is "orphaned" — will silently have no effect — when every group it
    # belongs to is inactive.
    _file_keys     = frozenset({'md5', 'sha1', 'sha256', 'filename', 'path', 'type', 'ext'})
    _disc_keys     = frozenset({'label', 'ident', 'fs'})
    _replay_keys   = frozenset(k for k in KNOWN_KEYS if k.startswith('replay_'))
    _art_hash_keys = frozenset({'md5', 'sha1', 'sha256'})
    _solo_keys     = frozenset({'protection', 'mastering', 'module', 'command', 'swi', 'tag', 'text', 'content'})

    def _group_active(neg_key):
        if neg_key in _file_keys and positive_keys & _file_keys:
            return True
        if neg_key in _disc_keys and positive_keys & _disc_keys:
            return True
        if neg_key in _art_hash_keys and positive_keys & _art_hash_keys:
            return True
        if neg_key in _replay_keys and positive_keys & _replay_keys:
            return True
        if neg_key in _solo_keys and neg_key in positive_keys:
            return True
        return False

    for neg_key in negated:
        if neg_key not in KNOWN_KEYS:
            continue  # already flagged by unknown_keys check
        if not _group_active(neg_key):
            k = escape(neg_key)
            if neg_key in _file_keys:
                hint = Markup("add a positive file term such as <code>filename:</code>, <code>type:</code>, or <code>ext:</code>")
            elif neg_key in _disc_keys:
                hint = Markup("add a positive disc/partition term: <code>label:</code>, <code>ident:</code>, or <code>fs:</code>")
            elif neg_key in _replay_keys:
                hint = Markup("add a positive Replay term such as <code>replay_title:</code>")
            else:
                hint = Markup(f"add a positive <code>{k}:</code> term")
            warnings.append(Markup(
                f"<code>!{k}:</code> has no effect — {hint} to activate that search."
            ))

    # Invalid RISC OS filetype name or code
    for v, neg in [(v, False) for v in tokens.get('type', [])] + \
                  [(v, True)  for v in negated.get('type', [])]:
        if lookup_filetype_hex(v) is None:
            vesc = escape(v)
            pfx = Markup(f"!type:{vesc}") if neg else Markup(f"type:{vesc}")
            warnings.append(Markup(
                f"<code>{pfx}</code>: unknown RISC OS filetype — use a 3-digit hex code "
                "(e.g. <code>fff</code>) or a known name like "
                "<code>Text</code>, <code>BASIC</code>, <code>Absolute</code>."
            ))

    # Wildcards in hash searches — hashes are compared exactly, * never matches
    for hkey in ('md5', 'sha1', 'sha256'):
        for v in tokens.get(hkey, []) + negated.get(hkey, []):
            if '*' in v or '%' in v:
                warnings.append(Markup(
                    f"<code>{escape(hkey)}:</code> matches the full hash exactly — "
                    f"<code>{escape(v)}</code> will never match anything."
                ))

    # Hash value format / length validation.
    # Shorter-than-full values are valid prefix matches (e.g. md5:deadbeef).
    # Warn only when the value is longer than the full hash or contains non-hex chars.
    _hash_lengths = {'md5': 32, 'sha1': 40, 'sha256': 64}
    _hex_re = re.compile(r'^[0-9a-f]+$', re.IGNORECASE)
    for hkey, expected in _hash_lengths.items():
        for v in tokens.get(hkey, []) + negated.get(hkey, []):
            if '*' in v or '%' in v:
                continue  # already warned above
            if not _hex_re.match(v):
                warnings.append(Markup(
                    f"<code>{escape(hkey)}:{escape(v)}</code>: "
                    "hash values must be hexadecimal characters only."
                ))
            elif len(v) > expected:
                warnings.append(Markup(
                    f"<code>{escape(hkey)}:{escape(v)}</code>: "
                    f"too long — {escape(hkey)} hashes are {expected} hex characters."
                ))

    return warnings


def result_hints(tokens: dict, results: dict | None) -> list:
    """Post-search hints that depend on the *result counts*, not just the query.

    Complements :func:`_check_query_warnings` (which is purely static): here we
    can nudge a user whose query was valid but returned nothing useful.

    Currently: a ``filename:`` term is an *exact* match unless it carries a
    wildcard (``_ilike_path``), so ``filename:readme`` finding nothing is usually
    a partial-match the user expected — suggest the wildcard form.
    """
    hints = []
    if not results:
        return hints
    if results.get('totals', {}).get('files', 0) == 0:
        for v in tokens.get('filename', []):
            if '*' not in v:
                vesc = escape(v)
                hints.append(Markup(
                    f"<code>filename:{vesc}</code> matches that name exactly and found "
                    f"nothing — try <code>filename:{vesc}*</code> or "
                    f"<code>filename:*{vesc}*</code> for a partial match."
                ))
                break
    return hints


def _run_search(tokens: dict, page: int = 1, per_page: int = PER_PAGE, dedupe: bool = False) -> dict:
    """Execute queries and return result buckets.

    Each result bucket (files / artefacts / catalogue_items) is paginated
    independently but the three share a single page number, so the number of
    pages needed to view everything is the largest bucket's page count.  Because
    ceil() is monotonic, ``max(ceil(bucket_total / per_page))`` equals
    ``ceil(max(bucket_total) / per_page)`` — so ``results['total']`` reports the
    largest bucket total and the caller derives the real page count from it
    (replacing the old next-page-only sentinel).

    Bucket totals are the sum of the contributing sub-searches' real counts.
    When several sub-searches feed the same bucket *and* match overlapping rows
    (rare — only multi-key queries), this is a slight over-count, which can show
    a sparse final page but never hides results.

    The file bucket is a single intersected query: file-level keys
    (hash/name/path/type/ext), RISC OS module/command/SWI, and Acorn Replay
    metadata all constrain the *same* ExtractedFile, so combining families
    *refines* (ANDs) rather than unions — e.g. ``type:ARMovie
    replayvideoformat:900`` or ``module:ADFS swi:ADFS_DiscOp``.  The other
    buckets (artefacts / catalogue_items) remain a union of their independent
    sub-searches.  With *dedupe*, byte-identical files consolidate to one
    representative (see :func:`_search_file_bucket`).
    """
    results = {
        'files':           [],
        'artefacts':       [],
        'catalogue_items': [],
        'documents':       [],
        'has_next':        False,
    }
    bucket_totals = {'files': 0, 'artefacts': 0, 'catalogue_items': 0, 'documents': 0}

    has_file_terms = any(k in tokens for k in ('md5', 'sha1', 'sha256', 'filename', 'path', 'type', 'ext'))
    has_module_terms = any(k in tokens for k in ('module', 'command', 'swi'))
    has_replay_terms = any(k.startswith('replay_') for k in tokens)
    has_disc_terms = any(k in tokens for k in ('label', 'ident', 'fs'))
    has_text = 'text' in tokens
    has_content = 'content' in tokens

    def _add(bucket, rows, has_more, total):
        if rows:
            results[bucket].extend(rows)
        if has_more:
            results['has_next'] = True
        bucket_totals[bucket] += total

    # File bucket — one intersected query across every file-producing key family
    # (file-level / module / command / SWI / Replay), so additional families
    # refine rather than union (see _search_file_bucket).
    if has_file_terms or has_module_terms or has_replay_terms:
        files, has_more, total = _search_file_bucket(tokens, page=page, per_page=per_page, dedupe=dedupe)
        _add('files', files, has_more, total)

    # Disc/partition search
    if has_disc_terms:
        partitions, has_more, total = _search_partitions(tokens, page=page, per_page=per_page)
        _add('artefacts', [
            {'type': 'partition', 'partition': p, 'artefact': a, 'item': i}
            for p, a, i in partitions
        ], has_more, total)

    # Protection indicator search
    if 'protection' in tokens:
        prot_results, has_more, total = _search_protection(tokens, page=page, per_page=per_page)
        _add('artefacts', prot_results, has_more, total)

    # Mastering indicator search
    if 'mastering' in tokens:
        mast_results, has_more, total = _search_mastering(tokens, page=page, per_page=per_page)
        _add('artefacts', mast_results, has_more, total)

    # Tag search
    if 'tag' in tokens:
        tag_results, has_more, total = _search_tags(tokens, page=page, per_page=per_page)
        _add('artefacts', tag_results, has_more, total)

    # Artefact hash search
    if any(k in tokens for k in ('md5', 'sha1', 'sha256')):
        hash_results, has_more, total = _search_artefact_hashes(tokens, page=page, per_page=per_page)
        _add('artefacts', hash_results, has_more, total)

    # Free-text search
    if has_text:
        items, has_more, total = _search_text_items(tokens, page=page, per_page=per_page)
        _add('catalogue_items', items, has_more, total)

        art_text_results, has_more, total = _search_text_artefacts(tokens, page=page, per_page=per_page)
        _add('artefacts', art_text_results, has_more, total)

    # Document content search (content:) — its own bucket.
    if has_content:
        doc_results, has_more, total = _search_documents(tokens, page=page, per_page=per_page)
        _add('documents', doc_results, has_more, total)

    # Deduplicate file results
    seen_file_ids = set()
    deduped_files = []
    for row in results['files']:
        ef = row[0]
        if ef.id not in seen_file_ids:
            seen_file_ids.add(ef.id)
            deduped_files.append(row)
    results['files'] = deduped_files

    # Per-bucket totals so each result tab can show the true match count in its
    # badge (the rendered rows are only the current page, so |length| there would
    # cap at per_page and disagree with the "Showing 1–N of M" pagination line).
    results['totals'] = dict(bucket_totals)

    # Largest bucket drives the page count (see docstring).
    results['total'] = max(bucket_totals.values())

    return results


def run_duplicate_search(key: str, page: int = 1, per_page: int = PER_PAGE):
    """Return ``(rows, total)`` for every visible copy of one content hash.

    *key* is the ``COALESCE(sha256, sha1, md5)`` group key produced by the
    collapsed (deduped) file search — the "×N" duplicate badge target.  Results
    are visibility-filtered, so a user only ever sees (and counts) the copies
    they are allowed to see.  Rows are ``(ExtractedFile, Partition, Artefact,
    Item)`` tuples in the canonical file order.
    """
    hashkey = _file_hashkey()
    q = (
        db.session.query(ExtractedFile, Partition, Artefact, Item)
        .join(Partition, ExtractedFile.partition_id == Partition.id)
        .join(Artefact, Partition.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(hashkey == key)
        .filter(ExtractedFile.is_directory == False)
        .filter(artefact_visibility_clause(current_user))
    )
    total = _count_distinct(q, ExtractedFile.id)
    rows = (
        q.options(*_file_eager_options())
        .order_by(*_file_order())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return rows, total


# vim: ts=4 sw=4 et
