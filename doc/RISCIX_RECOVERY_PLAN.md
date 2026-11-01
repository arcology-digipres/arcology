# RISC iX partition recovery: proposal for review

Status: proposal, 31 October 2026. Recovery is not implemented by this document.
The native-device-block fix is merged in [PR #784](https://github.com/philpem/arcology/pull/784)
as `6e3e879`. The proposed user experience is automatic discovery and extraction
on upload or re-analysis, with separate views for overlapping filesystems.

## Source findings

The authoritative evidence here is the Acorn SCSIDM source, pinned to
[`b40b11be6b03270497337380ed530de532333d58`](https://github.com/barryc-ro/RiscOS_2003/tree/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src).
Relevant routines are:

- [`wrtptable()` in `c/intcmds`, lines 820–913](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src/c/intcmds#L820-L913):
  writes the descriptor-selected primary table and copies at partition ends.
- [`partition()` in `c/cmds`, lines 993–1019](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src/c/cmds#L993-L1019):
  reserves table space at the beginning and end of the Unix region.
- `getparts()`, `getapart()` and `putparts()` in `c/dmpart`: reserve gaps
  between partitions and mark those receiving backup copies.
- [`scanptable()` in `c/cmds`, lines 1383–1517](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src/c/cmds#L1383-L1517):
  scans device blocks for lost tables, including old tables inside today's
  ADFS area. This version still requires `unixstartbyte()` to succeed first.
- [`chainpt()` in `c/dmutil2`, lines 558–608](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src/c/dmutil2#L558-L608):
  collapses candidates with equal timestamps. Arcology should use stronger
  identity checks rather than copy that shortcut.

For device-block size `B`, table size `T = 232` bytes and
`N = ceil(T / B)`, the primary table starts at the FileCore Unix-region
address. A marked partition's backup starts at:

```text
backup_byte = (partition.start + partition.length) * B
```

This is the first byte **after** the partition, not its last sector.
Subsequent partition defaults leave `N` blocks for the copy, plus any
alignment adjustment. The final partition may end before the last physical
block because of alignment and length rounding: checking only `EOF - B`
will miss copies.

`part_gotmap` is an in-memory bitmap used by the writer, not a field in the
232-byte table. Not every valid partition necessarily has a backup. The
table contains magic, a timestamp and eight entries; it has no checksum or
embedded device-block-size field. Its timestamp is evidence, not authority.

## Findings from the Conner images

All offsets below are absolute bytes. Copy identity was checked using
SHA-256 over all 232 bytes, including inactive slots and name padding.

| Image | Table version | Identical-copy offsets |
|---|---|---|
| CP30200 Easyfix | Descriptor-selected, 1993-04-02 | 8,396,800; 196,267,008; 213,045,248 |
| CP30200 Easyfix | Different version, dated 2001-03-31 | 2,252,800 |
| CFP1060S R260 BW96V42 | Surviving RISC iX version, 2002-03-31 | 134,414,336; 1,012,005,376; 1,062,337,536 |
| CFP1060S A540 | Descriptor-selected, 2001-04-21 16:55:38 | 210,108,416; 419,824,128; 1,062,337,536 |
| CFP1060S A540 | Different version, dated 20 seconds earlier | 1,062,337,024 |

Dates are decoded table values, not verified dates of installation or use.
The two later copies in each three-copy group match the source's
partition-end formula, using 1,024-byte blocks on CP30200 and 512-byte
blocks on the CFP1060S images.

The CP30200's descriptor-selected layout has a readable RISC iX Root. Its
newer-dated alternative lies inside the current ADFS region. Selecting the
highest timestamp would therefore replace a working, declared layout with
a conflicting historical candidate.

The R260 no longer declares a RISC iX region, but three matching copies
describe a surviving little-endian RISC iX Root. Traversal hashed 6,014
regular-file paths. It also contains a big-endian NetBSD root at byte zero
and valid ADFS structures. Readability does not establish that every file
survived later use unchanged.

The A540's `/` and `/usr` slices are non-overlapping, but their expected
superblocks contain `0x23` fill. More than 99.98% of each slice is that byte.
Valid partition tables alone do not establish an extractable filesystem.

## Proposed workflow

### 1. Run discovery automatically alongside normal extraction

Queue recovery discovery automatically for eligible disc images on upload or
re-analysis. Cheap discovery accompanies normal partition detection; a deeper
scan runs as a lower-priority follow-on worker job so ordinary extraction can
finish first. No recovery action or layout selection is required from the user.
Discovery must work even when the boot descriptor is missing or declares no
Unix region. It never rewrites the image, repairs a primary table, or removes
the existing catalogue.

The artefact page gains discovered volumes as analysis progresses. Show each
volume's filesystem, current/recovered origin, supporting copy count and status
(discovering, validating, extracting, extracted, unresolved or unreadable).
Expose table offsets, versions and validation evidence under discovery details.
An overlap notice explains that each filesystem is shown separately and that
readable files may have been changed by later disc use. Manual controls are for
retrying unresolved candidates or supplying an interpretation, not routine use.

Start with a reusable, side-effect-free SCSIDM table parser shared with the
normal detector. Keep table validation separate from device-block-unit
selection and filesystem identification.

### 2. Locate and validate table candidates

Use cheap targeted reads first: the descriptor-selected address, the tail
of the image and partition-end addresses from accepted candidates. Then
automatically schedule a bounded-memory full-image scan for aligned table magic
on eligible images, even when the primary layout is readable: CP30200 contains
an additional version outside the descriptor-selected layout. Full scans
need progress, cancellation, candidate limits and recorded scan coverage;
a capped or interrupted scan must not report that no other tables exist.

Try supported device-block sizes independently, preferring corroborated
geometry rather than assuming that today's boot record describes every
historical layout. Initially support the real-validated 512- and 1,024-byte
cases. Preserve unresolved unit interpretations; defer unvalidated ST506
addressing to [#782](https://github.com/philpem/arcology/issues/782).

For each interpretation, validate flags, non-empty in-bounds extents,
alignment, aliases and relationships between table location and partition
ends. Preserve invalid entries and reasons without extracting them. `All`
is an alias, not a filesystem to carve; an invalid `All` must not discard
otherwise valid slices. Copy agreement and a matching whole-device extent
corroborate units but do not prove filesystem content.

Group exact copies by their full table bytes, retaining every copy offset.
Retain distinct versions even when timestamps match. Record raw timestamp,
flags, names and padding, chosen or alternative block units, hashes and
validation evidence. Label a copy descriptor-selected, partition-end backup
or scan-only only when its location supports that classification.

### 3. Validate filesystem candidates and build extent relationships

Probe every usable slice independently. Names such as `Root`, `Boot` or
`Swap` remain declarations. Check superblock geometry, the root inode and
directory traversal using bounded reads before scheduling extraction.
Record the table's declared extent separately from the filesystem's
self-reported extent. Do not silently resize the partition to make an
overlap disappear.

Include independently discovered whole-image filesystems in the report.
For the R260, the NetBSD root requires BSD directory/inode interpretation:
the current RISC iX extraction default is insufficient. Validate and route
the reader variant explicitly rather than relying on byte order alone.

Build an extent graph using half-open byte ranges. Distinguish exact aliases,
disjoint ranges, containment and partial overlaps. An ADFS volume whose map
describes the whole device is an overlapping alternative; a few readable
files do not prove that all of its claimed space is unused. Allocated-block
analysis could refine this later, but must not be assumed in the first pass.

### 4. Extract every independently validated filesystem view

Automatically extract every independently validated, distinct filesystem,
including candidates absent from today's primary table. Do not pick a single
filesystem for the whole image before discovering its other volumes. Identical
extents and identities should be extracted once, with links to all supporting
table versions/copies. Do not create a second extraction of a volume already
being processed by the normal pipeline.

When independently readable filesystems overlap, extract them into separately
labelled views automatically. Extent overlap is a warning, not a reason to
require layout selection or suppress a readable view. Do not silently prefer
the newest table or merge file listings from competing views. Existing
catalogue results remain available. Distinguish overlapping readable views
from ambiguous interpretations of the same structures: unresolved block units
or reader variants remain unresolved until evidence distinguishes them; do not
launch speculative interpretations as established filesystems. Unsupported or
unrecognisable slices stay visible as raw regions with their diagnostics and
must not fall through to speculative 7z jobs.

Use existing derived-artefact and extraction jobs for accepted slices, with
stable identities based on source, extent and interpretation. Repeated
recovery should reuse those identities and completed results. Store recovery
provenance in analysis details: source offsets, table-copy/version hashes,
declared and observed extents, reader format, confidence, conflicts and errors.
Enforce existing visibility, restriction and special-file download rules.

### 5. Keep file-level overwrite attribution as a follow-up

Track allocation-based analysis in [#785](https://github.com/philpem/arcology/issues/785).
It should correlate the used data and metadata areas of overlapping filesystems
with each recovered file's extents, then annotate files potentially affected
by later allocations. Allocation overlap alone cannot establish chronology or
prove that bytes changed; report evidence, coverage and uncertainty explicitly.

Recovery should retain source coordinates, reader interpretation and overlap
provenance needed by that later analysis, but exposing allocation maps and
computing per-file overwrite warnings must not delay automatic recovery. The
first milestone reports volume-level overlaps and makes no per-file integrity
claim merely because extraction succeeded.

## Implementation and review order

1. Shared parser, copy discovery and report schema; synthetic tests for
   missing descriptors, corrupt primaries, equal timestamps/different tables,
   multiple units, out-of-bounds entries, aliases and scan limits.
2. Automatic targeted discovery and lower-priority scan scheduling, with a
   read-only discovery report and extent graph; verify the copy groups above
   without replacing normal partition-detection results.
3. Candidate validation and reader-variant routing; test old RISC iX and
   BSD-format UFS independently, including damaged root directories.
4. Automatic extraction of validated views and UI/API integration; test
   normal/recovery job deduplication, rerun idempotency, overlapping views,
   unresolved interpretations, partial job failure and existing access gates.

Acceptance checks on the real images:

- CP30200: retain the working descriptor-selected layout and expose the
  conflicting newer-dated table without replacing it. Automatically extract
  any independently validated additional filesystem as a separate view.
- R260: automatically recover the old RISC iX Root despite its absent
  descriptor and extract the disjoint NetBSD root after reader-variant
  validation. Retain readable ADFS results separately, with overlapping claims
  explicit and without requiring the user to choose a layout.
- A540: group the three matching current copies and the older distinct
  table; expose the two disjoint current slices but report missing filesystem
  evidence rather than claim successful recovery from fill data.

Automatic discovery, validation and extraction are the first milestone. The
report explains results and exceptions rather than gating extraction on a
user decision. Filesystem repair, file-by-file salvage from damaged structures
and allocation-based overwrite attribution (#785) are later work.

## First implementation

Partition detection automatically queues a lower-priority `FILESYSTEM_RECOVERY`
job for images of at least 4 MiB with Acorn-layout, ADFS or UFS evidence. The
ordinary extraction pipeline proceeds independently. Recovery scans for SCSIDM
tables even when the FileCore descriptor is missing or a primary layout works.
The initial implementation uses a streaming whole-image scan rather than a
separate targeted-read pass. Its table decoder is separate from the normal
descriptor-selected detector; both retain the same 512/1,024-byte addressing.

The report preserves full table bytes and SHA-256 identity, raw timestamps,
inactive and malformed entries, copy offsets, and partition-end corroboration
for each block-unit interpretation. Table timestamps never select a winner.
Each UFS candidate must pass a complete directory traversal with the pinned
reader. RISC iX and BSD 4.4 interpretations are tested separately; differing
successful interpretations, timeouts and work limits remain unresolved.
Normal ADFS extraction is retained; additional historical candidates currently
use the UFS reader, not arbitrary filesystem or repair tools.

Limits are explicit: 256 table versions, 4,096 total copy locations, 128
candidate validations, a 15-minute validation budget, up to 90 seconds per
reader invocation, and 64 GiB of additional carved views per job. Reader
manifests are spooled to temporary files and capped at 100,000 records of
64 KiB each. Interrupted discovery fails the job for retry; capped discovery
and validation are marked incomplete or unresolved in the report. Ordinary
file-extraction jobs retain their existing cancellation and failure handling.

Views are grouped by source extent and retain all supporting table
interpretations. Table-declared bounds and filesystem-observed bounds are
reported separately. A byte-zero filesystem without a table is carved to its
self-described extent, retaining the original probe extent in the report.
Readable overlapping views receive separate derived artefacts and extraction
jobs; normal UFS views using the same reader are not extracted twice. Repeated
recovery reuses completed extraction jobs with the same recovery identity.
The artefact page shows view status, reader, overlap warnings, limits and the
full provenance report. Unknown slices remain report entries without speculative
extraction jobs. Allocation-level attribution remains #785.

### Real-image and archive checks

The checked reader and Arcology extraction adapter were run locally on:

| Image | Recovery result |
|---|---|
| CP30200 Easyfix | Two table versions; working 1,024-byte-block Root retained in the normal pipeline without duplicate extraction. The newer alternative did not validate. |
| R260 BW96V42 | Historical RISC iX Root recovered despite the missing descriptor: 6,471 catalogue entries. The byte-zero NetBSD/BSD-format root also extracted: 1,246 entries. Both retain the normal ADFS overlap warning. |
| A540 CFP1060S | Two table versions retained; no UFS candidate validated in the predominantly `0x23`-filled slices. |
| 4corn 270 MB | Six table versions discovered; the existing readable Root was not duplicated. |
| 4corn 2 GB | One table version; the existing readable Root was not duplicated. |

These counts exclude the filesystem root directory. Successful traversal and
extraction establish readability, not historical integrity of every file.

A read-only staging inventory covered 825 raw or compressed-raw artefacts.
Header checks covered 805 uncompressed images. All 22 uncompressed images of
at least 4 MiB were additionally downloaded and fully scanned (approximately
24 GB); the only table found was in the existing CP30200-derived Unix region,
with no additional readable UFS view. All 19 compressed images were covered:
the three Conner images above and full scans of the other 16. Those other
compressed images had no SCSIDM table candidates. Smaller uncompressed images
received header checks, not complete table scans. No staging jobs or catalogue
records were changed during validation.
