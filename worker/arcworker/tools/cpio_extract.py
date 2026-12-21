"""Read-only CPIO archive extraction, including Unix compress (.Z) streams.

Supports old ASCII (070707), binary (070707, both byte orders) and new ASCII
(070701/070702) CPIO headers.  Only regular files and directories are
materialised; symlinks and special files are skipped, matching the TAR
extractor's safety policy.
"""

from __future__ import annotations
import os
import shutil
import sys
from pathlib import Path

try:
    from .tar_extract import validate_entry_path
except ImportError:  # executed as a standalone script
    from tar_extract import validate_entry_path

_CHUNK = 65536
_MAX_ENTRIES = 100000
_MAX_PATH_LENGTH = 1000
_MAX_NAME_SIZE = 4096
_MAX_FILE_SIZE = 4 * 1024 * 1024 * 1024
_S_IFMT = 0o170000
_S_IFDIR = 0o040000
_S_IFREG = 0o100000


class CPIOError(ValueError):
    pass


_ASCII_OLD = b'070707'
_ASCII_NEW = (b'070701', b'070702')
_BINARY_MAGIC = (b'\xc7\x71', b'\x71\xc7')
_ASCII_OLD_HEADER_SIZE = 76
_ASCII_NEW_HEADER_SIZE = 110
_BINARY_HEADER_SIZE = 26
_KNOWN_FILE_TYPES = frozenset({
    0o010000,  # FIFO
    0o020000,  # character device
    0o040000,  # directory
    0o060000,  # block device
    0o100000,  # regular
    0o120000,  # symlink
    0o140000,  # socket
})


def _parse_header_fields(header: bytes, magic: bytes) -> dict:
    """Parse the numeric fields of one fixed-size CPIO header."""
    if magic == _ASCII_OLD:
        if len(header) != _ASCII_OLD_HEADER_SIZE or header[:6] != magic:
            raise CPIOError('Out-of-phase old ASCII CPIO header')
        dev = _parse_octal(header[6:12], 'dev')
        ino = _parse_octal(header[12:18], 'ino')
        mode = _parse_octal(header[18:24], 'mode')
        uid = _parse_octal(header[24:30], 'uid')
        gid = _parse_octal(header[30:36], 'gid')
        nlink = _parse_octal(header[36:42], 'nlink')
        rdev = _parse_octal(header[42:48], 'rdev')
        mtime = _parse_octal(header[48:59], 'mtime')
        namesize = _parse_octal(header[59:65], 'namesize')
        filesize = _parse_octal(header[65:76], 'filesize')
        padding = 0
    elif magic in _ASCII_NEW:
        if len(header) != _ASCII_NEW_HEADER_SIZE or header[:6] != magic:
            raise CPIOError('Out-of-phase new ASCII CPIO header')
        values = [_parse_hex(header[6 + index * 8:14 + index * 8], f'field{index}')
                  for index in range(13)]
        (ino, mode, uid, gid, nlink, mtime, filesize, dev_major,
         dev_minor, rdev_major, rdev_minor, namesize, _check) = values
        dev = (dev_major << 8) | dev_minor
        rdev = (rdev_major << 8) | rdev_minor
        padding = 4
    elif magic in _BINARY_MAGIC:
        if len(header) != _BINARY_HEADER_SIZE or header[:2] != magic:
            raise CPIOError('Out-of-phase binary CPIO header')
        byteorder = 'big' if magic == b'\x71\xc7' else 'little'

        def word(offset):
            return int.from_bytes(header[offset:offset + 2], byteorder)

        def longword(offset):
            return (word(offset) << 16) | word(offset + 2)

        dev = word(2)
        ino = word(4)
        mode = word(6)
        uid = word(8)
        gid = word(10)
        nlink = word(12)
        rdev = word(14)
        mtime = longword(16)
        namesize = word(20)
        filesize = longword(22)
        padding = 2
    else:
        raise CPIOError('Unsupported CPIO magic')
    return {
        'dev': dev, 'ino': ino, 'mode': mode, 'uid': uid, 'gid': gid,
        'nlink': nlink, 'rdev': rdev, 'mtime': mtime,
        'namesize': namesize, 'filesize': filesize, 'padding': padding,
    }


def _valid_header_fields(fields: dict) -> bool:
    if not 1 <= fields['namesize'] <= _MAX_NAME_SIZE:
        return False
    if not 0 <= fields['filesize'] <= _MAX_FILE_SIZE:
        return False
    file_type = fields['mode'] & _S_IFMT
    if fields['mode'] != 0 and file_type not in _KNOWN_FILE_TYPES:
        return False
    return True


def _plausible_cpio_header(header: bytes) -> str | None:
    """Validate a CPIO header prefix and return its expected suffix, if valid."""
    if len(header) >= 6 and header[:6] == _ASCII_OLD:
        magic = _ASCII_OLD
        size = _ASCII_OLD_HEADER_SIZE
    elif len(header) >= 6 and header[:6] in _ASCII_NEW:
        magic = header[:6]
        size = _ASCII_NEW_HEADER_SIZE
    elif len(header) >= 2 and header[:2] in _BINARY_MAGIC:
        magic = header[:2]
        size = _BINARY_HEADER_SIZE
    else:
        return None
    if len(header) < size:
        return None
    try:
        fields = _parse_header_fields(header[:size], magic)
    except CPIOError:
        return None
    if not _valid_header_fields(fields):
        return None
    return '.cpio'


class _UnixCompressDecoder:
    """Streaming decoder for the Unix compress (.Z) LZW format."""

    def __init__(self, stream):
        magic = stream.read(3)
        if len(magic) != 3 or magic[:2] != b'\x1f\x9d':
            raise CPIOError('Not a Unix compress stream')
        flags = magic[2]
        self.maxbits = flags & 0x1f
        if not 9 <= self.maxbits <= 16:
            raise CPIOError(f'Unsupported Unix compress maxbits: {self.maxbits}')
        self.block_mode = bool(flags & 0x80)
        self.maxmaxcode = 1 << self.maxbits
        self.stream = stream
        self._inbuf = bytearray()
        self._inpos = 0
        self._bitbuf = 0
        self._bitcount = 0
        self._eof = False

    def _next_byte(self):
        if self._inpos < len(self._inbuf):
            byte = self._inbuf[self._inpos]
            self._inpos += 1
            return byte
        if self._eof:
            return None
        chunk = self.stream.read(_CHUNK)
        if not chunk:
            self._eof = True
            return None
        self._inbuf = bytearray(chunk)
        self._inpos = 1
        return self._inbuf[0]

    def _read_code(self, nbits: int):
        while self._bitcount < nbits:
            byte = self._next_byte()
            if byte is None:
                return None
            self._bitbuf |= byte << self._bitcount
            self._bitcount += 8
        code = self._bitbuf & ((1 << nbits) - 1)
        self._bitbuf >>= nbits
        self._bitcount -= nbits
        return code

    def chunks(self):
        maxcode_size = self.maxmaxcode
        prefix = [0] * maxcode_size
        suffix = bytearray(maxcode_size)
        n_bits = 9
        maxcode = 1 << n_bits
        free_ent = 257 if self.block_mode else 256
        oldcode = -1
        finch = 0
        out = bytearray()

        def emit(code: int, stack: list[int]) -> int:
            nonlocal finch
            if code >= free_ent:
                if code != free_ent or oldcode < 0:
                    raise CPIOError('Invalid Unix compress LZW code')
                stack.append(finch)
                code = oldcode
            while code >= 256:
                if code >= free_ent:
                    raise CPIOError('Invalid Unix compress LZW dictionary reference')
                stack.append(suffix[code])
                code = prefix[code]
            stack.append(code)
            first = code
            for byte in reversed(stack):
                out.append(byte)
            return first

        while True:
            code = self._read_code(n_bits)
            if code is None:
                break
            if self.block_mode and code == 256:
                free_ent = 257
                n_bits = 9
                maxcode = 1 << n_bits
                oldcode = -1
                continue
            if oldcode < 0:
                if code >= 256:
                    raise CPIOError('Invalid Unix compress LZW start code')
                out.append(code)
                finch = code
                oldcode = code
            else:
                in_code = code
                stack: list[int] = []
                first = emit(code, stack)
                if free_ent < maxcode_size:
                    prefix[free_ent] = oldcode
                    suffix[free_ent] = first
                    free_ent += 1
                    # The decoder's table is one entry behind the encoder at
                    # each code boundary, so it widens when free_ent reaches
                    # maxcode (>=); the encoder widens before emitting when
                    # free_ent > (1 << n_bits).
                    if free_ent >= maxcode and n_bits < self.maxbits:
                        n_bits += 1
                        maxcode = 1 << n_bits
                oldcode = in_code
                finch = first
            if len(out) >= _CHUNK:
                yield bytes(out)
                out.clear()
        if out:
            yield bytes(out)


class _Reader:
    """Small exact-read wrapper over a file or decompressor chunk iterator."""

    def __init__(self, stream=None, chunks=None):
        self.stream = stream
        self._chunks = iter(chunks) if chunks is not None else None
        self._buf = bytearray()
        self._eof = False

    def _fill(self, size: int) -> None:
        if self._chunks is None:
            return
        while len(self._buf) < size and not self._eof:
            try:
                self._buf.extend(next(self._chunks))
            except StopIteration:
                self._eof = True

    def read(self, size: int) -> bytes:
        if size <= 0:
            return b''
        if self._chunks is None:
            return self.stream.read(size)
        self._fill(size)
        data = bytes(self._buf[:size])
        del self._buf[:size]
        return data

    def read_exact(self, size: int) -> bytes:
        out = bytearray()
        while len(out) < size:
            chunk = self.read(size - len(out))
            if not chunk:
                raise CPIOError('Truncated CPIO archive')
            out.extend(chunk)
        return bytes(out)

    def skip(self, size: int) -> None:
        remaining = size
        while remaining > 0:
            chunk = self.read(min(remaining, _CHUNK))
            if not chunk:
                raise CPIOError('Truncated CPIO archive')
            remaining -= len(chunk)

    def copy_to(self, target: Path, size: int) -> None:
        with target.open('wb') as out:
            remaining = size
            while remaining > 0:
                chunk = self.read(min(remaining, _CHUNK))
                if not chunk:
                    raise CPIOError('Truncated CPIO archive')
                out.write(chunk)
                remaining -= len(chunk)


def _parse_octal(raw: bytes, field: str) -> int:
    try:
        return int(raw.decode('ascii'), 8)
    except (UnicodeDecodeError, ValueError) as exc:
        raise CPIOError(f'Invalid CPIO octal {field}') from exc


def _parse_hex(raw: bytes, field: str) -> int:
    try:
        return int(raw.decode('ascii'), 16)
    except (UnicodeDecodeError, ValueError) as exc:
        raise CPIOError(f'Invalid CPIO hex {field}') from exc


def _name_from_bytes(raw: bytes) -> str:
    name = raw.split(b'\0', 1)[0]
    if not name:
        raise CPIOError('CPIO entry has an empty name')
    try:
        text = name.decode('utf-8')
    except UnicodeDecodeError:
        text = name.decode('latin-1')
    return text


def _safe_destination(root: Path, name: str, *, directory: bool = False) -> Path:
    try:
        validate_entry_path(name, 'CPIO')
    except ValueError as exc:
        raise CPIOError(str(exc)) from exc
    while name.startswith('./'):
        name = name[2:]
    if not name or name in ('.', '..'):
        raise CPIOError(f'Invalid CPIO entry name: {name!r}')
    if len(name) > _MAX_PATH_LENGTH:
        raise CPIOError(f'CPIO path too long: {name[:80]!r}...')
    path = root / name
    if path.resolve() != path or path.is_symlink():
        raise CPIOError(f'CPIO path crosses a symbolic link: {name!r}')
    if not directory:
        # Ensure parent directories cannot be symlinks (none should exist).
        parent = path.parent
        while parent != root:
            if parent.is_symlink():
                raise CPIOError(f'CPIO path crosses a symbolic link: {name!r}')
            parent = parent.parent
    return path


def _remove_existing(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            path.rmdir()
    except OSError:
        pass


def _read_entry(reader: _Reader, magic: bytes):
    if magic == _ASCII_OLD:
        header = reader.read_exact(_ASCII_OLD_HEADER_SIZE)
    elif magic in _ASCII_NEW:
        header = reader.read_exact(_ASCII_NEW_HEADER_SIZE)
    elif magic in _BINARY_MAGIC:
        header = reader.read_exact(_BINARY_HEADER_SIZE)
    else:
        raise CPIOError('Unsupported CPIO magic')
    fields = _parse_header_fields(header, magic)
    if not _valid_header_fields(fields):
        raise CPIOError(
            f'Invalid CPIO header (name size {fields["namesize"]}, '
            f'file size {fields["filesize"]})')
    name_raw = reader.read_exact(fields['namesize'])
    name = _name_from_bytes(name_raw)
    if fields['padding']:
        remainder = (len(header) + fields['namesize']) % fields['padding']
        if remainder:
            reader.skip(fields['padding'] - remainder)
    return {**fields, 'name': name}


def extract_cpio(input_path: Path, output_dir: Path) -> int:
    """Extract *input_path* into *output_dir*; returns skipped entry count."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with input_path.open('rb') as stream:
        head = stream.read(2)
        stream.seek(0)
        if head == b'\x1f\x9d':
            decoder = _UnixCompressDecoder(stream)
            stream_reader = _Reader(chunks=decoder.chunks())
        else:
            stream_reader = _Reader(stream=stream)
        first = stream_reader.read_exact(2)
        if first in (b'\xc7\x71', b'\x71\xc7'):
            magic = first
        else:
            rest = stream_reader.read_exact(4)
            magic = first + rest
            if magic not in (b'070707', b'070701', b'070702'):
                raise CPIOError('Not a CPIO archive')
        reader = _PrependReader(magic, stream_reader)
        return _extract_entries(reader, output_dir, magic)


class _PrependReader(_Reader):
    def __init__(self, prefix: bytes, inner: _Reader):
        super().__init__()
        self._buf = bytearray(prefix)
        self._inner = inner
        self._chunks = None
        self._eof = False

    def read(self, size: int) -> bytes:
        if not self._buf:
            return self._inner.read(size)
        data = bytes(self._buf[:size])
        del self._buf[:size]
        if len(data) < size:
            data += self._inner.read(size - len(data))
        return data

    def skip(self, size: int) -> None:
        take = min(size, len(self._buf))
        del self._buf[:take]
        size -= take
        if size:
            self._inner.skip(size)


def _apply_file_metadata(path: Path, mode: int, mtime: int) -> None:
    try:
        path.chmod((mode & 0o755) | 0o600)
    except OSError:
        pass
    if mtime > 0:
        try:
            os.utime(path, (mtime, mtime))
        except (OSError, OverflowError, ValueError):
            pass


def _link_or_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    _remove_existing(target)
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError:
        shutil.copyfile(source, target)


def _extract_entries(reader: _Reader, output_dir: Path, magic: bytes) -> int:
    entries = 0
    skipped = 0
    hardlink_targets: dict[tuple[int, int], Path] = {}
    pending_hardlinks: dict[tuple[int, int], list[tuple[Path, int, int]]] = {}

    def resolve_pending() -> None:
        for group, members in pending_hardlinks.items():
            source = hardlink_targets.get(group)
            for path, mode, mtime in members:
                if source is not None and source.exists():
                    _link_or_copy(source, path)
                    _apply_file_metadata(path, mode, mtime)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _remove_existing(path)
                    path.touch()
                    _apply_file_metadata(path, mode, mtime)

    while True:
        entry = _read_entry(reader, magic)
        entries += 1
        if entries > _MAX_ENTRIES:
            raise CPIOError('CPIO archive exceeds entry limit')
        name = entry['name']
        if name == 'TRAILER!!!':
            resolve_pending()
            return skipped
        mode = entry['mode']
        file_type = mode & _S_IFMT
        directory = file_type == _S_IFDIR
        path = _safe_destination(output_dir, name, directory=directory)
        if directory:
            if path.exists() and not path.is_dir():
                _remove_existing(path)
            path.mkdir(parents=True, exist_ok=True)
            if entry['filesize']:
                reader.skip(entry['filesize'])
        elif file_type == _S_IFREG:
            group = ((entry['dev'], entry['ino'])
                     if entry['nlink'] > 1 else None)
            if group is not None and entry['filesize'] == 0:
                # CPIO hard-link members without data are resolved after the
                # archive has been scanned, when any data-bearing member is
                # known (order is archive-dependent).
                pending_hardlinks.setdefault(group, []).append(
                    (path, mode, entry['mtime']))
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _remove_existing(path)
                reader.copy_to(path, entry['filesize'])
                _apply_file_metadata(path, mode, entry['mtime'])
                if group is not None:
                    hardlink_targets.setdefault(group, path)
        else:
            reader.skip(entry['filesize'])
            skipped += 1
        if entry['padding']:
            remainder = entry['filesize'] % entry['padding']
            if remainder:
                reader.skip(entry['padding'] - remainder)


def sniff_cpio(path: Path) -> str | None:
    """Return '.cpio' or '.cpio.Z' if *path* is a CPIO archive/wrapped CPIO."""
    try:
        with path.open('rb') as stream:
            head = stream.read(2)
            stream.seek(0)
            if head == b'\x1f\x9d':
                decoder = _UnixCompressDecoder(stream)
                prefix = bytearray()
                for chunk in decoder.chunks():
                    prefix.extend(chunk)
                    if len(prefix) >= _ASCII_NEW_HEADER_SIZE:
                        break
                if _plausible_cpio_header(bytes(prefix)):
                    return '.cpio.Z'
                return None
            raw = stream.read(_ASCII_NEW_HEADER_SIZE)
            return _plausible_cpio_header(raw)
    except (OSError, CPIOError):
        return None
    return None


def main() -> int:
    input_path, output_dir = sys.argv[1:3]
    try:
        skipped = extract_cpio(Path(input_path), Path(output_dir).resolve(strict=True))
    except (OSError, CPIOError, EOFError, ValueError, OverflowError) as exc:
        print(f'Cannot extract CPIO archive: {exc}', file=sys.stderr)
        return 1
    if skipped:
        print(f'Skipped {skipped} CPIO entries (symlinks or special files)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
