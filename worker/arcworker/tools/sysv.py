"""Read-only System V filesystem extraction (Torch Unix / AT&T UNIX PC).

Only regular-file bytes are materialised.  Unix special entries and symlink
targets come from inode metadata, never from host device nodes or links.
"""
from __future__ import annotations
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from arcology_shared.unix_paths import display_bytes, storage_component, unix_path_parts
from .base import compute_file_hash_full
from .ddrescue import DdrescueMap, parse_ddrescue_map

# System V filesystem superblock constants.  The traditional layout stores the
# magic at +0x1f8; the AT&T UNIX PC ``struct filsys`` places it at +0x1f0.
BLOCK_SIZE = 1024
SUPERBLOCK_OFFSET = 0x200
SUPERBLOCK_SIZE = 512
SUPERBLOCK_MAGIC_VALUE = 0xfd187e20
SUPERBLOCK_MAGIC = SUPERBLOCK_MAGIC_VALUE.to_bytes(4, 'big')
SUPERBLOCK_VERSION = 2
INODE_SIZE = 64
DIRECT_BLOCKS = 10
DIRECTORY_ENTRY_SIZE = 16
DIRECTORY_NAME_SIZE = 14
MAX_ENTRIES = 100000
MAX_PATH_LENGTH = 1000
MAX_PATH_DEPTH = 128
MAX_SYMLINK_TARGET = 1024
_TEXT_PROBE_LIMIT = 1024 * 1024
MAX_SUPERBLOCK_MAGIC_HITS = 10000

# (variant, byteorder, magic_offset, type_offset, allowed s_type values)
_SUPERBLOCK_LAYOUTS = (
    ('classic', 'big', 0x1f8, 0x1fc, (1, 2)),
    ('classic', 'little', 0x1f8, 0x1fc, (1, 2)),
    ('unixpc', 'big', 0x1f0, 0x1f4, (1, 2)),
    ('unixpc', 'little', 0x1f0, 0x1f4, (1, 2)),
)
_MAGIC_BYTE_PATTERNS = (
    (SUPERBLOCK_MAGIC_VALUE.to_bytes(4, 'big'), 'big'),
    (SUPERBLOCK_MAGIC_VALUE.to_bytes(4, 'little'), 'little'),
)


def _read_u16(raw: bytes, offset: int, byteorder: str) -> int:
    return int.from_bytes(raw[offset:offset + 2], byteorder)


def _read_u32(raw: bytes, offset: int, byteorder: str) -> int:
    return int.from_bytes(raw[offset:offset + 4], byteorder)


def _read_ptr(raw: bytes, offset: int, byteorder: str) -> int:
    return int.from_bytes(raw[offset:offset + 3], byteorder)


def _superblock_magic_candidates(header: bytes) -> list[tuple[str, str, int, int]]:
    """Return layouts whose magic matches *header* (even if type is invalid)."""
    matches = []
    for variant, byteorder, magic_offset, type_offset, _allowed in _SUPERBLOCK_LAYOUTS:
        if _read_u32(header, magic_offset, byteorder) == SUPERBLOCK_MAGIC_VALUE:
            matches.append((variant, byteorder, magic_offset, type_offset))
    return matches

# A primary superblock missing from a damaged partition can sometimes be
# replaced by a copy elsewhere in the partition.  Identification scans only a
# bounded prefix (it runs for every unknown image); salvage recovery can scan
# further.
IDENTIFICATION_SCAN_BYTES = 64 * 1024
SALVAGE_SCAN_BYTES = 64 * 1024 * 1024
MAX_EMPTY_INODE_BLOCKS = 128
MAX_CARVE_INODE_BLOCKS = 65536
MAX_WARNINGS = 200
RECOVERY_DIRECTORY = 'lost+found'
# Deliberately conspicuous marker so damaged content cannot be mistaken for
# genuine zero-filled file data.  A hint can request null fill instead.
DAMAGED_FILL_PATTERN = b'<<<BAD SECTOR>>>'
DAMAGED_FILL_NULL = b'\x00'
_DAMAGED_FILL_NULL_NAMES = frozenset({'null', 'nulls', 'zero', 'zeros', '0x00'})
_DAMAGED_FILL_PATTERN_NAMES = frozenset({'', 'pattern', 'marker', 'damaged'})

# Offset 0x400 is an unrelated older superblock found on some Torch images and
# is deliberately never treated as a backup (see doc/SYSV_EXTRACTION.md).
STALE_SUPERBLOCK_OFFSET = 0x400

_TYPES = {stat.S_IFREG: 'regular', stat.S_IFDIR: 'directory', stat.S_IFLNK: 'symlink',
          stat.S_IFBLK: 'block', stat.S_IFCHR: 'character', stat.S_IFIFO: 'fifo',
          stat.S_IFSOCK: 'socket'}


def damaged_fill_bytes(mode: str | None) -> bytes:
    """Resolve the damaged-block fill hint to its repeating byte pattern."""
    if mode is None:
        return DAMAGED_FILL_PATTERN
    value = str(mode).strip().lower()
    if value in _DAMAGED_FILL_NULL_NAMES:
        return DAMAGED_FILL_NULL
    if value in _DAMAGED_FILL_PATTERN_NAMES:
        return DAMAGED_FILL_PATTERN
    raise ValueError(f'Unsupported damaged block fill mode: {mode!r}')


def _fill_bytes(pattern: bytes, length: int) -> bytes:
    if length <= 0:
        return b''
    return (pattern * ((length + len(pattern) - 1) // len(pattern)))[:length]


def _text_encoding(path: Path) -> str | None:
    if path.stat().st_size > _TEXT_PROBE_LIMIT:
        return None
    with path.open('rb') as stream:
        raw = stream.read(_TEXT_PROBE_LIMIT + 1)
    if not raw or len(raw) > _TEXT_PROBE_LIMIT:
        return None
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return None
    if any(not char.isprintable() and char not in '\t\n\r\f\b' for char in text):
        return None
    return 'utf-8'


def _parse_inode(number: int, raw: bytes, byteorder: str = 'big') -> dict:
    return {
        'number': number,
        'mode': _read_u16(raw, 0, byteorder),
        'nlink': _read_u16(raw, 2, byteorder),
        'uid': _read_u16(raw, 4, byteorder),
        'gid': _read_u16(raw, 6, byteorder),
        'size': _read_u32(raw, 8, byteorder),
        'ptrs': [_read_ptr(raw, 12 + index * 3, byteorder)
                 for index in range(13)],
        'atime': _read_u32(raw, 0x34, byteorder),
        'mtime': _read_u32(raw, 0x38, byteorder),
        'ctime': _read_u32(raw, 0x3c, byteorder),
    }


def parse_superblock(header: bytes, image_size: int) -> dict:
    """Parse the 512-byte old-format System V superblock, validated to fit.

    Supports both the traditional layout (magic at +0x1f8) and the AT&T UNIX PC
    layout (magic at +0x1f0), in either byte order.  ``s_type`` 1 is a 512-byte
    block filesystem and 2 is a 1024-byte block filesystem.
    """
    if len(header) != SUPERBLOCK_SIZE:
        raise ValueError('System V image is too small for a superblock')
    magic_matches = _superblock_magic_candidates(header)
    if not magic_matches:
        raise ValueError('Not a System V filesystem')
    unsupported = False
    invalid = False
    truncated = None
    for variant, byteorder, magic_offset, type_offset in magic_matches:
        allowed_types = next(a for v, b, mo, to, a in _SUPERBLOCK_LAYOUTS
                             if (v, b, mo, to) == (variant, byteorder, magic_offset, type_offset))
        type_value = _read_u32(header, type_offset, byteorder)
        if type_value not in allowed_types:
            unsupported = True
            continue
        block_size = 512 if type_value == 1 else 1024
        isize = _read_u16(header, 0, byteorder)
        fsize = _read_u32(header, 2, byteorder)
        if not (3 <= isize < fsize):
            invalid = True
            continue
        fs_size = fsize * block_size
        if fs_size < 16384:
            invalid = True
            continue
        if fs_size > image_size:
            truncated = (f'System V filesystem is truncated (needs {fs_size} bytes, '
                         f'image has {image_size})')
            continue
        return {
            'isize': isize, 'fsize': fsize, 'fs_size': fs_size,
            'block_size': block_size, 'byteorder': byteorder,
            'variant': variant, 'magic_offset': magic_offset,
            'type_offset': type_offset, 'type': type_value,
        }
    if truncated is not None:
        raise ValueError(truncated)
    if unsupported:
        raise ValueError('Unsupported System V filesystem version')
    if invalid:
        raise ValueError('Invalid System V filesystem geometry')
    raise ValueError('Not a System V filesystem')


def _geometry_layout(geometry: dict) -> tuple[int, str]:
    return (int(geometry.get('block_size', BLOCK_SIZE)),
            geometry.get('byteorder', 'big'))


def validate_root_inode(stream, image_size: int, superblock: dict, *,
                        require_volume: bool = False) -> str:
    """Classify the root inode of a candidate superblock's geometry."""
    isize = superblock['isize']
    fsize = superblock['fsize']
    block_size, byteorder = _geometry_layout(superblock)
    inode_offset = 2 * block_size + INODE_SIZE
    if inode_offset + INODE_SIZE > isize * block_size or isize * block_size > image_size:
        return 'invalid'
    position = stream.tell()
    try:
        stream.seek(inode_offset)
        inode = stream.read(INODE_SIZE)
    finally:
        stream.seek(position)
    if len(inode) != INODE_SIZE:
        return 'incomplete' if require_volume else 'invalid'
    mode = _read_u16(inode, 0, byteorder)
    file_size = _read_u32(inode, 8, byteorder)
    root_block = _read_ptr(inode, 12, byteorder)
    if (stat.S_IFMT(mode) != stat.S_IFDIR or file_size < 32
            or file_size % DIRECTORY_ENTRY_SIZE
            or not isize <= root_block < fsize):
        return 'invalid'
    if require_volume:
        root_offset = root_block * block_size
        check_length = min(block_size, file_size)
        if root_offset + check_length > image_size:
            return 'incomplete'
        position = stream.tell()
        try:
            stream.seek(root_offset)
            root_data = stream.read(check_length)
        finally:
            stream.seek(position)
        if len(root_data) < 32:
            return 'incomplete'
        dot_number = _read_u16(root_data, 0, byteorder)
        dot_name = root_data[2:16].split(b'\x00', 1)[0]
        dotdot_number = _read_u16(root_data, 16, byteorder)
        dotdot_name = root_data[18:32].split(b'\x00', 1)[0]
        if (not dot_number or dot_name != b'.'
                or not dotdot_number or dotdot_name != b'..'):
            return 'incomplete'
    return 'match'


def scan_superblocks(stream, image_size: int, *, max_bytes: int | None = None) -> list[dict]:
    """Find validated superblocks in a bounded prefix of the image.

    The authoritative primary at 0x200 is tried first.  Other copies are only
    considered when the primary is missing (or its geometry is unusable); the
    documented stale Torch copy at 0x400 is never accepted.  Both superblock
    layouts and both byte orders are scanned.
    """
    limit = image_size if max_bytes is None else min(image_size, max_bytes)
    found: dict[int, dict] = {}
    chunk_size = 1024 * 1024
    overlap = max(len(pattern) for pattern, _ in _MAGIC_BYTE_PATTERNS) - 1
    cursor = 0
    carry = b''
    while cursor < limit:
        stream.seek(cursor)
        data = stream.read(min(chunk_size, limit - cursor))
        if not data:
            break
        window = carry + data
        base = cursor - len(carry)
        for pattern, _byteorder in _MAGIC_BYTE_PATTERNS:
            search = 0
            while (index := window.find(pattern, search)) >= 0:
                search = index + 1
                magic_absolute = base + index
                for magic_offset in (0x1f8, 0x1f0):
                    sb_offset = magic_absolute - magic_offset
                    if (sb_offset < 0 or sb_offset % 512
                            or sb_offset == STALE_SUPERBLOCK_OFFSET
                            or sb_offset + SUPERBLOCK_SIZE > image_size
                            or sb_offset in found):
                        continue
                    stream.seek(sb_offset)
                    header = stream.read(SUPERBLOCK_SIZE)
                    try:
                        geometry = parse_superblock(header, image_size)
                    except ValueError:
                        continue
                    if geometry.get('magic_offset') != magic_offset:
                        continue
                    found[sb_offset] = {'offset': sb_offset, **geometry}
        cursor += len(data)
        carry = window[-overlap:] if overlap else b''
    candidates = list(found.values())
    for candidate in candidates:
        candidate['root_status'] = validate_root_inode(stream, image_size, candidate)
    candidates.sort(key=lambda c: (
        c['offset'] != SUPERBLOCK_OFFSET,
        c['root_status'] != 'match',
        c['offset'],
    ))
    return candidates


def _plausible_inode(raw: bytes, image_size: int, *,
                     block_size: int = BLOCK_SIZE, byteorder: str = 'big') -> bool:
    """Cheap structural test used when inferring geometry without a superblock."""
    if len(raw) < INODE_SIZE:
        return False
    mode = _read_u16(raw, 0, byteorder)
    file_type = stat.S_IFMT(mode)
    if file_type not in _TYPES:
        return False
    nlink = _read_u16(raw, 2, byteorder)
    if not 1 <= nlink <= 10000:
        return False
    size = _read_u32(raw, 8, byteorder)
    if file_type in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK) and size > image_size:
        return False
    if file_type == stat.S_IFDIR and (size < 32 or size % DIRECTORY_ENTRY_SIZE):
        return False
    max_block = image_size // block_size + 1
    ptrs = [_read_ptr(raw, 12 + index * 3, byteorder) for index in range(13)]
    if any(pointer >= max_block for pointer in ptrs[:DIRECT_BLOCKS]):
        return False
    mtime = _read_u32(raw, 0x38, byteorder)
    return 0 < mtime < 0x80000000


def _infer_sysv_geometry_for_layout(stream, image_size: int, block_size: int,
                                    byteorder: str, *,
                                    max_blocks: int | None = None) -> dict | None:
    image_blocks = image_size // block_size
    if image_blocks < 4:
        return None
    scan_limit = MAX_CARVE_INODE_BLOCKS if max_blocks is None else max_blocks
    limit = min(image_blocks, scan_limit)
    inodes_per_block = block_size // INODE_SIZE
    stream.seek(2 * block_size)
    first = stream.read(block_size)
    if len(first) != block_size:
        return None
    root_raw = first[INODE_SIZE:INODE_SIZE * 2]
    root_mode = _read_u16(root_raw, 0, byteorder)
    if (not _plausible_inode(root_raw, image_size, block_size=block_size, byteorder=byteorder)
            or stat.S_IFMT(root_mode) != stat.S_IFDIR):
        return None
    last_inode_block = 2
    empty_blocks = 0
    for block in range(3, limit):
        stream.seek(block * block_size)
        raw = stream.read(block_size)
        if len(raw) != block_size:
            break
        if not any(raw):
            empty_blocks += 1
            if empty_blocks > MAX_EMPTY_INODE_BLOCKS:
                break
            continue
        empty_blocks = 0
        if any(_plausible_inode(raw[index * INODE_SIZE:(index + 1) * INODE_SIZE],
                                image_size, block_size=block_size, byteorder=byteorder)
               for index in range(inodes_per_block)):
            last_inode_block = block
        else:
            break
    isize = max(3, last_inode_block + 1)
    if isize >= image_blocks:
        return None
    return {
        'isize': isize, 'fsize': image_blocks,
        'fs_size': image_blocks * block_size, 'carved': True,
        'block_size': block_size, 'byteorder': byteorder,
        'variant': 'classic', 'magic_offset': 0x1f8, 'type_offset': 0x1fc,
    }


def infer_sysv_geometry(stream, image_size: int, *,
                        max_blocks: int | None = None) -> dict:
    """Recover usable geometry by locating the inode table when no superblock exists."""
    for block_size in (1024, 512):
        for byteorder in ('big', 'little'):
            geometry = _infer_sysv_geometry_for_layout(
                stream, image_size, block_size, byteorder, max_blocks=max_blocks)
            if geometry is not None:
                return geometry
    raise ValueError('No System V superblock or inode table found')


class _SysVVolume:
    """Bounded random-access reader for one System V filesystem image."""

    def __init__(self, stream, image_size: int, *, superblock: dict | None = None,
                 geometry: dict | None = None, damage_map: DdrescueMap | None = None,
                 damaged_fill: bytes = DAMAGED_FILL_PATTERN):
        self.stream = stream
        self.image_size = image_size
        self._inode_cache: dict[int, dict] = {}
        self.damage_map = damage_map
        self.damaged_fill = damaged_fill
        if geometry is None:
            offset = SUPERBLOCK_OFFSET if superblock is None else superblock['offset']
            stream.seek(offset)
            header = stream.read(SUPERBLOCK_SIZE)
            geometry = parse_superblock(header, image_size)
            self.superblock_offset = offset
            self.superblock_source = 'primary' if offset == SUPERBLOCK_OFFSET else 'backup'
        else:
            self.superblock_offset = None
            self.superblock_source = 'carved' if geometry.get('carved') else 'backup'
        self.block_size, self.byteorder = _geometry_layout(geometry)
        self.inodes_per_block = self.block_size // INODE_SIZE
        self.pointers_per_block = self.block_size // 4
        self.inode_table_offset = 2 * self.block_size
        self.variant = geometry.get('variant', 'classic')
        self.layout_details = {
            'variant': self.variant,
            'block_size': self.block_size,
            'byteorder': self.byteorder,
        }
        self.isize = geometry['isize']
        self.fsize = geometry['fsize']
        self.fs_size = self.fsize * self.block_size
        if self.fs_size > image_size:
            raise ValueError(
                f'System V filesystem is truncated (needs {self.fs_size} bytes, '
                f'image has {image_size})')
        self.max_inodes = (self.isize - 2) * self.inodes_per_block

    def _read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.fs_size:
            raise ValueError('System V filesystem reference is outside the filesystem extent')
        self.stream.seek(offset)
        data = self.stream.read(length)
        if len(data) != length:
            raise ValueError('System V filesystem is truncated')
        if self.damage_map is not None:
            data, _ = self.damage_map.apply(data, offset, self.damaged_fill)
        return data

    def inode(self, number: int) -> dict:
        if not 1 <= number <= self.max_inodes:
            raise ValueError('System V inode number is out of range')
        cached = self._inode_cache.get(number)
        if cached is not None:
            return cached
        offset = self.inode_table_offset + (number - 1) * INODE_SIZE
        if offset + INODE_SIZE > self.isize * self.block_size:
            raise ValueError('System V inode lies outside the inode table')
        inode = _parse_inode(number, self._read_at(offset, INODE_SIZE), self.byteorder)
        self._inode_cache[number] = inode
        return inode

    def iter_inodes(self):
        """Yield every inode slot in bounded chunks (for salvage scans)."""
        number = 1
        while number <= self.max_inodes:
            count = min(1024, self.max_inodes - number + 1)
            offset = self.inode_table_offset + (number - 1) * INODE_SIZE
            raw = self._read_at(offset, count * INODE_SIZE)
            for index in range(count):
                yield _parse_inode(number + index,
                                   raw[index * INODE_SIZE:(index + 1) * INODE_SIZE],
                                   self.byteorder)
            number += count

    def _indirect_entry(self, block: int, index: int) -> int:
        if block == 0:
            return 0
        if not self.isize <= block < self.fsize:
            raise ValueError(f'System V indirect block {block} is outside the data area')
        if not 0 <= index < self.pointers_per_block:
            raise ValueError('System V indirect block index is out of range')
        offset = block * self.block_size + index * 4
        return int.from_bytes(self._read_at(offset, 4), self.byteorder)

    def _logical_block(self, inode: dict, logical: int) -> int:
        ptrs = inode['ptrs']
        if logical < DIRECT_BLOCKS:
            return ptrs[logical]
        index = logical - DIRECT_BLOCKS
        if index < self.pointers_per_block:
            return self._indirect_entry(ptrs[10], index)
        index -= self.pointers_per_block
        if index < self.pointers_per_block ** 2:
            first, second = divmod(index, self.pointers_per_block)
            return self._indirect_entry(self._indirect_entry(ptrs[11], first), second)
        index -= self.pointers_per_block ** 2
        if index >= self.pointers_per_block ** 3:
            return 0
        first, remainder = divmod(index, self.pointers_per_block ** 2)
        second, third = divmod(remainder, self.pointers_per_block)
        return self._indirect_entry(
            self._indirect_entry(self._indirect_entry(ptrs[12], first), second), third)

    def iter_file_blocks(self, inode: dict, *, allow_holes: bool = True):
        size = inode['size']
        if size > self.fs_size:
            raise ValueError('System V file size exceeds filesystem extent')
        remaining, logical = size, 0
        while remaining > 0:
            count = min(self.block_size, remaining)
            block = self._logical_block(inode, logical)
            if block == 0:
                if not allow_holes:
                    raise ValueError('System V file has a missing data block')
                yield bytes(count)
            else:
                if not self.isize <= block < self.fsize:
                    raise ValueError(f'System V data block {block} is outside the data area')
                yield self._read_at(block * self.block_size, count)
            remaining -= count
            logical += 1

    def _damaged_block_bytes(self, length: int) -> bytes:
        return _fill_bytes(self.damaged_fill, length)

    def iter_file_blocks_salvage(self, inode: dict):
        """Yield (bytes, damaged) pairs, filling unreadable/map-damaged blocks."""
        size = inode['size']
        if size > self.fs_size:
            raise ValueError('System V file size exceeds filesystem extent')
        remaining, logical = size, 0
        while remaining > 0:
            count = min(self.block_size, remaining)
            try:
                block = self._logical_block(inode, logical)
            except ValueError:
                block = None
            if block is None:
                yield self._damaged_block_bytes(count), True
            elif block == 0:
                yield bytes(count), False
            elif not self.isize <= block < self.fsize:
                yield self._damaged_block_bytes(count), True
            else:
                offset = block * self.block_size
                try:
                    data = self._read_at(offset, count)
                    damaged = bool(self.damage_map and self.damage_map.has_damage_in(offset, count))
                    yield data, damaged
                except ValueError:
                    yield self._damaged_block_bytes(count), True
            remaining -= count
            logical += 1

    def directory_entries(self, inode: dict) -> list[tuple[int, bytes]]:
        if stat.S_IFMT(inode['mode']) != stat.S_IFDIR:
            raise ValueError('System V directory inode has the wrong type')
        size = inode['size']
        if size <= 0 or size % DIRECTORY_ENTRY_SIZE:
            raise ValueError('System V directory size is invalid')
        entries = []
        for chunk in self.iter_file_blocks(inode, allow_holes=False):
            for offset in range(0, len(chunk), DIRECTORY_ENTRY_SIZE):
                raw = chunk[offset:offset + DIRECTORY_ENTRY_SIZE]
                number = _read_u16(raw, 0, self.byteorder)
                name = raw[2:2 + DIRECTORY_NAME_SIZE].split(b'\0', 1)[0]
                if number == 0:
                    continue
                if not name or b'/' in name:
                    raise ValueError('System V directory entry has an invalid name')
                entries.append((number, name))
                if len(entries) > MAX_ENTRIES:
                    raise ValueError('System V directory exceeds entry limit')
        return entries

    def read_symlink(self, inode: dict) -> bytes:
        size = inode['size']
        if not 0 < size <= MAX_SYMLINK_TARGET:
            raise ValueError('System V symbolic link target size is invalid')
        target = b''.join(self.iter_file_blocks(inode, allow_holes=False))
        if len(target) != size:
            raise ValueError('System V symbolic link target is truncated')
        return target


def _inode_metadata(inode: dict, raw_path: bytes) -> dict:
    metadata = {
        'inode': inode['number'],
        'mode': inode['mode'],
        'nlink': inode['nlink'],
        'uid': inode['uid'],
        'gid': inode['gid'],
        'size': inode['size'],
        'atime': inode['atime'],
        'mtime': inode['mtime'],
        'ctime': inode['ctime'],
        'path_hex': raw_path.hex(),
        'path_encoding': 'unix-bytes-v1',
    }
    try:
        metadata['modified_time'] = datetime.fromtimestamp(inode['mtime'], timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        metadata['modified_time'] = None
    return metadata


def _open_salvage_volume(stream, image_size: int, *,
                         damage_map: DdrescueMap | None = None,
                         damaged_fill: bytes = DAMAGED_FILL_PATTERN) -> _SysVVolume:
    """Open the most authoritative usable superblock, else carve the inode table."""
    for candidate in scan_superblocks(stream, image_size, max_bytes=SALVAGE_SCAN_BYTES):
        if damage_map and damage_map.has_damage_in(candidate['offset'], SUPERBLOCK_SIZE):
            continue
        try:
            return _SysVVolume(stream, image_size, superblock=candidate,
                               damage_map=damage_map, damaged_fill=damaged_fill)
        except ValueError:
            continue
    # A recognised but truncated superblock is a damaged filesystem extent, not
    # proof that no superblock exists.  Do not fabricate geometry for it.
    primary_damaged = bool(
        damage_map and damage_map.has_damage_in(SUPERBLOCK_OFFSET, SUPERBLOCK_SIZE))
    if not primary_damaged:
        stream.seek(SUPERBLOCK_OFFSET)
        header = stream.read(SUPERBLOCK_SIZE)
        if (len(header) == SUPERBLOCK_SIZE
                and _superblock_magic_candidates(header)):
            parse_superblock(header, image_size)
    geometry = infer_sysv_geometry(stream, image_size)
    return _SysVVolume(stream, image_size, geometry=geometry,
                       damage_map=damage_map, damaged_fill=damaged_fill)


def _salvage_extract(stream, image_size: int, published: Path, *,
                     damage_map: DdrescueMap | None = None,
                     damaged_fill: bytes = DAMAGED_FILL_PATTERN) -> tuple[list[dict], dict]:
    """Carve readable metadata from a damaged System V filesystem.

    Traversal starts at the root when its directory block survives.  Directories
    and files whose names were lost with a damaged parent block are recovered
    from the inode table under ``lost+found/inode_<n>``.  Files with damaged
    data blocks keep their known path under ``lost+found/<original path>``.
    """
    volume = _open_salvage_volume(
        stream, image_size, damage_map=damage_map, damaged_fill=damaged_fill)
    warnings: list[str] = []
    warning_count = 0

    def warn(message: str) -> None:
        nonlocal warning_count
        warning_count += 1
        if len(warnings) < MAX_WARNINGS:
            warnings.append(message)

    inodes: dict[int, dict] = {}
    for inode in volume.iter_inodes():
        file_type = stat.S_IFMT(inode['mode'])
        if file_type not in _TYPES or inode['nlink'] == 0:
            continue
        if file_type in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
            if inode['size'] > volume.fs_size:
                warn(f'inode {inode["number"]} has an out-of-range size')
                continue
        inodes[inode['number']] = inode

    directory_cache: dict[int, list[tuple[int, bytes]]] = {}

    def directory_entries(number: int) -> list[tuple[int, bytes]]:
        cached = directory_cache.get(number)
        if cached is not None:
            return cached
        inode = inodes.get(number)
        entries: list[tuple[int, bytes]] = []
        directory_cache[number] = entries
        if not inode or stat.S_IFMT(inode['mode']) != stat.S_IFDIR:
            return entries
        size = inode['size']
        if size <= 0 or size % DIRECTORY_ENTRY_SIZE:
            warn(f'directory inode {number} has an invalid size {size}')
            return entries
        for chunk, damaged in volume.iter_file_blocks_salvage(inode):
            if damaged:
                warn(f'directory inode {number} has an unreadable data block')
                continue
            for offset in range(0, len(chunk), DIRECTORY_ENTRY_SIZE):
                raw = chunk[offset:offset + DIRECTORY_ENTRY_SIZE]
                child = _read_u16(raw, 0, volume.byteorder)
                name = raw[2:2 + DIRECTORY_NAME_SIZE].split(b'\0', 1)[0]
                if child == 0:
                    continue
                if not name or b'/' in name:
                    warn(f'directory inode {number} contains an invalid entry name')
                    continue
                if child not in inodes:
                    warn(f'directory inode {number} references unusable inode {child}')
                    continue
                entries.append((child, name))
                if len(entries) >= MAX_ENTRIES:
                    warn(f'directory inode {number} exceeds entry limit')
                    break
        dots = {name for _, name in entries if name in (b'.', b'..')}
        if dots != {b'.', b'..'}:
            warn(f'directory inode {number} is missing . or .. entries')
        return entries

    files: list[dict] = []
    seen_paths: set[str] = set()
    storage_names: dict[str, bytes] = {}
    processed_nondirs: set[int] = set()
    visited_directories: set[int] = set()
    orphaned_inodes = 0

    def reserve_path(raw_parts: tuple[bytes, ...]):
        if len(raw_parts) > MAX_PATH_DEPTH:
            raise ValueError('System V path depth exceeds limit')
        raw_path = b'/' + b'/'.join(raw_parts)
        unix_parts = unix_path_parts(raw_path)
        parts = [storage_component(part) for part in unix_parts]
        for depth in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:depth])
            original = b'/'.join(raw_parts[:depth])
            if prefix in storage_names and storage_names[prefix] != original:
                raise ValueError('System V storage path collision')
            storage_names[prefix] = original
        storage_path = '/'.join(parts)
        if storage_path in seen_paths or len(storage_path) > MAX_PATH_LENGTH:
            return None
        seen_paths.add(storage_path)
        return parts, raw_path

    synthetic_root: tuple[bytes, ...] | None = None
    ensured_synthetic_dirs: set[tuple[bytes, ...]] = set()
    relocated_damaged_files = 0

    def add_synthetic_directory(raw_parts: tuple[bytes, ...]):
        resolved = reserve_path(raw_parts)
        if resolved is None:
            return None
        parts, raw_path = resolved
        published.joinpath(*parts).mkdir(parents=True, exist_ok=True)
        files.append({
            'path': '/'.join(parts),
            'entry_type': 'directory',
            'is_directory': True,
            'unix_metadata': {
                'inode': None, 'recovered': True, 'synthetic': True,
                'path_hex': raw_path.hex(), 'path_encoding': 'unix-bytes-v1',
            },
            'modified_time': None,
            'size': None,
        })
        return parts, raw_path

    def lost_found_root() -> tuple[bytes, ...]:
        nonlocal synthetic_root
        if synthetic_root is not None:
            return synthetic_root
        base = RECOVERY_DIRECTORY
        name_bytes = base.encode()
        root_names: set[bytes] = set()
        if 2 in inodes and stat.S_IFMT(inodes[2]['mode']) == stat.S_IFDIR:
            root_names = {name for _, name in directory_entries(2)}
        suffix = 0
        while True:
            candidate = name_bytes if suffix == 0 else f'{base}_{suffix}'.encode()
            storage_name = storage_component(candidate)
            if (candidate not in root_names
                    and storage_name not in seen_paths
                    and storage_name not in storage_names):
                break
            suffix += 1
        if add_synthetic_directory((candidate,)) is None:  # pragma: no cover
            raise ValueError('System V storage path collision')
        synthetic_root = (candidate,)
        ensured_synthetic_dirs.add(synthetic_root)
        return synthetic_root

    def ensure_synthetic_directory(raw_parts: tuple[bytes, ...]) -> None:
        if raw_parts in ensured_synthetic_dirs:
            return
        ensured_synthetic_dirs.add(raw_parts)
        add_synthetic_directory(raw_parts)

    def relocate_damaged_entry(record: dict, metadata: dict,
                               original_raw_parts: tuple[bytes, ...],
                               original_storage_path: str,
                               target_path: Path | None = None) -> Path | None:
        nonlocal relocated_damaged_files
        lf_root = lost_found_root()
        metadata['original_path'] = original_storage_path
        metadata['recovered'] = True
        metadata.setdefault('recovery_reason', 'damaged blocks')
        for depth in range(1, len(original_raw_parts)):
            ensure_synthetic_directory(lf_root + original_raw_parts[:depth])
        new_raw_parts = lf_root + original_raw_parts
        resolved = reserve_path(new_raw_parts)
        if resolved is None:
            warn(f'could not relocate damaged inode {metadata.get("inode")}: path collision')
            return target_path
        new_parts, _ = resolved
        if target_path is not None:
            new_target = published.joinpath(*new_parts)
            new_target.parent.mkdir(parents=True, exist_ok=True)
            target_path.replace(new_target)
            target_path = new_target
        record['path'] = '/'.join(new_parts)
        seen_paths.discard(original_storage_path)
        relocated_damaged_files += 1
        return target_path

    def emit_entry(number: int, raw_parts: tuple[bytes, ...], *, recovered: bool = False):
        inode = inodes.get(number)
        if inode is None:
            warn(f'inode {number} is no longer usable')
            return False
        entry_type = _TYPES.get(stat.S_IFMT(inode['mode']))
        if entry_type is None:
            warn(f'inode {number} has an unsupported type')
            return False
        resolved = reserve_path(raw_parts)
        if resolved is None:
            warn(f'duplicate or overlong recovered path for inode {number}')
            return False
        parts, raw_path = resolved
        original_storage_path = '/'.join(parts)
        metadata = _inode_metadata(inode, raw_path)
        if recovered:
            metadata['recovered'] = True
            metadata['recovery_reason'] = 'orphaned inode'
        modified_time = metadata.pop('modified_time')
        record = {
            'path': original_storage_path,
            'entry_type': entry_type,
            'is_directory': entry_type == 'directory',
            'unix_metadata': metadata,
            'modified_time': modified_time,
            'size': None,
        }
        target: Path | None = None
        try:
            if entry_type == 'directory':
                published.joinpath(*parts).mkdir(parents=True, exist_ok=True)
            elif entry_type == 'regular':
                target = published.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                damaged_blocks = 0
                with target.open('wb') as output:
                    for chunk, damaged in volume.iter_file_blocks_salvage(inode):
                        output.write(chunk)
                        if damaged:
                            damaged_blocks += 1
                if damaged_blocks:
                    metadata['damaged_blocks'] = damaged_blocks
                    metadata['recovered'] = True
                md5, sha1, sha256, size = compute_file_hash_full(target)
                if size != inode['size']:
                    warn(f'inode {number} recovered size {size} does not match inode')
                record.update(md5=md5, sha1=sha1, sha256=sha256, size=size)
                encoding = _text_encoding(target)
                if encoding:
                    metadata['text_encoding'] = encoding
            elif entry_type == 'symlink':
                size = inode['size']
                if not 0 < size <= MAX_SYMLINK_TARGET:
                    warn(f'symlink inode {number} has an invalid target size')
                    return False
                chunks = []
                for chunk, damaged in volume.iter_file_blocks_salvage(inode):
                    chunks.append(chunk)
                    if damaged:
                        metadata['damaged_blocks'] = metadata.get('damaged_blocks', 0) + 1
                        metadata['recovered'] = True
                target_bytes = b''.join(chunks)[:size]
                metadata.update(
                    symlink_target=display_bytes(target_bytes),
                    symlink_target_hex=target_bytes.hex(),
                )
            elif entry_type in ('block', 'character'):
                device = inode['ptrs'][0]
                metadata.update(
                    device_word=device,
                    device_major=(device >> 8) & 0xff,
                    device_minor=device & 0xff,
                )
            if (entry_type in ('regular', 'symlink') and not recovered
                    and metadata.get('damaged_blocks')):
                target = relocate_damaged_entry(
                    record, metadata, raw_parts, original_storage_path,
                    target_path=target)
        except (ValueError, OSError) as exc:
            if target is not None:
                target.unlink(missing_ok=True)
            warn(f'inode {number} could not be recovered: {exc}')
            return False
        files.append(record)
        if entry_type != 'directory':
            processed_nondirs.add(number)
        return True

    def walk_directory(number: int, parent_raw_parts: tuple[bytes, ...], *,
                       recovered: bool = False) -> None:
        if number in visited_directories:
            warn(f'directory inode {number} is referenced more than once')
            return
        visited_directories.add(number)
        for child, name in directory_entries(number):
            if name in (b'.', b'..'):
                continue
            raw_parts = parent_raw_parts + (name,)
            child_inode = inodes.get(child)
            if child_inode is None:
                continue
            if stat.S_IFMT(child_inode['mode']) == stat.S_IFDIR:
                if child in visited_directories:
                    warn(f'directory inode {child} forms a cycle or duplicate link')
                    continue
                if emit_entry(child, raw_parts, recovered=recovered):
                    walk_directory(child, raw_parts, recovered=recovered)
            else:
                emit_entry(child, raw_parts, recovered=recovered)

    if 2 in inodes and stat.S_IFMT(inodes[2]['mode']) == stat.S_IFDIR:
        walk_directory(2, ())

    directory_inodes = [number for number, inode in inodes.items()
                        if stat.S_IFMT(inode['mode']) == stat.S_IFDIR]
    child_directories = {
        child
        for number in directory_inodes
        for child, name in directory_entries(number)
        if name not in (b'.', b'..')
        and child in inodes and stat.S_IFMT(inodes[child]['mode']) == stat.S_IFDIR
    }
    for number in sorted(directory_inodes):
        if number == 2 or number in visited_directories or number in child_directories:
            continue
        base = lost_found_root()
        raw_parts = base + (f'inode_{number}'.encode(),)
        if emit_entry(number, raw_parts, recovered=True):
            orphaned_inodes += 1
            walk_directory(number, raw_parts, recovered=True)
    # Disconnected directory cycles remain unreachable above; recover each as
    # an orphan root rather than dropping its contents.
    for number in sorted(directory_inodes):
        if number == 2 or number in visited_directories:
            continue
        base = lost_found_root()
        raw_parts = base + (f'inode_{number}'.encode(),)
        if emit_entry(number, raw_parts, recovered=True):
            orphaned_inodes += 1
            walk_directory(number, raw_parts, recovered=True)

    for number in sorted(inodes):
        inode = inodes[number]
        if stat.S_IFMT(inode['mode']) == stat.S_IFDIR or number in processed_nondirs:
            continue
        base = lost_found_root()
        raw_parts = base + (f'inode_{number}'.encode(),)
        if emit_entry(number, raw_parts, recovered=True):
            orphaned_inodes += 1

    if not files:
        raise ValueError('System V salvage recovery found no readable entries')
    recovery = {
        'mode': 'salvage',
        'superblock_offset': volume.superblock_offset,
        'superblock_source': volume.superblock_source,
        'layout': volume.layout_details,
        'orphaned_inodes': orphaned_inodes,
        'relocated_damaged_files': relocated_damaged_files,
        'warning_count': warning_count,
        'warnings': warnings,
    }
    return files, recovery


def translate_unixpc_ddrescue_map(damage: DdrescueMap, geometry: dict) -> DdrescueMap:
    """Translate whole-image physical damage ranges into a UNIX PC logical view.

    Physical offsets follow the original disk's track layout; a logical slice
    view skips spare last sectors on odd-sector tracks and substitutes any BBT
    alternate sector.  Damage on an unused spare sector is ignored, while
    damage on an alternate sector marks the logical sector it backs.
    """
    sectorsz = int(geometry.get('sector_size', SUPERBLOCK_SIZE))
    psectrk = int(geometry['sectors_per_track'])
    usable = int(geometry['usable_sectors_per_track'])
    heads = int(geometry['heads'])
    start_track = int(geometry['start_track'])
    end_track = int(geometry['end_track'])
    track_bytes = psectrk * sectorsz
    track_remaps: dict[int, list[tuple[int, int]]] = {}
    for cell in geometry.get('bad_blocks', ()):
        cyl = int(cell['cylinder'])
        bad = int(cell['bad_sector'])
        alt = int(cell['alternate_track'])
        track_head, sec = divmod(bad, psectrk)
        if sec >= usable:
            continue
        abs_track = cyl * heads + track_head
        track_remaps.setdefault(abs_track, []).append((sec, alt))
    translated: list[tuple[int, int]] = []

    def add_intersections(physical_start: int, logical_start: int, length: int) -> None:
        for start, stop in damage.ranges_for(physical_start, length):
            translated.append((
                logical_start + (start - physical_start),
                logical_start + (stop - physical_start),
            ))

    for local_track in range(end_track - start_track):
        track = start_track + local_track
        physical_track_base = track * track_bytes
        logical_track_base = local_track * usable * sectorsz
        remaps = sorted(track_remaps.get(track, ()), key=lambda item: item[0])
        cursor = 0
        for sec, alt_track in remaps:
            logical_offset = sec * sectorsz
            if logical_offset > cursor:
                add_intersections(
                    physical_track_base + cursor,
                    logical_track_base + cursor,
                    logical_offset - cursor,
                )
            alt_offset = alt_track * track_bytes + (psectrk - 1) * sectorsz
            add_intersections(
                alt_offset,
                logical_track_base + logical_offset,
                sectorsz,
            )
            cursor = logical_offset + sectorsz
        normal_length = usable * sectorsz
        if cursor < normal_length:
            add_intersections(
                physical_track_base + cursor,
                logical_track_base + cursor,
                normal_length - cursor,
            )
    return DdrescueMap(translated, entries=damage.entries,
                       skipped_lines=damage.skipped_lines)


def extract_sysv(image: Path, output_dir: Path, *, salvage: bool = True,
                 ddrescue_map: Path | str | None = None, map_offset: int = 0,
                 damaged_fill: str | None = 'pattern',
                 map_geometry: dict | None = None) -> dict:
    """Extract a System V (Torch Unix) slice; leave no partial tree on failure.

    A clean filesystem is extracted strictly.  When that fails because metadata
    or directory blocks are damaged, salvage recovery searches for a backup
    superblock (or carves geometry from the inode table) and recovers the tree
    reachable from surviving directories plus orphaned inodes under
    ``lost+found/inode_<n>``.  Files with damaged data blocks are placed under
    ``lost+found/<original path>`` and their unreadable bytes are filled with a
    conspicuous marker (or nulls when requested via *damaged_fill*).  A
    ddrescue mapfile can mark exact damaged ranges; *map_offset* translates
    whole-image map offsets to this partition slice.
    """
    result = {'success': False, 'tool': 'sysv_extract'}
    owns_output = False
    try:
        fill = damaged_fill_bytes(damaged_fill)
        output_dir.mkdir(parents=True, exist_ok=True)
        if any(output_dir.iterdir()):
            raise ValueError('System V extraction destination must be empty')
        owns_output = True
        with tempfile.TemporaryDirectory(prefix='.arcology-sysv-', dir=output_dir.parent) as scratch:
            published = Path(scratch) / 'published'
            published.mkdir()
            files: list[dict] = []
            seen: set[str] = set()
            storage_names: dict[str, bytes] = {}
            visited_directories: set[int] = set()

            with image.open('rb') as stream:
                image_size = image.stat().st_size
                damage_map = None
                map_info = None
                if ddrescue_map is not None:
                    try:
                        parsed_map = parse_ddrescue_map(Path(ddrescue_map))
                        if map_geometry and 'start_track' in map_geometry:
                            translated = translate_unixpc_ddrescue_map(
                                parsed_map, map_geometry)
                            damage_map = translated.clipped(0, image_size)
                            map_info = {
                                'used': damage_map.has_damage,
                                'map_bad_bytes': parsed_map.bad_bytes,
                                'bad_bytes': damage_map.bad_bytes,
                                'bad_ranges': len(damage_map.bad_ranges),
                                'skipped_lines': parsed_map.skipped_lines,
                                'translated_geometry': True,
                            }
                        else:
                            damage_map = parsed_map.clipped(max(0, int(map_offset)), image_size)
                            map_info = {
                                'used': damage_map.has_damage,
                                'map_bad_bytes': parsed_map.bad_bytes,
                                'bad_bytes': damage_map.bad_bytes,
                                'bad_ranges': len(damage_map.bad_ranges),
                                'skipped_lines': parsed_map.skipped_lines,
                            }
                    except (OSError, ValueError) as exc:
                        map_info = {'used': False, 'error': str(exc)}
                    result['ddrescue_map'] = map_info
                try:
                    if damage_map is not None and damage_map.has_damage:
                        raise ValueError(
                            'ddrescue map marks damaged sectors in the filesystem')
                    volume = _SysVVolume(stream, image_size)
                    result['layout'] = volume.layout_details
                    root = volume.inode(2)
                    if stat.S_IFMT(root['mode']) != stat.S_IFDIR:
                        raise ValueError('System V root inode 2 is not a directory')
                    if root['size'] < 32 or root['size'] % DIRECTORY_ENTRY_SIZE:
                        raise ValueError('System V root directory is empty or invalid')

                    def walk(directory_inode: int, parent_raw: tuple[bytes, ...], is_root: bool):
                        if directory_inode in visited_directories:
                            raise ValueError('System V directory cycle or duplicate directory inode')
                        visited_directories.add(directory_inode)
                        directory = volume.inode(directory_inode)
                        entries = volume.directory_entries(directory)
                        dots = set()
                        for number, name in entries:
                            if name in (b'.', b'..'):
                                dots.add(name)
                                continue
                            raw_parts = parent_raw + (name,)
                            raw_path = b'/' + b'/'.join(raw_parts)
                            if len(raw_parts) > MAX_PATH_DEPTH:
                                raise ValueError('System V path depth exceeds limit')
                            unix_parts = unix_path_parts(raw_path)
                            parts = [storage_component(part) for part in unix_parts]
                            for depth in range(1, len(parts) + 1):
                                prefix = '/'.join(parts[:depth])
                                original = b'/'.join(raw_parts[:depth])
                                if prefix in storage_names and storage_names[prefix] != original:
                                    raise ValueError('System V storage path collision')
                                storage_names[prefix] = original
                            storage_path = '/'.join(parts)
                            if storage_path in seen or len(storage_path) > MAX_PATH_LENGTH:
                                raise ValueError('Duplicate or overlong System V catalogue path')
                            seen.add(storage_path)
                            if len(files) >= MAX_ENTRIES:
                                raise ValueError('System V filesystem exceeds entry limit')
                            child = volume.inode(number)
                            entry_type = _TYPES.get(stat.S_IFMT(child['mode']))
                            if entry_type is None:
                                raise ValueError('Unsupported System V entry type')
                            metadata = _inode_metadata(child, raw_path)
                            record = {
                                'path': storage_path,
                                'entry_type': entry_type,
                                'is_directory': entry_type == 'directory',
                                'unix_metadata': metadata,
                                'modified_time': metadata.pop('modified_time'),
                                'size': None,
                            }
                            if entry_type == 'directory':
                                published.joinpath(*parts).mkdir(parents=True, exist_ok=True)
                                files.append(record)
                                walk(number, raw_parts, False)
                                continue
                            if entry_type == 'regular':
                                target = published.joinpath(*parts)
                                target.parent.mkdir(parents=True, exist_ok=True)
                                with target.open('wb') as output:
                                    for chunk in volume.iter_file_blocks(child, allow_holes=True):
                                        output.write(chunk)
                                md5, sha1, sha256, size = compute_file_hash_full(target)
                                if size != child['size']:
                                    raise ValueError('System V extracted content size does not match inode')
                                record.update(md5=md5, sha1=sha1, sha256=sha256, size=size)
                                encoding = _text_encoding(target)
                                if encoding:
                                    metadata['text_encoding'] = encoding
                            elif entry_type == 'symlink':
                                target_bytes = volume.read_symlink(child)
                                metadata.update(
                                    symlink_target=display_bytes(target_bytes),
                                    symlink_target_hex=target_bytes.hex(),
                                )
                            elif entry_type in ('block', 'character'):
                                device = child['ptrs'][0]
                                metadata.update(
                                    device_word=device,
                                    device_major=(device >> 8) & 0xff,
                                    device_minor=device & 0xff,
                                )
                            files.append(record)
                        if dots != {b'.', b'..'}:
                            if is_root:
                                raise ValueError('System V root directory is empty or corrupt')
                            raise ValueError('System V subdirectory is missing . or .. entries')

                    walk(2, (), True)
                except ValueError as strict_error:
                    if not salvage:
                        raise
                    shutil.rmtree(published)
                    published.mkdir()
                    try:
                        files, recovery = _salvage_extract(
                            stream, image_size, published,
                            damage_map=damage_map, damaged_fill=fill)
                    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                        raise ValueError(f'{strict_error} (salvage recovery failed: {exc})') from strict_error
                    if map_info is not None:
                        recovery['ddrescue_map'] = map_info
                    result['recovery'] = recovery

            for child in published.iterdir():
                shutil.move(str(child), output_dir / child.name)
            result.update(success=True, files=files)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        if owns_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        result['error'] = str(exc)
    return result


# vim: ts=4 sw=4 et
