# RISC iX partitioning (SCSIDM and ST506)

Arcology recognises the FileCore RISC iX descriptor, carves the ADFS volume
and usable Unix slices, and preserves table metadata. Supported UFS1/FFS
filesystems use the [UFS extraction pipeline](../../UFS_EXTRACTION.md);
a partition's name does not identify its filesystem. Swap is retained as raw data.

## Sources and authority

For the FileCore structures, see the [FileCore guide, sections 2.1–2.2](filecore_guide.md#21-the-disc-record)
and the [FileCore PRM, “The boot block”](https://www.riscos.com/support/developers/prm/filecore.html).
ADFS/FileCore and formatting-tool source takes precedence where the PRM
disagrees. The pinned Acorn source references below make the evidence reproducible:

- [FileCore `Doc/BootBlock`](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/FileSys/FileCore/Doc/BootBlock)
  and [HForm `bas/!RunImage`](https://github.com/barryc-ro/RiscOS_2003/blob/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/HForm/bas/%21RunImage): boot block and checksum writer.
- [SCSIDM source directory](https://github.com/barryc-ro/RiscOS_2003/tree/b40b11be6b03270497337380ed530de532333d58/RiscOS/Sources/Utilities/Patches/SCSIDM/src):
  `h/partition` defines the descriptor and geometry macros; `h/ps_direct`
  defines the table; `c/dmpart` writes it and computes the checksum.
- [Linux Acorn partition reader](https://github.com/torvalds/linux/blob/master/block/partitions/acorn.c):
  corroborates format IDs 1 (MFM/ST506) and 2 (SCSI), both using the same
  RISC iX table parser with 512-byte block addresses. This is secondary
  interoperability evidence for ST506, not an original ST506 formatter specification.

## FileCore descriptor

The boot block occupies bytes `0xC00–0xDFF`, independently of the device's
sector size. All offsets below are relative to `0xC00`.

| Offset | Size | Meaning |
|---|---|---|
| `0x1C0` | 60 | FileCore disc record |
| `0x1FC` | 1 | Low nibble: foreign format; high nibble: reserved flags |
| `0x1FD` | 2 | Little-endian start cylinder of the foreign region |
| `0x1FF` | 1 | Boot-block checksum |

The PRM lists format 1 for RISC iX; SCSIDM's `RISCiXDISCFORMAT` is 2.
Arcology accepts both, subject to a valid checksum and bounded geometry.
The checksum follows HForm/SCSIDM: add bytes `0x1FE` down to zero with
8-bit carry into the next addition; discard the final carry.

The Unix-region byte offset is:

```text
start_cylinder × physical_heads × sectors_per_track × (1 << log2_sector_size)
```

For sequenced sides, disc-record `lowsector` bit 6 means the stored head
count is one less than the physical count. The ADFS extent starts at byte
zero and ends at the smaller of the disc-record `disc_size` and the
Unix-region start. The size field can describe the entire device, including
the foreign region, as on the RISC iX 1.21 sample below. Preserve that original
size as metadata; do not reject the layout because it exceeds the Unix-region
start. Neither extent is inferred from a Unix partition name.

## RISC iX table

The table begins at the Unix-region offset. Integer fields are little-endian
32-bit values; the layout is 232 bytes:

| Offset | Size | Meaning |
|---|---|---|
| `0` | 4 | Magic `0x4A657320` (stored bytes `20 73 65 4A`) |
| `4` | 4 | Timestamp, preserved without interpreting its epoch |
| `8` | 224 | Eight 28-byte partition entries |

Each entry contains:

| Entry offset | Size | Meaning |
|---|---|---|
| `0` | 4 | Start block, absolute from device block zero |
| `4` | 4 | Length in blocks |
| `8` | 4 | Flags: bit 0 valid, bit 1 read-only |
| `12` | 16 | Name, normally NUL-terminated |

**Do not add the Unix-region offset to an entry's start address.**
SCSIDM uses device-block units; Linux's compatible reader assumes 512-byte
blocks. Arcology uses the FileCore sector size for table extents on validated
512- and 1,024-byte-sector layouts. The TNMOC CP30200 sample confirms 1,024-byte
units: Root starts one device block after the table, its UFS extent agrees with
the table length, and `All` spans the image. Other sector sizes retain the
undivided Unix region until their addressing convention can be verified.

Slots conventionally identify Root (0), Boot (1), Swap (6) and All (7).
SCSIDM's revision history says Boot was removed for SCSI devices in June
1989, so slot 1 is not required. Names and raw name bytes, flags, slot
numbers, timestamp, descriptor and geometry are retained in analysis details.

## Aliases, overlaps and incomplete tables

- A valid `All` entry (or slot 7) spanning the device is metadata only.
- An entry matching the ADFS extent aliases that volume, which is carved once.
- Other entries must be non-empty, wholly within the image, and start within
  the foreign region. Invalid entries are retained as metadata with warnings.
- Overlapping Unix entries remain separate downloadable slices and generate
  warnings. Gap calculation uses the union of their extents.
- A missing, truncated or unsupported table leaves the validated descriptor's
  entire Unix region available as one raw slice. If a decoded table has no
  usable Unix entries, the same fallback applies.
- Non-uniform gaps are preserved by the normal partition pipeline. Uniform
  gaps are omitted with a note. The table remains in its owning raw slice
  or preserved non-uniform gap.

The synthetic ADFS row uses index 8, outside the table's slots 0–7; a Boot
alias supplies its slot instead. The undivided-region fallback uses index 9.
Byte probes decide filesystem identity. Unsupported Unix slices and swap
receive visible partition rows without queuing a speculative generic extractor.
Strong byte evidence for an existing supported filesystem can enable its
normal extraction path for a Unix- or swap-labelled slice. Weak hints and
heuristics leave both kinds raw-only.

Partition declarations share the `partition_type` metadata structure with
MBR and GPT: `scheme`, original `value`, `source`, intended-use `kind`,
`description` and `filesystem_hints`. MBR/GPT values are their type byte or
GUID. RISC iX has no explicit type field: its `adfs`, `unix` and `swap`
classifications record whether they came from the FileCore record,
descriptor, or table slot/name convention. They do not identify the filesystem
stored in a Unix slice. Raw names, slots and flags remain available separately.

## Real-image validation

The [4corn RISC iX 1.21 archive](https://www.4corn.co.uk/archive/riscix/riscix121chdimage.zip)
contains `hdimage`, 270,749,696 bytes, with SHA-256
`039e9ceaa2fd0e898206ece797e74c2278f5884ad8be0afdaf9b9100172c7740`.
The detector recognises its valid format-2 SCSIDM descriptor and table:

| Region | Start byte | Length in bytes |
|---|---:|---:|
| ADFS `2508_0807` | 0 | 62,976,000 |
| Table slot 0, `Root` | 62,976,512 | 186,777,600 |
| Table slot 1, `Boot` | 249,754,624 | 20,994,048 |

Its geometry is 512-byte sectors, 125 sectors per track and two heads;
the foreign region starts at cylinder 492, byte 62,976,000. The FileCore
size is the full image size. `Boot` is a separate Unix slice here, not an
ADFS alias. `Swap` is an inactive zero-length entry. `All` spans the image
and is retained as metadata. The parser regression reproduces these structural
fields in a sparse synthetic image without including the media payload.

The installed `/etc/fstab` in both hard-disc samples configures `/dev/sd0b`
as swap despite its table name `Boot`. Neither has FFS magic at the normal
superblock location in that slice. The label alone must not select a reader.

The [4corn 2 GB image](https://www.4corn.co.uk/archive/riscix/riscix121chdimage2G.zip)
contains `hdimagebig.hdf`, 2,146,435,072 bytes, with SHA-256
`e3c82a66c49ae122c3d1f881befe9f9191159282b7d44588191857cc4f888dec`.
It also has a valid format-2 SCSIDM descriptor and table:

| Region | Start byte | Length in bytes |
|---|---:|---:|
| ADFS `3004_0230` | 0 | 63,438,848 |
| Table slot 0, `Root` | 63,439,360 | 2,062,000,128 |
| Table slot 1, `Boot` | 2,125,440,000 | 20,994,048 |

Its geometry is 512-byte sectors, 64 sectors per track and 16 heads;
the foreign region starts at cylinder 121. The FileCore size and `All`
entry both describe 2,146,435,584 bytes, one sector beyond the actual file.
The detector retains the three in-bounds regions and warns about the invalid
`All` extent. `Swap` is inactive. This is an additional SCSI layout check,
not validation of ST506 support or Unix filesystem extraction.

### TNMOC Conner images

The images in [TNMOC 2026-10-30](https://arco-staging.philpem.me.uk/items/a62048bc-tnmoc-2026-10-30)
were inspected in October 2026. Structural regression fixtures contain no media payload.

- **CP30200 Easyfix AP99XQ3:** 213,047,296 bytes; 1,024-byte sectors,
  50 sectors per track and four heads. The table starts at cylinder 41,
  byte 8,396,800. Root is at byte 8,397,824, length 187,869,184; slot 1
  is at byte 196,268,032, length 16,777,216. Table addresses are absolute
  1,024-byte device blocks. Root is little-endian UFS1/FFS; extraction
  produced 7,243 entries excluding its root directory, with 6,716 regular files.
- **CFP1060S A540:** valid SCSIDM table, with `/` and `/usr` extents at
  bytes 210,108,928 and 419,824,640. Both expected superblocks contain
  `0x23` fill. More than 99.98% of each extent is that fill byte; the table
  alone is insufficient evidence that an extractable filesystem survives.
- **CFP1060S R260 BW96V42:** its boot descriptor no longer declares a
  foreign region. A big-endian filesystem at byte zero identifies itself
  as NetBSD 1.5. A surviving SCSIDM table at byte 134,414,336 describes an
  older Root at byte 134,414,848, length 877,590,528. That little-endian
  filesystem identifies itself as RISC iX 1.21; recursive traversal read and
  hashed 6,014 regular-file paths. The image also retains valid ADFS structures.
  These overlapping historical layouts require explicit recovery handling;
  the normal descriptor-based detector does not search for stale tables or
  establish which historical files have been overwritten.

## ST506 recovery-media leads

The [Granada Microcare recovery instructions, dated 1 August 1990](https://chrisacorns.computinghistory.org.uk/docs/Acorn/Misc/GrenadaReadMe.txt)
state that the supplied ADFS utilities disc contained `st506form2`, and that
the formatter was intended for the RISC iX 1.13 upgrade disc. The three
recovery floppies created by its scripts are a separate set; obtaining those
alone does not establish that the formatter is included.

The [Stardot ST506 discussion](https://stardot.org.uk/forums/viewtopic.php?t=11154)
includes a report of original `st506form2` version 1.5 and a restored 1.15
installation. Its downloadable HForm-iX replacement explicitly omits the
RISC iX defect list and makes assumptions about the layout, so it cannot
serve as the original formatter specification. No original ST506 drive image
or formatter download was verified during this investigation.

## Validation limits

Parser and worker tests use synthetic images with source-derived structures,
including format IDs 1 and 2. The real-image check above validates SCSIDM
partition detection; the TNMOC CP30200 check also exercises UFS extraction.
Real ST506 media have not yet been validated. Sector sizes other than 512
and 1,024 bytes and other ST506 layouts remain unsupported. Track original
ST506-media validation in [#782](https://github.com/philpem/arcology/issues/782).
