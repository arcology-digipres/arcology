"""Read-only UFS1 extraction through the pinned ufsreader CLI.

Only regular-file bytes are materialised. Unix special entries and symlink
targets come from the JSONL manifest, never from host device nodes or links.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from arcology_shared.unix_paths import display_bytes, storage_component, unix_path_parts
from .base import compute_file_hash_full, get_process_output, run_tool

_TYPES = {stat.S_IFREG: 'regular', stat.S_IFDIR: 'directory', stat.S_IFLNK: 'symlink',
          stat.S_IFBLK: 'block', stat.S_IFCHR: 'character', stat.S_IFIFO: 'fifo',
          stat.S_IFSOCK: 'socket'}

_TEXT_PROBE_LIMIT = 1024 * 1024


def _text_encoding(path: Path) -> str | None:
    # Check the entire bounded file, not just its header: executables can start
    # with printable bytes. Larger files remain unclassified rather than being
    # loaded into memory during extraction.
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


def extract_ufs(image: Path, output_dir: Path, *, reader_format: str = 'riscix') -> dict:
    """Extract a RISC iX UFS1 slice; leave no partial tree on failure."""
    result = {'success': False, 'tool': 'ufsreader'}
    # ufsreader requires a new destination. The caller supplies an empty root;
    # keep manifests outside it so they cannot become extracted user files.
    owns_output = False
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        if any(output_dir.iterdir()):
            raise ValueError('UFS extraction destination must be empty')
        owns_output = True
        with tempfile.TemporaryDirectory(prefix='.arcology-ufs-', dir=output_dir.parent) as scratch:
            destination = Path(scratch) / 'files'
            published = Path(scratch) / 'published'
            published.mkdir()
            if reader_format not in ('riscix', 'bsd44'):
                raise ValueError('Unsupported UFS reader format')
            cmd = ['ufsreader', '--format', reader_format, '--content-only',
                   'extract', str(image.resolve()), str(destination)]
            with (Path(scratch) / 'manifest.jsonl').open('w+b') as manifest:
                process = run_tool(cmd, write_dirs=(Path(scratch),), stdout_file=manifest)
                result['process_output'] = get_process_output(process, cmd)
                if process.returncode:
                    raise ValueError(process.stderr.decode(errors='replace')[:2000])
                manifest.seek(0)
                files, seen, storage_names = [], set(), {}
                for count in range(100001):
                    line = manifest.readline(65537)
                    if not line:
                        break
                    if count == 100000 or len(line) > 65536:
                        raise ValueError('UFS manifest exceeds entry or record limit')
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get('schema_version') != 1:
                        raise ValueError('Unsupported ufsreader manifest schema')
                    raw_path = bytes.fromhex(row['path_hex'])
                    raw_parts = unix_path_parts(raw_path)
                    if not raw_parts:
                        continue
                    parts = [storage_component(part) for part in raw_parts]
                    # Check each prefix, including directories omitted from a
                    # malformed manifest. Never silently alias distinct byte names.
                    for depth in range(1, len(parts) + 1):
                        prefix = '/'.join(parts[:depth])
                        original = b'/'.join(raw_parts[:depth])
                        if prefix in storage_names and storage_names[prefix] != original:
                            raise ValueError('UFS storage path collision')
                        storage_names[prefix] = original
                    name = '/'.join(parts)
                    if name in seen or len(name) > 1000:
                        raise ValueError('Duplicate or overlong UFS catalogue path')
                    seen.add(name)
                    inode = row['inode']
                    entry_type = _TYPES.get(stat.S_IFMT(inode['mode']))
                    if entry_type is None:
                        raise ValueError('Unsupported Unix entry type')
                    metadata = dict(inode)
                    metadata['path_hex'] = row['path_hex']
                    metadata['path_encoding'] = 'unix-bytes-v1'
                    if entry_type in ('block', 'character'):
                        # RISC iX /usr/include/sys/types.h: major=(dev>>8)&255,
                        # minor=dev&255. Do not use the host's dev_t encoding.
                        device = inode['device_word']
                        metadata.update(device_major=(device >> 8) & 255, device_minor=device & 255)
                    if entry_type == 'symlink':
                        metadata.update(symlink_target=display_bytes(bytes.fromhex(row['symlink_target_hex'])),
                                        symlink_target_hex=row['symlink_target_hex'])
                    record = {'path': name, 'entry_type': entry_type,
                              'is_directory': entry_type == 'directory', 'unix_metadata': metadata,
                              'modified_time': datetime.fromtimestamp(inode['mtime'], timezone.utc).isoformat(),
                              'size': None}
                    if entry_type == 'regular':
                        content = destination.joinpath(*(os.fsdecode(part) for part in raw_parts))
                        if not content.is_file() or content.is_symlink():
                            raise ValueError('UFS regular file content is missing')
                        md5, sha1, sha256, size = compute_file_hash_full(content)
                        if size != inode['size'] or sha256 != row['sha256']:
                            raise ValueError('UFS extracted content does not match its manifest')
                        record.update(md5=md5, sha1=sha1, sha256=sha256, size=size)
                        encoding = _text_encoding(content)
                        if encoding:
                            metadata['text_encoding'] = encoding
                        target = published.joinpath(*parts)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(content), target)
                    elif entry_type == 'directory':
                        published.joinpath(*parts).mkdir(parents=True, exist_ok=True)
                    files.append(record)
            for child in published.iterdir():
                shutil.move(str(child), output_dir / child.name)
            result.update(success=True, files=files)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.TimeoutExpired) as exc:
        if owns_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        result['error'] = str(exc)
    return result


# vim: ts=4 sw=4 et
