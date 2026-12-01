"""Bounded inline previews of converted text."""

TEXT_PREVIEW_BYTES = 1024


def text_preview(text: str) -> str:
    """Return the first two lines, using at most 1024 UTF-8 bytes."""
    encoded = text[:TEXT_PREVIEW_BYTES].encode('utf-8', errors='replace')
    prefix = encoded[:TEXT_PREVIEW_BYTES].decode('utf-8', errors='ignore')
    return '\n'.join(prefix.split('\n', 2)[:2])
