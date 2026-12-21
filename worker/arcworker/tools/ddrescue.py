"""Bounded parser for GNU ddrescue mapfiles.

A mapfile records contiguous status runs for a rescued image.  Only runs marked
``+`` (finished) are known-good; every other status (``?`` non-tried, ``*``
non-trimmed, ``/`` non-scraped, ``-`` bad-sector) is treated as damaged.
"""

from bisect import bisect_right
from pathlib import Path

DDRESCUE_STATUSES = frozenset('+-?*/')
MAX_MAP_FILE_BYTES = 64 * 1024 * 1024
MAX_DAMAGED_RANGES = 1_000_000


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


class DdrescueMap:
    """Merged half-open damaged byte ranges in one coordinate space."""

    def __init__(self, bad_ranges=(), *, entries: int = 0, skipped_lines: int = 0):
        self.bad_ranges = _merge_ranges(list(bad_ranges))
        self._starts = [start for start, _ in self.bad_ranges]
        self.entries = entries
        self.skipped_lines = skipped_lines

    @property
    def has_damage(self) -> bool:
        return bool(self.bad_ranges)

    @property
    def bad_bytes(self) -> int:
        return sum(end - start for start, end in self.bad_ranges)

    def ranges_for(self, offset: int, length: int) -> list[tuple[int, int]]:
        if length <= 0 or not self.bad_ranges:
            return []
        end = offset + length
        index = max(0, bisect_right(self._starts, offset) - 1)
        found = []
        while index < len(self.bad_ranges):
            start, stop = self.bad_ranges[index]
            if start >= end:
                break
            if stop > offset:
                found.append((max(start, offset), min(stop, end)))
            index += 1
        return found

    def has_damage_in(self, offset: int, length: int) -> bool:
        return bool(self.ranges_for(offset, length))

    def apply(self, data: bytes, offset: int, fill: bytes) -> tuple[bytes, bool]:
        """Replace damaged bytes in *data* with repeated *fill*."""
        overlap = self.ranges_for(offset, len(data))
        if not overlap:
            return data, False
        if not fill:
            raise ValueError('Damaged block fill pattern must not be empty')
        result = bytearray(data)
        for start, stop in overlap:
            start -= offset
            stop -= offset
            length = stop - start
            pattern = (fill * ((length + len(fill) - 1) // len(fill)))[:length]
            result[start:stop] = pattern
        return bytes(result), True

    def clipped(self, offset: int, length: int) -> 'DdrescueMap':
        """Return a map whose ranges are relative to the slice [offset, offset+length)."""
        clipped = []
        for start, stop in self.ranges_for(offset, length):
            clipped.append((start - offset, stop - offset))
        return DdrescueMap(clipped, entries=self.entries, skipped_lines=self.skipped_lines)


def parse_ddrescue_map(path: Path, *, max_bytes: int = MAX_MAP_FILE_BYTES) -> DdrescueMap:
    """Parse a ddrescue mapfile, rejecting oversize or unrecognisable files."""
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f'ddrescue map is too large ({size} bytes)')
    bad_ranges: list[tuple[int, int]] = []
    entries = 0
    skipped = 0
    with path.open('rb') as stream:
        for raw_line in stream:
            line = raw_line.strip().decode('ascii', errors='ignore')
            if not line or line.startswith('#'):
                continue
            fields = line.split()
            if len(fields) < 3:
                skipped += 1
                continue
            pos_text, size_text, status = fields[0], fields[1], fields[2]
            if (not pos_text.lower().startswith('0x')
                    or not size_text.lower().startswith('0x')
                    or len(status) != 1 or status not in DDRESCUE_STATUSES):
                skipped += 1
                continue
            try:
                position = int(pos_text, 16)
                run_size = int(size_text, 16)
            except ValueError:
                skipped += 1
                continue
            if position < 0 or run_size <= 0:
                continue
            entries += 1
            if status != '+':
                bad_ranges.append((position, position + run_size))
                if len(bad_ranges) > MAX_DAMAGED_RANGES:
                    raise ValueError('ddrescue map has too many damaged ranges')
    if entries == 0:
        raise ValueError('Not a valid ddrescue map file')
    return DdrescueMap(bad_ranges, entries=entries, skipped_lines=skipped)


# vim: ts=4 sw=4 et
