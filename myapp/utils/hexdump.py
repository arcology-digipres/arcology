"""Hex-dump formatting for template display."""


def format_hexdump(hex_str, bytes_per_row=16):
    """Format a hex string as an xxd-style offset / hex / ASCII dump.

    Returns the input unchanged if it is not valid hex, so a malformed stored
    payload degrades to raw text instead of breaking the page.
    """
    try:
        data = bytes.fromhex(hex_str)
    except (ValueError, TypeError):
        return hex_str or ''
    rows = []
    for i in range(0, len(data), bytes_per_row):
        chunk = data[i:i + bytes_per_row]
        # Two groups of 8 bytes, separated by an extra space.
        left = ' '.join(f'{b:02x}' for b in chunk[:8])
        right = ' '.join(f'{b:02x}' for b in chunk[8:])
        hex_part = f'{left}  {right}' if chunk[8:] else left
        hex_part = hex_part.ljust(bytes_per_row * 3 + 1)
        ascii_part = ''.join(chr(b) if 0x20 <= b < 0x7F else '.' for b in chunk)
        rows.append(f'{i:04x}  {hex_part}  {ascii_part}')
    return '\n'.join(rows)

# vim: ts=4 sw=4 et
