"""Shared rules for meaningful hash-database matching.

Every zero-length file has the same three canonical digests.  If one of those
digests lands in a hash database — through an import, an artefact snapshot or a
manual entry — it would otherwise match every empty file in the catalogue:
the size check cannot separate one empty file from another, and a KnownFile
with no recorded size matches any size.

The exclusion is applied at match time, so it covers hash databases that were
populated before this rule existed and needs no data migration.  It is
unconditional, mirroring the rule already used for duplicate accounting
(:mod:`myapp.services.dedup`) and content-set similarity.

A digest is excluded as a *match key*, not as a reason to discard a whole row:
a KnownFile with an empty MD5 but a real SHA-1 is a legitimate fingerprint and
must still be matchable by its SHA-1.  Only rows with no meaningful digest at
all are ignored.
"""

from sqlalchemy import and_, func, or_

EMPTY_MD5 = 'd41d8cd98f00b204e9800998ecf8427e'
EMPTY_SHA1 = 'da39a3ee5e6b4b0d3255bfef95601890afd80709'
EMPTY_SHA256 = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'

_EMPTY_DIGESTS = frozenset((EMPTY_MD5, EMPTY_SHA1, EMPTY_SHA256))


def is_empty_file_digest(value):
    """True if *value* is one of the canonical digests of zero-length content."""
    return bool(value) and str(value).strip().lower() in _EMPTY_DIGESTS


def matchable_hash(value):
    """Return a normalised hash value, or '' if empty / empty-file content.

    Used by product recognition and the linking paths when indexing real files:
    canonical empty-file digests carry no discriminating information and must
    not seed or verify a match.
    """
    if not value:
        return ''
    value = str(value).strip().lower()
    return '' if is_empty_file_digest(value) else value


def _meaningful_digest(column, empty_digest):
    """Column-level clause: present and not a canonical empty-file digest."""
    return and_(column.isnot(None), func.lower(column) != empty_digest)


def meaningful_digest_clause(model):
    """SQLAlchemy clause selecting rows with at least one meaningful digest.

    Works for any model exposing ``md5``, ``sha1`` and ``sha256`` columns
    (``KnownFile`` and ``ExtractedFile``).  NULL hash columns carry no
    information, so a row whose only hashes are canonical empty-file digests
    (or NULLs) is excluded — while a row with one empty and one real digest is
    retained and can still be matched via the real one.  Comparison is
    case-insensitive via ``lower()``.
    """
    return or_(
        _meaningful_digest(model.md5, EMPTY_MD5),
        _meaningful_digest(model.sha1, EMPTY_SHA1),
        _meaningful_digest(model.sha256, EMPTY_SHA256),
    )


# vim: ts=4 sw=4 et
