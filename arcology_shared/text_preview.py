"""Bounded inline previews of converted text."""

TEXT_PREVIEW_BYTES = 1024


def text_preview_prefix(text: str) -> str:
    """Return at most 1024 UTF-8 bytes, leaving line selection to the viewer."""
    encoded = text[:TEXT_PREVIEW_BYTES].encode('utf-8', errors='replace')
    return encoded[:TEXT_PREVIEW_BYTES].decode('utf-8', errors='ignore')
