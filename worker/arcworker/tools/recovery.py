"""Bounded, read-only discovery of historical SCSIDM tables and UFS views."""

import hashlib
import json
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from ..exceptions import JobCancelledException
from .base import is_cancelled, run_tool

MAGIC = b'\x20\x73\x65\x4a'
TABLE_SIZE = 232
MAX_TABLES = 256


def parse_table(data: bytes, image_size: int, block_size: int) -> list[dict]:
    """Decode candidates without allowing malformed entries to hide good ones."""
    if len(data) != TABLE_SIZE or data[:4] != MAGIC or block_size not in (512, 1024):
        return []
    entries = []
    for slot in range(8):
        start, length, flags, name = struct.unpack_from('<III16s', data, 8 + slot * 28)
        offset, size = start * block_size, length * block_size
        label = name.split(b'\0', 1)[0].decode('latin-1')
        entry = dict(slot=slot, start_byte=offset, size_bytes=size, flags=flags,
                     name=label, name_hex=name.hex(), start_block=start, length_blocks=length,
                     extent_valid=bool(size and offset + size <= image_size))
        if not flags & 1:
            entry['status'] = 'inactive'
        elif offset == 0 and (label == 'All' or slot == 7):
            entry['status'] = 'alias'
        elif not size or offset + size > image_size:
            entry['status'] = 'invalid'
            entry['reason'] = 'Empty extent' if not size else 'Extent exceeds source image'
        else:
            entry['status'] = 'candidate'
        entries.append(entry)
    return entries


def discover_tables(image: Path, *, progress=None, max_tables: int = MAX_TABLES) -> dict:
    """Scan with fixed memory, reporting exact coverage even when capped."""
    size = image.stat().st_size
    groups = {}
    scanned, tail, capped, copies = 0, b'', False, 0
    with image.open('rb') as source:
        while chunk := source.read(1024 * 1024):
            if is_cancelled():
                raise JobCancelledException('Historical filesystem scan cancelled')
            data = tail + chunk
            base = scanned - len(tail)
            cursor = 0
            while (found := data.find(MAGIC, cursor)) >= 0:
                cursor = found + 1
                offset = base + found
                if offset % 512:
                    continue
                position = source.tell()
                source.seek(offset)
                table = source.read(TABLE_SIZE)
                source.seek(position)
                if len(table) != TABLE_SIZE:
                    continue
                digest = hashlib.sha256(table).hexdigest()
                if digest not in groups:
                    if len(groups) >= max_tables:
                        capped = True
                        break
                    interpretations = []
                    for unit in (512, 1024):
                        entries = parse_table(table, size, unit)
                        usable = [e for e in entries if e['status'] == 'candidate']
                        if usable:
                            interpretations.append(dict(block_size=unit, entries=entries))
                    if not interpretations:
                        continue
                    groups[digest] = dict(hash=digest, timestamp=struct.unpack_from('<I', table, 4)[0],
                                          raw_hex=table.hex(), copies=[], interpretations=interpretations)
                # Bound provenance too: a malicious image can repeat one table.
                if copies >= 4096:
                    capped = True
                    break
                groups[digest]['copies'].append(offset)
                copies += 1
            scanned = offset if capped else scanned + len(chunk)
            if progress:
                progress(scanned, size)
            if capped:
                break
            tail = data[-3:]
    for group in groups.values():
        for interpretation in group['interpretations']:
            interpretation['copy_evidence'] = [
                dict(offset=offset, partition_end_slots=[
                    entry['slot'] for entry in interpretation['entries']
                    if entry['status'] == 'candidate'
                    and entry['start_byte'] + entry['size_bytes'] == offset])
                for offset in group['copies']
            ]
    return dict(schema_version=1, tables=list(groups.values()), scanned_bytes=scanned, image_size=size,
                complete=not capped, limit_reached=capped)


def validate_ufs(image: Path, offset: int, length: int, *, budget: float = 180) -> dict | None:
    """Require a bounded full directory traversal, not magic or byte order alone.

    Competing interpretations remain unresolved if both traverse differently.
    The manifest is spooled, never captured as an unbounded subprocess string.
    """
    if offset < 0 or length < 16384 or offset + length > image.stat().st_size:
        return None
    with image.open('rb') as stream:
        stream.seek(offset + 8192)
        header = stream.read(1376)
    if len(header) != 1376 or header[1372:1376] not in (b'T\x19\x01\0', b'\0\x01\x19T'):
        return None
    endian = '<' if header[1372:1376] == b'T\x19\x01\0' else '>'
    observed = struct.unpack_from(endian + 'I', header, 36)[0] * struct.unpack_from(endian + 'I', header, 52)[0]
    if not 16384 <= observed <= length:
        return None
    successes = []
    deadline = time.monotonic() + budget
    errors = []
    rejected = []
    for variant in ('riscix', 'bsd44'):
        cmd = ['ufsreader', '--format', variant, '--offset', str(offset), '--length', str(length),
               'list', str(image.resolve())]
        with tempfile.TemporaryFile() as manifest:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append('Reader validation budget exhausted')
                break
            try:
                result = run_tool(cmd, timeout=min(90, remaining), write_dirs=(), stdout_file=manifest)
            except subprocess.TimeoutExpired:
                errors.append(f'{variant} reader timed out')
                continue
            if result.returncode:
                diagnostic = (result.stderr or b'')[:1024].decode('utf-8', errors='replace').strip()
                rejected.append(dict(reader_format=variant, returncode=result.returncode,
                                     error=diagnostic or 'Reader rejected filesystem structures'))
                continue
            manifest.seek(0)
            fingerprint = hashlib.sha256()
            count = 0
            try:
                for count in range(100001):
                    line = manifest.readline(65537)
                    if not line:
                        break
                    if count == 100000 or len(line) > 65536:
                        break
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get('schema_version') != 1:
                        raise ValueError('Unsupported reader manifest')
                    fingerprint.update(json.dumps(row, sort_keys=True).encode())
            except (ValueError, UnicodeError):
                errors.append(f'{variant} returned an invalid manifest')
                continue
            if line:  # limit, not EOF
                errors.append(f'{variant} manifest exceeded validation limits')
                continue
            if count:
                successes.append(dict(reader_format=variant, entries=count,
                                      fingerprint=fingerprint.hexdigest()))
    if errors:
        return dict(status='unresolved', interpretations=successes, errors=errors, observed_size=observed,
                    rejected_interpretations=rejected)
    if not successes:
        return dict(status='unreadable', observed_size=observed, rejected_interpretations=rejected)
    if len({s['fingerprint'] for s in successes}) > 1:
        return dict(status='ambiguous', interpretations=successes, observed_size=observed)
    return dict(status='validated', observed_size=observed, rejected_interpretations=rejected,
                **successes[0])


# vim: ts=4 sw=4 et
