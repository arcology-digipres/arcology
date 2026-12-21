# Torch Unix, AT&T UNIX PC and System V filesystem extraction

Arcology recognises the Torch `XpArTiTiOnS` partition header and the AT&T UNIX PC
(3B1) Volume Header Block (VHB), and extracts their System V filesystems with a
built-in, read-only reader. No host mount or external filesystem tool is used.
The same reader supports traditional big- or little-endian System V layouts,
512- or 1024-byte blocks, and filesystems embedded in UNIX PC logical slices.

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
  is clipped with a warning; its filesystem is not extracted. Slot 1 has a valid
  primary superblock and inode table, but its root directory block falls in a
  ddrescue-damaged region. Salvage extraction recovers the surviving directory
  tree and orphaned inodes under `lost+found/` rather than failing the whole
  partition. Slot 3 has scattered damaged directory blocks; salvage skips those
  blocks and recovers the rest of the filesystem.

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

## System V filesystem layout

The System V filesystem uses 512- or 1024-byte blocks and big- or little-endian
integers:

- The primary superblock is 512 bytes at filesystem offset `0x200`.
  `s_isize` (`u16`) at `+0` is the absolute index of the first data block;
  `s_fsize` (`u32`) at `+2` is the total number of blocks. The traditional
  layout has magic `0xfd187e20` at `+0x1f8` and type/version at `+0x1fc`; the
  AT&T UNIX PC `struct filsys` places magic at `+0x1f0` and type at `+0x1f4`.
  Type `1` selects 512-byte blocks and type `2` selects 1024-byte blocks.
- The `0x200` superblock is authoritative. Some Torch images also contain an
  unrelated older superblock at `0x400`; it is deliberately ignored and never
  used as a backup.
- Inodes are 64 bytes in the table starting at block 2 (`2 * block_size`).
  Inode `n` is at `2 * block_size + (n - 1) * 64`; inode 2 is the root
  directory. The mode and link count are `u16` at `+0`/`+2`, UID/GID at
  `+4`/`+6`, size `u32` at `+8`, and thirteen 3-byte block pointers at
  `+0x0c..+0x32`. Timestamps are `u32` at `+0x34`, `+0x38` and `+0x3c`.
- Each inode has ten direct pointers followed by single, double and triple
  indirect blocks. Indirect blocks contain 4-byte block numbers; all integer
  and pointer fields follow the detected byte order. All block numbers are
  absolute filesystem block indexes (`block * block_size`), not offsets
  relative to `s_isize`.
- Directories contain 16-byte records: an inode number and a 14-byte NUL-padded
  name. Symbolic links are block-stored, unlike later Unix filesystems with
  inline targets. Device inodes use the RISC iX/Torch encoding
  `major = (device_word >> 8) & 0xff`, `minor = device_word & 0xff`.

Identification requires the magic, version 2, valid `s_isize`/`s_fsize`
geometry and a readable root directory inode. For unknown whole-image uploads
the root directory block must begin with its `.` and `..` entries; a truncated
or zeroed root is reported as incomplete rather than promoted as a complete
volume.

When the primary magic is absent, identification also accepts recovery
evidence: a validated alternate superblock copy (scanned in a bounded prefix,
excluding the stale `0x400` slot) or geometry carved from a plausible inode
table starting at block 2. Both are recorded at `RECOVERY` evidence level so a
real signature or validated filesystem still wins a conflict.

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
  Recognised-but-truncated superblocks still fail rather than being treated as
  absent.
- The root directory is traversed when readable. Damaged directory blocks are
  skipped with warnings, and their unreferenced child inodes are recovered from
  the inode table.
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

The catalogue uses the same Unix byte-name mapping and `unix_metadata` schema as
UFS extraction: original path bytes (`path_hex`), inode, mode, link count, UID,
GID, size, `atime`/`mtime`/`ctime`, symlink targets (display and hex), device
word and decoded major/minor, and text encoding where detected. Hard links
appear as separate catalogue paths sharing the same inode metadata. The
`sysv` filesystem value is recorded in partitions; the migration adds `SYSV` to
the PostgreSQL `filesystemtype` enum and remaps it to `UNKNOWN` on downgrade.

Synthetic coverage lives in `ci/test_torch_partition.py`,
`ci/test_sysv_extraction.py`, `ci/test_unixpc.py` and `ci/test_cpio.py`;
historical images are not stored in the repository.
