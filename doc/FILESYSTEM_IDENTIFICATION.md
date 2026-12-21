# Filesystem and partition identification

The worker collects filesystem evidence, resolves conflicts, then chooses an
extraction backend. Partition detection and file extraction share
`worker/arcworker/tools/filesystems.py`, so an extraction hint cannot silently
override a stronger identification from the image's bytes.

## Registries

`FILESYSTEMS` records each filesystem's probes and extraction backend.
`SIGNATURE_PROBES` registers the bounded-header probes. The FileCore and Acorn
volume adapters supply structural and heuristic candidates alongside them.

| Filesystem | Identification evidence | Extraction backend |
|---|---|---|
| FAT12, FAT16, FAT32 | BPB geometry, boot trailer and variant checks | 7z |
| NTFS | Identifier, sector/cluster geometry and boot trailer | 7z |
| ISO9660 | Primary volume descriptor identifier at sector 16 | 7z |
| UFS1/FFS | Superblock magic, geometry and root inode | ufsreader |
| System V | Primary superblock at `0x200` (traditional or AT&T UNIX PC magic placement, big/little endian, 512/1024-byte blocks), or recovery evidence from an alternate superblock copy / carved inode table, with magic, geometry and root inode | sysv |
| CPIO archive | Old/new ASCII or binary CPIO header, optionally after Unix compress (`.Z`) | cpio |
| ADFS | FileCore structures and/or Acorn volume identification | acornfsextract |
| AFS | Acorn volume identification | acornfsextract |
| DFS | Plausible catalogue within DFS addressable capacity | acornfsextract |
| HPFS, HFS, HFS+, Amiga OFS/FFS, CDFS, CP/M | Explicit hint only | 7z |

The final row preserves existing hint-based routing; it does not imply that 7z
can extract every variant. Unknown images retain the generic 7z fallback.
The `acorn` hint is a compatibility alias for the Acorn backend.

FAT probes require a non-empty data area and non-zero FAT size. FAT12/16 variants
come from the cluster count, not the formatter's descriptive type string. A FAT32
BPB must also locate its root cluster within the declared data area.

## Evidence and conflicts

Candidates carry an identity, evidence level, probe name and supporting facts.
The resolver ranks these levels from strongest to weakest:

1. **Validated:** complete FileCore structures or structural Acorn volume
   identification.
2. **Signature:** a recognised filesystem header with its required checks.
3. **Recovery:** FileCore evidence retained despite a failed checksum.
4. **Heuristic:** a plausible DFS catalogue.
5. **Hint:** an unverified declaration or caller-supplied filesystem.

The highest level wins independently of probe order. Incompatible identities at
the same highest level produce an `ambiguous` result, and extraction is withheld.
A hint cannot break this tie. An adapter's explicit hybrid volume bundle can
corroborate a subset candidate: an ADFS/AFS bundle is compatible with an independent
ADFS match. Separate ADFS and AFS candidates alone do not establish a hybrid.

With no byte evidence, a single supported hint gives a provisional `hinted`
result. Multiple possible identities remain `unknown`. For example, MBR type
`07` means NTFS, HPFS or exFAT; it does not establish NTFS. exFAT is currently
declaration context only, with no dedicated identification probe or route.

Analysis details record candidates, evidence levels, selection/rejection reasons,
probe outcomes and hint mismatches. Probe outcomes distinguish `no_match`,
`rejected`, `error` and `unavailable` from a positive `match`.
Acorn CLI exit code 2 means `no_match`; operational failures and signals mean
`error`, with process output retained for diagnosis. Cancellation propagates to
the worker without starting another extractor. Captions from rejected filesystem
hints are discarded along with those hints.

## Layouts and address ranges

Layout probes determine boundaries separately from filesystem identification:

- Decoded Nexus, ICS, HCCS and Simtec layouts retain their scheme-specific
  handling. A Simtec signature without decoded boundaries does not assert ADFS.
- Torch `XpArTiTiOnS` headers provide 512-byte-sector slot bounds and
  per-slot permission bytes; inactive or invalid slots are skipped with
  warnings and extents past the image are clipped. Each slot is probed
  independently, see [System V/Torch extraction](SYSV_EXTRACTION.md) and the
  [Torch partition format note](format_info/torch/partition_torch.md).
- AT&T UNIX PC VHB headers provide geometry, a new- or old-style 16-slice table
  and a bad-block table. Mountable slices are 1–15 (slice 0 is the kernel's
  whole-disk view). Odd-sector tracks have a spare last sector and BBT
  redirection; slices are carved as contiguous logical views, see
  [the UNIX PC VHB format note](format_info/unixpc/partition_vhb.md).
- Strong whole-volume filesystem evidence takes priority over a possible stale
  PC table. Otherwise an accepted MBR/GPT layout takes priority over a whole-image
  DFS heuristic or damaged-checksum recovery candidate.
- `PARTITION_HINTS` maps MBR codes and GPT GUIDs to possible identities. Each
  accepted extent is probed using its own bytes before extraction is queued.
  A wrong declaration is retained in the trace rather than replacing byte
  evidence.
- Layout offsets and lengths are normalised to bytes using the reported sector
  size. Extended MBR container entries are skipped while logical partitions
  remain eligible. Existing out-of-image, stale FAT-BPB and overlap checks apply;
  a truncated partition is retained when its start is present.
- Logical Acorn volumes share absolute image addresses. They are recorded as
  separate volumes, kept in one image and extracted once. Physical partitions
  are carved; Nexus printer regions remain downloadable without file extraction.

## Extending identification

For a new bounded-header format, add its `SignatureProbe` entry and a
`FILESYSTEMS` capability. For a structural format, adapt its result into a
`Candidate` in `identify_filesystem()`, assigning an evidence level based on the
checks actually performed. Update `PARTITION_HINTS` only where a declaration has
a defined meaning; broad declarations should remain candidate sets.

Add anonymous synthetic regressions for recognition, conflicts and extraction
routing. Keep staging images and their contents outside the repository. The
current regressions are in `ci/test_filesystem_identification.py`, with Acorn
layout, hybrid-volume and dispatch coverage in `ci/test_acorn_extraction.py`,
FileCore structure checks in `ci/test_adfs_detection.py`, Torch partition
coverage in `ci/test_torch_partition.py`, UNIX PC VHB/BBT coverage in
`ci/test_unixpc.py`, CPIO coverage in `ci/test_cpio.py` and System V extraction
in `ci/test_sysv_extraction.py`.
