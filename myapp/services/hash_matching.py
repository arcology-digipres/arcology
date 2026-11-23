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
"""

from sqlalchemy import and_, or_

EMPTY_MD5 = 'd41d8cd98f00b204e9800998ecf8427e'
EMPTY_SHA1 = 'da39a3ee5e6b4b0d3255bfef95601890afd80709'
EMPTY_SHA256 = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'

_EMPTY_DIGESTS = frozenset((EMPTY_MD5, EMPTY_SHA1, EMPTY_SHA256))
_EMPTY_MD5_VALUES = (EMPTY_MD5, EMPTY_MD5.upper())
_EMPTY_SHA1_VALUES = (EMPTY_SHA1, EMPTY_SHA1.upper())
_EMPTY_SHA256_VALUES = (EMPTY_SHA256, EMPTY_SHA256.upper())


def is_empty_file_digest(value):
    """True if *value* is one of the canonical digests of zero-length content."""
    return bool(value) and str(value).strip().lower() in _EMPTY_DIGESTS


def matchable_hash(value):
    """Return a normalised hash value, or '' if empty / empty-file content.

    Used by product recognition when indexing real files: canonical empty-file
    digests carry no discriminating information and must not seed or verify a
    product match.
    """
    if not value:
        return ''
    value = str(value).strip().lower()
    return '' if is_empty_file_digest(value) else value


def non_empty_digest_clause(model):
    """SQLAlchemy clause excluding rows carrying a canonical empty-file digest.

    Works for any model exposing ``md5``, ``sha1`` and ``sha256`` columns
    (``KnownFile`` and ``ExtractedFile``).  NULL hash columns pass: they simply
    have no digest to exclude.  Upper-case variants are covered as well so
    older or externally sourced rows cannot slip through.
    """
    return and_(
        or_(model.md5.is_(None), model.md5.notin_(_EMPTY_MD5_VALUES)),
        or_(model.sha1.is_(None), model.sha1.notin_(_EMPTY_SHA1_VALUES)),
        or_(model.sha256.is_(None), model.sha256.notin_(_EMPTY_SHA256_VALUES)),
    )


# vim: ts=4 sw=4 et
