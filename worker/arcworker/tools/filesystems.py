"""Filesystem capabilities, evidence and order-independent identification.

Layout probes own boundaries. Filesystem probes inspect one addressable image;
partition declarations and caller hints provide context, never byte evidence.
"""

from __future__ import annotations
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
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
    'iso9660': FilesystemCapability(('iso_descriptor',), '7z'),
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
    elif (scheme == 'dos' and code == '82') or (
        scheme == 'gpt' and code == '0657fd6d-a4ab-43c4-84e5-0933c84b4f4f'
    ):
        # MBR 0x82 was also used by Solaris; do not suppress probing on this
        # declaration alone. Keep the ambiguity visible in the description.
        kind = 'swap' if scheme == 'gpt' else 'unknown'
        description = 'Linux swap' if scheme == 'gpt' else 'Linux swap / Solaris'
    return {'scheme': scheme, 'value': value, 'source': source, 'kind': kind,
            'description': description, 'filesystem_hints': list(hints)}


def signature_candidates(path: Path) -> tuple[list[Candidate], list[dict]]:
    """Read a bounded header once; every registered signature probe sees it."""
    try:
        with path.open('rb') as stream:
            boot = stream.read(512)
            stream.seek(0x8000)
            iso = stream.read(7)
            stream.seek(8192)
            ufs = stream.read(1376)
    except OSError as exc:
        return [], [{'probe': 'headers', 'status': 'error', 'error': str(exc)}]
    candidates, outcomes = [], []
    byteorder = next((order for order in ('little', 'big')
                      if len(ufs) == 1376 and int.from_bytes(ufs[1372:1376], order) == 0x11954), None)
    if byteorder:
        def word(offset):
            return int.from_bytes(ufs[offset:offset + 4], byteorder)
        block, fragment = word(48), word(52)
        valid = (4096 <= block <= 65536 and block & (block - 1) == 0
                 and 512 <= fragment <= block and fragment & (fragment - 1) == 0
                 and word(56) == block // fragment <= 8 and word(44) > 0
                 and word(184) > 0 and word(188) > 0
                 and word(120) == block // 128 and word(116) == block // 4
                 and 16384 <= word(36) * fragment <= path.stat().st_size)
        outcomes.append({'probe': 'ufs1_superblock', 'status': 'match' if valid else 'invalid'})
        if valid:
            candidates.append(Candidate(('ufs',), EvidenceLevel.SIGNATURE, 'ufs1_superblock',
                                        ('UFS1 magic and consistent superblock geometry',),
                                        container_format='UFS1/FFS'))
    for probe in SIGNATURE_PROBES:
        fs = probe.inspect(boot, iso)
        outcomes.append({'probe': probe.name, 'status': 'match' if fs else 'no_match'})
        if fs:
            candidates.append(Candidate((fs,), EvidenceLevel.SIGNATURE, probe.name, probe.evidence))
    return candidates, outcomes


def identify_filesystem(path: Path, *, hints: Iterable[str] = (),
                        adfs_result: dict | None = None,
                        volume_result: dict | None = None) -> Identification:
    """Collect evidence from all filesystem families, then resolve once.

    Optional adapter results let the partition handler reuse metadata probes.
    Acorn imports are lazy because its adapter also uses signature evidence to
    validate extraction output. Neither layer needs to call this recursively.
    """
    from .acorn import acorn_volume_format, probe_acorn_volumes

    candidates, outcomes = signature_candidates(path)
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
