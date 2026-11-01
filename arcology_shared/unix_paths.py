"""Separate Unix byte names from portable storage and escaped display names."""

import hashlib

_PREFIX = '~ufs-'


def unix_path_parts(raw: bytes) -> list[bytes]:
    """Validate an absolute, canonical manifest path without normalising it."""
    if not raw.startswith(b'/') or b'\0' in raw:
        raise ValueError('Invalid Unix manifest path')
    if raw == b'/':
        return []
    parts = raw[1:].split(b'/')
    if any(not part or part in (b'.', b'..') or len(part) > 255 for part in parts):
        raise ValueError('Invalid Unix manifest path component')
    return parts


def storage_component(raw: bytes) -> str:
    """Keep ordinary UTF-8 names; reserve an opaque namespace for other names.

    Original bytes remain in path_hex metadata. Reserved-prefix names are also
    mapped so a literal name cannot impersonate an encoded name. Callers must
    detect digest collisions before publishing any output.
    """
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        text = ''
    if text and not text.startswith(_PREFIX) and all(c.isprintable() for c in text):
        return text
    # Preserve compound suffixes too: .dd.zst must still be recognised as a
    # compressed disc image rather than queued as a standalone compressor.
    suffixes = []
    for suffix in reversed(raw.split(b'.')[1:]):
        if len(suffixes) == 3 or not suffix or len(suffix) > 16 or not all(
                48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 for c in suffix):
            break
        suffixes.insert(0, suffix.decode('ascii'))
    extension = '.' + '.'.join(suffixes) if suffixes else ''
    return _PREFIX + hashlib.sha256(raw).hexdigest() + extension


def display_bytes(raw: bytes) -> str:
    """Render bytes reversibly: invalid UTF-8 as \\xNN, literal slashes unchanged."""
    result = []
    for char in raw.decode('utf-8', errors='surrogateescape'):
        code = ord(char)
        if 0xdc80 <= code <= 0xdcff:
            result.append(f'\\x{code - 0xdc00:02x}')
        elif char == '\\':
            result.append('\\\\')
        elif not char.isprintable():
            result.append(f'\\x{code:02x}' if code < 128 else (
                f'\\u{code:04x}' if code <= 65535 else f'\\U{code:08x}'))
        else:
            result.append(char)
    return ''.join(result)


# vim: ts=4 sw=4 et
