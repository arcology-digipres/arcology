# RISC iX UFS extraction

Arcology recognises UFS1/FFS superblocks and extracts RISC iX filesystems with
the read-only [`philpem/ufsreader`](https://github.com/philpem/ufsreader) tool.
The worker image builds a pinned revision; no host filesystem mount is needed.

## Detection and extraction

The shared filesystem resolver checks the superblock at byte 8192, including
the UFS1 magic, block and fragment sizes, inode geometry and filesystem extent.
This is signature evidence. Partition labels and RISC iX slot conventions remain
hints: an entry called `Boot` may contain swap rather than a filesystem.
Extraction performs the reader's deeper structural validation and fails the job
if any directory, inode or content read fails.

The worker invokes `ufsreader --format riscix --content-only extract`. This
uses bounded reads and preserves original Unix metadata in a JSON Lines
manifest. The worker streams that manifest to a temporary file on the output
volume, hashes regular-file bytes, verifies their sizes and SHA-256 digests,
then registers the catalogue entries. Failed extraction does not register a
partial listing. The manifest is not included among extracted user files.

Support is validated for the old-format, little-endian UFS1 used by RISC iX.
Recognition of the UFS1 magic alone does not establish compatibility with every
later BSD variant. The adapter currently rejects non-UTF-8 or overlong catalogue
paths rather than silently changing their names.

## Unix entries and downloadable content

`ExtractedFile.entry_type` records `regular`, `directory`, `symlink`, `block`,
`character`, `fifo` or `socket`. Existing rows with no entry type retain their
previous regular-file/directory behaviour.

Only regular files have downloadable content. The extractor writes regular
files and directories with worker-accessible permissions; it creates no device
nodes, FIFOs, sockets or symbolic links. These entries are nevertheless present
in the catalogue and API, with their original metadata:

- inode number, full mode, UID, GID, link count and source size;
- access, modification and inode-change timestamps;
- symbolic-link targets, including a lossless hexadecimal representation;
- device word and decoded major/minor numbers for block and character devices.

RISC iX uses `major = (device >> 8) & 255` and `minor = device & 255`, as defined
in its `/usr/include/sys/types.h`. A block device can therefore be displayed as
**Unix block special 252,31**. Host operating-system device-number decoding is
not used. Inode-change time is preserved as `unix_metadata.ctime`, not presented
as a creation timestamp.

The file browser and search results display entry types and omit download links
for metadata-only entries. The shared storage/download services also reject
these entries, covering web downloads, inline streams and API downloads even
when a request supplies a UUID directly. They have no content hashes and are
not submitted to archive extraction or hash-database contribution.

## Deployment and verification

Apply the database migration (`flask db upgrade`) and rebuild the worker image.
The migration adds the `UFS` filesystem value and the nullable `entry_type` and
`unix_metadata` columns. Its downgrade remaps UFS partitions to `UNKNOWN` before
removing the metadata columns.

`ci/test_ufs_extraction.py` covers synthetic superblocks, extraction routing,
manifest ingestion, special-file display and download enforcement. A synthetic
end-to-end CLI test runs when `ufsreader` is on `PATH`; other tests use controlled
tool responses and do not require the binary. Historical images are not checked
into the repository.

The investigation used the recovery floppy from
[`sink.me.uk/RISCiX/`](http://sink.me.uk/RISCiX/) and the two
[4corn hard-disc images](https://www.4corn.co.uk/archive/riscix/).
The extractor's recursive file contents and Unix metadata were compared with
Linux's read-only `ufstype=old` driver. See
[RISC iX partitioning](format_info/acorn32bit/partition_riscix.md) for the
hard-disc layouts and image hashes.
