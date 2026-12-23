# RISC iX UFS extraction

Arcology recognises UFS1/FFS superblocks and extracts RISC iX filesystems with
the read-only [`arcology-digipres/ufsreader`](https://github.com/arcology-digipres/ufsreader) tool.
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
later BSD variant. Overlong catalogue paths are rejected explicitly.

## Unix filename bytes

Unix names need not be UTF-8. Arcology keeps three representations separate:

- `path` and `filename` are UTF-8 storage and browsing keys. Ordinary printable
  UTF-8 components are unchanged. Invalid UTF-8, control characters and components
  beginning with the reserved `~ufs-` prefix are mapped to `~ufs-` plus their
  SHA-256 digest. A short alphanumeric extension is retained for MIME detection
  and archive/media follow-ups. The worker checks each mapped prefix for collisions
  before publishing the extraction; a collision fails rather than aliasing files.
- `unix_metadata.path_hex` retains the exact original absolute path bytes.
  `path_encoding: unix-bytes-v1` identifies this mapping. The digest alone is not
  reversible; the retained hexadecimal path is the authoritative original name.
- API `display_path` and `display_filename`, catalogue labels and attachment
  names use the original name with escaping. Invalid bytes appear as `\xff`,
  literal backslashes as `\\`, and control characters as byte or Unicode escapes.
  Thus a literal name containing `\xff` is distinguishable from a name containing
  the invalid byte `ff`. Symbolic-link targets use the same escaping and also
  retain their original hexadecimal bytes.

Mapped directory components are shared by every descendant, so nested browsing,
storage lookup and follow-up jobs use the same safe keys. The worker creates a
separate mapped output tree, preserving file content and hard links without
passing surrogate characters to JSON, PostgreSQL or object-storage keys. Unix
special entries remain metadata-only regardless of their names. No additional
database migration or reader rebuild is needed for this mapping.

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
