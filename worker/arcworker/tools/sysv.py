"""Read-only traditional Unix (s5fs) filesystem extraction.

Covers System V (Torch Unix / AT&T UNIX PC) and magic-less V7 / 2.xBSD /
3BSD / 4.x filesystems, including PDP-11 middle-endian images, 512/1024/2048
byte blocks, and 2.9BSD dump(8) tapes (flat or SIMH .tap).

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
FS_CLEAN_MAGIC = 0x7c269d38
SUPERBLOCK_BLOCK_SIZES = {1: 512, 2: 1024, 3: 2048}

# (variant, byteorder, magic_offset, type_offset, allowed s_type values)
_SUPERBLOCK_LAYOUTS = (
    ('classic', 'big', 0x1f8, 0x1fc, (1, 2, 3)),
    ('classic', 'little', 0x1f8, 0x1fc, (1, 2, 3)),
    ('classic', 'pdp11', 0x1f8, 0x1fc, (1, 2, 3)),
    ('aligned', 'little', 0x1f8, 0x1fc, (1, 2, 3)),
    ('unixpc', 'big', 0x1f0, 0x1f4, (1, 2, 3)),
    ('unixpc', 'little', 0x1f0, 0x1f4, (1, 2, 3)),
    ('unixpc', 'pdp11', 0x1f0, 0x1f4, (1, 2, 3)),
)


def _encode_pdp32(value: int) -> bytes:
    return bytes((value >> 16 & 0xff, value >> 24 & 0xff,
                  value & 0xff, value >> 8 & 0xff))


_MAGIC_BYTE_PATTERNS = (
    (SUPERBLOCK_MAGIC_VALUE.to_bytes(4, 'big'), 'big'),
    (SUPERBLOCK_MAGIC_VALUE.to_bytes(4, 'little'), 'little'),
    (_encode_pdp32(SUPERBLOCK_MAGIC_VALUE), 'pdp11'),
)


def _read_u16(raw: bytes, offset: int, byteorder: str) -> int:
    if byteorder == 'pdp11':
        byteorder = 'little'
    return int.from_bytes(raw[offset:offset + 2], byteorder)


def _read_u32(raw: bytes, offset: int, byteorder: str) -> int:
    if byteorder == 'pdp11':
        b = raw[offset:offset + 4]
        if len(b) < 4:
            return int.from_bytes(b, 'little')
        return ((b[1] << 24) | (b[0] << 16) | (b[3] << 8) | b[2])
    return int.from_bytes(raw[offset:offset + 4], byteorder)


def _read_ptr(raw: bytes, offset: int, byteorder: str) -> int:
    b = raw[offset:offset + 3]
    if byteorder == 'pdp11':
        if len(b) < 3:
            return 0
        return (b[0] << 16) | (b[2] << 8) | b[1]
    return int.from_bytes(b, byteorder)


def _label_bytes(raw: bytes) -> str:
    return raw.split(b'\0', 1)[0].decode('latin-1', errors='replace').strip()


def _superblock_metadata(header: bytes, byteorder: str, flavor: str, *,
                         aligned: bool = False) -> dict:
    """Decode labels, clean state and free totals from a superblock."""
    # Three 16-bit padding fields precede s_time in the aligned layout.
    padding = 6 if aligned else 0
    metadata = {
        'filesystem_name': None,
        'pack_name': None,
        'volume_label': None,
        'clean': None,
        'tfree': None,
        'tinode': None,
        'time': _read_u32(header, 414 + padding, byteorder),
        'interleave_m': None,
        'interleave_n': None,
    }
    if flavor == 'sysv':
        metadata['interleave_m'] = _read_u16(header, 418 + padding, byteorder)
        metadata['interleave_n'] = _read_u16(header, 420 + padding, byteorder)
        metadata['tfree'] = _read_u32(header, 426 + padding, byteorder)
        metadata['tinode'] = _read_u16(header, 430 + padding, byteorder)
        name = _label_bytes(header[432 + padding:438 + padding])
        pack = _label_bytes(header[438 + padding:444 + padding])
        metadata['filesystem_name'] = name or None
        metadata['pack_name'] = pack or None
        metadata['volume_label'] = name or pack or None
        state = _read_u32(header, 500, byteorder)
        metadata['clean'] = (
            ((FS_CLEAN_MAGIC - metadata['time']) & 0xffffffff) == state
            if state else None
        )
    else:
        metadata['interleave_m'] = _read_u16(header, 424, byteorder)
        metadata['interleave_n'] = _read_u16(header, 426, byteorder)
        metadata['tfree'] = _read_u32(header, 418, byteorder)
        metadata['tinode'] = _read_u16(header, 422, byteorder)
        label = _label_bytes(header[428:440])
        metadata['volume_label'] = label or None
    return metadata


def _block_profile(flavor: str, block_size: int) -> tuple[int, int]:
    """Return (naddr, direct-block count) for the filesystem profile."""
    if flavor == 'v7' and block_size == 1024:
        # UCB_NKB 1024-byte profile used by 2.xBSD: 7 address slots, 4 direct.
        return 7, 4
    return 13, 10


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


def parse_superblock(header: bytes, image_size: int, *,
                     offset: int = SUPERBLOCK_OFFSET) -> dict:
    """Parse the 512-byte old-format System V superblock, validated to fit.

    Supports packed and 4-byte-aligned System V superblocks (magic at +0x1f8)
    and the AT&T UNIX PC layout (magic at +0x1f0).  ``s_type`` 1 is 512-byte blocks,
    2 is 1024 and 3 is 2048 (SysV Fs4b).
    *offset* records where the superblock was read from (the oldest Torch/UNIX PC
    images place it at 0x200; S5FS-generated 2048-byte SysV images place it in
    block 1 at 0x800).
    """
    if len(header) != SUPERBLOCK_SIZE:
        raise ValueError('System V image is too small for a superblock')
    magic_matches = _superblock_magic_candidates(header)
    if not magic_matches:
        raise ValueError('Not a System V filesystem')
    unsupported = False
    invalid = False
    truncated = None
    geometries = []
    for variant, byteorder, magic_offset, type_offset in magic_matches:
        allowed_types = next(a for v, b, mo, to, a in _SUPERBLOCK_LAYOUTS
                             if (v, b, mo, to) == (variant, byteorder, magic_offset, type_offset))
        type_value = _read_u32(header, type_offset, byteorder)
        if type_value not in allowed_types:
            unsupported = True
            continue
        block_size = SUPERBLOCK_BLOCK_SIZES[type_value]
        isize = _read_u16(header, 0, byteorder)
        aligned = variant == 'aligned'
        fsize = _read_u32(header, 4 if aligned else 2, byteorder)
        if not (3 <= isize < fsize):
            invalid = True
            continue
        fs_size = fsize * block_size
        if fs_size < 16384:
            invalid = True
            continue
        if fs_size > image_size:
            if truncated is None:
                truncated = (f'System V filesystem is truncated (needs {fs_size} bytes, '
                             f'image has {image_size})')
            continue
        naddr, laddr = _block_profile('sysv', block_size)
        metadata = _superblock_metadata(header, byteorder, 'sysv', aligned=aligned)
        geometries.append({
            'isize': isize, 'fsize': fsize, 'fs_size': fs_size,
            'block_size': block_size, 'byteorder': byteorder,
            'variant': variant, 'magic_offset': magic_offset,
            'type_offset': type_offset, 'type': type_value,
            'flavor': 'sysv', 'naddr': naddr, 'laddr': laddr,
            'superblock_offset': offset,
            **metadata,
        })
    if geometries:
        # The layouts share a magic. Use the extent and clean-state checksum
        # to break ties, with the established packed layout first otherwise.
        return max(geometries, key=lambda g: (g['fs_size'] == image_size, g['clean'] is True))
    if truncated is not None:
        raise ValueError(truncated)
    if unsupported:
        raise ValueError('Unsupported System V filesystem version')
    if invalid:
        raise ValueError('Invalid System V filesystem geometry')
    raise ValueError('Not a System V filesystem')


def parse_v7_superblock(header: bytes, image_size: int, block_size: int,
                        byteorder: str, *, offset: int | None = None) -> dict:
    """Parse a magic-less V7 / 2.xBSD / 3BSD / 4.x superblock.

    The superblock sits in block 1 (offset == block_size); callers pass the
    512-byte header read from that offset.  Structural self-consistency against
    the image length plus root-inode validation supplies the identification
    that the SysV magic provides for System V images.
    """
    if len(header) < SUPERBLOCK_SIZE:
        raise ValueError('V7 superblock is too small')
    if block_size not in (512, 1024, 2048):
        raise ValueError('Unsupported V7 block size')
    isize = _read_u16(header, 0, byteorder)
    fsize = _read_u32(header, 2, byteorder)
    if not (3 <= isize < fsize):
        raise ValueError('Invalid V7 filesystem geometry')
    fs_size = fsize * block_size
    if fs_size < 16384 or fs_size > image_size:
        raise ValueError('Invalid or truncated V7 filesystem geometry')
    naddr, laddr = _block_profile('v7', block_size)
    metadata = _superblock_metadata(header, byteorder, 'v7')
    return {
        'isize': isize, 'fsize': fsize, 'fs_size': fs_size,
        'block_size': block_size, 'byteorder': byteorder,
        'variant': 'classic', 'magic_offset': None, 'type_offset': None,
        'type': None, 'flavor': 'v7', 'naddr': naddr, 'laddr': laddr,
        'superblock_offset': block_size if offset is None else offset,
        **metadata,
    }


def detect_v7_superblock(stream, image_size: int, *, require_volume: bool = False) -> dict | None:
    """Locate and validate a magic-less V7/2.xBSD superblock at block 1."""
    for block_size in (1024, 512, 2048):
        offset = block_size
        if offset + SUPERBLOCK_SIZE > image_size:
            continue
        position = stream.tell()
        try:
            stream.seek(offset)
            header = stream.read(SUPERBLOCK_SIZE)
        finally:
            stream.seek(position)
        if len(header) != SUPERBLOCK_SIZE:
            continue
        if _superblock_magic_candidates(header):
            continue
        for byteorder in ('pdp11', 'little', 'big'):
            try:
                geometry = parse_v7_superblock(header, image_size, block_size,
                                               byteorder, offset=offset)
            except ValueError:
                continue
            if validate_root_inode(stream, image_size, geometry,
                                   require_volume=require_volume) != 'match':
                continue
            return geometry
    return None


def probe_sysv_block1(stream, image_size: int, *,
                      require_volume: bool = False) -> tuple[dict | None, str]:
    """Probe the S5FS SysV block-1 superblock at offset 0x800 (Fs4b).

    The 1024-byte offset 0x400 is deliberately not accepted: Torch images can
    carry an unrelated stale superblock copy there (see STALE_SUPERBLOCK_OFFSET).
    """
    block_size = 2048
    offset = block_size
    if offset + SUPERBLOCK_SIZE > image_size:
        return None, 'no_match'
    position = stream.tell()
    try:
        stream.seek(offset)
        header = stream.read(SUPERBLOCK_SIZE)
    finally:
        stream.seek(position)
    if len(header) != SUPERBLOCK_SIZE or not _superblock_magic_candidates(header):
        return None, 'no_match'
    try:
        geometry = parse_superblock(header, image_size, offset=offset)
    except ValueError as exc:
        if 'truncated' in str(exc):
            return None, 'incomplete' if require_volume else 'invalid'
        return None, 'invalid'
    if geometry.get('block_size') != block_size:
        return None, 'no_match'
    status = validate_root_inode(stream, image_size, geometry,
                                 require_volume=require_volume)
    if status == 'match':
        return geometry, 'match'
    if status == 'incomplete' and require_volume:
        return None, 'incomplete'
    return None, 'invalid'


def _is_primary_superblock(geometry: dict) -> bool:
    offset = geometry.get('superblock_offset')
    if geometry.get('flavor') == 'v7':
        return offset == geometry.get('block_size')
    if offset == SUPERBLOCK_OFFSET:
        return True
    return geometry.get('block_size') == 2048 and offset == geometry.get('block_size')


def sysv_container_format(geometry: dict | None) -> str:
    if not geometry:
        return 'System V'
    if geometry.get('flavor') == 'v7':
        if geometry.get('byteorder') == 'pdp11':
            return 'V7/2.xBSD (PDP-11)'
        return 'V7/2.xBSD'
    return {
        'unixpc': 'System V (AT&T UNIX PC)',
        'aligned': 'System V (4-byte-aligned s5)',
    }.get(geometry.get('variant'), 'System V')


def _geometry_layout(geometry: dict) -> tuple[int, str]:
    return (int(geometry.get('block_size', BLOCK_SIZE)),
            geometry.get('byteorder', 'big'))


def validate_root_inode(stream, image_size: int, superblock: dict, *,
                        require_volume: bool = False,
                        damage_map: DdrescueMap | None = None) -> str:
    """Classify the root inode of a candidate superblock's geometry."""
    isize = superblock['isize']
    fsize = superblock['fsize']
    block_size, byteorder = _geometry_layout(superblock)
    inode_offset = 2 * block_size + INODE_SIZE
    if inode_offset + INODE_SIZE > isize * block_size or isize * block_size > image_size:
        return 'invalid'
    if damage_map and damage_map.has_damage_in(inode_offset, INODE_SIZE):
        return 'incomplete'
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


def truncated_torch_geometry(stream, image_size: int, declared_size: int | None, *,
                             damage_map: DdrescueMap | None = None) -> dict | None:
    """Use the Torch partition extent to bound salvage of a clipped slice."""
    if not isinstance(declared_size, int) or declared_size <= image_size:
        return None
    if damage_map and damage_map.has_damage_in(SUPERBLOCK_OFFSET, SUPERBLOCK_SIZE):
        return None
    stream.seek(SUPERBLOCK_OFFSET)
    try:
        geometry = parse_superblock(stream.read(SUPERBLOCK_SIZE), declared_size)
    except ValueError:
        return None
    if geometry['fs_size'] <= image_size:
        return None
    if validate_root_inode(stream, image_size, geometry, damage_map=damage_map) != 'match':
        return None
    return geometry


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
    naddr, laddr = _block_profile('sysv', block_size)
    return {
        'isize': isize, 'fsize': image_blocks,
        'fs_size': image_blocks * block_size, 'carved': True,
        'block_size': block_size, 'byteorder': byteorder,
        'variant': 'classic', 'magic_offset': 0x1f8, 'type_offset': 0x1fc,
        'flavor': 'sysv', 'naddr': naddr, 'laddr': laddr,
        'superblock_offset': None,
    }


def infer_sysv_geometry(stream, image_size: int, *,
                        max_blocks: int | None = None) -> dict:
    """Recover usable geometry by locating the inode table when no superblock exists."""
    for block_size in (1024, 512, 2048):
        for byteorder in ('big', 'little', 'pdp11'):
            geometry = _infer_sysv_geometry_for_layout(
                stream, image_size, block_size, byteorder, max_blocks=max_blocks)
            if geometry is not None:
                return geometry
    raise ValueError('No System V superblock or inode table found')


class _SysVVolume:
    """Bounded random-access reader for one System V filesystem image."""

    def __init__(self, stream, image_size: int, *, superblock: dict | None = None,
                 geometry: dict | None = None, damage_map: DdrescueMap | None = None,
                 damaged_fill: bytes = DAMAGED_FILL_PATTERN, allow_truncated: bool = False):
        self.stream = stream
        self.image_size = image_size
        self._inode_cache: dict[int, dict] = {}
        self.damage_map = damage_map
        self.damaged_fill = damaged_fill
        if geometry is None:
            offset = SUPERBLOCK_OFFSET if superblock is None else superblock['offset']
            stream.seek(offset)
            header = stream.read(SUPERBLOCK_SIZE)
            geometry = parse_superblock(header, image_size, offset=offset)
            self.superblock_offset = offset
            self.superblock_source = (
                'primary' if _is_primary_superblock(geometry) else 'backup')
        else:
            self.superblock_offset = geometry.get('superblock_offset')
            if geometry.get('carved'):
                self.superblock_source = 'carved'
            elif self.superblock_offset is not None:
                self.superblock_source = (
                    'primary' if _is_primary_superblock(geometry) else 'backup')
            else:
                self.superblock_source = 'backup'
        self.block_size, self.byteorder = _geometry_layout(geometry)
        self.inodes_per_block = self.block_size // INODE_SIZE
        self.pointers_per_block = self.block_size // 4
        self.inode_table_offset = 2 * self.block_size
        self.variant = geometry.get('variant', 'classic')
        self.flavor = geometry.get('flavor', 'sysv')
        self.naddr = int(geometry.get('naddr', 13))
        self.laddr = int(geometry.get('laddr', self.naddr - 3))
        self.layout_details = {
            'variant': self.variant,
            'flavor': self.flavor,
            'block_size': self.block_size,
            'byteorder': self.byteorder,
            'naddr': self.naddr,
            'direct_blocks': self.laddr,
        }
        self.isize = geometry['isize']
        self.fsize = geometry['fsize']
        self.fs_size = self.fsize * self.block_size
        self.truncated_bytes = max(0, self.fs_size - image_size)
        self.salvage_byte_budget = image_size if self.truncated_bytes else None
        if self.truncated_bytes and not allow_truncated:
            raise ValueError(
                f'System V filesystem is truncated (needs {self.fs_size} bytes, '
                f'image has {image_size})')
        if self.truncated_bytes:
            ranges = damage_map.bad_ranges if damage_map else []
            self.damage_map = DdrescueMap([*ranges, (image_size, self.fs_size)])
        self.max_inodes = (self.isize - 2) * self.inodes_per_block
        self.volume_label = geometry.get('volume_label')
        self.superblock_metadata = {
            'flavor': self.flavor,
            'variant': self.variant,
            'block_size': self.block_size,
            'byteorder': self.byteorder,
            'isize': self.isize,
            'fsize': self.fsize,
            'naddr': self.naddr,
            'direct_blocks': self.laddr,
            'volume_label': geometry.get('volume_label'),
            'filesystem_name': geometry.get('filesystem_name'),
            'pack_name': geometry.get('pack_name'),
            'clean': geometry.get('clean'),
            'tfree': geometry.get('tfree'),
            'tinode': geometry.get('tinode'),
            'time': geometry.get('time'),
            'interleave_m': geometry.get('interleave_m'),
            'interleave_n': geometry.get('interleave_n'),
            'superblock_source': self.superblock_source,
            'superblock_offset': self.superblock_offset,
        }
        self._superblock_geometry = geometry
        self.superblock_header = None
        if self.superblock_offset is not None:
            position = stream.tell()
            try:
                stream.seek(self.superblock_offset)
                header = stream.read(SUPERBLOCK_SIZE)
                if len(header) == SUPERBLOCK_SIZE:
                    self.superblock_header = header
            finally:
                stream.seek(position)

    def _read_at(self, offset: int, length: int, *, allow_damage: bool = False) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.fs_size:
            raise ValueError('System V filesystem reference is outside the filesystem extent')
        if (not allow_damage and self.damage_map
                and self.damage_map.has_damage_in(offset, length)):
            raise ValueError('System V byte range intersects unreadable data')
        available = max(0, min(length, self.image_size - offset))
        if available:
            self.stream.seek(offset)
        data = self.stream.read(available)
        if len(data) != available:
            raise ValueError('System V filesystem is truncated')
        if available != length:
            if not allow_damage:
                raise ValueError('System V filesystem is truncated')
            data = data.ljust(length, b'\0')
        if allow_damage and self.damage_map is not None:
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
        """Yield readable inode slots in bounded chunks."""
        number = 1
        while number <= self.max_inodes:
            count = min(1024, self.max_inodes - number + 1)
            offset = self.inode_table_offset + (number - 1) * INODE_SIZE
            length = count * INODE_SIZE
            raw = self._read_at(offset, length, allow_damage=True)
            unreadable = set()
            if self.damage_map:
                for start, end in self.damage_map.ranges_for(offset, length):
                    first = (start - offset) // INODE_SIZE
                    last = (end - 1 - offset) // INODE_SIZE
                    unreadable.update(range(first, last + 1))
            for index in range(count):
                if index in unreadable:
                    continue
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
        return _read_u32(self._read_at(offset, 4), 0, self.byteorder)

    def _logical_block(self, inode: dict, logical: int) -> int:
        ptrs = inode['ptrs']
        laddr = self.laddr
        if logical < laddr:
            return ptrs[logical]
        index = logical - laddr
        single = ptrs[laddr] if laddr < len(ptrs) else 0
        if index < self.pointers_per_block:
            return self._indirect_entry(single, index)
        index -= self.pointers_per_block
        double = ptrs[laddr + 1] if laddr + 1 < len(ptrs) else 0
        if index < self.pointers_per_block ** 2:
            first, second = divmod(index, self.pointers_per_block)
            return self._indirect_entry(self._indirect_entry(double, first), second)
        index -= self.pointers_per_block ** 2
        if index >= self.pointers_per_block ** 3:
            return 0
        triple = ptrs[laddr + 2] if laddr + 2 < len(ptrs) else 0
        first, remainder = divmod(index, self.pointers_per_block ** 2)
        second, third = divmod(remainder, self.pointers_per_block)
        return self._indirect_entry(
            self._indirect_entry(self._indirect_entry(triple, first), second), third)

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
        for data, damaged_ranges in self._iter_file_blocks_salvage(inode):
            yield data, bool(damaged_ranges)

    def iter_directory_blocks_salvage(self, inode: dict):
        """Yield directory spans, excluding only records that overlap damage."""
        for data, damaged_ranges in self._iter_file_blocks_salvage(inode, allow_holes=False):
            cursor = 0
            for start, end in damaged_ranges:
                first = start // DIRECTORY_ENTRY_SIZE * DIRECTORY_ENTRY_SIZE
                stop = (end + DIRECTORY_ENTRY_SIZE - 1) // DIRECTORY_ENTRY_SIZE * DIRECTORY_ENTRY_SIZE
                if cursor < first:
                    yield data[cursor:first], False
                if cursor < stop:
                    yield data[max(cursor, first):stop], True
                    cursor = stop
            if cursor < len(data):
                yield data[cursor:], False

    def _iter_file_blocks_salvage(self, inode: dict, *, allow_holes: bool = True):
        """Yield each block with its damaged byte ranges relative to the block."""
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
            if block is None or (not allow_holes and block == 0):
                yield self._damaged_block_bytes(count), [(0, count)]
            elif block == 0:
                yield bytes(count), []
            elif not self.isize <= block < self.fsize:
                yield self._damaged_block_bytes(count), [(0, count)]
            else:
                offset = block * self.block_size
                try:
                    data = self._read_at(offset, count, allow_damage=True)
                except ValueError:
                    yield self._damaged_block_bytes(count), [(0, count)]
                else:
                    ranges = self.damage_map.ranges_for(offset, count) if self.damage_map else []
                    yield data, [(start - offset, end - offset) for start, end in ranges]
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


def validate_volume_integrity(volume) -> dict:
    """Read-only fsck-style audit of block ownership, links and connectivity.

    Returns a JSON-serialisable report; extraction does not fail on findings.
    Also collects surviving deleted directory names (inode field zeroed while
    the 14-byte name remains).
    """
    max_inodes = volume.max_inodes
    issues: list[str] = []
    error_count = 0
    link_mismatches = 0
    dangling_entries = 0
    invalid_modes = 0

    def add_issue(message: str) -> None:
        nonlocal error_count
        error_count += 1
        if len(issues) < 500:
            issues.append(message)

    block_audit = getattr(volume, 'flavor', None) != 'dump'
    use = (bytearray(volume.fsize)
           if block_audit and volume.fsize <= 50_000_000 else None)
    if block_audit and use is None:
        add_issue(f'filesystem too large for block audit ({volume.fsize} blocks)')
    audited_indirect: set[tuple[int, int]] = set()

    def mark_used(block: int, owner: int, label: str) -> None:
        if block == 0 or use is None:
            return
        if block < volume.isize or block >= volume.fsize:
            add_issue(f'inode {owner} {label} block {block} out of range')
            return
        if use[block] & 0x7f:
            add_issue(f'inode {owner} references already-used block {block}')
        use[block] = min(0x7f, (use[block] & 0x7f) + 1) | (use[block] & 0x80)

    def mark_indirect(block: int, level: int, owner: int, active: set[int]) -> None:
        if block == 0:
            return
        mark_used(block, owner, f'indirect level {level}')
        if use is None or block < volume.isize or block >= volume.fsize:
            return
        if block in active:
            add_issue(f'inode {owner} indirect block cycle at {block}')
            return
        key = (block, level)
        if key in audited_indirect:
            return
        try:
            data = volume._read_at(block * volume.block_size, volume.block_size)
        except (OSError, ValueError) as exc:
            add_issue(f'inode {owner} unreadable indirect block {block}: {exc}')
            return
        audited_indirect.add(key)
        active.add(block)
        for index in range(volume.pointers_per_block):
            child = _read_u32(data, index * 4, volume.byteorder)
            if not child:
                continue
            if level <= 1:
                mark_used(child, owner, f'indirect data (slot {index})')
            else:
                mark_indirect(child, level - 1, owner, active)
        active.discard(block)

    inodes: dict[int, dict] = {}
    alloc = bytearray(max_inodes + 1)
    isdir = bytearray(max_inodes + 1)
    dnlink = [0] * (max_inodes + 1)
    linkcnt = [0] * (max_inodes + 1)
    dir_entries: dict[int, list[tuple[int, bytes]]] = {}
    deleted_names: list[dict] = []
    file_count = 0

    try:
        for inode in volume.iter_inodes():
            number = inode['number']
            if number < 1 or number > max_inodes or inode['mode'] == 0:
                continue
            inodes[number] = inode
            alloc[number] = 1
            dnlink[number] = inode['nlink']
            file_count += 1
            file_type = stat.S_IFMT(inode['mode'])
            if file_type not in _TYPES:
                invalid_modes += 1
                add_issue(f'inode {number} has invalid mode {oct(inode["mode"])}')
                continue
            if file_type == stat.S_IFDIR:
                isdir[number] = 1
            if use is None or file_type not in (
                    stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                continue
            ptrs = inode['ptrs']
            for index in range(min(volume.laddr, len(ptrs))):
                mark_used(ptrs[index], number, 'direct')
            for level, slot in ((1, volume.laddr), (2, volume.laddr + 1),
                                (3, volume.laddr + 2)):
                if slot < volume.naddr and slot < len(ptrs):
                    mark_indirect(ptrs[slot], level, number, set())
    except (OSError, ValueError) as exc:
        add_issue(f'inode table audit failed: {exc}')

    directory_budget = getattr(volume, 'salvage_byte_budget', None)
    for number in [index for index in range(1, max_inodes + 1) if isdir[index]]:
        inode = inodes[number]
        size = inode['size']
        if size <= 0 or size % DIRECTORY_ENTRY_SIZE:
            add_issue(f'directory inode {number} has invalid size {size}')
            continue
        if directory_budget is not None:
            if size > directory_budget:
                add_issue(f'directory inode {number} exceeds the directory audit byte budget')
                continue
            directory_budget -= size
        entries: list[tuple[int, bytes]] = []
        dir_entries[number] = entries
        try:
            for chunk, damaged in volume.iter_directory_blocks_salvage(inode):
                if damaged:
                    add_issue(f'directory inode {number} has an unreadable data span')
                    continue
                for offset in range(0, len(chunk), DIRECTORY_ENTRY_SIZE):
                    raw = chunk[offset:offset + DIRECTORY_ENTRY_SIZE]
                    child = _read_u16(raw, 0, volume.byteorder)
                    name = raw[2:2 + DIRECTORY_NAME_SIZE].split(b'\0', 1)[0]
                    if child == 0:
                        if (name and len(deleted_names) < 200
                                and all(0x20 <= byte < 0x7f or byte >= 0x80
                                        for byte in name)):
                            deleted_names.append({
                                'directory_inode': number,
                                'name': display_bytes(name),
                                'name_hex': name.hex(),
                            })
                        continue
                    if not name or b'/' in name:
                        add_issue(f'directory inode {number} has invalid entry name')
                        continue
                    if child > max_inodes:
                        add_issue(
                            f'directory inode {number} entry {name!r} '
                            f'points to out-of-range inode {child}')
                        continue
                    entries.append((child, name))
                    linkcnt[child] += 1
                    if not alloc[child]:
                        dangling_entries += 1
                        add_issue(
                            f'directory inode {number} entry {name!r} '
                            f'points to unallocated inode {child} (dangling)')
                    if name == b'.' and child != number:
                        add_issue(
                            f'directory inode {number} "." points to {child}, not itself')
        except (OSError, ValueError) as exc:
            add_issue(f'directory inode {number} unreadable: {exc}')

    for number in range(1, max_inodes + 1):
        if linkcnt[number] == dnlink[number]:
            continue
        if not alloc[number] and linkcnt[number] == 0:
            continue
        link_mismatches += 1
        if dnlink[number] == 0:
            add_issue(
                f'inode {number} is free but {linkcnt[number]} directory '
                'entries reference it')
        else:
            add_issue(
                f'inode {number} di_nlink={dnlink[number]} but '
                f'{linkcnt[number]} directory entries reference it')

    reached = bytearray(max_inodes + 1)

    def mark_reached(number: int) -> None:
        if (number < 1 or number > max_inodes or reached[number]
                or not alloc[number]):
            return
        reached[number] = 1
        if not isdir[number]:
            return
        for child, _name in dir_entries.get(number, ()):
            mark_reached(child)

    if alloc[2] if max_inodes >= 2 else False:
        mark_reached(2)
    else:
        add_issue('root inode 2 is not allocated')
    if max_inodes >= 1:
        reached[1] = 1  # bad-block list is legitimately unlinked
    orphan_inodes = [
        number for number in range(1, max_inodes + 1)
        if alloc[number] and not reached[number]
    ]
    for number in orphan_inodes[:200]:
        kind = 'dir' if isdir[number] else 'file'
        add_issue(
            f'inode {number} ({kind}) allocated but unreachable from root (orphan)')

    used_blocks = free_blocks = lost_blocks = both_blocks = None
    if use is not None and volume.superblock_header is not None:
        header = volume.superblock_header
        byteorder = volume.byteorder
        nfree = _read_u16(header, 6, byteorder)
        if nfree > 50:
            add_issue(f'free list count {nfree} exceeds cache size')
            nfree = 50
        free = [_read_u32(header, 8 + index * 4, byteorder)
                for index in range(50)]
        steps = 0
        while True:
            if nfree <= 0:
                add_issue('free list count underflow')
                break
            nfree -= 1
            block = free[nfree]
            if block == 0:
                break
            if block < volume.isize or block >= volume.fsize:
                add_issue(f'free block {block} out of range')
                continue
            if use[block] & 0x7f:
                add_issue(f'block {block} free AND used')
            if use[block] & 0x80:
                add_issue(f'free list loops (block {block} seen twice)')
                break
            use[block] |= 0x80
            steps += 1
            if steps > volume.fsize:
                add_issue('free list does not terminate')
                break
            if nfree <= 0:
                try:
                    fb = volume._read_at(block * volume.block_size,
                                         volume.block_size)
                except (OSError, ValueError) as exc:
                    add_issue(f'unreadable free-list block {block}: {exc}')
                    break
                nfree = _read_u16(fb, 0, byteorder)
                if nfree > 50:
                    add_issue(f'free-list block {block} count {nfree} exceeds cache size')
                    nfree = 50
                free = [_read_u32(fb, 2 + index * 4, byteorder)
                        for index in range(50)]
        used_blocks = free_blocks = lost_blocks = both_blocks = 0
        for block in range(volume.isize, volume.fsize):
            used = bool(use[block] & 0x7f)
            is_free = bool(use[block] & 0x80)
            if used:
                used_blocks += 1
            if is_free:
                free_blocks += 1
            if used and is_free:
                both_blocks += 1
            if not used and not is_free:
                lost_blocks += 1
        if lost_blocks:
            add_issue(f'{lost_blocks} data blocks neither used nor free')
        if both_blocks:
            add_issue(f'{both_blocks} data blocks both used and free')
        tfree = volume.superblock_metadata.get('tfree')
        if tfree is not None and free_blocks != tfree:
            add_issue(
                f'counted free blocks {free_blocks} != superblock tfree {tfree}')

    return {
        'ok': error_count == 0,
        'issue_count': error_count,
        'issues': issues,
        'files': file_count,
        'used_blocks': used_blocks,
        'free_blocks': free_blocks,
        'lost_blocks': lost_blocks,
        'both_blocks': both_blocks,
        'orphaned_inodes': len(orphan_inodes),
        'orphan_inodes': orphan_inodes[:200],
        'link_mismatches': link_mismatches,
        'dangling_entries': dangling_entries,
        'invalid_modes': invalid_modes,
        'deleted_names': deleted_names,
        'superblock_tfree': volume.superblock_metadata.get('tfree'),
        'superblock_tinode': volume.superblock_metadata.get('tinode'),
    }


def _open_primary_volume(stream, image_size: int) -> _SysVVolume:
    """Open a SysV-magic image, or a magic-less V7/2.xBSD primary superblock."""
    try:
        return _SysVVolume(stream, image_size)
    except ValueError as sysv_error:
        block1_geometry, _status = probe_sysv_block1(stream, image_size)
        if block1_geometry is not None:
            return _SysVVolume(stream, image_size, geometry=block1_geometry)
        geometry = detect_v7_superblock(stream, image_size)
        if geometry is None:
            raise sysv_error
        return _SysVVolume(stream, image_size, geometry=geometry)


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
    v7_geometry = detect_v7_superblock(stream, image_size)
    if v7_geometry is not None:
        try:
            return _SysVVolume(stream, image_size, geometry=v7_geometry,
                               damage_map=damage_map, damaged_fill=damaged_fill)
        except ValueError:
            pass
    geometry = infer_sysv_geometry(stream, image_size)
    return _SysVVolume(stream, image_size, geometry=geometry,
                       damage_map=damage_map, damaged_fill=damaged_fill)


def _salvage_extract(stream, image_size: int, published: Path, *,
                     damage_map: DdrescueMap | None = None,
                     damaged_fill: bytes = DAMAGED_FILL_PATTERN,
                     clipped_geometry: dict | None = None) -> tuple[list[dict], dict]:
    """Carve readable metadata from a damaged System V filesystem.

    Traversal starts at the root when its directory block survives.  Directories
    and files whose names were lost with a damaged parent block are recovered
    from the inode table under ``lost+found/inode_<n>``.  Files with damaged
    data blocks keep their known path under ``lost+found/<original path>``.
    """
    if clipped_geometry:
        volume = _SysVVolume(stream, image_size, geometry=clipped_geometry,
                             damage_map=damage_map, damaged_fill=damaged_fill,
                             allow_truncated=True)
    else:
        volume = _open_salvage_volume(
            stream, image_size, damage_map=damage_map, damaged_fill=damaged_fill)
    files, recovery = _salvage_extract_volume(volume, published)
    if volume.truncated_bytes:
        recovery['truncated_bytes'] = volume.truncated_bytes
    recovery['superblock'] = volume.superblock_metadata
    recovery['integrity'] = validate_volume_integrity(volume)
    return files, recovery


def _salvage_extract_volume(volume, published: Path) -> tuple[list[dict], dict]:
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
            if inode['number'] in getattr(volume, 'oversized_inodes', ()):
                warn(f'inode {inode["number"]} is excluded by the logical size budget')
                continue
        inodes[inode['number']] = inode

    directory_cache: dict[int, list[tuple[int, bytes]]] = {}
    directory_budget = output_budget = getattr(volume, 'salvage_byte_budget', None)

    def directory_entries(number: int) -> list[tuple[int, bytes]]:
        nonlocal directory_budget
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
        if directory_budget is not None:
            if size > directory_budget:
                warn(f'directory inode {number} exceeds the directory salvage byte budget')
                return entries
            directory_budget -= size
        for chunk, damaged in volume.iter_directory_blocks_salvage(inode):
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
            if len(entries) >= MAX_ENTRIES:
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
        nonlocal output_budget
        inode = inodes.get(number)
        if inode is None:
            warn(f'inode {number} is no longer usable')
            return False
        entry_type = _TYPES.get(stat.S_IFMT(inode['mode']))
        if entry_type is None:
            warn(f'inode {number} has an unsupported type')
            return False
        if entry_type == 'regular' and output_budget is not None and inode['size'] > output_budget:
            warn(f'inode {number} exceeds the salvage output byte budget')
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
                if output_budget is not None:
                    output_budget -= inode['size']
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


# 2.9BSD dump(8) tape format (dumprestor.h), flat or SIMH .tap framed.
DUMP_MAGIC = 60011
DUMP_CHECKSUM = 84446
TS_TAPE, TS_INODE, TS_BITS, TS_ADDR, TS_END, TS_CLRI = 1, 2, 3, 4, 5, 6
C_TYPE, C_DATE, C_DDATE, C_VOLUME = 0, 2, 6, 10
C_INUM, C_MAGIC, C_CHECKSUM, C_DINODE = 16, 18, 20, 22
C_COUNT, C_ADDR = 86, 88
D_MODE, D_NLINK, D_UID, D_GID, D_SIZE = 22, 24, 26, 28, 30
D_ADDR, D_ATIME, D_MTIME, D_CTIME = 34, 74, 78, 82
# A dump tape carries no filesystem-size field.  Bound declared inode sizes by
# the actual data records on the tape (with a small floor for sparse files) so
# a tiny hostile tape cannot make extraction expand gigabytes of zero holes.
DUMP_MIN_FILESYSTEM_BYTES = 16 * 1024 * 1024


def _dump_header_valid(record: bytes, block_size: int, byteorder: str) -> bool:
    if len(record) < block_size:
        return False
    if _read_u16(record, C_MAGIC, byteorder) != DUMP_MAGIC:
        return False
    if _read_u16(record, C_TYPE, byteorder) not in (
            TS_TAPE, TS_INODE, TS_BITS, TS_ADDR, TS_END, TS_CLRI):
        return False
    total = 0
    for index in range(block_size // 2):
        total += _read_u16(record, index * 2, byteorder)
    return (total & 0xffff) == (DUMP_CHECKSUM & 0xffff)


def sniff_sysv_dump(path: Path) -> dict | None:
    """Identify a flat or SIMH .tap 2.9BSD dump tape (bounded prefix read)."""
    try:
        with path.open('rb') as stream:
            head = stream.read(8192)
    except OSError:
        return None
    if len(head) < 512:
        return None
    for block_size in (512, 1024, 2048):
        if len(head) < 2 * block_size:
            continue
        for byteorder in ('pdp11', 'little', 'big'):
            if (_dump_header_valid(head[:block_size], block_size, byteorder)
                    and _dump_header_valid(
                        head[block_size:2 * block_size], block_size, byteorder)):
                return {
                    'container': 'flat', 'block_size': block_size,
                    'byteorder': byteorder, 'record_size': block_size,
                }
    if len(head) < 8:
        return None
    length = int.from_bytes(head[:4], 'little')
    if not 0 < length <= 64 * 1024 * 1024:
        return None
    for block_size in (512, 1024, 2048):
        if (length < 2 * block_size or length % block_size
                or len(head) < 4 + 2 * block_size):
            continue
        trailer_position = 4 + length
        if trailer_position + 4 <= len(head):
            trailer = int.from_bytes(head[trailer_position:trailer_position + 4], 'little')
            if trailer != length:
                continue
        for byteorder in ('pdp11', 'little', 'big'):
            if (_dump_header_valid(head[4:4 + block_size], block_size, byteorder)
                    and _dump_header_valid(
                        head[4 + block_size:4 + 2 * block_size],
                        block_size, byteorder)):
                return {
                    'container': 'simh-tap', 'block_size': block_size,
                    'byteorder': byteorder, 'record_size': block_size,
                }
    return None


class _DumpRecordReader:
    """Yield fixed-size logical dump records from flat or SIMH .tap streams."""

    def __init__(self, stream, info: dict):
        self.stream = stream
        self.block_size = int(info['block_size'])
        self.tap = info['container'] == 'simh-tap'
        self._buffer = b''
        self._offset = 0

    def _fill_tap_record(self) -> bool:
        while True:
            length_bytes = self.stream.read(4)
            if len(length_bytes) < 4:
                return False
            length = int.from_bytes(length_bytes, 'little')
            if length == 0:
                return False
            if length > 64 * 1024 * 1024 or length % self.block_size:
                raise ValueError('Invalid SIMH .tap record length')
            data = self.stream.read(length)
            if len(data) != length:
                raise ValueError('Truncated SIMH .tap record')
            trailer = self.stream.read(4)
            if len(trailer) < 4 or int.from_bytes(trailer, 'little') != length:
                raise ValueError('SIMH .tap record length trailer mismatch')
            self._buffer = data
            self._offset = 0
            return True

    def next_record(self) -> bytes | None:
        if self.tap:
            if self._offset >= len(self._buffer):
                if not self._fill_tap_record():
                    return None
            if self._offset + self.block_size > len(self._buffer):
                raise ValueError('SIMH .tap record not a multiple of the block size')
            record = self._buffer[self._offset:self._offset + self.block_size]
            self._offset += self.block_size
            return record
        record = self.stream.read(self.block_size)
        if len(record) < self.block_size:
            return None
        return record


def _read_dump_header(reader: _DumpRecordReader, block_size: int,
                      byteorder: str) -> bytes | None:
    record = reader.next_record()
    if record is None:
        return None
    if _read_u16(record, C_MAGIC, byteorder) != DUMP_MAGIC:
        raise ValueError('Dump tape record has bad magic')
    if not _dump_header_valid(record, block_size, byteorder):
        raise ValueError('Dump tape record checksum mismatch')
    return record


def _consume_dump_blocks(reader: _DumpRecordReader, header: bytes, nblk: int,
                         block_size: int, byteorder: str, scratch) -> tuple[list, bytes | None]:
    offsets: list[int | None] = []
    current = header
    block = 0
    max_flags = block_size - C_ADDR
    while True:
        count = _read_u16(current, C_COUNT, byteorder)
        if count > max_flags:
            count = max_flags
        for index in range(count):
            if block >= nblk:
                break
            if current[C_ADDR + index]:
                record = reader.next_record()
                if record is None:
                    raise ValueError('Dump tape truncated inside file data')
                offset = scratch.tell()
                scratch.write(record)
                offsets.append(offset)
            else:
                offsets.append(None)
            block += 1
        if block >= nblk:
            # Skip any trailing TS_ADDR continuation blocks (with their data).
            while True:
                next_header = _read_dump_header(reader, block_size, byteorder)
                if next_header is None:
                    return offsets, None
                if _read_u16(next_header, C_TYPE, byteorder) != TS_ADDR:
                    return offsets, next_header
                trailing_count = min(_read_u16(next_header, C_COUNT, byteorder), max_flags)
                for index in range(trailing_count):
                    if next_header[C_ADDR + index]:
                        if reader.next_record() is None:
                            raise ValueError('Dump tape truncated inside trailing data')
        else:
            next_header = _read_dump_header(reader, block_size, byteorder)
            if next_header is None:
                return offsets, None
            if _read_u16(next_header, C_TYPE, byteorder) != TS_ADDR:
                return offsets, next_header
            current = next_header


class _DumpVolume:
    """Filesystem-like view over the inodes restored from a dump tape."""

    def __init__(self, scratch_stream, inodes: dict[int, dict], info: dict):
        self.stream = scratch_stream
        self.inodes = inodes
        self.block_size = int(info['block_size'])
        self.byteorder = info['byteorder']
        self.inodes_per_block = self.block_size // INODE_SIZE
        self.pointers_per_block = self.block_size // 4
        self.variant = 'dump'
        self.flavor = 'dump'
        self.naddr = 13
        self.laddr = 10
        self.max_inodes = max(inodes, default=0)
        current = scratch_stream.tell()
        scratch_stream.seek(0, 2)
        data_bytes = scratch_stream.tell()
        scratch_stream.seek(current)
        self.data_bytes = data_bytes
        self.fs_size = max(self.block_size, data_bytes, DUMP_MIN_FILESYSTEM_BYTES)
        self.fsize = max(1, (self.fs_size + self.block_size - 1) // self.block_size)
        self.oversized_inodes: set[int] = set()
        candidates = []
        for number, inode in sorted(inodes.items()):
            if stat.S_IFMT(inode['mode']) not in (
                    stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                continue
            size = max(0, inode['size'])
            if size > self.fs_size:
                self.oversized_inodes.add(number)
            else:
                candidates.append((number, size))
        # Keep the root directory first, then the smallest inodes, so the
        # cumulative declared size of accepted inodes stays within the bound.
        candidates.sort(key=lambda item: (item[0] != 2, item[1], item[0]))
        used = 0
        for number, size in candidates:
            if used + size > self.fs_size:
                self.oversized_inodes.add(number)
            else:
                used += size
        self.superblock_offset = None
        self.superblock_source = 'dump'
        self.superblock_header = None
        self.volume_label = None
        self.layout_details = {
            'variant': 'dump', 'flavor': 'dump',
            'block_size': self.block_size, 'byteorder': self.byteorder,
            'container': info.get('container'),
        }
        self.superblock_metadata = {
            'flavor': 'dump', 'variant': 'dump',
            'block_size': self.block_size, 'byteorder': self.byteorder,
            'volume_label': None, 'superblock_source': 'dump',
        }
        self.dump_info = info

    def inode(self, number: int) -> dict:
        inode = self.inodes.get(number)
        if inode is None:
            raise ValueError('System V inode number is out of range')
        return inode

    def iter_inodes(self):
        for number in sorted(self.inodes):
            yield self.inodes[number]

    def iter_file_blocks(self, inode: dict, *, allow_holes: bool = True):
        size = inode['size']
        if size > self.fs_size:
            raise ValueError('System V file size exceeds filesystem extent')
        if inode.get('number') in getattr(self, 'oversized_inodes', ()):
            raise ValueError('Dump tape logical content exceeds tape data extent')
        offsets = inode.get('block_offsets', [])
        remaining, logical = size, 0
        while remaining > 0:
            count = min(self.block_size, remaining)
            offset = offsets[logical] if logical < len(offsets) else None
            if offset is None:
                if not allow_holes:
                    raise ValueError('System V file has a missing data block')
                yield bytes(count)
            else:
                self.stream.seek(offset)
                data = self.stream.read(count)
                if len(data) != count:
                    raise ValueError('Dump tape file data is truncated')
                yield data
            remaining -= count
            logical += 1

    def iter_file_blocks_salvage(self, inode: dict, *, allow_holes: bool = True):
        size = inode['size']
        if size > self.fs_size:
            raise ValueError('System V file size exceeds filesystem extent')
        if inode.get('number') in getattr(self, 'oversized_inodes', ()):
            raise ValueError('Dump tape logical content exceeds tape data extent')
        offsets = inode.get('block_offsets', [])
        remaining, logical = size, 0
        while remaining > 0:
            count = min(self.block_size, remaining)
            offset = offsets[logical] if logical < len(offsets) else None
            if offset is None:
                yield bytes(count), not allow_holes
            else:
                try:
                    self.stream.seek(offset)
                    data = self.stream.read(count)
                    if len(data) != count:
                        raise ValueError('truncated')
                    yield data, False
                except (OSError, ValueError):
                    yield bytes(count), True
            remaining -= count
            logical += 1

    # The tape reader only has damage information at whole-block granularity.
    def iter_directory_blocks_salvage(self, inode: dict):
        yield from self.iter_file_blocks_salvage(inode, allow_holes=False)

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


def _load_dump_volume(stream, info: dict, scratch) -> _DumpVolume:
    """Parse a 2.9BSD dump tape into a random-access scratch-backed volume."""
    block_size = int(info['block_size'])
    byteorder = info['byteorder']
    reader = _DumpRecordReader(stream, info)
    header = _read_dump_header(reader, block_size, byteorder)
    if header is None:
        raise ValueError('Dump tape is empty or unreadable')
    if _read_u16(header, C_TYPE, byteorder) != TS_TAPE:
        raise ValueError('Dump tape does not start with a TS_TAPE record')
    inodes: dict[int, dict] = {}
    while header is not None:
        record_type = _read_u16(header, C_TYPE, byteorder)
        if record_type == TS_END:
            break
        if record_type != TS_INODE:
            count = _read_u16(header, C_COUNT, byteorder)
            for _ in range(count):
                if reader.next_record() is None:
                    raise ValueError('Dump tape truncated inside a map record')
            header = _read_dump_header(reader, block_size, byteorder)
            continue
        number = _read_u16(header, C_INUM, byteorder)
        raw_size = _read_u32(header, D_SIZE, byteorder)
        size = raw_size if raw_size < 0x80000000 else raw_size - 0x100000000
        if size < 0:
            raise ValueError(f'Dump inode {number} has a negative size')
        mode = _read_u16(header, D_MODE, byteorder)
        nlink = _read_u16(header, D_NLINK, byteorder)
        uid = _read_u16(header, D_UID, byteorder)
        gid = _read_u16(header, D_GID, byteorder)
        atime = _read_u32(header, D_ATIME, byteorder)
        mtime = _read_u32(header, D_MTIME, byteorder)
        ctime = _read_u32(header, D_CTIME, byteorder)
        ptrs = [0] * 13
        file_type = stat.S_IFMT(mode)
        if file_type in (stat.S_IFBLK, stat.S_IFCHR):
            ptrs[0] = _read_ptr(header, D_ADDR, byteorder)
        nblk = (size + block_size - 1) // block_size if size else 0
        offsets, header = _consume_dump_blocks(
            reader, header, nblk, block_size, byteorder, scratch)
        inodes[number] = {
            'number': number,
            'mode': mode,
            'nlink': nlink,
            'uid': uid,
            'gid': gid,
            'size': size,
            'ptrs': ptrs,
            'atime': atime,
            'mtime': mtime,
            'ctime': ctime,
            'block_offsets': offsets,
        }
    if not inodes:
        raise ValueError('Dump tape contains no inode records')
    return _DumpVolume(scratch, inodes, info)


def _extract_strict_volume(volume, published: Path) -> list[dict]:
    """Extract a healthy filesystem strictly; raise on any inconsistency."""
    files: list[dict] = []
    seen: set[str] = set()
    storage_names: dict[str, bytes] = {}
    visited_directories: set[int] = set()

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

    root = volume.inode(2)
    if stat.S_IFMT(root['mode']) != stat.S_IFDIR:
        raise ValueError('System V root inode 2 is not a directory')
    if root['size'] < 32 or root['size'] % DIRECTORY_ENTRY_SIZE:
        raise ValueError('System V root directory is empty or invalid')
    walk(2, (), True)
    return files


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

            with image.open('rb') as stream:
                image_size = image.stat().st_size
                dump_info = sniff_sysv_dump(image)
                if dump_info is not None:
                    result['dump'] = dump_info
                    dump_data = Path(scratch) / 'dump-data.bin'
                    with dump_data.open('w+b') as dump_stream:
                        volume = _load_dump_volume(stream, dump_info, dump_stream)
                        result['layout'] = volume.layout_details
                        try:
                            files = _extract_strict_volume(volume, published)
                        except ValueError as strict_error:
                            if not salvage:
                                raise
                            shutil.rmtree(published)
                            published.mkdir()
                            try:
                                files, recovery = _salvage_extract_volume(volume, published)
                            except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                                raise ValueError(
                                    f'{strict_error} (salvage recovery failed: {exc})') from strict_error
                            recovery['superblock'] = volume.superblock_metadata
                            recovery['integrity'] = validate_volume_integrity(volume)
                            result['recovery'] = recovery
                            result['integrity'] = recovery['integrity']
                        else:
                            result['integrity'] = validate_volume_integrity(volume)
                        result['superblock'] = volume.superblock_metadata
                        result['volume_label'] = volume.volume_label
                else:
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
                    clipped_geometry = truncated_torch_geometry(
                        stream, image_size, (map_geometry or {}).get('declared_torch_size'),
                        damage_map=damage_map)
                    try:
                        if clipped_geometry:
                            raise ValueError('Clipped Torch System V filesystem requires salvage')
                        if damage_map is not None and damage_map.has_damage:
                            raise ValueError(
                                'ddrescue map marks damaged sectors in the filesystem')
                        volume = _open_primary_volume(stream, image_size)
                        result['layout'] = volume.layout_details
                        files = _extract_strict_volume(volume, published)
                        result['superblock'] = volume.superblock_metadata
                        result['volume_label'] = volume.volume_label
                        result['integrity'] = validate_volume_integrity(volume)
                    except ValueError as strict_error:
                        if not salvage:
                            raise
                        shutil.rmtree(published)
                        published.mkdir()
                        try:
                            files, recovery = _salvage_extract(
                                stream, image_size, published,
                                damage_map=damage_map, damaged_fill=fill,
                                clipped_geometry=clipped_geometry)
                        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                            raise ValueError(
                                f'{strict_error} (salvage recovery failed: {exc})') from strict_error
                        if map_info is not None:
                            recovery['ddrescue_map'] = map_info
                        result['recovery'] = recovery
                        if recovery.get('superblock') is not None:
                            result['superblock'] = recovery['superblock']
                            result['volume_label'] = recovery['superblock'].get('volume_label')
                        if recovery.get('integrity') is not None:
                            result['integrity'] = recovery['integrity']

            for child in published.iterdir():
                shutil.move(str(child), output_dir / child.name)
            result.update(success=True, files=files)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        if owns_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        result['error'] = str(exc)
    return result


# vim: ts=4 sw=4 et
