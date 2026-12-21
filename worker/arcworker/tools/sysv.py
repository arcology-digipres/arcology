"""Read-only System V filesystem extraction (Torch Unix).

Only regular-file bytes are materialised.  Unix special entries and symlink
targets come from inode metadata, never from host device nodes or links.
"""

import shutil
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from arcology_shared.unix_paths import display_bytes, storage_component, unix_path_parts
from .base import compute_file_hash_full
from .ddrescue import DdrescueMap, parse_ddrescue_map

BLOCK_SIZE = 1024
SUPERBLOCK_OFFSET = 0x200
SUPERBLOCK_SIZE = 512
SUPERBLOCK_MAGIC = bytes.fromhex('fd187e20')
SUPERBLOCK_VERSION = 2
INODE_TABLE_OFFSET = 0x800
INODE_SIZE = 64
INODES_PER_BLOCK = BLOCK_SIZE // INODE_SIZE
DIRECT_BLOCKS = 10
POINTERS_PER_BLOCK = BLOCK_SIZE // 4
DIRECTORY_ENTRY_SIZE = 16
DIRECTORY_NAME_SIZE = 14
MAX_ENTRIES = 100000
MAX_PATH_LENGTH = 1000
MAX_PATH_DEPTH = 128
MAX_SYMLINK_TARGET = 1024
_TEXT_PROBE_LIMIT = 1024 * 1024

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


def _parse_inode(number: int, raw: bytes) -> dict:
    return {
        'number': number,
        'mode': int.from_bytes(raw[0:2], 'big'),
        'nlink': int.from_bytes(raw[2:4], 'big'),
        'uid': int.from_bytes(raw[4:6], 'big'),
        'gid': int.from_bytes(raw[6:8], 'big'),
        'size': int.from_bytes(raw[8:12], 'big'),
        'ptrs': [int.from_bytes(raw[12 + index * 3:15 + index * 3], 'big')
                 for index in range(13)],
        'atime': int.from_bytes(raw[0x34:0x38], 'big'),
        'mtime': int.from_bytes(raw[0x38:0x3c], 'big'),
        'ctime': int.from_bytes(raw[0x3c:0x40], 'big'),
    }


def parse_superblock(header: bytes, image_size: int) -> dict:
    """Parse the 512-byte old-format System V superblock, validated to fit."""
    if len(header) != SUPERBLOCK_SIZE:
        raise ValueError('System V image is too small for a superblock')
    if header[0x1f8:0x1fc] != SUPERBLOCK_MAGIC:
        raise ValueError('Not a System V filesystem')
    if int.from_bytes(header[0x1fc:0x200], 'big') != SUPERBLOCK_VERSION:
        raise ValueError('Unsupported System V filesystem version')
    isize = int.from_bytes(header[0:2], 'big')
    fsize = int.from_bytes(header[2:6], 'big')
    if not (3 <= isize < fsize):
        raise ValueError('Invalid System V filesystem geometry')
    fs_size = fsize * BLOCK_SIZE
    if fs_size < 16384:
        raise ValueError('System V filesystem extent is too small')
    if fs_size > image_size:
        raise ValueError(
            f'System V filesystem is truncated (needs {fs_size} bytes, '
            f'image has {image_size})')
    return {'isize': isize, 'fsize': fsize, 'fs_size': fs_size}


def validate_root_inode(stream, image_size: int, superblock: dict, *,
                        require_volume: bool = False) -> str:
    """Classify the root inode of a candidate superblock's geometry."""
    isize = superblock['isize']
    fsize = superblock['fsize']
    inode_offset = INODE_TABLE_OFFSET + INODE_SIZE
    if inode_offset + INODE_SIZE > isize * BLOCK_SIZE or isize * BLOCK_SIZE > image_size:
        return 'invalid'
    position = stream.tell()
    try:
        stream.seek(inode_offset)
        inode = stream.read(INODE_SIZE)
    finally:
        stream.seek(position)
    if len(inode) != INODE_SIZE:
        return 'incomplete' if require_volume else 'invalid'
    mode = int.from_bytes(inode[0:2], 'big')
    file_size = int.from_bytes(inode[8:12], 'big')
    root_block = int.from_bytes(inode[12:15], 'big')
    if (stat.S_IFMT(mode) != stat.S_IFDIR or file_size < 32
            or file_size % DIRECTORY_ENTRY_SIZE
            or not isize <= root_block < fsize):
        return 'invalid'
    if require_volume:
        root_offset = root_block * BLOCK_SIZE
        if root_offset + min(BLOCK_SIZE, file_size) > image_size:
            return 'incomplete'
        position = stream.tell()
        try:
            stream.seek(root_offset)
            root_data = stream.read(min(BLOCK_SIZE, file_size))
        finally:
            stream.seek(position)
        if len(root_data) < 32:
            return 'incomplete'
        dot_number = int.from_bytes(root_data[0:2], 'big')
        dot_name = root_data[2:16].split(b'\x00', 1)[0]
        dotdot_number = int.from_bytes(root_data[16:18], 'big')
        dotdot_name = root_data[18:32].split(b'\x00', 1)[0]
        if (not dot_number or dot_name != b'.'
                or not dotdot_number or dotdot_name != b'..'):
            return 'incomplete'
    return 'match'


def scan_superblocks(stream, image_size: int, *, max_bytes: int | None = None) -> list[dict]:
    """Find validated superblocks in a bounded prefix of the image.

    The authoritative primary at 0x200 is tried first.  Other copies are only
    considered when the primary is missing (or its geometry is unusable); the
    documented stale Torch copy at 0x400 is never accepted.
    """
    limit = image_size if max_bytes is None else min(image_size, max_bytes)
    found: dict[int, dict] = {}
    chunk_size = 1024 * 1024
    overlap = len(SUPERBLOCK_MAGIC) - 1
    cursor = 0
    carry = b''
    while cursor < limit:
        stream.seek(cursor)
        data = stream.read(min(chunk_size, limit - cursor))
        if not data:
            break
        window = carry + data
        base = cursor - len(carry)
        search = 0
        while (index := window.find(SUPERBLOCK_MAGIC, search)) >= 0:
            search = index + 1
            sb_offset = base + index - 0x1f8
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


def _plausible_inode(raw: bytes, image_size: int) -> bool:
    """Cheap structural test used when inferring geometry without a superblock."""
    mode = int.from_bytes(raw[0:2], 'big')
    file_type = stat.S_IFMT(mode)
    if file_type not in _TYPES:
        return False
    nlink = int.from_bytes(raw[2:4], 'big')
    if not 1 <= nlink <= 10000:
        return False
    size = int.from_bytes(raw[8:12], 'big')
    if file_type in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK) and size > image_size:
        return False
    if file_type == stat.S_IFDIR and (size < 32 or size % DIRECTORY_ENTRY_SIZE):
        return False
    max_block = image_size // BLOCK_SIZE + 1
    ptrs = [int.from_bytes(raw[12 + index * 3:15 + index * 3], 'big')
            for index in range(13)]
    if any(pointer >= max_block for pointer in ptrs[:DIRECT_BLOCKS]):
        return False
    mtime = int.from_bytes(raw[0x38:0x3c], 'big')
    return 0 < mtime < 0x80000000


def infer_sysv_geometry(stream, image_size: int, *,
                        max_blocks: int | None = None) -> dict:
    """Recover usable geometry by locating the inode table when no superblock exists."""
    image_blocks = image_size // BLOCK_SIZE
    if image_blocks < 4:
        raise ValueError('No System V superblock or inode table found')
    scan_limit = MAX_CARVE_INODE_BLOCKS if max_blocks is None else max_blocks
    limit = min(image_blocks, scan_limit)
    stream.seek(2 * BLOCK_SIZE)
    first = stream.read(BLOCK_SIZE)
    if len(first) != BLOCK_SIZE:
        raise ValueError('No System V superblock or inode table found')
    root_raw = first[INODE_SIZE:INODE_SIZE * 2]
    root_mode = int.from_bytes(root_raw[0:2], 'big')
    if (not _plausible_inode(root_raw, image_size)
            or stat.S_IFMT(root_mode) != stat.S_IFDIR):
        raise ValueError('No System V superblock or inode table found')
    last_inode_block = 2
    empty_blocks = 0
    for block in range(3, limit):
        stream.seek(block * BLOCK_SIZE)
        raw = stream.read(BLOCK_SIZE)
        if len(raw) != BLOCK_SIZE:
            break
        if not any(raw):
            empty_blocks += 1
            if empty_blocks > MAX_EMPTY_INODE_BLOCKS:
                break
            continue
        empty_blocks = 0
        if any(_plausible_inode(raw[index * INODE_SIZE:(index + 1) * INODE_SIZE], image_size)
               for index in range(INODES_PER_BLOCK)):
            last_inode_block = block
        else:
            break
    isize = max(3, last_inode_block + 1)
    if isize >= image_blocks:
        raise ValueError('System V inode table leaves no data area')
    return {'isize': isize, 'fsize': image_blocks,
            'fs_size': image_blocks * BLOCK_SIZE, 'carved': True}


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
        self.isize = geometry['isize']
        self.fsize = geometry['fsize']
        self.fs_size = self.fsize * BLOCK_SIZE
        if self.fs_size > image_size:
            raise ValueError(
                f'System V filesystem is truncated (needs {self.fs_size} bytes, '
                f'image has {image_size})')
        self.max_inodes = (self.isize - 2) * INODES_PER_BLOCK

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
        offset = INODE_TABLE_OFFSET + (number - 1) * INODE_SIZE
        if offset + INODE_SIZE > self.isize * BLOCK_SIZE:
            raise ValueError('System V inode lies outside the inode table')
        inode = _parse_inode(number, self._read_at(offset, INODE_SIZE))
        self._inode_cache[number] = inode
        return inode

    def iter_inodes(self):
        """Yield every inode slot in bounded chunks (for salvage scans)."""
        number = 1
        while number <= self.max_inodes:
            count = min(1024, self.max_inodes - number + 1)
            offset = INODE_TABLE_OFFSET + (number - 1) * INODE_SIZE
            raw = self._read_at(offset, count * INODE_SIZE)
            for index in range(count):
                yield _parse_inode(number + index,
                                   raw[index * INODE_SIZE:(index + 1) * INODE_SIZE])
            number += count

    def _indirect_entry(self, block: int, index: int) -> int:
        if block == 0:
            return 0
        if not self.isize <= block < self.fsize:
            raise ValueError(f'System V indirect block {block} is outside the data area')
        if not 0 <= index < POINTERS_PER_BLOCK:
            raise ValueError('System V indirect block index is out of range')
        offset = block * BLOCK_SIZE + index * 4
        return int.from_bytes(self._read_at(offset, 4), 'big')

    def _logical_block(self, inode: dict, logical: int) -> int:
        ptrs = inode['ptrs']
        if logical < DIRECT_BLOCKS:
            return ptrs[logical]
        index = logical - DIRECT_BLOCKS
        if index < POINTERS_PER_BLOCK:
            return self._indirect_entry(ptrs[10], index)
        index -= POINTERS_PER_BLOCK
        if index < POINTERS_PER_BLOCK ** 2:
            first, second = divmod(index, POINTERS_PER_BLOCK)
            return self._indirect_entry(self._indirect_entry(ptrs[11], first), second)
        index -= POINTERS_PER_BLOCK ** 2
        if index >= POINTERS_PER_BLOCK ** 3:
            return 0
        first, remainder = divmod(index, POINTERS_PER_BLOCK ** 2)
        second, third = divmod(remainder, POINTERS_PER_BLOCK)
        return self._indirect_entry(
            self._indirect_entry(self._indirect_entry(ptrs[12], first), second), third)

    def iter_file_blocks(self, inode: dict, *, allow_holes: bool = True):
        size = inode['size']
        if size > self.fs_size:
            raise ValueError('System V file size exceeds filesystem extent')
        remaining, logical = size, 0
        while remaining > 0:
            count = min(BLOCK_SIZE, remaining)
            block = self._logical_block(inode, logical)
            if block == 0:
                if not allow_holes:
                    raise ValueError('System V file has a missing data block')
                yield bytes(count)
            else:
                if not self.isize <= block < self.fsize:
                    raise ValueError(f'System V data block {block} is outside the data area')
                yield self._read_at(block * BLOCK_SIZE, count)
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
            count = min(BLOCK_SIZE, remaining)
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
                offset = block * BLOCK_SIZE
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
                number = int.from_bytes(raw[0:2], 'big')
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
        if len(header) == SUPERBLOCK_SIZE and header[0x1f8:0x1fc] == SUPERBLOCK_MAGIC:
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
                child = int.from_bytes(raw[0:2], 'big')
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
        'orphaned_inodes': orphaned_inodes,
        'relocated_damaged_files': relocated_damaged_files,
        'warning_count': warning_count,
        'warnings': warnings,
    }
    return files, recovery


def extract_sysv(image: Path, output_dir: Path, *, salvage: bool = True,
                 ddrescue_map: Path | str | None = None, map_offset: int = 0,
                 damaged_fill: str | None = 'pattern') -> dict:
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
