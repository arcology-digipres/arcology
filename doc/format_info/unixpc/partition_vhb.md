# AT&T UNIX PC (3B1) volume header and partitioning

AT&T UNIX PC hard disks and floppies begin with a 1024-byte big-endian Volume
Header Block (VHB), written by `iv`. Arcology decodes its slice table, accounts
for odd-sector track spares and bad-block redirection, and extracts System V
filesystems or CPIO archives from the resulting logical slices. See
[System V/UNIX PC extraction](../../SYSV_EXTRACTION.md) for extraction details.

## VHB layout

| Offset | Size | Meaning |
|---|---:|---|
| `0x00` | 4 | Magic `55 51 56 51` (`0x55515651`, big-endian) |
| `0x04` | 4 | Checksum adjustment (sum of all 256 BE 32-bit words = `0xffffffff`) |
| `0x08` | 6 | Disk/pack name |
| `0x0e` | 2 | Cylinders |
| `0x10` | 2 | Heads per cylinder |
| `0x12` | 2 | Physical sectors per track |
| `0x14` | 2 | Physical sectors per cylinder |
| `0x16` | 1 | Flags (`0x08` = `NEWPARTTAB`) |
| `0x17` | 1 | Stepper rate |
| `0x18` | 2 | Physical sector size (512) |
| `0x1a` | 64 | 16-entry partition table (new or old style) |
| `0x5a` | 48 | Reserved-area map (`resmap[8]`, each `uint32 block`, `uint16 count`) |
| `0x8a` | 1 | `fpulled` flag |
| `0x8b` | 640 | Automount names (16 × 40 bytes) |

The reserved-area map indexes are loader (0), bad-block table (1), dump (2),
download image (3), bootable program (4), then unused entries.

## Slice table

- **New style** (`NEWPARTTAB` set): 16 big-endian `uint32` start tracks.
  Slice `i` ends at slice `i+1`'s start track, or at the end of the disk for the
  final slice. Unused trailing slots are zero.
- **Old style**: 16 `(uint16 start_track, uint16 nsecs)` entries; `nsecs` is in
  1024-byte logical blocks.

On-disk slice 0 describes the reserved/boot/VHB area. The kernel treats device
slice 0 as the whole physical disk and refuses to mount it; mountable partitions
are slices 1–15. Arcology omits slice 0 from the mountable partition list and
preserves the reserved area as a labelled unpartitioned gap.

## Spare sectors and bad-block table

Bad-block handling exists only on disks with an **odd** physical
`sectors_per_track` (commonly 17). The last physical sector of every track is a
spare and is omitted from the logical sector stream, so logical sectors per
track = `psectrk & ~1`. Even-sector floppies (8/10 sectors) and even-sector hard
disks have no spare sectors or bad-block support.

For odd-sector disks, VHB `resmap[1]` locates the bad-block table (BBT) in
logical 1024-byte blocks on slice 0. Each 1024-byte BBT block has a checksum over
256 big-endian 32-bit words summing to `0xffffffff`; its first cell holds the
checksum and the next chained block number, and real entries start at offset 8.
Each entry is `>HHHH`:

| Field | Meaning |
|---|---|
| `cyl` | Cylinder containing the bad block |
| `badblk` | Physical sector within cylinder: `track_in_cyl * psectrk + sector` |
| `altblk` | Flat track number (`cylinder * heads + head`) of the alternate |
| `nxtind` | On-disk per-cylinder chain index (recomputed by the kernel) |

A matching logical bad sector is redirected to the last physical sector of
`altblk`, whose track may lie outside the affected slice or partition. Arcology
therefore materialises UNIX PC odd-sector slices as a **logical view**: it skips
spare sectors and substitutes BBT alternate sectors from the whole image before
filesystem/archive probing and extraction. The raw carved slice download is the
same contiguous logical-sector stream.
