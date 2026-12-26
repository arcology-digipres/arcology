# Torch Unix, AT&T UNIX PC, INTERACTIVE UNIX, System V and V7/2.xBSD extraction

Arcology recognises the Torch `XpArTiTiOnS` partition header, the AT&T UNIX PC
(3B1) Volume Header Block (VHB), and INTERACTIVE UNIX disk slices. It extracts
their System V filesystems with a built-in, read-only reader. No host mount or external filesystem tool is used.
The same reader supports traditional big-, little- and PDP-11 middle-endian
layouts, 512-, 1024- and 2048-byte blocks (SysV `Fs4b`), magic-less V7 / 2.xBSD /
3BSD / 4.x superblocks, filesystems embedded in UNIX PC logical slices, and
2.9BSD `dump(8)` tapes (flat or SIMH `.tap`).

## Torch partition header

Torch Unix stores `struct dsc_frmt` at disc offset zero. The layout is:

| Offset | Size | Meaning |
|---|---:|---|
| `0x00` | 14 | Magic `ea 0c 58 70 41 72 54 69 54 69 4f 6e 53 00` (`XpArTiTiOnS`) |
| `0x0e` | 132 | 33 big-endian 32-bit partition bounds, in 512-byte sectors |
| `0x92` | 32 | Per-partition Unix permission bytes |
| `0xb2` | 78 | Controller/configuration bytes, preserved as metadata |

Partition `i` spans sectors `bounds[i]` through `bounds[i + 1]` (half-open), for
slots 0–31; there is no partition-count field. Repeated trailing bounds are the
normal sentinel for unused slots. Permission bit `0x80` grants read access and
`0x40` grants write access. A slot without the write bit is shown as read-only;
permission bytes are retained even for slots with no Unix access.

Arcology validates bounds per slot, skips empty or non-monotonic slots with
warnings, and clips a range that extends beyond the image to the available
bytes. The declared size is retained on the partition record when clipping
occurs. The pre-partition gap (the header sectors) is labelled separately and
preserved as normal unpartitioned data unless uniform. Each slot is then
identified from its own bytes: a Torch permission byte never claims a particular
filesystem, and an unidentified slot is left as downloadable raw data rather
than sent to a generic extractor.

Torch Unix is a separate, non-Acorn platform. Its partition reader is checked
first in the shared sector-zero partition dispatcher (which also holds the Acorn
schemes) because the `XpArTiTiOnS` magic is unambiguous at sector zero.

### Sample layouts

- `cdc-94211-5-torch4-root` (91,571,200 bytes, SHA-256
  `172d31da81a0f5896540eb8cece7aa9e231cc27d48e99dcf90896bfc1dadf914`)
  declares slots at sectors `[2, 176, 20300, 30450, 158550]`. Slot 0 has no
  Unix access and its superblock geometry exceeds its 89,088-byte extent; slot 2
  has no System V superblock at the expected offset (swap-like content); slots 1
  and 3 are valid System V filesystems. Data after slot 3 is preserved as
  post-partition space.
- `cdc-torch4src` (78,721,024 bytes, SHA-256
  `0010472f7ff841a244ff434f0f4461badc1ddc117dab66254febe154144d4717`)
  declares slot 3 through sector 158,450, beyond the truncated image. The slot
  is clipped with a warning. Its readable inode table and primary superblock
  support salvage with the missing tail marked as damaged. Slot 1 has a valid
  primary superblock and inode table, but its root directory block falls in a
  ddrescue-damaged region. Salvage recovers surviving directory entries and
  places orphaned inodes under `lost+found/`. Slot 3 is also missing its root
  directory data in this capture. Surviving directory entries in its
  disconnected subtrees supply 44 regular-file names.

## AT&T UNIX PC partition header and logical slices

The AT&T UNIX PC uses a 1024-byte big-endian Volume Header Block at disc offset
zero. Its full layout, slice table formats and bad-block table are documented in
[the UNIX PC VHB format note](format_info/unixpc/partition_vhb.md).

Key points for extraction:

- VHB slice 0 is the reserved/boot/VHB area; the kernel exposes device slice 0 as
  the whole physical disk and mountable partitions are slices 1–15. Arcology
  omits slice 0 and preserves the reserved area as a labelled gap.
- On odd `sectors_per_track` disks (e.g. 17), the last physical sector of every
  track is a spare and is skipped from the logical stream. The VHB bad-block
  table can redirect a logical bad sector to the spare sector of a track
  anywhere on the disk, including outside the slice.
- Arcology carves UNIX PC odd-sector slices as a contiguous **logical view**
  with spare sectors skipped and BBT alternates substituted. Even-sector 8/10
  sector floppies are already contiguous. ddrescue sidecar maps are translated
  through the same mapping (damage to an alternate marks the logical sector it
  backs; damage to an unused spare or the superseded bad sector is ignored).
- A slice containing CPIO (optionally compressed with Unix `compress`) is
  identified as an archive and its raw downloadable partition artefact keeps a
  `.cpio` / `.cpio.Z` filename. CPIO support covers old ASCII (`070707`), binary
  (`070707` both byte orders), new ASCII (`070701`/`070702`) and `.Z` LZW
  streams.

## INTERACTIVE UNIX disk slices

An INTERACTIVE UNIX disk can store a Volume Table of Contents (VTOC) inside
an MBR `0x63` partition. With 512-byte sectors, the Physical Descriptor
Information (PDINFO) starts at sector 29 relative to that partition. The
little-endian PDINFO magic `0xca5e600d` is at `+0x04`. The VTOC byte offset
(relative to the MBR partition) and length are at `+0x54` and `+0x58`.

The VTOC begins with little-endian magic `0x600ddeee` and has a slice count at
`+0x10`. The slice table starts at `+0x3c` and has up to 16 entries. Each
12-byte entry contains a 16-bit tag, 16-bit flags, 32-bit absolute starting LBA
and 32-bit sector count. Arcology checks that slice 0 describes the enclosing
MBR partition and confirms that the declared child ranges fit and do not
overlap. An invalid VTOC leaves the original MBR partition available.

Arcology probes mountable Unix slices using their own bytes. Swap, boot,
non-Unix and alternate-sector slices are retained as raw data. The extractor
reads contiguous slice bytes. Software alternate-sector remapping is outside
this implementation.

On [rz25e-scsi0](https://arco-staging.philpem.me.uk/items/301e4a57-acc4000/artefacts/rz25e-scsi0),
the UNIX MBR partition starts at LBA 2048. Root is VTOC slice 1 at LBA 6144
and `/usr` is slice 3 at LBA 149504. Both contain little-endian, 1024-byte-block
System V filesystems with 4-byte-aligned superblock fields.

## Sybase SQL Server devices

During partition analysis, INTERACTIVE UNIX VTOC slices tagged `OTHER` are
checked for the little-endian Sybase SQL Server 4.2 device profile observed on
the ACC4000 images. Identification checks the allocation page together with
catalog or log page structure. The master catalog supplies logical database
allocations and raw-device paths. On the artefact page, Arcology links a
declared device to a visible raw slice on the same item when its VTOC slot,
device size, database ID, role and starting logical page match uniquely.

Arcology keeps every detected device downloadable as a raw image. When its
system catalog is readable, the drive's partition analysis publishes a schema
CSV with the user tables and their column names, declared types, byte widths
and nullability. Schema files inherit access from their source disk. The CSV
contains catalog metadata. Row export and transaction-log replay are outside
this reader's scope.

## System V / V7 filesystem layout

The traditional Unix (s5fs) filesystem uses 512-, 1024- or 2048-byte blocks and
big-, little- or PDP-11 middle-endian integers:

- The primary System V superblock is 512 bytes at filesystem offset `0x200`.
  `s_isize` (`u16`) at `+0` is the absolute index of the first data block;
  `s_fsize` (`u32`) at `+2` is the total number of blocks. The traditional
  layout has magic `0xfd187e20` at `+0x1f8` and type/version at `+0x1fc`; the
  AT&T UNIX PC `struct filsys` places magic at `+0x1f0` and type at `+0x1f4`.
  Type `1` selects 512-byte blocks, `2` selects 1024 and `3` selects 2048
  (SysV `Fs4b`). The little-endian, 4-byte-aligned layout used by
  INTERACTIVE UNIX shares the traditional magic and type offsets. Its
  `s_fsize` is at `+4`, and fields from `s_time` through `s_fpack` are
  6 bytes later than in the packed layout.
- Magic-less V7 / 2.xBSD / 3BSD / 4.x images place their superblock in block 1
  (offset `block_size`). They are identified by self-consistent geometry
  against the image length, a valid root inode and readable `.`/`..` entries.
  The 1024-byte UCB_NKB profile has 7 inode address slots (4 direct); the 512-
  and 2048-byte profiles have 13 slots (10 direct). System V dialect images
  keep 13 slots (10 direct) at all supported block sizes.
- The `0x200` superblock is authoritative for Torch/UNIX PC System V images.
  S5FS-generated 2048-byte SysV (`Fs4b`) images place the superblock in block 1
  at `0x800`; that primary layout is also recognised. Some Torch images contain
  an unrelated older superblock at `0x400`; it is deliberately ignored and
  never used as a backup (which also keeps the ambiguous 1024-byte block-1
  offset excluded).
- Superblock metadata is decoded into the analysis details: V7 `s_fsmnt` or
  SysV `s_fname`/`s_fpack` volume labels, SysV clean-state marker `s_state`,
  free totals `s_tfree`/`s_tinode`, `s_time` and interleave `s_dinfo`.
- Inodes are 64 bytes in the table starting at block 2 (`2 * block_size`).
  Inode `n` is at `2 * block_size + (n - 1) * 64`; inode 2 is the root
  directory. The mode and link count are `u16` at `+0`/`+2`, UID/GID at
  `+4`/`+6`, size `u32` at `+8`, and 3-byte block pointers at `+0x0c`.
  Timestamps are `u32` at `+0x34`, `+0x38` and `+0x3c`.
- The inode has direct pointers followed by single, double and triple indirect
  blocks. Indirect blocks contain 4-byte block numbers; all integer and pointer
  fields follow the detected byte order. PDP-11 32-bit fields are word-swapped
  middle-endian and its 3-byte block addresses use the `l3` `hi lo mid` order.
  All block numbers are absolute filesystem block indexes
  (`block * block_size`), not offsets relative to `s_isize`.
- Directories contain 16-byte records: an inode number and a 14-byte NUL-padded
  name. Symbolic links are block-stored, unlike later Unix filesystems with
  inline targets. Device inodes use the RISC iX/Torch encoding
  `major = (device_word >> 8) & 0xff`, `minor = device_word & 0xff`.

Identification of System V images requires the magic, a valid block-size type,
valid `s_isize`/`s_fsize` geometry and a readable root directory inode. For
unknown whole-image uploads the root directory block must begin with its `.`
and `..` entries; a truncated or zeroed root is reported as incomplete rather
than promoted as a complete volume.

When the primary magic is absent, identification also accepts magic-less V7 /
2.xBSD superblocks, a validated alternate System V superblock copy (scanned in
a bounded prefix, excluding the stale `0x400` slot) or geometry carved from a
plausible inode table starting at block 2. The latter two are recorded at
`RECOVERY` evidence level so a real signature or validated filesystem still
wins a conflict.

## 2.9BSD dump tapes

Flat `dump(8)` tapes and SIMH `.tap`-framed tapes are recognised from the
record header (MAGIC 60011, checksum 84446) in PDP-11, little- or big-endian
byte order. Extraction parses `TS_TAPE`, `TS_CLRI`, `TS_BITS`, `TS_INODE`,
`TS_ADDR` continuation records and `TS_END`, rebuilding inodes and data into a
temporary scratch file so file contents are read without holding the whole tape
in RAM. Metadata (mode, UID/GID, link count, timestamps, device numbers),
directory contents and files are extracted through the same catalogue path as
disk images; record checksums are verified. The `TS_CLRI`/`TS_BITS` inode maps
are skipped rather than applied. Because a dump tape has no filesystem-size
field, declared inode sizes are bounded by the tape's actual data size (with a
small floor for sparse files), and the cumulative declared size of accepted
inodes is bounded by the same budget, so a tiny malformed tape cannot expand
into gigabytes of zero-filled output.

## Extraction and metadata

`worker/arcworker/tools/sysv.py` reads only within the filesystem extent and
materialises regular files and directories; symbolic links, block/character
devices, FIFOs and sockets are catalogue metadata only and never become host
nodes or links.

A healthy filesystem is extracted strictly and publishes no partial tree on
inconsistency. If strict extraction fails, salvage recovery is attempted unless
disabled by the caller:

- The reader tries the primary superblock, then validated alternate copies
  found by scanning the image, then geometry carved from the inode table.
  A clipped Torch partition can be salvaged when the primary superblock fits
  the partition table's declared extent and the available bytes contain the
  inode table and a valid root inode. Both the primary superblock and the
  root inode must be readable according to any supplied ddrescue map. The
  reader marks the missing tail as damaged. The captured byte count limits
  total regular-file output, including each hard-link path, and independently
  bounds directory salvage and auditing. Truncated images without such a
  partition bound still fail.
- The root directory is traversed when readable. Salvage skips directory
  records that overlap unreadable bytes and keeps records in readable parts
  of the same block. Unreferenced child inodes are recovered from the inode
  table.
- Inodes whose names were lost (for example because the root or parent
  directory block was zeroed) are published under `lost+found/inode_<n>`, with
  their original relative subtree names preserved where those directory blocks
  survive. Directory entries whose parent could not be read are placed at the
  top of this synthetic directory.
- Files whose data blocks are known damaged are relocated under
  `lost+found/<original path>` (for example `bin/foo` becomes
  `lost+found/bin/foo`) so they cannot be mistaken for healthy originals;
  synthetic parent directories are created as needed and `unix_metadata`
  records `original_path`.
- Unreadable block pointers and damaged data blocks are filled with a
  conspicuous repeating marker (`<<<BAD SECTOR>>>`) rather than
  nulls, and marked in `unix_metadata` (`damaged_blocks`, plus `recovered` for
  orphaned or damaged entries) instead of aborting the whole filesystem. Set
  the `damaged_block_fill` analysis/upload hint to `null` (or `zeros`) to
  request null fill instead. True filesystem holes remain zero-filled.
- If a ddrescue `.map` file was bundled alongside the image as a sidecar
  artefact, extraction retrieves it and treats every run not marked `+` as
  damaged. Map offsets are translated through the partition start-byte hint
  for carved partitions. Malformed or non-map sidecars are ignored with an
  error recorded in `sysv_ddrescue_map`; they never fail extraction.
- The result carries a `recovery` object recording the superblock source
  (`primary`, `backup` or `carved`), offset, orphaned-inode and relocated-file
  counts, map summary and bounded warnings; the extraction analysis records it
  as `sysv_recovery` in details.
- Every extraction runs a read-only fsck-style integrity audit and records it as
  `sysv_integrity`: block ownership (out-of-range, multiply referenced), the
  chained free list (loops, free-and-used, lost blocks, superblock totals),
  directory references (dangling/out-of-range inodes, `.` self-reference),
  link-count mismatches, connectivity orphans (inode 1 is the bad-block list and
  is exempt) and surviving deleted directory names (zeroed inode slot with a
  retained 14-byte name). Findings are reported without failing extraction.
  Superblock metadata is recorded as `sysv_superblock`; dump tapes add
  `sysv_dump`. A decoded volume label is used as the partition label when no
  hint supplies one.

The catalogue uses the same Unix byte-name mapping and `unix_metadata` schema as
UFS extraction: original path bytes (`path_hex`), inode, mode, link count, UID,
GID, size, `atime`/`mtime`/`ctime`, symlink targets (display and hex), device
word and decoded major/minor, and text encoding where detected. Hard links
appear as separate catalogue paths sharing the same inode metadata. The
`sysv` filesystem value is recorded in partitions; the migration adds `SYSV` to
the PostgreSQL `filesystemtype` enum and remaps it to `UNKNOWN` on downgrade.

Synthetic coverage lives in `ci/test_torch_partition.py`,
`ci/test_sysv_extraction.py`, `ci/test_sysv_s5fs.py`, `ci/test_unixpc.py` and
`ci/test_cpio.py`; historical images are not stored in the repository.
