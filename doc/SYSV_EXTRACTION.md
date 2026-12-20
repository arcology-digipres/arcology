# Torch Unix and System V filesystem extraction

Arcology recognises the Torch `XpArTiTiOnS` partition header and extracts its
System V filesystems with a built-in, read-only reader. No host mount or
external filesystem tool is used.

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
  is clipped with a warning; its filesystem is not extracted. Slot 1 has valid
  System V metadata but a zeroed root directory and extraction fails cleanly.

## System V filesystem layout

The Torch Unix filesystem is the traditional System V filesystem with 1,024-byte
blocks, big-endian integers:

- The primary superblock is 512 bytes at filesystem offset `0x200` (block 0).
  `s_isize` (big-endian `u16`) is at `+0` and is the absolute index of the first
  data block; `s_fsize` (big-endian `u32`) at `+2` is the total number of blocks.
  Magic `0xfd187e20` is at superblock offset `0x1f8` and version/type `2` at
  `0x1fc`.
- Only the `0x200` superblock is authoritative. Some images also contain an
  unrelated older superblock at `0x400`; it is ignored.
- Inodes are 64 bytes in the table starting at block 2 (`0x800`). Inode `n` is
  at `0x800 + (n - 1) * 64`; inode 2 is the root directory. The mode and link
  count are big-endian `u16` at `+0`/`+2`, UID/GID at `+4`/`+6`, size `u32` at
  `+8`, and thirteen 3-byte block pointers at `+0x0c..+0x32`. Timestamps are
  big-endian `u32` at `+0x34`, `+0x38` and `+0x3c`.
- Each inode has ten direct pointers followed by single, double and triple
  indirect blocks. Indirect blocks contain 256 big-endian 4-byte block numbers.
  All block numbers are absolute filesystem block indexes (`block * 1024`), not
  offsets relative to `s_isize`.
- Directories contain 16-byte records: big-endian `u16` inode and a
  14-byte NUL-padded name. Symbolic links are block-stored, unlike later Unix
  filesystems with inline targets. Device inodes use the RISC iX/Torch encoding
  `major = (device_word >> 8) & 0xff`, `minor = device_word & 0xff`.

Identification requires the magic, version 2, valid `s_isize`/`s_fsize`
geometry and a readable root directory inode. For unknown whole-image uploads
the root directory block must begin with its `.` and `..` entries; a truncated
or zeroed root is reported as incomplete rather than promoted as a complete
volume.

## Extraction and metadata

`worker/arcworker/tools/sysv.py` reads only within the filesystem extent and
fails without publishing a partial tree if geometry, inode pointers, directory
entries or file sizes are inconsistent. It materialises regular files and
directories; symbolic links, block/character devices, FIFOs and sockets are
catalogue metadata only and never become host nodes or links.

The catalogue uses the same Unix byte-name mapping and `unix_metadata` schema as
UFS extraction: original path bytes (`path_hex`), inode, mode, link count, UID,
GID, size, `atime`/`mtime`/`ctime`, symlink targets (display and hex), device
word and decoded major/minor, and text encoding where detected. Hard links
appear as separate catalogue paths sharing the same inode metadata. The
`sysv` filesystem value is recorded in partitions; the migration adds `SYSV` to
the PostgreSQL `filesystemtype` enum and remaps it to `UNKNOWN` on downgrade.

Synthetic coverage lives in `ci/test_torch_partition.py` and
`ci/test_sysv_extraction.py`; historical images are not stored in the repository.
