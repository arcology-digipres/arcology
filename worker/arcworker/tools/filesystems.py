"""Filesystem capabilities, evidence and order-independent identification.

Layout probes own boundaries. Filesystem probes inspect one addressable image;
partition declarations and caller hints provide context, never byte evidence.
"""

from __future__ import annotations
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import BinaryIO
from .partition import detect_acorn_adfs, detect_fat_filesystem


class EvidenceLevel(IntEnum):
    HINT = 0
    HEURISTIC = 1
    RECOVERY = 2
    SIGNATURE = 3
    VALIDATED = 4


@dataclass(frozen=True)
class Candidate:
    filesystems: tuple[str, ...]
    level: EvidenceLevel
    probe: str
    evidence: tuple[str, ...]
    volumes: tuple[dict, ...] = ()
    container_format: str | None = None
    raw_container_suffix: str | None = None

    def details(self) -> dict:
        return {
            'filesystems': list(self.filesystems), 'level': self.level.name.lower(),
            'probe': self.probe, 'evidence': list(self.evidence),
        }


@dataclass
class Identification:
    status: str
    selected: Candidate | None
    candidates: list[Candidate]
    probes: list[dict] = field(default_factory=list)
    hints: tuple[str, ...] = ()

    @property
    def filesystem(self) -> str:
        return self.selected.filesystems[0] if self.selected else 'unknown'

    @property
    def backend(self) -> str | None:
        if not self.selected:
            return None
        backends = {FILESYSTEMS[fs].backend for fs in self.selected.filesystems if fs in FILESYSTEMS}
        return next(iter(backends)) if len(backends) == 1 else None

    def details(self) -> dict:
        selected = self.selected
        rows = []
        for candidate in self.candidates:
            row = candidate.details()
            if candidate is selected:
                row.update(disposition='selected', reason=(
                    'Unverified hint; no filesystem bytes matched' if self.status == 'hinted'
                    else 'Strongest compatible filesystem evidence'
                ))
            elif selected and set(candidate.filesystems) <= set(selected.filesystems):
                row.update(disposition='supporting', reason='Consistent with selected filesystem')
            else:
                row.update(disposition='rejected' if selected else 'unresolved', reason=(
                    'Weaker than selected filesystem evidence' if selected
                    else 'Incompatible equal-strength evidence' if self.status == 'ambiguous'
                    else 'Insufficient evidence'
                ))
            rows.append(row)
        return {
            'status': self.status, 'filesystem': self.filesystem, 'backend': self.backend,
            'hints': list(self.hints), 'hint_mismatch': bool(
                selected and self.hints and not set(selected.filesystems).intersection(self.hints)
            ), 'candidates': rows, 'probes': self.probes,
        }


def resolve(candidates: Iterable[Candidate], hints: Iterable[str] = ()) -> Identification:
    """Resolve evidence without relying on registration or execution order.

    Compatible subset/superset candidates allow a FileCore probe to corroborate
    an ADFS/AFS hybrid. Other equal-strength matches remain explicitly ambiguous.
    A single supported hint is a provisional route only when no bytes match.
    """
    candidates = sorted(candidates, key=lambda c: (c.filesystems, c.probe, c.evidence))
    hints = tuple(sorted(set(h for h in hints if h and h != 'unknown')))
    if not candidates:
        if len(hints) == 1 and hints[0] in FILESYSTEMS:
            candidate = Candidate(hints, EvidenceLevel.HINT, 'hint', ('Unverified caller/layout hint',))
            return Identification('hinted', candidate, [candidate], hints=hints)
        return Identification('unknown', None, [], hints=hints)
    level = max(c.level for c in candidates)
    strongest = [c for c in candidates if c.level == level]
    # A candidate must include all equally strong identities to win. This does
    # not make unrelated filesystems compatible merely because they share a tool.
    covering = [c for c in strongest if all(
        set(other.filesystems) <= set(c.filesystems) for other in strongest
    )]
    if not covering:
        return Identification('ambiguous', None, candidates, hints=hints)
    selected = sorted(covering, key=lambda c: (-len(c.volumes), c.probe, c.evidence))[0]
    return Identification('identified', selected, candidates, hints=hints)


@dataclass(frozen=True)
class SignatureProbe:
    name: str
    filesystems: tuple[str, ...]
    inspect: Callable[[bytes, bytes], str | None]
    evidence: tuple[str, ...]


def _ntfs(boot: bytes, iso: bytes) -> str | None:
    if (len(boot) == 512 and boot[3:11] == b'NTFS    '
            and boot[510:512] == b'\x55\xaa'
            and int.from_bytes(boot[11:13], 'little') in (256, 512, 1024, 2048, 4096)
            and boot[13] in (1, 2, 4, 8, 16, 32, 64, 128)
            and int.from_bytes(boot[40:48], 'little') > 0):
        return 'ntfs'
    return None


SIGNATURE_PROBES = (
    SignatureProbe('fat_bpb', ('fat12', 'fat16', 'fat32'),
                   lambda boot, iso: detect_fat_filesystem(boot),
                   ('FAT BPB fields and variant checks passed',)),
    SignatureProbe('ntfs_boot', ('ntfs',), _ntfs,
                   ('NTFS identifier, sector/cluster geometry and boot trailer',)),
    SignatureProbe('iso_descriptor', ('iso9660',),
                   lambda boot, iso: 'iso9660' if iso == b'\x01CD001\x01' else None,
                   ('ISO9660 primary volume descriptor identifier at sector 16',)),
)


@dataclass(frozen=True)
class FilesystemCapability:
    probes: tuple[str, ...]
    backend: str | None


# A type may have an extraction backend without an installed identification
# probe. Such types can be routed by an explicit hint, recorded as unverified.
FILESYSTEMS = {
    **{fs: FilesystemCapability(('fat_bpb',), '7z') for fs in ('fat12', 'fat16', 'fat32')},
    'ntfs': FilesystemCapability(('ntfs_boot',), '7z'),
    'ufs': FilesystemCapability(('ufs1_superblock',), 'ufsreader'),
    'sysv': FilesystemCapability((
        'sysv_superblock', 'sysv_block1_superblock', 'v7_superblock', 'sysv_dump'), 'sysv'),
    'iso9660': FilesystemCapability(('iso_descriptor',), '7z'),
    'archive': FilesystemCapability(('cpio_archive',), 'cpio'),
    'adfs': FilesystemCapability(('filecore', 'acorn_volumes'), 'acornfsextract'),
    'afs': FilesystemCapability(('acorn_volumes',), 'acornfsextract'),
    'dfs': FilesystemCapability(('acorn_volumes',), 'acornfsextract'),
    'acorn': FilesystemCapability(('acorn_volumes',), 'acornfsextract'),
    **{fs: FilesystemCapability((), '7z') for fs in (
        'hpfs', 'hfs', 'hfs_plus', 'amiga_ofs', 'amiga_ffs', 'cdfs', 'cpm',
    )},
}

# sfdisk emits hexadecimal MBR codes without a prefix and GPT GUIDs as text.
# Broad declarations deliberately remain candidate sets, not filesystem names.
PARTITION_HINTS = {
    'dos': {
        '1': ('fat12',), '4': ('fat16',), '6': ('fat16',), 'e': ('fat16',),
        'b': ('fat32',), 'c': ('fat32',), '7': ('ntfs', 'hpfs', 'exfat'),
        '11': ('fat12',), '14': ('fat16',), '16': ('fat16',),
        '1b': ('fat32',), '1c': ('fat32',), '1e': ('fat16',),
    },
    'gpt': {
        'ebd0a0a2-b9e5-4433-87c0-68b6b72699c7': ('ntfs', 'fat12', 'fat16', 'fat32', 'exfat'),
        'c12a7328-f81f-11d2-ba4b-00a0c93ec93b': ('fat12', 'fat16', 'fat32'),
        '48465300-0000-11aa-aa11-00306543ecac': ('hfs', 'hfs_plus'),
    },
}


def partition_hints(table_type: str, type_code: str) -> tuple[str, ...]:
    code = type_code.lower().removeprefix('0x')
    if table_type == 'dos':
        code = code.lstrip('0') or '0'
    return PARTITION_HINTS.get(table_type, {}).get(code, ())


def partition_type_metadata(scheme: str, value: str, *, source: str = 'type_field') -> dict:
    """Preserve a layout declaration separately from the probed filesystem.

    Values remain scheme-specific (MBR byte, GPT GUID or Acorn declaration).
    ``kind`` describes intended use, not a filesystem identification. RISC iX
    has no type field: callers explicitly identify slot/name-derived values.
    """
    code = value.lower().removeprefix('0x')
    if scheme == 'dos':
        code = code.lstrip('0') or '0'
    hints = partition_hints(scheme, value)
    kind = 'filesystem' if hints else 'unknown'
    description = value
    if scheme == 'riscix':
        kind = 'swap' if code == 'swap' else 'filesystem'
        description = {'adfs': 'ADFS volume', 'unix': 'RISC iX Unix', 'swap': 'Swap'}.get(code, value)
        hints = ('adfs',) if code == 'adfs' else ()
    elif scheme == 'torch':
        try:
            permissions = int(code, 16)
        except ValueError:
            permissions = None
        kind = 'unknown'
        if permissions is None:
            description = value
        elif permissions & 0x80 and permissions & 0x40:
            description = 'Torch Unix read/write'
        elif permissions & 0x80:
            description = 'Torch Unix read-only'
        elif permissions == 0:
            description = 'Torch partition (no Unix access)'
        else:
            description = f'Torch permissions 0x{permissions:02x}'
    elif scheme == 'unixpc':
        kind = 'unknown'
        description = f'UNIX PC slice {value}' if value else 'UNIX PC partition'
    elif scheme == 'interactive_vtoc':
        kind, description = {
            '1': ('reserved', 'Unix boot slice'),
            '2': ('filesystem', 'Unix root slice'),
            '3': ('swap', 'Unix swap slice'),
            '4': ('filesystem', 'Unix user slice'),
            '6': ('reserved', 'Alternate sector area'),
            '7': ('unknown', 'Non-Unix slice'),
            '8': ('reserved', 'Alternate track area'),
            '9': ('reserved', 'Alternate sector slice'),
        }.get(code, ('unknown', f'Unix VTOC tag 0x{code}'))
    elif (scheme == 'dos' and code == '82') or (
        scheme == 'gpt' and code == '0657fd6d-a4ab-43c4-84e5-0933c84b4f4f'
    ):
        # MBR 0x82 was also used by Solaris; do not suppress probing on this
        # declaration alone. Keep the ambiguity visible in the description.
        kind = 'swap' if scheme == 'gpt' else 'unknown'
        description = 'Linux swap' if scheme == 'gpt' else 'Linux swap / Solaris'
    return {'scheme': scheme, 'value': value, 'source': source, 'kind': kind,
            'description': description, 'filesystem_hints': list(hints)}


def _volume_structures_present(fs: str, stream: BinaryIO, boot: bytes, iso: bytes, size: int) -> bool:
    """Validate enough of a volume to promote an otherwise unknown upload."""
    sector_size = int.from_bytes(boot[11:13], 'little')
    if fs == 'ntfs':
        sectors = int.from_bytes(boot[40:48], 'little')
        cluster_size = sector_size * boot[13]
        mft = int.from_bytes(boot[48:56], 'little') * cluster_size
        if not cluster_size <= mft <= sectors * sector_size - 512 or sectors * sector_size > size:
            return False
        stream.seek(mft)
        return stream.read(4) == b'FILE'
    if fs.startswith('fat'):
        sectors = int.from_bytes(boot[19:21], 'little') or int.from_bytes(boot[32:36], 'little')
        if sectors * sector_size > size:
            return False
        stream.seek(int.from_bytes(boot[14:16], 'little') * sector_size)
        return stream.read(2) == bytes((boot[21], 0xff))

    # The ISO primary volume descriptor includes the size, block size and root
    # directory record in both byte orders. Require the full descriptor and
    # an addressable root directory, including for images with trailing padding.
    if len(iso) != 2048:
        return False
    blocks = int.from_bytes(iso[80:84], 'little')
    block_size = int.from_bytes(iso[128:130], 'little')
    root = iso[156:190]
    root_block = int.from_bytes(root[2:6], 'little')
    root_size = int.from_bytes(root[10:14], 'little')
    if not (
        blocks == int.from_bytes(iso[84:88], 'big')
        and block_size == int.from_bytes(iso[130:132], 'big')
        and block_size in (512, 1024, 2048)
        and root[0] == 34 and root[25] & 2 and root[32:34] == b'\x01\x00'
        and root_block == int.from_bytes(root[6:10], 'big')
        and root_size == int.from_bytes(root[14:18], 'big')
        and root_block > 0 and root_size >= 34
        and root_block * block_size + root_size <= blocks * block_size <= size
    ):
        return False
    stream.seek(root_block * block_size)
    first_record = stream.read(34)
    return (len(first_record) == 34 and first_record[0] >= 34
            and first_record[25] & 2 and first_record[32:34] == b'\x01\x00')


def _ufs1_status(stream: BinaryIO, header: bytes, size: int, require_volume: bool) -> str:
    byteorder = next((order for order in ('little', 'big')
                      if len(header) == 1376 and int.from_bytes(header[1372:1376], order) == 0x11954), None)
    if byteorder is None:
        return 'no_match'

    def word(offset):
        return int.from_bytes(header[offset:offset + 4], byteorder)

    block, fragment = word(48), word(52)
    length = word(36) * fragment
    if not (4096 <= block <= 65536 and block & (block - 1) == 0
            and 512 <= fragment <= block and fragment & (fragment - 1) == 0
            and word(56) == block // fragment <= 8 and word(44) > 0
            and word(184) > 0 and word(188) > 0
            and word(120) == block // 128 and word(116) == block // 4
            and length >= 16384):
        return 'invalid'
    if length > size:
        return 'incomplete' if require_volume else 'invalid'
    if require_volume:
        # UFS1 root inode 2 is in the inode block of cylinder group zero.
        inode_offset = word(16) * fragment + 2 * 128
        if not 8192 <= inode_offset <= length - 128:
            return 'incomplete'
        stream.seek(inode_offset)
        inode = stream.read(128)
        mode = int.from_bytes(inode[:2], byteorder)
        first_directory_block = int.from_bytes(inode[40:44], byteorder) * fragment
        if (len(inode) != 128 or mode & 0o170000 != 0o040000
                or not 0 < first_directory_block <= length - fragment):
            return 'incomplete'
    return 'match'


def _sysv_status(stream: BinaryIO, header: bytes, size: int, require_volume: bool) -> str:
    """Validate a System V filesystem superblock at offset 0x200.

    Supports packed and aligned layouts (magic +0x1f8) and the AT&T UNIX PC
    layout (magic +0x1f0), with 512/1024/2048-byte blocks.
    """
    from .sysv import _superblock_magic_candidates, parse_superblock, validate_root_inode
    if len(header) != 512:
        return 'no_match'
    if not _superblock_magic_candidates(header):
        return 'no_match'
    try:
        geometry = parse_superblock(header, size)
    except ValueError as exc:
        if 'truncated' in str(exc):
            return 'incomplete' if require_volume else 'invalid'
        return 'invalid'
    status = validate_root_inode(stream, size, geometry, require_volume=require_volume)
    if status == 'match':
        return 'match'
    if status == 'incomplete' and require_volume:
        return 'incomplete'
    return 'invalid'


def _sysv_container_format(stream: BinaryIO, size: int) -> str:
    from .sysv import SUPERBLOCK_OFFSET, SUPERBLOCK_SIZE, parse_superblock, sysv_container_format
    try:
        position = stream.tell()
        stream.seek(SUPERBLOCK_OFFSET)
        header = stream.read(SUPERBLOCK_SIZE)
        stream.seek(position)
        layout = parse_superblock(header, size)
    except (OSError, ValueError):
        return 'System V'
    return sysv_container_format(layout)


def _sysv_block1_candidate(stream: BinaryIO, size: int, require_volume: bool):
    """Detect an S5FS SysV block-1 superblock at 0x800 (2048-byte Fs4b)."""
    from .sysv import probe_sysv_block1, sysv_container_format
    geometry, status = probe_sysv_block1(
        stream, size, require_volume=require_volume)
    if status == 'no_match':
        return None, None
    outcome = {'probe': 'sysv_block1_superblock', 'status': status}
    if geometry is None:
        return None, outcome
    return (
        Candidate(('sysv',), EvidenceLevel.SIGNATURE, 'sysv_block1_superblock',
                  ('System V block-1 superblock magic, 2048-byte geometry and root inode',),
                  container_format=sysv_container_format(geometry)),
        outcome,
    )


def _v7_candidate(stream: BinaryIO, size: int, require_volume: bool):
    """Detect a magic-less V7/2.xBSD superblock at block 1."""
    from .sysv import detect_v7_superblock, sysv_container_format, validate_root_inode
    geometry = detect_v7_superblock(stream, size, require_volume=require_volume)
    if geometry is None:
        return None, {'probe': 'v7_superblock', 'status': 'no_match'}
    status = validate_root_inode(stream, size, geometry, require_volume=require_volume)
    if status != 'match':
        return None, {'probe': 'v7_superblock', 'status': status}
    byteorder = geometry.get('byteorder')
    return (
        Candidate(('sysv',), EvidenceLevel.SIGNATURE, 'v7_superblock',
                  (f'V7/2.xBSD superblock ({geometry["block_size"]}-byte blocks, '
                   f'{byteorder} byte order) with valid root inode',),
                  container_format=sysv_container_format(geometry)),
        {'probe': 'v7_superblock', 'status': 'match'},
    )


def _dump_candidate(path: Path):
    """Detect a flat or SIMH .tap 2.9BSD dump(8) tape."""
    from .sysv import sniff_sysv_dump
    info = sniff_sysv_dump(path)
    if info is None:
        return None, {'probe': 'sysv_dump', 'status': 'no_match'}
    container = '2.9BSD dump tape (SIMH .tap)' if info['container'] == 'simh-tap' else '2.9BSD dump tape'
    return (
        Candidate(('sysv',), EvidenceLevel.SIGNATURE, 'sysv_dump',
                  (f'2.9BSD dump tape header ({info["block_size"]}-byte records, '
                   f'{info["byteorder"]} byte order)',),
                  container_format=container),
        {'probe': 'sysv_dump', 'status': 'match'},
    )


def _sysv_backup_candidate(stream: BinaryIO, size: int, require_volume: bool):
    """Find an alternate superblock when the primary magic is absent.

    The documented stale 0x400 copy is excluded by scan_superblocks; an
    alternate copy is recovery evidence, never stronger than a valid primary.
    """
    from .sysv import IDENTIFICATION_SCAN_BYTES, scan_superblocks, validate_root_inode
    outcome = None
    for candidate in scan_superblocks(stream, size, max_bytes=IDENTIFICATION_SCAN_BYTES):
        status = validate_root_inode(stream, size, candidate, require_volume=require_volume)
        if status == 'match':
            container_format = (
                'System V (AT&T UNIX PC)'
                if candidate.get('variant') == 'unixpc' else 'System V')
            return (
                Candidate(('sysv',), EvidenceLevel.RECOVERY, 'sysv_backup_superblock',
                          (f'Alternate System V superblock at {candidate["offset"]:#x} '
                           'with valid geometry and root inode',),
                          container_format=container_format),
                {'probe': 'sysv_backup_superblock', 'status': 'match'},
            )
        if status != 'no_match':
            outcome = {'probe': 'sysv_backup_superblock', 'status': status}
    return None, outcome


def _sysv_carved_candidate(path: Path, require_volume: bool):
    """Recognise a System V inode table whose superblock is completely gone."""
    from .sysv import infer_sysv_geometry, validate_root_inode
    try:
        size = path.stat().st_size
        with path.open('rb') as stream:
            geometry = infer_sysv_geometry(stream, size, max_blocks=4096)
            if validate_root_inode(stream, size, geometry, require_volume=require_volume) != 'match':
                return None, None
    except (OSError, ValueError):
        return None, None
    return (
        Candidate(('sysv',), EvidenceLevel.RECOVERY, 'sysv_carved',
                  ('System V inode table geometry recovered without a superblock',),
                  container_format='System V'),
        {'probe': 'sysv_carved', 'status': 'match'},
    )


def signature_candidates(path: Path, *, require_volume: bool = False) -> tuple[list[Candidate], list[dict]]:
    """Read bounded signatures, with additional structure checks for unknown uploads."""
    candidates, outcomes = [], []
    try:
        size = path.stat().st_size
        with path.open('rb') as stream:
            boot = stream.read(512)
            stream.seek(0x8000)
            iso = stream.read(2048 if require_volume else 7)
            stream.seek(8192)
            ufs_status = _ufs1_status(stream, stream.read(1376), size, require_volume)
            if ufs_status != 'no_match':
                outcomes.append({'probe': 'ufs1_superblock', 'status': ufs_status})
            if ufs_status == 'match':
                candidates.append(Candidate(('ufs',), EvidenceLevel.SIGNATURE, 'ufs1_superblock',
                                            ('UFS1 magic and consistent superblock geometry',),
                                            container_format='UFS1/FFS'))
            stream.seek(0x200)
            sysv_status = _sysv_status(stream, stream.read(512), size, require_volume)
            if sysv_status != 'no_match':
                outcomes.append({'probe': 'sysv_superblock', 'status': sysv_status})
            if sysv_status == 'match':
                candidates.append(Candidate(
                    ('sysv',), EvidenceLevel.SIGNATURE, 'sysv_superblock',
                    ('System V superblock magic, geometry and root inode',),
                    container_format=_sysv_container_format(stream, size),
                ))
            else:
                block1, block1_outcome = _sysv_block1_candidate(
                    stream, size, require_volume)
                if block1_outcome:
                    outcomes.append(block1_outcome)
                if block1:
                    candidates.append(block1)
                else:
                    v7, v7_outcome = _v7_candidate(stream, size, require_volume)
                    outcomes.append(v7_outcome)
                    if v7:
                        candidates.append(v7)
                    else:
                        backup, outcome = _sysv_backup_candidate(stream, size, require_volume)
                        if outcome:
                            outcomes.append(outcome)
                        if backup:
                            candidates.append(backup)
            dump, dump_outcome = _dump_candidate(path)
            outcomes.append(dump_outcome)
            if dump:
                candidates.append(dump)
            from .cpio_extract import sniff_cpio
            cpio_suffix = sniff_cpio(path)
            outcomes.append({
                'probe': 'cpio_archive',
                'status': 'match' if cpio_suffix else 'no_match',
            })
            if cpio_suffix:
                container = ('CPIO Archive (Unix compress)' if cpio_suffix == '.cpio.Z'
                             else 'CPIO Archive')
                candidates.append(Candidate(
                    ('archive',), EvidenceLevel.SIGNATURE, 'cpio_archive',
                    (f'CPIO archive header{" after Unix compress (.Z) wrapper" if cpio_suffix == ".cpio.Z" else ""}',),
                    container_format=container,
                    raw_container_suffix=cpio_suffix,
                ))
            for probe in SIGNATURE_PROBES:
                fs = probe.inspect(boot, iso[:7])
                if not fs:
                    status = 'no_match'
                elif require_volume and not _volume_structures_present(fs, stream, boot, iso, size):
                    status = 'incomplete'
                else:
                    status = 'match'
                    candidates.append(Candidate((fs,), EvidenceLevel.SIGNATURE, probe.name, probe.evidence))
                outcomes.append({'probe': probe.name, 'status': status})
    except OSError as exc:
        return [], [{'probe': 'headers', 'status': 'error', 'error': str(exc)}]
    return candidates, outcomes


def identify_filesystem(path: Path, *, hints: Iterable[str] = (),
                        adfs_result: dict | None = None,
                        volume_result: dict | None = None,
                        signatures: tuple[list[Candidate], list[dict]] | None = None,
                        require_volume: bool = False,
                        declared_torch_size: int | None = None) -> Identification:
    """Collect evidence from all filesystem families, then resolve once.

    Optional adapter results let the partition handler reuse metadata probes.
    Acorn imports are lazy because its adapter also uses signature evidence to
    validate extraction output. Neither layer needs to call this recursively.
    """
    from .acorn import acorn_volume_format, probe_acorn_volumes

    candidates, outcomes = signature_candidates(path) if signatures is None else signatures
    sysv_primary_status = next(
        (p.get('status') for p in outcomes if p.get('probe') == 'sysv_superblock'),
        None,
    )
    if declared_torch_size and not require_volume and sysv_primary_status == 'invalid':
        from .sysv import truncated_torch_geometry
        try:
            with path.open('rb') as stream:
                geometry = truncated_torch_geometry(stream, path.stat().st_size, declared_torch_size)
        except OSError as exc:
            geometry = None
            outcomes.append({'probe': 'sysv_truncated_torch', 'status': 'error', 'error': str(exc)})
        if geometry:
            # Alternate copies are fallback geometry when the primary is unusable.
            candidates = [c for c in candidates if c.probe not in (
                'sysv_backup_superblock', 'sysv_block1_superblock', 'v7_superblock',
            )]
            candidates.append(Candidate(
                ('sysv',), EvidenceLevel.RECOVERY, 'sysv_truncated_torch',
                ('Primary System V superblock bounded by the Torch partition and a valid root inode',),
                container_format='System V',
            ))
    if (not any(c.filesystems == ('sysv',) for c in candidates)
            and sysv_primary_status is None):
        carved, outcome = _sysv_carved_candidate(path, require_volume)
        if outcome:
            outcomes.append(outcome)
        if carved:
            candidates.append(carved)
    adfs = detect_acorn_adfs(path) if adfs_result is None else adfs_result
    outcomes.append({'probe': 'filecore', 'status': (
        'error' if adfs.get('error') else 'match' if adfs.get('adfs_detected') else 'no_match'
    ), **({'error': adfs['error']} if adfs.get('error') else {})})
    if adfs.get('adfs_detected'):
        level = EvidenceLevel.RECOVERY if adfs.get('checksum_valid') is False else EvidenceLevel.VALIDATED
        candidates.append(Candidate(('adfs',), level, 'filecore',
                                    tuple(adfs.get('signatures', ('FileCore structures',))),
                                    container_format=adfs.get('container_format')))
    volumes = probe_acorn_volumes(path) if volume_result is None else volume_result
    outcomes.append({'probe': 'acorn_volumes', 'status': (
        'match' if volumes.get('success') else volumes.get('probe_status', 'no_match')
    ), **({'error': volumes['error']} if volumes.get('error') else {}),
        **({'process_output': volumes['process_output']} if volumes.get('process_output') else {})})
    if volumes.get('success'):
        rows = tuple(volumes['volumes'])
        identities = tuple(dict.fromkeys(acorn_volume_format(v)[0] for v in rows))
        if identities == ('dfs',):
            level = EvidenceLevel.HEURISTIC
        elif identities == ('adfs',) and adfs.get('checksum_valid') is False:
            level = EvidenceLevel.RECOVERY
        else:
            level = EvidenceLevel.VALIDATED
        candidates.append(Candidate(identities, level, 'acorn_volumes',
                                    tuple(acorn_volume_format(v)[1] for v in rows), rows,
                                    acorn_volume_format(rows[0])[1]))
    decision = resolve(candidates, hints)
    decision.probes = outcomes
    return decision


# vim: ts=4 sw=4 et
