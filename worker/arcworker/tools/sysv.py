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

BLOCK_SIZE = 1024
SUPERBLOCK_OFFSET = 0x200
SUPERBLOCK_SIZE = 512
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

_TYPES = {stat.S_IFREG: 'regular', stat.S_IFDIR: 'directory', stat.S_IFLNK: 'symlink',
          stat.S_IFBLK: 'block', stat.S_IFCHR: 'character', stat.S_IFIFO: 'fifo',
          stat.S_IFSOCK: 'socket'}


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


class _SysVVolume:
    """Bounded random-access reader for one System V filesystem image."""

    def __init__(self, stream, image_size: int):
        self.stream = stream
        self.image_size = image_size
        self._inode_cache: dict[int, dict] = {}
        stream.seek(SUPERBLOCK_OFFSET)
        header = stream.read(SUPERBLOCK_SIZE)
        if len(header) != SUPERBLOCK_SIZE:
            raise ValueError('System V image is too small for a superblock')
        if header[0x1f8:0x1fc] != bytes.fromhex('fd187e20'):
            raise ValueError('Not a System V filesystem')
        if int.from_bytes(header[0x1fc:0x200], 'big') != 2:
            raise ValueError('Unsupported System V filesystem version')
        self.isize = int.from_bytes(header[0:2], 'big')
        self.fsize = int.from_bytes(header[2:6], 'big')
        if not (3 <= self.isize < self.fsize):
            raise ValueError('Invalid System V filesystem geometry')
        self.fs_size = self.fsize * BLOCK_SIZE
        if self.fs_size < 16384:
            raise ValueError('System V filesystem extent is too small')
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
        raw = self._read_at(offset, INODE_SIZE)
        inode = {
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
        self._inode_cache[number] = inode
        return inode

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


def extract_sysv(image: Path, output_dir: Path) -> dict:
    """Extract a System V (Torch Unix) slice; leave no partial tree on failure."""
    result = {'success': False, 'tool': 'sysv_extract'}
    owns_output = False
    try:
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
                volume = _SysVVolume(stream, image.stat().st_size)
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

            for child in published.iterdir():
                shutil.move(str(child), output_dir / child.name)
            result.update(success=True, files=files)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        if owns_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        result['error'] = str(exc)
    return result


# vim: ts=4 sw=4 et
