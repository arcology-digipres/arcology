"""
Partition detection tools.

Tools for detecting partitions and filesystems in raw disc images.
Supports:
- sfdisk - Standard MBR/GPT partition tables and nested INTERACTIVE UNIX VTOCs
- Acorn partitioning schemes (ICS/Baildon IDEFS, HCCS, Simtec, and future additions)
- ADFS signature detection - Acorn ADFS filesystem heuristics
- file command - Generic format identification

All partitioning scheme detectors normalise their output to byte-based
offsets (start_byte / size_bytes) so that the downstream carving and
gap-detection code in analysis.py doesn't need to care about sectors,
CHS geometry, or any other addressing mode.

Adding a new Acorn partition scheme
-----------------------------------
1. Write a ``_detect_<scheme>`` function that returns a dict with at
   least ``detected`` (bool) and ``partitions`` (list of dicts with
   ``index``, ``start_byte``, ``size_bytes``, ``filesystem``).
2. Call it from ``detect_acorn_partitions()`` in the appropriate
   priority order.
"""

import json
import os
import struct
from pathlib import Path
from ..config import log
from .base import run_tool_with_output, tool_result

# =========================================================================
# Filecore disc-record helpers (shared by HCCS, Simtec, future schemes)
# =========================================================================

# Absolute disc offset of the Filecore boot block (512 bytes)
FILECORE_BOOT_BLOCK_OFFSET = 0xC00

# Size of the Filecore boot block
FILECORE_BOOT_BLOCK_SIZE = 0x200

# Offset of the hardware-dependent information field within the
# Filecore boot block.  Partition schemes (HCCS, Simtec, etc.) store
# their magic and metadata here.
FILECORE_BB_HWDEP_OFFSET = 0x1B0

# Offset of the disc record within the boot block
FILECORE_BB_DISC_RECORD_OFFSET = 0x1C0

# Disc record field offsets (relative to disc record start)
_DR_DISC_SIZE = 0x10      # ui32le: disc/partition size in bytes
_DR_DISC_NAME = 0x16      # 10 bytes, CR or null terminated


def _validate_filecore_boot_block_checksum(boot_block: bytes) -> bool:
    """Validate a 512-byte FileCore boot block checksum.

    Follow HForm FNsum and FileCore/Doc/BootBlock: walk backwards from 0x1FE to zero,
    passing carry to the next addition, without folding the final carry.

    Reference: filecore_guide.md, section 2.2 (PRM vol. 2, ch. 28).
    """
    if len(boot_block) < FILECORE_BOOT_BLOCK_SIZE:
        return False
    s = carry = 0
    for byte in reversed(boot_block[:511]):
        total = s + byte + carry
        s, carry = total & 255, total >> 8
    return s == boot_block[511]


# =========================================================================
# SJ Research Nexus Disc Sharer constants
# =========================================================================

# Absolute byte offset of the Nexus partition table on disc
NEXUS_TABLE_OFFSET = 0x20000

# Four-byte magic at offset 0 of the partition table
NEXUS_TABLE_MAGIC = b'Net1'

# Size of the partition table header
NEXUS_TABLE_HEADER_SIZE = 16

# Size of each partition entry
NEXUS_TABLE_ENTRY_SIZE = 16

# Maximum partition entries: 240 data bytes / 16 bytes each
NEXUS_TABLE_MAX_ENTRIES = 15

# Sector size (bytes) assumed for all Nexus disc images
NEXUS_SECTOR_SIZE = 512

# Filesystem label used for Printer partitions (flag bit 3, mask 0x08).
# Printer partitions are not Filecore formatted; they contain print-spool
# data only and cannot be decoded as ADFS.
# • 'other' — register as a downloadable artefact, skip ADFS extraction (default)
# • None    — omit printer partitions from the partition list entirely
#             (they will appear as unpartitioned gaps in the output)
# • any str — use that string as the filesystem label without checking
NEXUS_PRINTER_FILESYSTEM = 'other'


# =========================================================================
# ICS / Baildon Electronics partition table constants
# =========================================================================
# "IDEFS" was used by several RISC OS IDE manufacturers; function and
# constant names use the "ICS" prefix to unambiguously identify the
# ICS/Baildon/APDL variant documented in partition_ics_idefs.md.

# Sector size is always 512 bytes for ICS IDEFS
ICS_SECTOR_SIZE = 512

# Partition table occupies sector 0 (first 512 bytes of the drive)
ICS_PARTITION_TABLE_SIZE = 512

# Maximum RISC OS partitions supported by ICS IDEFS
ICS_MAX_PARTITIONS = 4

# Checksum seed: ASCII "Part" as a little-endian uint32
ICS_CHECKSUM_SEED = 0x50617274

# Offset of total disc capacity (uint32le, in sectors) within sector 0
ICS_TOTAL_CAPACITY_OFFSET = 0x1F8

# Offset of checksum (uint32le) within sector 0
ICS_CHECKSUM_OFFSET = 0x1FC

# Size of each partition entry (two uint32le: start_sector, size_sectors)
ICS_ENTRY_SIZE = 8

# Maximum number of partition entries that fit before the capacity/checksum
# fields: 504 bytes / 8 bytes per entry = 63
ICS_MAX_ENTRIES = ICS_TOTAL_CAPACITY_OFFSET // ICS_ENTRY_SIZE

# Offset of the ICS protection flags byte within the boot block
ICS_PROTECTION_OFFSET = 0x1A7

# Offset of the password hash words within the boot block (2 x uint32le)
ICS_PASSWORD_HASH_OFFSET = 0x1A8


def _decode_nexus_flags(flags: int) -> dict:
    """Decode a Nexus partition flags byte into a human-readable dict."""
    return {
        'writable': bool(flags & 0x01),
        'multiple': bool(flags & 0x02),
        'fixed':    bool(flags & 0x04),
        'printer':  bool(flags & 0x08),
        'local':    bool(flags & 0x10),
        'last':     bool(flags & 0x80),
        'raw':      f'0x{flags:02X}',
    }


def _decode_disc_name(disc_record: bytes) -> str:
    """Decode the 10-byte FileCore disc name at offset 0x16.

    The name is CR (0x0D) or NUL terminated and padded; decode as Latin-1
    (RISC OS uses the Latin-1 superset) and strip surrounding whitespace.
    """
    if len(disc_record) < _DR_DISC_NAME + 10:
        return ''
    raw = disc_record[_DR_DISC_NAME:_DR_DISC_NAME + 10]
    for terminator in (b'\r', b'\x00'):
        idx = raw.find(terminator)
        if idx != -1:
            raw = raw[:idx]
            break
    return raw.decode('latin-1', errors='replace').strip()


def parse_filecore_disc_record(disc_record: bytes) -> dict:
    """Decode a full FileCore disc record into all of its fields.

    This is the single, full-featured FileCore disc-record decoder shared by
    the partition-table detectors here (which need ``disc_name`` / ``disc_size``
    for labels) and the ARMlock remover in ``fs_riscos_armlock.py`` (which needs
    the geometry, root-dir SIN and zone-map fields).  It supersedes the two
    formerly-separate parsers so their field coverage cannot drift.

    Args:
        disc_record: The disc record itself, i.e.
            ``boot_block[FILECORE_BB_DISC_RECORD_OFFSET:]`` (disc address
            &C00 + &1C0 on a whole disc).  The on-disc record is 60 bytes.

    Returns:
        Dict of the raw fields plus the derived ``nzones``, ``disc_size`` (full
        64-bit), ``disc_size_lo``, ``sector_size`` and ``bpmb``.  Extended
        fields absent on pre-RISC OS 3.6 (old-map) records default to 0 / ''.
    """
    d = disc_record
    rec = {
        'log2_sector_size': d[0x00] if len(d) > 0x00 else 0,
        'sectors_per_track': d[0x01] if len(d) > 0x01 else 0,
        'heads': d[0x02] if len(d) > 0x02 else 0,
        'density': d[0x03] if len(d) > 0x03 else 0,
        'idlen': d[0x04] if len(d) > 0x04 else 0,
        'log2_bpmb': d[0x05] if len(d) > 0x05 else 0,
        'skew': d[0x06] if len(d) > 0x06 else 0,
        'boot_option': d[0x07] if len(d) > 0x07 else 0,
        'low_sector': d[0x08] if len(d) > 0x08 else 0,
        'nzones_lo': d[0x09] if len(d) > 0x09 else 0,
    }
    if len(d) >= 0x14:
        rec['zone_spare'] = struct.unpack_from('<H', d, 0x0A)[0]
        rec['root_dir'] = struct.unpack_from('<I', d, 0x0C)[0]
        rec['disc_size_lo'] = struct.unpack_from('<I', d, _DR_DISC_SIZE)[0]
    else:
        rec['zone_spare'] = 0
        rec['root_dir'] = 0
        rec['disc_size_lo'] = 0
    rec['disc_name'] = _decode_disc_name(d)
    # Extended fields (new map, RISC OS 3.6+); absent on old-map discs.
    if len(d) >= 0x30:
        rec['disc_id'] = struct.unpack_from('<H', d, 0x14)[0]
        rec['disc_size_hi'] = struct.unpack_from('<I', d, 0x24)[0]
        rec['share_size'] = d[0x28]
        rec['big_flag'] = d[0x29]
        rec['nzones_hi'] = d[0x2A]
        rec['format_version'] = struct.unpack_from('<I', d, 0x2C)[0]
    else:
        rec['disc_id'] = 0
        rec['disc_size_hi'] = 0
        rec['share_size'] = 0
        rec['big_flag'] = 0
        rec['nzones_hi'] = 0
        rec['format_version'] = 0
    rec['nzones'] = rec['nzones_lo'] | (rec['nzones_hi'] << 8)
    rec['disc_size'] = rec['disc_size_lo'] | (rec['disc_size_hi'] << 32)
    rec['sector_size'] = 1 << rec['log2_sector_size']
    rec['bpmb'] = 1 << rec['log2_bpmb']
    return rec


def _parse_filecore_disc_record(disc_record: bytes) -> dict:
    """
    Parse a Filecore disc record into a dict of useful fields.

    Thin projection over :func:`parse_filecore_disc_record` for the
    partition-table detectors that only need name/size/sector fields.
    ``disc_size`` is the low 32 bits (partition sub-discs are never
    big-format), preserving the historical behaviour of these callers.

    Args:
        disc_record: At least 64 bytes starting at the disc record
                     (boot_block[0x1C0:0x200]).

    Returns:
        Dict with ``disc_size``, ``disc_name``, and raw ``log2_sector_size``.
    """
    if len(disc_record) < 0x14:
        return {'disc_size': 0, 'disc_name': ''}

    full = parse_filecore_disc_record(disc_record)
    return {
        'disc_size': full['disc_size_lo'],
        'disc_name': full['disc_name'],
        'log2_sector_size': full['log2_sector_size'],
    }


def _is_valid_filecore_disc_record(disc_record: bytes) -> bool:
    """
    Return True if *disc_record* looks like a plausible Filecore disc record.

    Two fields are checked:

    * ``log2_sector_size`` (byte 0): must be between 8 and 12,
      corresponding to 256 through 4096-byte sectors.  2048/4096-byte
      sectors appear on Extended Format drives.  Any other value is not
      used by a real Filecore volume and almost certainly indicates that
      the boot block passed the checksum by coincidence.

    * ``disc_size`` (LE uint32 at offset 0x10): must be non-zero.

    These two checks together reduce the false-positive probability from
    the checksum's 1-in-256 to roughly 1-in-20,000.
    """
    if len(disc_record) < 0x14:
        return False
    if disc_record[0] not in (8, 9, 10, 11, 12):
        return False
    disc_size = struct.unpack_from('<I', disc_record, _DR_DISC_SIZE)[0]
    return disc_size > 0


def _is_valid_filecore_disc_record_strict(boot_block: bytes) -> bool:
    """Return True if *boot_block* contains a plausible Filecore disc record.

    This is a stricter variant of :func:`_is_valid_filecore_disc_record`
    intended for the fallback path where the boot block checksum has failed.
    It compensates for the missing 1-in-256 checksum filter by validating
    additional disc record fields.

    *boot_block* must be the full 512-byte boot block (starting at disc
    address &C00), not just the disc record portion.
    """
    if len(boot_block) < FILECORE_BOOT_BLOCK_SIZE:
        return False

    disc_record = boot_block[FILECORE_BB_DISC_RECORD_OFFSET:]

    # Base checks: log2_sector_size in {8, 9, 10, 12} and disc_size > 0
    if not _is_valid_filecore_disc_record(disc_record):
        return False

    log2_sector_size = disc_record[0]
    sectors_per_track = disc_record[1]
    heads = disc_record[2]

    # Both fields must be non-zero on any real disc geometry.
    if sectors_per_track == 0 or heads == 0:
        return False

    # disc_size must be a whole number of sectors.
    disc_size = struct.unpack_from('<I', disc_record, _DR_DISC_SIZE)[0]
    if disc_size % (1 << log2_sector_size) != 0:
        return False

    return True


# =========================================================================
# ICS / Baildon Electronics partition detection
# =========================================================================

def _detect_ics_partitions(input_path: Path) -> dict:
    """
    Detect ICS/Baildon Electronics IDEFS partitions.

    The ICS IDEFS partition table occupies sector 0 of the physical drive.
    It contains up to 63 eight-byte entries (start_sector + size_sectors),
    a total capacity field at offset 0x1F8, and a "Part"-seeded checksum
    at offset 0x1FC.  Each valid partition has a FileCore boot block at
    partition_start + 0xC00 with protection flags and password hashes.

    Returns:
        Dict with ``detected``, ``scheme``, ``partitions`` list.
    """
    file_size = input_path.stat().st_size
    if file_size < ICS_PARTITION_TABLE_SIZE:
        return {'detected': False, 'scheme': 'ics_idefs'}

    with open(input_path, 'rb') as f:
        sector0 = f.read(ICS_PARTITION_TABLE_SIZE)

    if len(sector0) < ICS_PARTITION_TABLE_SIZE:
        return {'detected': False, 'scheme': 'ics_idefs'}

    # Validate the "Part" checksum — this is the primary identification
    if not _validate_ics_checksum(sector0):
        return {'detected': False, 'scheme': 'ics_idefs'}

    # Total disc capacity in sectors (informational)
    total_capacity_sectors = struct.unpack_from(
        '<I', sector0, ICS_TOTAL_CAPACITY_OFFSET
    )[0]

    # Parse partition entries
    partitions = []
    valid_count = 0

    for entry_idx in range(ICS_MAX_ENTRIES):
        if valid_count >= ICS_MAX_PARTITIONS:
            break

        offset = entry_idx * ICS_ENTRY_SIZE
        start_sector, size_sectors = struct.unpack_from(
            '<II', sector0, offset
        )

        # Zero size = end-of-table marker
        if size_sectors == 0:
            break

        # Bit 31 set = deleted/unused slot — skip and continue
        if size_sectors & 0x80000000:
            continue

        start_byte = start_sector * ICS_SECTOR_SIZE
        size_bytes = size_sectors * ICS_SECTOR_SIZE

        # Clamp to remaining image
        if start_byte + size_bytes > file_size:
            size_bytes = file_size - start_byte

        partition_info = {
            'index': valid_count,
            'start_byte': start_byte,
            'size_bytes': size_bytes,
            'start_sector': start_sector,
            'size_sectors': size_sectors,
            'filesystem': 'adfs',
            'scheme': 'ics_idefs',
            'description': f'ICS IDEFS partition {valid_count}',
            'disc_name': '',
            'boot_block_valid': False,
            'protection': None,
            'password_hash': None,
        }

        # Read the partition's boot block at partition_start + 0xC00
        bb_offset = start_byte + FILECORE_BOOT_BLOCK_OFFSET
        if bb_offset + FILECORE_BOOT_BLOCK_SIZE <= file_size:
            with open(input_path, 'rb') as f:
                f.seek(bb_offset)
                boot_block = f.read(FILECORE_BOOT_BLOCK_SIZE)

            if len(boot_block) == FILECORE_BOOT_BLOCK_SIZE:
                bb_checksum_ok = _validate_filecore_boot_block_checksum(boot_block)
                partition_info['boot_block_valid'] = bb_checksum_ok

                # Extract protection flags and password hashes
                partition_info['protection'] = _decode_ics_protection(
                    boot_block[ICS_PROTECTION_OFFSET]
                )
                partition_info['password_hash'] = _extract_ics_password_hashes(
                    boot_block
                )

                # Parse FileCore disc record for disc name and size
                disc_record = boot_block[FILECORE_BB_DISC_RECORD_OFFSET:]
                if bb_checksum_ok and _is_valid_filecore_disc_record(disc_record):
                    dr = _parse_filecore_disc_record(disc_record)
                    partition_info['disc_name'] = dr['disc_name']
                elif _is_valid_filecore_disc_record_strict(boot_block):
                    dr = _parse_filecore_disc_record(disc_record)
                    partition_info['disc_name'] = dr['disc_name']
                    log.warning(
                        f"ICS IDEFS partition {valid_count}: boot block "
                        f"checksum invalid but disc record looks valid"
                    )

        partitions.append(partition_info)
        valid_count += 1

    return {
        'detected': len(partitions) > 0,
        'scheme': 'ics_idefs',
        'total_capacity_sectors': total_capacity_sectors,
        'total_capacity_bytes': total_capacity_sectors * ICS_SECTOR_SIZE,
        'partitions': partitions,
    }


# =========================================================================
# HCCS partition detection
# =========================================================================

def _decode_hccs_password(obfuscated: bytes) -> str:
    """Decode an HCCS XOR-obfuscated partition password."""
    xor_key = bytes([0x06, 0x14, 0x1F, 0x07, 0x02, 0x1D, 0x17, 0x17])
    decoded = bytes(b ^ k for b, k in zip(obfuscated[:8], xor_key, strict=False))
    return decoded.rstrip(b'\x00').decode('latin-1', errors='replace')

def _decode_hccs_access_flags(flags: int) -> dict:
    """
    Decode an HCCS / Simtec access-flags word.

    Returns a dict with boolean ``read``, ``write``, and ``not_mounted``
    fields plus a human-readable ``summary`` string.
    """
    read = bool(flags & 0x10)
    write = bool(flags & 0x20)
    not_mounted = bool(flags & 0x200)

    if read and write:
        summary = 'read/write'
    elif read:
        summary = 'read only'
    else:
        summary = 'no access'
    if not_mounted:
        summary += ', not mounted'

    return {
        'read': read,
        'write': write,
        'not_mounted': not_mounted,
        'raw': f'0x{flags:04X}',
        'summary': summary,
    }

# =========================================================================
# ICS / Baildon Electronics partition helpers
# =========================================================================

def _validate_ics_checksum(sector: bytes) -> bool:
    """Validate the ICS IDEFS partition table checksum.

    The checksum is: seed 0x50617274 ("Part") plus the sum of the first
    508 bytes (offsets 0x000–0x1FB), compared against the uint32le at
    offset 0x1FC.
    """
    if len(sector) < ICS_PARTITION_TABLE_SIZE:
        return False
    expected = struct.unpack_from('<I', sector, ICS_CHECKSUM_OFFSET)[0]
    checksum = ICS_CHECKSUM_SEED
    for i in range(ICS_CHECKSUM_OFFSET):
        checksum += sector[i]
    checksum &= 0xFFFFFFFF
    return checksum == expected


def _decode_ics_protection(flags_byte: int) -> dict:
    """Decode the ICS IDEFS protection flags byte (boot block offset 0x1A7).

    Bits 1:0 encode the protection level:
      0 = no protection
      1 = read/write access requires password
      2 = read-only access requires password
      3 = no access (fully locked)
    """
    level = flags_byte & 0x03
    summaries = {
        0: 'none',
        1: 'read/write (password required)',
        2: 'read only (password required)',
        3: 'no access',
    }
    return {
        'level': level,
        'summary': summaries[level],
        'raw': f'0x{flags_byte:02X}',
    }


def _extract_ics_password_hashes(boot_block: bytes) -> dict:
    """Extract ICS IDEFS password hash words from a boot block.

    The hash is a non-reversible shift-XOR with key 0x01810284.
    We store the two uint32le words at offsets 0x1A8 (lo) and 0x1AC (hi)
    for display only.
    """
    hash_lo = struct.unpack_from('<I', boot_block, ICS_PASSWORD_HASH_OFFSET)[0]
    hash_hi = struct.unpack_from('<I', boot_block, ICS_PASSWORD_HASH_OFFSET + 4)[0]
    return {
        'hash_lo': f'0x{hash_lo:08X}',
        'hash_hi': f'0x{hash_hi:08X}',
    }


def _detect_hccs_partitions(input_path: Path) -> dict:
    """
    Detect HCCS-format Acorn partitions.

    HCCS partitions follow each other contiguously.  The first partition
    starts at byte 0; its boot block (at partition_start + 0xC00) contains
    an ``Andy`` magic at +0x1B0 followed by the password, access flags
    and a Filecore disc record whose ``disc_size`` field gives the
    partition length in bytes.  The next partition starts immediately
    after, and so on.

    Returns:
        Dict with ``detected``, ``scheme``, ``partitions`` list.
    """
    file_size = input_path.stat().st_size
    partitions = []
    current_offset = 0
    index = 0

    with open(input_path, 'rb') as f:
        while current_offset + FILECORE_BOOT_BLOCK_OFFSET + FILECORE_BOOT_BLOCK_SIZE <= file_size:
            # Read boot block (512 bytes at 0xC00 from partition start)
            f.seek(current_offset + FILECORE_BOOT_BLOCK_OFFSET)
            boot_block = f.read(FILECORE_BOOT_BLOCK_SIZE)
            if len(boot_block) < FILECORE_BOOT_BLOCK_SIZE:
                break

            # Check magic
            magic = boot_block[FILECORE_BB_HWDEP_OFFSET:FILECORE_BB_HWDEP_OFFSET + 4]
            if magic != b'Andy':
                break

            # --- Partition header (at 0x1B0) ---
            hdr_off = FILECORE_BB_HWDEP_OFFSET
            password = _decode_hccs_password(boot_block[hdr_off + 4:hdr_off + 12])
            access_before = struct.unpack_from('<H', boot_block, hdr_off + 12)[0]
            access_after = struct.unpack_from('<H', boot_block, hdr_off + 14)[0]

            # --- Disc record (at 0x1C0) ---
            disc_record = boot_block[FILECORE_BB_DISC_RECORD_OFFSET:]
            dr = _parse_filecore_disc_record(disc_record)
            partition_size = dr['disc_size']
            if partition_size == 0:
                log.warning(f"HCCS partition {index}: disc record has zero size, stopping")
                break

            # Clamp to remaining image
            if current_offset + partition_size > file_size:
                partition_size = file_size - current_offset

            partitions.append({
                'index': index,
                'start_byte': current_offset,
                'size_bytes': partition_size,
                'filesystem': 'adfs',
                'scheme': 'hccs',
                'description': f'HCCS partition {index}',
                'disc_name': dr['disc_name'],
                'password': password,
                'access_default': _decode_hccs_access_flags(access_before),
                'access_unlocked': _decode_hccs_access_flags(access_after),
            })

            current_offset += partition_size
            index += 1

    return {
        'detected': len(partitions) > 0,
        'scheme': 'hccs',
        'partitions': partitions,
    }


# =========================================================================
# SJ Research Nexus Disc Sharer partition detection
# =========================================================================

def _detect_nexus_partitions(input_path: Path) -> dict:
    """
    Detect an SJ Research Nexus Disc Sharer partition table.

    The table sits at a fixed offset (NEXUS_TABLE_OFFSET = 0x20000,
    i.e. 256 × 512-byte sectors from the start of the disc) and is
    identified by the four-byte magic ``Net1``.  The 0x20000 bytes before
    the table contain the disc sharer firmware; this region is captured in
    the returned dict so that the caller can label it appropriately when
    carving unpartitioned space.

    Partition addresses are stored as plain sector numbers (ui32le).
    The combined size/drive word stores the drive number in bits 31–24
    and the size in sectors in bits 23–0.

    Printer partitions (flag bit 3) are checked against the Filecore boot
    block checksum as a quick ADFS sanity test.  If the check passes the
    filesystem is set to ``adfs``; if it fails an informational message is
    logged and the filesystem is still set to NEXUS_PRINTER_FILESYSTEM
    (default ``'adfs'``).  Set NEXUS_PRINTER_FILESYSTEM to a different
    string to override the label, or to None to omit printer partitions
    from the output entirely (they will appear as unpartitioned gaps).

    Disc names are read from the Filecore disc record inside the boot block
    at ``partition_start + 0xC00`` when the boot block is present.

    Returns:
        Dict with ``detected`` (bool).  When True, also includes
        ``scheme`` (``'nexus'``), ``partitions`` (list of dicts with at
        least ``index``, ``start_byte``, ``size_bytes``, ``filesystem``),
        and ``nexus_header`` with disc-level Nexus metadata.
    """
    file_size = input_path.stat().st_size

    # Minimum size: table offset + header + at least one entry
    if file_size < NEXUS_TABLE_OFFSET + NEXUS_TABLE_HEADER_SIZE + NEXUS_TABLE_ENTRY_SIZE:
        return {'detected': False, 'scheme': 'nexus'}

    partitions = []
    network_number = header_unknown_5 = delay = 0

    with open(input_path, 'rb') as f:
        f.seek(NEXUS_TABLE_OFFSET)
        table_bytes = f.read(256)

        if len(table_bytes) < NEXUS_TABLE_HEADER_SIZE or table_bytes[:4] != NEXUS_TABLE_MAGIC:
            return {'detected': False, 'scheme': 'nexus'}

        # --- Partition table header ---
        network_number    = table_bytes[4]
        header_unknown_5  = table_bytes[5]
        delay             = (table_bytes[7] << 8) | table_bytes[6]  # delay_high, delay_low

        for i in range(NEXUS_TABLE_MAX_ENTRIES):
            eo = NEXUS_TABLE_HEADER_SIZE + i * NEXUS_TABLE_ENTRY_SIZE
            if eo + NEXUS_TABLE_ENTRY_SIZE > len(table_bytes):
                break

            flags_byte      = table_bytes[eo]
            station         = table_bytes[eo + 1]
            # eo+2, eo+3 are reserved
            addr_word       = struct.unpack_from('<I', table_bytes, eo + 4)[0]
            size_drive_word = struct.unpack_from('<I', table_bytes, eo + 8)[0]
            # eo+12..eo+15 are reserved

            decoded_flags = _decode_nexus_flags(flags_byte)
            is_last    = decoded_flags['last']
            is_printer = decoded_flags['printer']

            start_sector    = addr_word
            drive_number    = (size_drive_word >> 24) & 0xFF
            size_in_sectors = size_drive_word & 0x00FFFFFF
            start_byte_val  = start_sector    * NEXUS_SECTOR_SIZE
            size_bytes_val  = size_in_sectors * NEXUS_SECTOR_SIZE

            if size_bytes_val == 0:
                if is_last:
                    break
                continue

            # Respect NEXUS_PRINTER_FILESYSTEM = None to omit printer partitions
            if is_printer and NEXUS_PRINTER_FILESYSTEM is None:
                log.debug(f"Nexus partition {i}: printer partition omitted (NEXUS_PRINTER_FILESYSTEM=None)")
                if is_last:
                    break
                continue

            # Clamp to image size
            if start_byte_val + size_bytes_val > file_size:
                size_bytes_val = max(0, file_size - start_byte_val)

            # --- Filecore boot block: read once, used for ADFS check and disc name ---
            bb_abs     = start_byte_val + FILECORE_BOOT_BLOCK_OFFSET
            boot_block = b''
            if bb_abs + FILECORE_BOOT_BLOCK_SIZE <= file_size:
                f.seek(bb_abs)
                boot_block = f.read(FILECORE_BOOT_BLOCK_SIZE)

            # --- Determine filesystem ---
            if is_printer:
                # Printer partitions are not Filecore formatted; they hold
                # print-spool data.  Mark them with NEXUS_PRINTER_FILESYSTEM
                # ('other' by default) so they are registered as downloadable
                # artefacts without being fed into the ADFS extraction pipeline.
                filesystem = NEXUS_PRINTER_FILESYSTEM
            else:
                filesystem = 'adfs'

            # --- Parse disc name from Filecore disc record ---
            # Only extract the disc name when the boot block has a valid ADFS
            # checksum.  If the checksum fails the boot block is either absent
            # or contains garbage (e.g. because the Nexus partition table's
            # sector addresses placed this partition at the wrong location on
            # disc), and decoding the name field from garbage bytes can produce
            # strings with embedded NUL characters that PostgreSQL rejects.
            disc_name = ''
            if len(boot_block) >= FILECORE_BOOT_BLOCK_SIZE:
                bb_checksum_ok = _validate_filecore_boot_block_checksum(boot_block)
                if bb_checksum_ok:
                    dr = _parse_filecore_disc_record(boot_block[FILECORE_BB_DISC_RECORD_OFFSET:])
                    disc_name = dr.get('disc_name', '')
                else:
                    log.warning(
                        f"Nexus partition {i}: boot block checksum invalid"
                        f" — disc name not extracted (partition boundaries may be incorrect)"
                    )

            partition = {
                'index':                  i,
                'start_byte':             start_byte_val,
                'size_bytes':             size_bytes_val,
                'filesystem':             filesystem,
                'scheme':                 'nexus',
                'description':            f'Nexus partition {i}',
                'nexus_drive_number':     drive_number,
                'nexus_station':          station,
                'nexus_flags':            decoded_flags,
                'nexus_network_number':   network_number,
                'nexus_header_unknown_5': header_unknown_5,
                'nexus_delay':            delay,
            }
            if disc_name:
                partition['disc_name'] = disc_name

            partitions.append(partition)

            if is_last:
                break

    if not partitions:
        # Magic matched but no usable entries — treat as not detected
        return {'detected': False, 'scheme': 'nexus'}

    return {
        'detected': True,
        'scheme': 'nexus',
        'partitions': partitions,
        'nexus_header': {
            'nexus_network_number':   network_number,
            'nexus_header_unknown_5': header_unknown_5,
            'nexus_delay':            delay,
        },
    }


# =========================================================================
# Simtec signature detection (decode not implemented)
# =========================================================================

def _detect_simtec_signature(input_path: Path) -> dict:
    """
    Detect the Simtec IDEFS partition table signature.

    Only the presence of the ``andy`` magic at 0xC00 + 0x1B0 is checked;
    the partition table is not decoded because the documentation is
    incomplete (password algorithm and some fields are unknown).

    Returns:
        Dict with ``detected``, ``scheme``, and a ``description``.
    """
    file_size = input_path.stat().st_size
    if file_size < FILECORE_BOOT_BLOCK_OFFSET + FILECORE_BOOT_BLOCK_SIZE:
        return {'detected': False, 'scheme': 'simtec'}

    with open(input_path, 'rb') as f:
        f.seek(FILECORE_BOOT_BLOCK_OFFSET + FILECORE_BB_HWDEP_OFFSET)
        magic = f.read(4)

    if magic != b'andy':
        return {'detected': False, 'scheme': 'simtec'}

    return {
        'detected': True,
        'scheme': 'simtec',
        'partitions': [],  # No partition decoding for Simtec
        'description': (
            'Simtec IDEFS partition table detected '
            '(partition decoding not implemented — documentation incomplete)'
        ),
    }


# =========================================================================
# RISC iX (SCSIDM SCSI and compatible ST506 tables)
# =========================================================================

def _detect_riscix_partitions(input_path: Path) -> dict:
    """Decode FileCore's foreign-region descriptor and the RISC iX table.

    FileCore geometry locates the table; its entries address absolute device
    blocks. Only 512-byte table blocks are established by the available reader
    implementations. Other sector sizes retain the undivided foreign region.
    """
    from .filesystems import partition_type_metadata

    absent = {'detected': False, 'scheme': 'riscix'}
    file_size = input_path.stat().st_size
    with input_path.open('rb') as image:
        image.seek(FILECORE_BOOT_BLOCK_OFFSET)
        boot = image.read(FILECORE_BOOT_BLOCK_SIZE)
        if len(boot) != FILECORE_BOOT_BLOCK_SIZE:
            return absent
        format_id = boot[0x1FC] & 15
        if format_id not in (1, 2) or not _validate_filecore_boot_block_checksum(boot):
            return absent
        log2sec, sectors, heads = boot[0x1C0:0x1C3]
        if not 8 <= log2sec <= 12 or not sectors:
            return absent
        # Sequenced sides store N-1 heads (PRM disc-record lowsector bit 6).
        heads += (boot[0x1C8] >> 6) & 1
        cylinder = int.from_bytes(boot[0x1FD:0x1FF], 'little')
        unix_start = cylinder * heads * sectors * (1 << log2sec)
        if not heads or unix_start < FILECORE_BOOT_BLOCK_OFFSET + FILECORE_BOOT_BLOCK_SIZE or unix_start >= file_size:
            return absent
        record = parse_filecore_disc_record(boot[0x1C0:0x1FC])
        if record['disc_size'] <= 0:
            return absent
        # FileCore can describe the whole device, including its foreign
        # region (as on the 4corn RISC iX 1.21 image). The descriptor bounds
        # the ADFS slice; the disc-size field is not necessarily that bound.
        adfs_size = min(record['disc_size'], unix_start)
        if adfs_size < FILECORE_BOOT_BLOCK_OFFSET + FILECORE_BOOT_BLOCK_SIZE:
            return absent
        warnings = []
        if boot[0x1FC] & 0xF0:
            warnings.append('Reserved FileCore partition flags are non-zero.')
        partitions = [{
            'index': 8, 'start_byte': 0, 'size_bytes': adfs_size,
            'filesystem': 'adfs', 'disc_name': record['disc_name'],
            'partition_type': partition_type_metadata('riscix', 'adfs', source='filecore_disc_record'),
        }]
        image.seek(unix_start)
        table = image.read(232)

    result = {
        'detected': True, 'scheme': 'riscix', 'partitions': partitions,
        'description': 'RISC iX ' + ('ST506' if format_id == 1 else 'SCSI'),
        'format_id': format_id, 'descriptor_flags': boot[0x1FC] >> 4,
        'start_cylinder': cylinder, 'unix_start_byte': unix_start,
        'filecore_disc_size': record['disc_size'],
        'geometry': {'sector_size': 1 << log2sec, 'sectors_per_track': sectors, 'heads': heads},
        'table_block_size': 1 << log2sec, 'table_status': 'unrecognised',
        'entries': [], 'warnings': warnings,
    }
    # SCSIDM uses device blocks, not fixed 512-byte sectors. The TNMOC
    # CP30200 image has 1024-byte blocks: its Root starts one such block
    # after this table and All spans the device in the same units.
    # Keep the unvalidated ST506/256-byte table case conservative.
    block_size = 1 << log2sec
    if len(table) == 232 and table[:4] == b'\x20\x73\x65\x4a' and log2sec in (9, 10):
        result['table_status'] = 'decoded'
        result['timestamp'] = int.from_bytes(table[4:8], 'little')
        for slot in range(8):
            start, length, flags, raw_name = struct.unpack_from('<III16s', table, 8 + slot * 28)
            name = raw_name.split(b'\0', 1)[0].decode('latin-1').rstrip()
            entry = {'slot': slot, 'start_block': start, 'length_blocks': length,
                     'flags': flags, 'name': name, 'raw_name_hex': raw_name.hex()}
            result['entries'].append(entry)
            if not flags & 1:
                entry['status'] = 'unused'
                continue
            if start == 0 and length * block_size == file_size and (name == 'All' or slot == 7):
                entry['status'] = 'whole_disc_alias'
                continue
            start_byte, size_bytes = start * block_size, length * block_size
            if not size_bytes or start_byte + size_bytes > file_size:
                entry['status'] = 'invalid'
                warnings.append(f'RISC iX slot {slot} has an empty or out-of-image extent.')
                continue
            if start_byte == 0 and size_bytes == adfs_size:
                entry['status'] = 'adfs_alias'
                partitions[0].update(index=slot, riscix_flags=flags, read_only=bool(flags & 2))
                continue
            # The foreign region must not describe bytes from the ADFS volume.
            if start_byte < unix_start:
                entry['status'] = 'invalid'
                warnings.append(f'RISC iX slot {slot} starts before the Unix region.')
                continue
            entry['status'] = 'partition'
            partition_type = 'swap' if slot == 6 or name.lower() == 'swap' else 'unix'
            partitions.append({
                'index': slot, 'start_byte': start_byte, 'size_bytes': size_bytes,
                'filesystem': 'unknown', 'disc_name': name,
                'partition_type': partition_type_metadata('riscix', partition_type, source='slot_and_name'),
                'riscix_flags': flags, 'read_only': bool(flags & 2),
                'extraction_skip_reason': f'RISC iX {partition_type} extraction is not supported.',
            })
        foreign = [p for p in partitions if p['start_byte'] >= unix_start]
        if foreign:
            for i, left in enumerate(foreign):
                for right in foreign[i + 1:]:
                    if max(left['start_byte'], right['start_byte']) < min(
                        left['start_byte'] + left['size_bytes'], right['start_byte'] + right['size_bytes'],
                    ):
                        warnings.append(f'RISC iX slots {left["index"]} and {right["index"]} overlap.')
        else:
            warnings.append('No usable RISC iX table entries; preserving the Unix region.')
    else:
        warnings.append('RISC iX table is truncated, unrecognised or uses unsupported sector geometry.')
    if len(partitions) == 1:
        partitions.append({
            'index': 9, 'start_byte': unix_start, 'size_bytes': file_size - unix_start,
            'filesystem': 'unknown', 'disc_name': 'RISC iX region',
            'partition_type': partition_type_metadata('riscix', 'unix', source='filecore_descriptor'),
            'extraction_skip_reason': 'RISC iX region has no usable supported partition table.',
        })
    return result


# =========================================================================
# Torch partition table constants
# =========================================================================
# Torch's kernel stores partition boundaries and per-partition permission
# bytes in the first 256 bytes of the disc, in ``struct dsc_frmt``.
# The magic is HEADER_PATTERN from the kernel source (``\352\014XpArTiTiOnS``).

TORCH_HEADER_MAGIC = b'\xea\x0cXpArTiTiOnS\x00'
TORCH_HEADER_PATTERN_SIZE = 14
TORCH_MAX_PARTITIONS = 32
TORCH_BOUNDS_OFFSET = TORCH_HEADER_PATTERN_SIZE
TORCH_BOUNDS_COUNT = TORCH_MAX_PARTITIONS + 1
TORCH_PERMS_OFFSET = TORCH_BOUNDS_OFFSET + TORCH_BOUNDS_COUNT * 4
TORCH_CONFIG_OFFSET = TORCH_PERMS_OFFSET + TORCH_MAX_PARTITIONS
TORCH_HEADER_SIZE = 256
TORCH_SECTOR_SIZE = 512
TORCH_UNIX_RD_PERM = 0x80
TORCH_UNIX_WR_PERM = 0x40


def _detect_torch_partitions(input_path: Path) -> dict:
    """Detect Torch (Torch Unix) XpArTiTiOnS partition tables.

    ``struct dsc_frmt`` lives at disc offset 0: a 14-byte signature, 33
    big-endian sector bounds (partition i is ``bounds[i]..bounds[i+1]``),
    then 32 per-partition Unix permission bytes.  Repeated trailing bounds
    are the normal sentinel for unused partition slots (there is no count
    field).  The structure is padded to 256 bytes and also carries controller
    configuration bytes.
    """
    try:
        file_size = input_path.stat().st_size
        with input_path.open('rb') as stream:
            header = stream.read(TORCH_HEADER_SIZE)
    except OSError as exc:
        return {'detected': False, 'error': str(exc)}

    if len(header) < TORCH_HEADER_PATTERN_SIZE or header[:TORCH_HEADER_PATTERN_SIZE] != TORCH_HEADER_MAGIC:
        return {'detected': False}

    result = {
        'detected': True,
        'scheme': 'torch',
        'description': 'Torch partition table (XpArTiTiOnS header)',
        'sector_size': TORCH_SECTOR_SIZE,
        'partitions': [],
        'warnings': [],
    }
    if len(header) < TORCH_CONFIG_OFFSET:
        result['warnings'].append(
            'Torch partition header is truncated; partition bounds are unavailable.')
        return result

    bounds = struct.unpack_from('>33I', header, TORCH_BOUNDS_OFFSET)
    permissions = header[TORCH_PERMS_OFFSET:TORCH_CONFIG_OFFSET]
    config = header[TORCH_CONFIG_OFFSET:]
    result['config'] = {
        'req_config': config[0] if len(config) >= 1 else None,
        'controller_type': config[1] if len(config) >= 2 else None,
        'command_byte': config[2] if len(config) >= 3 else None,
        'config_command_hex': config[3:13].hex(),
        'raw_hex': config.hex(),
    }
    if len(header) < TORCH_HEADER_SIZE:
        result['warnings'].append(
            'Torch partition header is shorter than 256 bytes; configuration data is incomplete.')

    from .filesystems import partition_type_metadata

    image_sectors = file_size // TORCH_SECTOR_SIZE
    for slot in range(TORCH_MAX_PARTITIONS):
        start_sector = bounds[slot]
        end_sector = bounds[slot + 1]
        if start_sector == end_sector:
            continue
        if end_sector < start_sector:
            result['warnings'].append(
                f'Torch partition {slot} has non-monotonic bounds '
                f'({start_sector} > {end_sector} sectors); ignored.')
            continue

        start_byte = start_sector * TORCH_SECTOR_SIZE
        declared_size = (end_sector - start_sector) * TORCH_SECTOR_SIZE
        if start_byte >= file_size:
            result['warnings'].append(
                f'Torch partition {slot} starts beyond the end of the image '
                f'(sector {start_sector}); ignored.')
            continue
        size_bytes = declared_size
        if start_byte + size_bytes > file_size:
            size_bytes = file_size - start_byte
            result['warnings'].append(
                f'Torch partition {slot} extends past the end of the image '
                f'(declared end sector {end_sector}, image has {image_sectors} sectors); '
                'partition truncated.')
        permission = permissions[slot]
        entry = {
            'index': slot,
            'start_byte': start_byte,
            'size_bytes': size_bytes,
            'filesystem': 'unknown',
            'unix_permissions': permission,
            'read_only': not bool(permission & TORCH_UNIX_WR_PERM),
            'partition_type': partition_type_metadata(
                'torch', f'{permission:02x}', source='permissions_byte'),
        }
        if size_bytes != declared_size:
            entry['declared_size_bytes'] = declared_size
        result['partitions'].append(entry)

    if not result['partitions']:
        result['warnings'].append('Torch partition table contains no usable partitions.')
    return result


# =========================================================================
# AT&T UNIX PC (3B1) Volume Header Block / partition decoder
# =========================================================================
# The VHB occupies the first 1024 bytes of a physical disk.  It is written by
# ``iv`` and includes a 16-entry slice table (new or old style), a reserved
# area map and the bad-block table chain pointer.  See gdisk.h / iv/init.c.

UNIXPC_VHB_MAGIC = b'\x55\x51\x56\x51'   # VHBMAGIC 0x55515651, big-endian
UNIXPC_VHB_SIZE = 1024
UNIXPC_SECTOR_SIZE = 512
UNIXPC_MAX_SLICES = 16
UNIXPC_NEWPARTTAB = 0x08
UNIXPC_PARTAB_OFFSET = 0x1a
UNIXPC_RESMAP_OFFSET = UNIXPC_PARTAB_OFFSET + UNIXPC_MAX_SLICES * 4
UNIXPC_MNTNAME_OFFSET = UNIXPC_RESMAP_OFFSET + 8 * 6 + 1
UNIXPC_MNTNAME_SIZE = 40
UNIXPC_MAX_BBT_ENTRIES = 127
UNIXPC_MAX_CYLS = 65535
UNIXPC_MAX_HEADS = 16
UNIXPC_MAX_SECTORS = 33


def _unixpc_block_offset(block: int, sectorsz: int, psectrk: int, usable: int) -> int:
    """Map a logical 1024-byte block number on slice 0 to a physical offset."""
    if usable <= 0:
        raise ValueError('Invalid UNIX PC track geometry')
    sector_offset = block * 2
    if usable == psectrk:
        return block * 1024
    track, sector = divmod(sector_offset, usable)
    return track * psectrk * sectorsz + sector * sectorsz


def _parse_unixpc_bbt(input_path: Path, file_size: int, geometry: dict,
                      resmap: list[dict], warnings: list[str]) -> dict:
    """Parse the UNIX PC bad-block table chain from slice 0.

    Returns metadata plus a list of validated cells.  The BBT is a chained
    1024-byte logical block table: offset 0 is a checksum cell (next block in
    ``altblk``) and entries start at offset 8, each ``>HHHH``
    (cylinder, bad sector within cylinder, alternate flat track, next index).
    """
    result = {'present': False, 'valid': False, 'entries': [], 'count': 0}
    if not resmap:
        return result
    bbt = resmap[1] if len(resmap) > 1 else None
    if not bbt or not bbt.get('block_count'):
        return result
    result['present'] = True
    result['block_start'] = bbt['block_start']
    result['block_count'] = bbt['block_count']
    sectorsz = geometry['sector_size']
    psectrk = geometry['sectors_per_track']
    usable = geometry['usable_sectors_per_track']
    heads = geometry['heads']
    cyls = geometry['cylinders']
    total_tracks = heads * cyls
    current = bbt['block_start']
    visited: set[int] = set()
    entries: list[dict] = []
    valid_blocks = 0
    try:
        with input_path.open('rb') as stream:
            while current and len(visited) < 64:
                if current in visited:
                    warnings.append('UNIX PC bad block table chain contains a loop; stopped.')
                    break
                visited.add(current)
                offset = _unixpc_block_offset(current, sectorsz, psectrk, usable)
                if offset < 0 or offset + 1024 > file_size:
                    warnings.append(
                        f'UNIX PC bad block table block {current} is outside the image; ignored.')
                    break
                stream.seek(offset)
                block = stream.read(1024)
                if len(block) != 1024:
                    warnings.append('UNIX PC bad block table block is truncated; ignored.')
                    break
                checksum = sum(struct.unpack_from('>256I', block, 0)) & 0xffffffff
                if checksum != 0xffffffff:
                    warnings.append(
                        f'UNIX PC bad block table block {current} has an invalid checksum; '
                        'bad-block remapping is disabled.')
                    break
                valid_blocks += 1
                next_block = int.from_bytes(block[4:6], 'big')
                for index in range(1, 128):
                    cyl, badblk, altblk, nxtind = struct.unpack_from('>HHHH', block, index * 8)
                    if cyl == 0 and badblk == 0:
                        break
                    if len(entries) >= UNIXPC_MAX_BBT_ENTRIES:
                        warnings.append('UNIX PC bad block table exceeds entry limit; extra entries ignored.')
                        break
                    if cyl >= cyls or badblk >= psectrk * heads or altblk >= total_tracks:
                        warnings.append(
                            f'UNIX PC bad block table entry ({cyl}, {badblk}) is out of range; ignored.')
                        continue
                    entries.append({
                        'cylinder': cyl,
                        'bad_sector': badblk,
                        'alternate_track': altblk,
                        'next_index': nxtind,
                    })
                current = next_block
    except OSError as exc:
        warnings.append(f'Could not read UNIX PC bad block table: {exc}')
        return result
    result['valid'] = valid_blocks > 0
    result['blocks_read'] = valid_blocks
    result['entries'] = entries
    result['count'] = len(entries)
    return result


def _detect_unixpc_partitions(input_path: Path) -> dict:
    """Detect AT&T UNIX PC (3B1) volume header blocks and decode slices."""
    try:
        file_size = input_path.stat().st_size
        with input_path.open('rb') as stream:
            header = stream.read(UNIXPC_VHB_SIZE)
    except OSError as exc:
        return {'detected': False, 'error': str(exc)}
    if len(header) < len(UNIXPC_VHB_MAGIC) or header[:4] != UNIXPC_VHB_MAGIC:
        return {'detected': False}

    result = {
        'detected': True,
        'scheme': 'unixpc',
        'description': 'AT&T UNIX PC volume header (VHB)',
        'sector_size': UNIXPC_SECTOR_SIZE,
        'partitions': [],
        'warnings': [],
        'config': {},
    }
    warnings = result['warnings']
    if len(header) < UNIXPC_VHB_SIZE:
        warnings.append('UNIX PC volume header is truncated; partition table is unavailable.')
        return result

    checksum = sum(struct.unpack_from('>256I', header, 0)) & 0xffffffff
    checksum_valid = checksum == 0xffffffff
    if not checksum_valid:
        warnings.append('UNIX PC volume header checksum is invalid; partition table ignored.')

    name = header[8:14].split(b'\0', 1)[0].decode('latin1', errors='replace')
    cyls, heads, psectrk, pseccyl = struct.unpack_from('>HHHH', header, 14)
    flags, step, sectorsz = struct.unpack_from('>BBH', header, 22)
    resmap = []
    for index in range(8):
        block_start, block_count = struct.unpack_from('>IH', header, UNIXPC_RESMAP_OFFSET + index * 6)
        resmap.append({'index': index, 'block_start': block_start, 'block_count': block_count})
    automount = []
    for index in range(UNIXPC_MAX_SLICES):
        raw_name = header[UNIXPC_MNTNAME_OFFSET + index * UNIXPC_MNTNAME_SIZE:
                          UNIXPC_MNTNAME_OFFSET + (index + 1) * UNIXPC_MNTNAME_SIZE]
        automount.append(raw_name.split(b'\0', 1)[0].decode('latin1', errors='replace'))

    result['config'] = {
        'checksum_valid': checksum_valid,
        'name': name,
        'cylinders': cyls,
        'heads': heads,
        'sectors_per_track': psectrk,
        'physical_sectors_per_cylinder': pseccyl,
        'flags': flags,
        'step_rate': step,
        'sector_size': sectorsz,
        'partition_table_style': 'new' if flags & UNIXPC_NEWPARTTAB else 'old',
        'reservations': [r for r in resmap if r['block_count']],
        'automount': automount,
    }
    if not checksum_valid:
        return result
    if not (1 <= cyls <= UNIXPC_MAX_CYLS and 1 <= heads <= UNIXPC_MAX_HEADS
            and 1 <= psectrk <= UNIXPC_MAX_SECTORS and sectorsz == UNIXPC_SECTOR_SIZE):
        warnings.append('UNIX PC volume header geometry is invalid; partition table ignored.')
        return result
    if pseccyl != psectrk * heads:
        warnings.append(
            f'UNIX PC physical sectors/cylinder ({pseccyl}) does not match '
            f'heads*sectors_per_track ({heads * psectrk}); using computed value.')
    usable = psectrk & ~1
    if usable <= 0:
        warnings.append('UNIX PC track geometry has no usable sectors.')
        return result
    total_tracks = cyls * heads
    track_bytes = psectrk * sectorsz
    logical_track_bytes = usable * sectorsz
    from .filesystems import partition_type_metadata

    raw_slices: list[tuple[int, int, int, int]] = []   # (index, start, end, logical_bytes)
    if flags & UNIXPC_NEWPARTTAB:
        starts = struct.unpack_from('>16I', header, UNIXPC_PARTAB_OFFSET)
        if starts[0] != 0:
            warnings.append('UNIX PC slice 0 does not start at track 0.')
        seen_zero = False
        for index in range(1, UNIXPC_MAX_SLICES):
            start_track = starts[index]
            if start_track == 0:
                seen_zero = True
                continue
            if seen_zero:
                warnings.append(
                    f'UNIX PC slice {index} appears after an unused table slot; ignored.')
                continue
            end_track = starts[index + 1] if index + 1 < UNIXPC_MAX_SLICES else 0
            if end_track == 0:
                end_track = total_tracks
            if end_track <= start_track:
                warnings.append(
                    f'UNIX PC slice {index} has non-monotonic bounds '
                    f'({start_track}..{end_track}); ignored.')
                continue
            if start_track >= total_tracks:
                warnings.append(
                    f'UNIX PC slice {index} starts beyond the disk (track {start_track}); ignored.')
                continue
            end_track = min(end_track, total_tracks)
            tracks = end_track - start_track
            raw_slices.append((index, start_track, end_track,
                               tracks * logical_track_bytes))
    else:
        entries = [struct.unpack_from('>HH', header, UNIXPC_PARTAB_OFFSET + index * 4)
                   for index in range(UNIXPC_MAX_SLICES)]
        blocks_per_track = usable // 2
        for index in range(1, UNIXPC_MAX_SLICES):
            start_track, nsecs = entries[index]
            if start_track == 0:
                break
            if nsecs <= 0:
                warnings.append(f'UNIX PC slice {index} has an empty size; ignored.')
                continue
            if start_track >= total_tracks:
                warnings.append(
                    f'UNIX PC slice {index} starts beyond the disk (track {start_track}); ignored.')
                continue
            tracks = (nsecs + blocks_per_track - 1) // blocks_per_track
            end_track = min(start_track + tracks, total_tracks)
            if end_track <= start_track:
                warnings.append(f'UNIX PC slice {index} lies beyond the end of the disk; ignored.')
                continue
            if nsecs % blocks_per_track:
                warnings.append(
                    f'UNIX PC slice {index} size is not track-aligned; physical extent rounded up.')
            raw_slices.append((index, start_track, end_track, nsecs * 1024))

    bbt_geometry = {
        'sector_size': sectorsz,
        'sectors_per_track': psectrk,
        'usable_sectors_per_track': usable,
        'heads': heads,
        'cylinders': cyls,
    }
    if psectrk & 1:
        bbt = _parse_unixpc_bbt(input_path, file_size, bbt_geometry, resmap, warnings)
        result['config']['bad_block_table'] = bbt
    else:
        if any(r['index'] == 1 and r['block_count'] for r in resmap):
            warnings.append('UNIX PC bad block table present on an even-sector disk; ignored.')
        result['config']['bad_block_table'] = {
            'present': False, 'valid': False, 'entries': [], 'count': 0,
        }
    bad_blocks = result['config'].get('bad_block_table', {}).get('entries', [])

    for index, start_track, end_track, logical_bytes in raw_slices:
        start_byte = start_track * track_bytes
        declared_physical = (end_track - start_track) * track_bytes
        if start_byte >= file_size:
            warnings.append(
                f'UNIX PC slice {index} starts beyond the end of the image; ignored.')
            continue
        size_bytes = declared_physical
        if start_byte + size_bytes > file_size:
            size_bytes = file_size - start_byte
            warnings.append(
                f'UNIX PC slice {index} extends past the end of the image '
                f'(declared end track {end_track}); partition truncated.')
        entry = {
            'index': index,
            'start_byte': start_byte,
            'size_bytes': size_bytes,
            'logical_size_bytes': logical_bytes,
            'filesystem': 'unknown',
            'partition_type': partition_type_metadata(
                'unixpc', str(index), source='vhb_partition_table'),
            'vhb_geometry': {
                **bbt_geometry,
                'start_track': start_track,
                'end_track': end_track,
                'tracks': end_track - start_track,
                'bad_blocks': list(bad_blocks),
            },
        }
        if automount[index]:
            entry['disc_name'] = automount[index]
        if size_bytes != declared_physical:
            entry['declared_size_bytes'] = declared_physical
        result['partitions'].append(entry)

    if not result['partitions']:
        warnings.append('UNIX PC volume header contains no usable mountable slices.')
    return result


def extract_unixpc_logical_slice(input_path: Path, output_path: Path,
                                 geometry: dict, *, start_track: int,
                                 end_track: int, logical_size_bytes: int | None = None) -> None:
    """Materialise one UNIX PC slice's logical sector stream.

    Skips the spare last sector of every odd-sector track and substitutes any
    logical sector recorded in the BBT with its alternate sector.  The result is
    a contiguous image suitable for filesystem/archive probing and extraction.
    """
    sectorsz = int(geometry['sector_size'])
    psectrk = int(geometry['sectors_per_track'])
    usable = int(geometry['usable_sectors_per_track'])
    heads = int(geometry['heads'])
    track_bytes = psectrk * sectorsz
    track_remaps: dict[int, list[tuple[int, int]]] = {}
    for cell in geometry.get('bad_blocks', ()):
        cyl = int(cell['cylinder'])
        bad = int(cell['bad_sector'])
        alt = int(cell['alternate_track'])
        track_head, sec = divmod(bad, psectrk)
        if sec >= usable:
            continue  # a bad spare sector does not map a logical sector
        abs_track = cyl * heads + track_head
        track_remaps.setdefault(abs_track, []).append((sec, alt))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(input_path, os.O_RDONLY)
    written = 0
    try:
        with output_path.open('wb') as out:
            for local_track in range(end_track - start_track):
                track = start_track + local_track
                base = track * track_bytes
                data = os.pread(fd, usable * sectorsz, base)
                if not data:
                    break
                data = bytearray(data)
                for sec, alt_track in track_remaps.get(track, ()):
                    offset = sec * sectorsz
                    if offset >= len(data):
                        continue
                    alt_offset = alt_track * track_bytes + (psectrk - 1) * sectorsz
                    alt_data = os.pread(fd, sectorsz, alt_offset)
                    if len(alt_data) < sectorsz:
                        alt_data = alt_data + bytes(sectorsz - len(alt_data))
                    end = min(offset + sectorsz, len(data))
                    data[offset:end] = alt_data[:end - offset]
                if logical_size_bytes is not None and written + len(data) > logical_size_bytes:
                    data = data[:max(0, logical_size_bytes - written)]
                out.write(data)
                written += len(data)
                if logical_size_bytes is not None and written >= logical_size_bytes:
                    break
                if len(data) < usable * sectorsz:
                    break
    finally:
        os.close(fd)


# =========================================================================
# Top-level sector-zero partition scheme dispatcher
# =========================================================================

# Priority-ordered registry of sector-zero partition probes.  It is shared
# with the Acorn schemes only because they all key off sector 0; Torch Unix
# is a separate, non-Acorn platform.
# Each entry is (scheme_name, probe_fn).  To add a new scheme, write a
# _detect_<scheme> function and append (or insert) it here.
#
# Priority rationale:
#  1. torch  — 'XpArTiTiOnS' magic at sector 0 (unambiguous, fast; Torch
#              Unix, a non-Acorn platform dispatched here for convenience)
#  2. unixpc — AT&T UNIX PC VHB magic at sector 0 (unambiguous, fast)
#  3. nexus  — 'Net1' magic at 0x20000 (unambiguous, fast; checked first so
#              HCCS doesn't waste time on Nexus discs whose 0xC00 area holds
#              sharer firmware rather than the 'Andy' Filecore boot block)
#  3. ics    — strong "Part" checksum at sector 0 gives unambiguous ID
#              without touching the 0xC00 area, so checked before HCCS
#  4. hccs   — most common Acorn hard-disc partitioning
#  5. riscix — checksummed FileCore descriptor and bounded foreign region
#  6. simtec — signature only; documentation incomplete
_ACORN_SCHEMES = [
    ('torch',  _detect_torch_partitions),   # Torch Unix (XpArTiTiOnS header)
    ('unixpc', _detect_unixpc_partitions),  # AT&T UNIX PC VHB
    ('nexus',  _detect_nexus_partitions),   # SJ Research Nexus Disc Sharer
    ('ics',    _detect_ics_partitions),     # ICS / Baildon Electronics IDEFS
    ('hccs',   _detect_hccs_partitions),    # HCCS
    ('riscix', _detect_riscix_partitions),  # RISC iX SCSI / ST506
    ('simtec', _detect_simtec_signature),   # Simtec IDEFS
]


def detect_acorn_partitions(input_path: Path) -> dict:
    """
    Try all known Acorn partitioning schemes in priority order.

    Each scheme detector returns partitions with byte-based offsets
    (``start_byte`` / ``size_bytes``) so the caller can use them
    directly for image carving and gap detection.

    To add a new scheme, write a ``_detect_<scheme>`` function and
    add it to ``_ACORN_SCHEMES`` in the appropriate priority position.

    Returns:
        A dict with at least ``detected`` (bool).  When a scheme is
        found, also includes ``scheme`` (str) and ``partitions`` (list).
        Schemes that are detected but cannot be decoded (e.g. Simtec)
        return ``partitions: []`` with a ``description``.
    """
    for _name, probe in _ACORN_SCHEMES:
        result = probe(input_path)
        if result.get('detected'):
            return result
    return {'detected': False}


# =========================================================================
# Standard (PC) partition detection — sfdisk
# =========================================================================

# Partition declarations are contextual hints. The filesystem registry owns
# their interpretation; the handler probes bytes inside each accepted extent.


_VTOC_SECTOR_SIZE = 512
_PDINFO_SECTOR = 29
_PDINFO_MAGIC = 0xCA5E600D
_VTOC_MAGIC = 0x600DDEEE
_VTOC_HEADER_SIZE = 60
_VTOC_SLICE = struct.Struct('<HHII')
_VTOC_MAX_SLICES = 16
_VTOC_VALID = 0x200
_VTOC_UNMOUNTABLE = 0x001
_VTOC_RAW_TAGS = {1, 3, 6, 7, 8, 9}  # Boot, swap, non-Unix and alternate areas.


def _read_interactive_vtoc(stream, parent: dict, image_size: int) -> list[dict]:
    """Read an INTERACTIVE UNIX PDINFO and its VTOC inside an MBR partition."""
    from .filesystems import partition_type_metadata

    start = parent['start_byte']
    parent_size = parent['size_bytes']
    pdinfo_offset = _PDINFO_SECTOR * _VTOC_SECTOR_SIZE
    if pdinfo_offset + _VTOC_SECTOR_SIZE > parent_size:
        return []
    stream.seek(start + pdinfo_offset)
    sector = stream.read(_VTOC_SECTOR_SIZE)
    if (len(sector) != _VTOC_SECTOR_SIZE
            or struct.unpack_from('<I', sector, 4)[0] != _PDINFO_MAGIC
            or struct.unpack_from('<I', sector, 0x24)[0] != _VTOC_SECTOR_SIZE):
        return []

    # PDINFO's VTOC pointer is in bytes relative to the MBR partition.
    # Each VTOC slice's starting sector is absolute on the disk.
    offset, length = struct.unpack_from('<IH', sector, 0x54)
    if (offset < pdinfo_offset or offset + length > parent_size
            or length < _VTOC_HEADER_SIZE + _VTOC_SLICE.size
            or length > _VTOC_SECTOR_SIZE):
        return []
    stream.seek(start + offset)
    vtoc = stream.read(length)
    if len(vtoc) != length or struct.unpack_from('<I', vtoc)[0] != _VTOC_MAGIC:
        return []
    count = struct.unpack_from('<H', vtoc, 0x10)[0]
    if (not 1 < count <= _VTOC_MAX_SLICES
            or _VTOC_HEADER_SIZE + count * _VTOC_SLICE.size > length):
        return []

    entries = list(_VTOC_SLICE.iter_unpack(
        vtoc[_VTOC_HEADER_SIZE:_VTOC_HEADER_SIZE + count * _VTOC_SLICE.size]))
    tag, flags, first, sectors = entries[0]
    if (tag != 5 or not flags & _VTOC_VALID or first * _VTOC_SECTOR_SIZE != start
            or sectors * _VTOC_SECTOR_SIZE != parent_size):
        return []

    partitions = []
    for slot, (tag, flags, first, sectors) in enumerate(entries[1:], start=1):
        if not sectors or not flags & _VTOC_VALID or tag == 5:
            continue
        slice_start = first * _VTOC_SECTOR_SIZE
        slice_size = sectors * _VTOC_SECTOR_SIZE
        if slice_start < start or slice_start + slice_size > start + parent_size:
            return []
        declared_type = partition_type_metadata('interactive_vtoc', f'{tag:x}')
        partition = {
            'index': slot,
            'vtoc_slice': slot,
            'vtoc_flags': flags,
            'mbr_partition_index': parent['index'],
            'partition_type': declared_type,
            'description': declared_type['description'],
            'start_sector': first,
            'size_sectors': sectors,
            'start_byte': slice_start,
            'size_bytes': slice_size,
            'filesystem': 'unknown',
        }
        if flags & _VTOC_UNMOUNTABLE or tag in _VTOC_RAW_TAGS:
            partition['extraction_skip_reason'] = 'INTERACTIVE UNIX VTOC declares a raw slice.'
        partitions.append(partition)

    ordered = sorted(partitions, key=lambda part: part['start_byte'])
    if any(a['start_byte'] + a['size_bytes'] > b['start_byte']
           for a, b in zip(ordered, ordered[1:], strict=False)):
        return []

    available = []
    for part in partitions:
        capture_size = image_size - part['start_byte']
        if capture_size <= 0:
            continue
        if capture_size < part['size_bytes']:
            part['declared_size_bytes'] = part['size_bytes']
            part['size_bytes'] = capture_size
        available.append(part)
    return available


def _expand_interactive_vtoc(input_path: Path, partitions: list[dict]) -> list[dict]:
    """Expand validated Unix containers, retaining MBR entries on other layouts."""
    result = []
    image_size = input_path.stat().st_size
    next_index = max(part['index'] for part in partitions) + 1
    with input_path.open('rb') as stream:
        for part in partitions:
            slices = []
            if part['type'].lower().removeprefix('0x').lstrip('0') == '63':
                slices = _read_interactive_vtoc(stream, part, image_size)
            if not slices:
                result.append(part)
                continue
            if len(partitions) > 1:
                # The original slice number remains available in vtoc_slice.
                for index, slice_part in enumerate(slices, start=next_index):
                    slice_part['index'] = index
                next_index += len(slices)
            result.extend(slices)
    return result


def detect_partitions_sfdisk(input_path: Path, *, timeout: int = 30) -> dict:
    """
    Detect partitions using sfdisk (handles MBR and GPT).

    Args:
        input_path: Path to raw disc image

    Returns:
        Result dict with success status, partitions list, and process_output.
        Each record carries candidate ``filesystem_hints`` from its declaration.
        ``filesystem`` remains unknown until the extent's bytes are inspected.
    """
    try:
        cmd = ['sfdisk', '--json', str(input_path)]
        result, process_output = run_tool_with_output(cmd, timeout=timeout, write_dirs=())
    except FileNotFoundError:
        return tool_result(
            False, tool='sfdisk', error='sfdisk not installed', partitions=[],
        )

    if result.returncode != 0:
        return tool_result(
            False, tool='sfdisk',
            error=f'sfdisk failed (exit {result.returncode})',
            process_output=process_output,
            partitions=[],
        )

    try:
        data = json.loads(result.stdout)
        table = data.get('partitiontable', {})
        sector_size = table.get('sectorsize', 512)
        table_type = table.get('label', 'unknown')
        if not isinstance(sector_size, int) or sector_size <= 0:
            raise ValueError('Invalid partition-table sector size')
        from .filesystems import partition_type_metadata

        partitions = []

        for i, part in enumerate(table.get('partitions', [])):
            start_sector = part.get('start', 0)
            size_sectors = part.get('size', 0)
            ptype = part.get('type', 'unknown')
            if (not isinstance(start_sector, int) or not isinstance(size_sectors, int)
                    or start_sector < 0 or size_sectors <= 0):
                continue
            # Extended MBR entries contain logical partitions; they are not
            # filesystems and intentionally overlap those child extents.
            if table_type == 'dos' and ptype.lower().removeprefix('0x').lstrip('0') in ('5', 'f', '85'):
                continue
            declared_type = partition_type_metadata(table_type, ptype)
            partitions.append({
                'index': i,
                'start_sector': start_sector,
                'size_sectors': size_sectors,
                # Normalise to byte offsets for uniform downstream handling
                'start_byte': start_sector * sector_size,
                'size_bytes': size_sectors * sector_size,
                'type': ptype,
                'partition_type': declared_type,
                'filesystem': 'unknown',
                'filesystem_hints': declared_type['filesystem_hints'],
                'node': part.get('node', ''),
            })

        # Check for an empty DOS/MBR partition table: the 55 AA signature
        # is present but all partition entries have type 0 and/or size 0.
        # This happens on discs reformatted from PC to another format
        # (e.g. Acorn) that retain a stale MBR in the first sector.
        # Log the situation and report no usable partitions so the caller
        # can fall through to other detection methods.
        if table_type == 'dos' and partitions:
            non_empty = [p for p in partitions if p['type'] != '0' and p['size_bytes'] > 0]
            if not non_empty:
                log.info(
                    f"sfdisk found a DOS partition table but all {len(partitions)} "
                    f"entry/entries are empty (type 0 / size 0) — likely a stale MBR"
                )
                partitions = []

        warnings = []
        dropped_partitions = []

        # PRIMARY CHECK: Does the boot sector look like a FAT BPB?
        # A DOS floppy/volume starts with a FAT BPB, not an MBR.  The bytes
        # sfdisk interprets as the partition table (0x1BE–0x1FD) are actually
        # BPB / bootstrap data, producing bogus entries with absurd sector
        # numbers.  If the BPB fields all validate, discard every sfdisk
        # partition and let the caller fall through to unpartitioned handling.
        if table_type == 'dos' and partitions:
            if detect_fat_filesystem(input_path) is not None:
                msg = (
                    "sfdisk: DOS partition table rejected — boot sector "
                    "contains a valid FAT BPB (unpartitioned FAT volume)"
                )
                log.info(msg)
                warnings.append(msg)
                dropped_partitions = partitions
                partitions = []

        # SECONDARY CHECK: discard partitions that start beyond the image.
        # A partition whose start offset is >= file_size does not exist in
        # the image at all and must be dropped.  A partition that starts
        # within the image but ends beyond it belongs to a truncated image
        # (e.g. bad sectors at the end of a disc); it is kept so that the
        # downstream extraction can recover whatever data is present.
        if partitions:
            file_size = input_path.stat().st_size
            in_range = []
            for p in partitions:
                if p['start_byte'] >= file_size:
                    msg = (
                        f"sfdisk: dropped partition {p['index']} — "
                        f"start {p['start_byte']} >= image size {file_size}"
                    )
                    log.info(msg)
                    warnings.append(msg)
                    dropped_partitions.append(p)
                else:
                    in_range.append(p)
            partitions = in_range

        # TERTIARY CHECK: reject overlapping partitions.
        # Two partitions whose byte ranges overlap cannot both be valid;
        # this indicates a corrupt or misinterpreted partition table.
        # Reject the entire table so the caller can fall through to other
        # detection methods rather than extracting nonsensical ranges.
        if len(partitions) > 1:
            sorted_parts = sorted(partitions, key=lambda p: p['start_byte'])
            for a, b in zip(sorted_parts, sorted_parts[1:], strict=False):
                a_end = a['start_byte'] + a['size_bytes']
                if a_end > b['start_byte']:
                    msg = (
                        f"sfdisk: partitions {a['index']} and {b['index']} overlap "
                        f"(end {a_end} > start {b['start_byte']}) — "
                        "rejecting partition table"
                    )
                    log.warning(msg)
                    warnings.append(msg)
                    dropped_partitions.extend(partitions)
                    partitions = []
                    break

        if (table_type == 'dos' and sector_size == _VTOC_SECTOR_SIZE
                and any(p['type'].lower().removeprefix('0x').lstrip('0') == '63' for p in partitions)):
            partitions = _expand_interactive_vtoc(input_path, partitions)

        result_dict = {
            'success': len(partitions) > 0,
            'tool': 'sfdisk',
            'table_type': table_type,
            'sector_size': sector_size,
            'partitions': partitions,
            'process_output': process_output,
        }
        if warnings:
            result_dict['warnings'] = warnings
        if dropped_partitions:
            result_dict['dropped_partitions'] = dropped_partitions
        return result_dict
    except (ValueError, KeyError, TypeError) as e:
        return tool_result(
            False, tool='sfdisk',
            error=f'Failed to parse sfdisk output: {e}',
            process_output=process_output,
            partitions=[],
        )


# =========================================================================
# ADFS filesystem signature detection
# =========================================================================

def _determine_adfs_subformat(
    map_type: str | None,
    directory_type: str | None,
    disc_size: int,
    disc_record: dict | None = None,
) -> str | None:
    """Name standard formats only when structure and geometry agree.

    Boot-block location does not distinguish E from F. Arbitrary hard-disc
    geometry has no recoverable E/F letter (FileCore guide, sections 1–2).
    """
    if map_type == 'old_map':
        if directory_type == 'old':
            return {163840: 'S', 327680: 'M', 655360: 'L'}.get(disc_size)
        if directory_type == 'new' and disc_size == 819200:
            return 'D'
    elif map_type == 'new_map' and disc_record:
        rec = disc_record
        if directory_type == 'big' and rec['sector_size'] in (2048, 4096):
            return 'G'
        if (rec['density'] == 0 or rec['sector_size'] != 1024
                or rec['heads'] != 2):
            return None
        geometry = (rec['sectors_per_track'], rec['nzones'], disc_size)
        letter = {(5, 1, 819200): 'E', (10, 4, 1638400): 'F'}.get(geometry)
        if letter and directory_type in ('new', 'big'):
            return letter + ('+' if directory_type == 'big' else '')
    return None


def _plausible_new_map_record(data: bytes, *, require_root: bool = True) -> dict | None:
    """Validate a disc record, allowing an unused root in the zone-0 copy."""
    if len(data) < 60 or not _is_valid_filecore_disc_record(data):
        return None
    rec = parse_filecore_disc_record(data[:60])
    if not (1 <= rec['sectors_per_track'] <= 255 and rec['heads'] > 0
            and 1 <= rec['idlen'] <= 21 and 1 <= rec['nzones']
            and 0 <= rec['log2_bpmb'] <= 31
            and 32 <= rec['zone_spare'] < rec['sector_size'] * 8
            and (not require_root or rec['root_dir'] > 0)
            and rec['format_version'] in (0, 1)
            and rec['disc_size'] % rec['sector_size'] == 0):
        return None
    return rec


def _filecore_zone_check(sector: bytes) -> int:
    """Compute ZoneCheck, not the unrelated boot-block byte checksum."""
    acc = carry = 0
    for offset in range(len(sector) - 4, -1, -4):
        total = acc + int.from_bytes(sector[offset:offset + 4], 'little') + carry
        acc = total & 0xFFFFFFFF
        carry = int(total > 0xFFFFFFFF)
    acc = (acc - sector[0]) & 0xFFFFFFFF
    acc ^= acc >> 16
    acc ^= acc >> 8
    return acc & 255


def _old_map_directory(header: bytes) -> tuple[str | None, int | None]:
    """Match a complete fixed-location root, including its validation tail."""
    for root, size, kind in ((0x200, 0x500, 'old'), (0x400, 0x800, 'new')):
        directory = header[root:root + size]
        if len(directory) != size:
            continue
        magic = directory[1:5]
        if (magic in ((b'Hugo',) if kind == 'old' else (b'Hugo', b'Nick'))
                and directory[-5:-1] == magic
                and directory[0] == directory[-6]):
            return kind, root
    return None, None


def detect_acorn_adfs(input_path: Path) -> dict:
    """Probe FileCore structure using bounded reads; do not guess HD letters.

    New-map directory type comes from the disc record, so roots beyond the
    probe window and Hugo roots cannot be mistaken for old-map media.
    Damaged checksums remain recoverable, with warnings and no format letter.
    """
    try:
        file_size = input_path.stat().st_size
        with open(input_path, 'rb') as f:
            header = f.read(min(file_size, 16384))

        signatures = []
        warnings = []
        adfs_variant = None
        directory_type = None
        boot_block_at = None
        disc_record = None
        checksum_valid = None
        root_offset = None
        declared_size = None
        candidates = []
        boot_block = header[0xC00:0xE00]
        candidate = _plausible_new_map_record(boot_block[0x1C0:])
        if candidate:
            candidates.append((candidate, 'C00',
                               _validate_filecore_boot_block_checksum(boot_block)))
        if detect_fat_filesystem(header[:512]) is None:
            candidate = _plausible_new_map_record(header[4:64])
            # Only a single-zone map belongs at zero. Multi-zone maps move.
            if candidate and candidate['nzones'] == 1:
                sector = header[:candidate['sector_size']]
                if len(sector) == candidate['sector_size']:
                    candidates.append((candidate, 'sector0',
                                       _filecore_zone_check(sector) == sector[0]))

        old_directory_type, old_root_offset = _old_map_directory(header)
        selected = next((c for c in candidates if c[2]), None)
        # A failed-checksum record can be ordinary file data. Use it for
        # recovery only if neither a validated record nor a complete old root
        # provides stronger evidence of the filesystem actually present.
        if selected is None and not old_directory_type and candidates:
            selected = candidates[0]
        if selected:
            disc_record, boot_block_at, checksum_valid = selected
            signatures.append(
                'FileCore disc record at &DC0 (boot block at &C00)'
                if boot_block_at == 'C00' else 'FileCore disc record at &4 (zone 0 map)'
            )

        if disc_record:
            if boot_block_at == 'C00':
                # The boot copy locates the map; zone 0 has authoritative
                # extended metadata, often absent from the boot copy.
                rec = disc_record
                middle = rec['nzones'] // 2
                map_units = max(0, middle * (rec['sector_size'] * 8 - rec['zone_spare']) - 480)
                map_offset = map_units << rec['log2_bpmb']
                for offset in (map_offset, map_offset + rec['nzones'] * rec['sector_size']):
                    if offset + rec['sector_size'] > file_size:
                        continue
                    with open(input_path, 'rb') as f:
                        f.seek(offset)
                        sector = f.read(rec['sector_size'])
                    # Only the boot copy supplies the root SIN. Zone 0 may
                    # leave it zero while carrying authoritative big-dir metadata.
                    zone_rec = _plausible_new_map_record(sector[4:64], require_root=False)
                    geometry = ('sector_size', 'sectors_per_track', 'heads', 'idlen',
                                'log2_bpmb', 'nzones', 'zone_spare', 'disc_size')
                    if (zone_rec and _filecore_zone_check(sector) == sector[0]
                            and all(zone_rec[key] == rec[key] for key in geometry)):
                        disc_record['format_version'] = zone_rec['format_version']
                        signatures.append(f'Validated zone 0 disc record at 0x{offset + 4:X}')
                        break
            adfs_variant = 'new_map'
            directory_type = 'big' if disc_record['format_version'] == 1 else 'new'
            declared_size = disc_record['disc_size']
            if not checksum_valid:
                warnings.append('FileCore checksum failed; using plausible disc record for recovery')
        else:
            directory_type, root_offset = old_directory_type, old_root_offset
            if directory_type:
                adfs_variant = 'old_map'
                declared_size = int.from_bytes(header[0xFC:0xFF], 'little') * 256
                signatures.append(f'Old-map {directory_type} root directory at 0x{root_offset:X}')

        if declared_size and declared_size != file_size:
            warnings.append(f'Declared size {declared_size} differs from image size {file_size}')
        # Exact capacities are evidence only for complete, standard media.
        adfs_subformat = None
        if declared_size == file_size and checksum_valid is not False:
            adfs_subformat = _determine_adfs_subformat(
                adfs_variant, directory_type, declared_size, disc_record,
            )
        container_format = None
        if adfs_subformat:
            container_format = f'Acorn ADFS {adfs_subformat}'
        elif adfs_variant:
            map_label = 'old map' if adfs_variant == 'old_map' else 'new map'
            container_format = f'Acorn ADFS ({map_label}, {directory_type} directories)'

        return {
            'adfs_detected': len(signatures) > 0,
            'adfs_variant': adfs_variant,
            'adfs_subformat': adfs_subformat,
            'directory_type': directory_type,
            'disc_record': disc_record,
            'declared_disc_size': declared_size,
            'root_offset': root_offset,
            'checksum_valid': checksum_valid,
            'container_format': container_format,
            'boot_block_at': boot_block_at,
            'disc_size': file_size,
            'signatures': signatures,
            'warnings': warnings,
        }

    except Exception as e:
        # Don't let a probe failure crash the caller, but log it: a bug in
        # the detection logic must not silently read as "not ADFS".
        log.warning(f"detect_acorn_adfs: probe failed for {input_path}: {e}")
        return {
            'adfs_detected': False,
            'error': str(e),
        }


# =========================================================================
# Generic format identification
# =========================================================================

def detect_format_file_cmd(input_path: Path) -> dict:
    """
    Use the 'file' command to identify disc image format.

    Args:
        input_path: Path to disc image

    Returns:
        Result dict with file type info and process_output
    """
    try:
        cmd = ['file', '-b', str(input_path)]
        result, process_output = run_tool_with_output(cmd, timeout=10, write_dirs=())
    except FileNotFoundError:
        return tool_result(
            False, tool='file', error='file command not installed', file_type='',
        )

    file_type = result.stdout.decode(errors='replace').strip() if result.returncode == 0 else ''

    return tool_result(
        result.returncode == 0,
        tool='file',
        process_output=process_output,
        file_type=file_type,
    )



# =========================================================================
# FAT filesystem identification (boot sector BPB)
# =========================================================================

# Valid bytes-per-sector values (powers of 2 from 512 to 4096)
_FAT_VALID_BPS = frozenset({512, 1024, 2048, 4096})

# Valid media-descriptor byte values (FAT spec §3)
_FAT_VALID_MEDIA = frozenset({
    0xF0, 0xF8, 0xF9, 0xFA, 0xFB, 0xFC, 0xFD, 0xFE, 0xFF,
})


def detect_non_acorn_filesystem(input_path: Path) -> str | None:
    """Compatibility facade for callers needing only signature evidence."""
    from .filesystems import resolve, signature_candidates

    candidates, _ = signature_candidates(input_path)
    decision = resolve(candidates)
    return decision.filesystem if decision.selected else None


def detect_fat_filesystem(source: bytes | Path) -> str | None:
    """
    Identify a FAT12/16/32 filesystem from a raw disc image.

    *source* may be either a :class:`~pathlib.Path` (the first 512 bytes are
    read from the file) or a :class:`bytes` object of at least 512 bytes
    (the caller's buffer is used directly, avoiding a second file read when
    the sector is already in memory).

    Returns ``'fat12'``, ``'fat16'`` or ``'fat32'``, or ``None`` if the image
    does not look like a FAT volume.

    Pure Python — reads exactly 512 bytes, no subprocesses.  The function is
    intentionally conservative: every checked BPB field must be within its
    legal range so that Acorn, ISO and other formats are never misclassified.

    References:
      Microsoft "FAT: General Overview of On-Disk Format" v1.03 (Dec 2000)
      https://download.microsoft.com/download/1/6/1/161ba512-40e2-4cc9-843a-923143f3456c/fatgen103.doc

    FAT12/16 type is determined by cluster count (spec §3.5). The formatter's
    type string is descriptive, not authoritative. FAT32 has a distinct BPB
    layout, which must describe a non-empty data area and a valid root cluster.
    """
    if isinstance(source, bytes):
        sector = source
    else:
        try:
            with open(source, 'rb') as f:
                sector = f.read(512)
        except OSError:
            return None

    if len(sector) < 512:
        return None

    # ── Structural checks ────────────────────────────────────────────────

    # Boot-sector signature (0x55 0xAA at bytes 510–511).
    # Spec §3.1: "This signature is present in all FAT boot sectors."
    if sector[510] != 0x55 or sector[511] != 0xAA:
        return None

    # BPB_BytsPerSec (LE 16-bit, offset 11): 512 / 1024 / 2048 / 4096.
    # Spec §3.1: "Legal values for this field are 512, 1024, 2048, or 4096."
    # (Not relying on BS_jmpBoot / byte 0: the jump instruction is a PC BIOS
    # artefact and may differ or be absent in non-PC FAT images.)
    bps = int.from_bytes(sector[11:13], 'little')
    if bps not in _FAT_VALID_BPS:
        return None

    # BPB_SecPerClus (offset 13): must be a non-zero power of two ≤ 128.
    # Spec §3.1: "Legal values are 1, 2, 4, 8, 16, 32, 64, and 128."
    spc = sector[13]
    if spc == 0 or (spc & (spc - 1)) != 0 or spc > 128:
        return None

    # BPB_RsvdSecCnt (LE 16-bit, offset 14): at least 1.
    # Spec §3.1: "Must not be 0."
    rsvd = int.from_bytes(sector[14:16], 'little')
    if rsvd < 1:
        return None

    # BPB_NumFATs (offset 16): 1 or 2.
    # Spec §3.1: "Any FAT volume must have at least 1 FAT … strongly
    # recommend … always 2."
    num_fats = sector[16]
    if num_fats not in (1, 2):
        return None

    # BPB_Media (offset 21): 0xF0 or 0xF8–0xFF.
    # Spec §3.1: "Legal values for this field are 0xF0, 0xF8, 0xF9, 0xFA,
    # 0xFB, 0xFC, 0xFD, 0xFE, and 0xFF."
    if sector[21] not in _FAT_VALID_MEDIA:
        return None

    # ── FAT variant determination ─────────────────────────────────────────

    # BPB_FATSz16 (LE 16-bit, offset 22): zero only on FAT32
    fat_sz16 = int.from_bytes(sector[22:24], 'little')
    fat_size = fat_sz16 or int.from_bytes(sector[36:40], 'little')
    root_ent_cnt  = int.from_bytes(sector[17:19], 'little')
    tot_sec16     = int.from_bytes(sector[19:21], 'little')
    tot_sec32     = int.from_bytes(sector[32:36], 'little')
    total_sectors = tot_sec16 if tot_sec16 != 0 else tot_sec32
    if total_sectors == 0 or fat_size == 0:
        return None

    root_dir_sectors   = (root_ent_cnt * 32 + bps - 1) // bps
    data_sectors       = total_sectors - rsvd - (num_fats * fat_size) - root_dir_sectors
    count_of_clusters  = data_sectors // spc
    if count_of_clusters <= 0:
        return None  # Never promote impossible/negative geometry to evidence.

    if fat_sz16 == 0:
        root_cluster = int.from_bytes(sector[44:48], 'little')
        if root_ent_cnt != 0 or not 2 <= root_cluster < count_of_clusters + 2:
            return None
        return 'fat32'
    if root_ent_cnt == 0:
        return None

    if count_of_clusters < 4085:
        return 'fat12'
    if count_of_clusters < 65525:
        return 'fat16'
    return None  # FAT32 cluster count with a FAT12/16 BPB is inconsistent.


# FAT directory entry constants (spec §6)
_FAT_ATTR_READ_ONLY = 0x01
_FAT_ATTR_HIDDEN    = 0x02
_FAT_ATTR_SYSTEM    = 0x04
_FAT_ATTR_VOLUME_ID = 0x08
_FAT_ATTR_DIRECTORY = 0x10
_FAT_ATTR_ARCHIVE   = 0x20
_FAT_ATTR_LONG_NAME = (
    _FAT_ATTR_READ_ONLY | _FAT_ATTR_HIDDEN
    | _FAT_ATTR_SYSTEM | _FAT_ATTR_VOLUME_ID
)  # 0x0F


def _decode_fat_label(raw: bytes) -> str | None:
    """Decode an 11-byte FAT volume label field.

    Labels are stored space-padded in the OEM codepage (typically CP437 or
    CP850).  "NO NAME    " is the sentinel for "no label set".  Returns the
    stripped Unicode string, or ``None`` if the label is empty or the
    "NO NAME" sentinel.
    """
    # Truncate at the first NUL byte (C-string semantics; NUL is not a valid
    # FAT label character and Linux NUL-terminates POSIX filenames).
    nul_pos = raw.find(b'\x00')
    stripped = raw[:nul_pos].rstrip(b' ') if nul_pos >= 0 else raw.rstrip(b' ')
    if not stripped:
        return None
    # DIR_Name byte 0 of 0x05 represents a legitimate 0xE5 first character
    # (Japanese Kanji), which would otherwise collide with the deleted-entry
    # marker.  Restore the original byte before decoding.
    if stripped[0] == 0x05:
        stripped = b'\xE5' + stripped[1:]
    try:
        label = stripped.decode('cp850').rstrip()
    except UnicodeDecodeError:
        label = stripped.decode('cp850', errors='replace').rstrip()
    if not label or label.upper() == 'NO NAME':
        return None
    return label


def read_fat_volume_label(path: Path) -> str | None:
    """Return the volume label of a FAT12/16/32 disc image, or ``None``.

    Prefers the authoritative root-directory ``ATTR_VOLUME_ID`` entry (which
    tools like DOS ``LABEL`` or Windows Explorer update).  Falls back to the
    BPB ``BS_VolLab`` field written at format time.

    Only valid FAT images are accepted: the caller should gate this function
    with :func:`detect_fat_filesystem` if the image type is uncertain.  The
    function tolerates truncated or unreadable images by returning ``None``
    rather than raising.

    Reference: Microsoft "FAT: General Overview of On-Disk Format" v1.03
    (Dec 2000), §3 (BPB), §6 (directory entries).
    """
    try:
        with open(path, 'rb') as f:
            sector = f.read(512)
            if len(sector) < 512 or sector[510] != 0x55 or sector[511] != 0xAA:
                return None

            bps          = int.from_bytes(sector[11:13], 'little')
            spc          = sector[13]
            rsvd         = int.from_bytes(sector[14:16], 'little')
            num_fats     = sector[16]
            root_ent_cnt = int.from_bytes(sector[17:19], 'little')
            fat_sz16     = int.from_bytes(sector[22:24], 'little')

            if bps not in _FAT_VALID_BPS or spc == 0 or num_fats not in (1, 2):
                return None

            if fat_sz16 == 0:
                # FAT32: root directory lives in a cluster chain starting at
                # BPB_RootClus (offset 44).  BS_VolLab is at offset 71.
                fat_sz32  = int.from_bytes(sector[36:40], 'little')
                root_clus = int.from_bytes(sector[44:48], 'little')
                bpb_label = sector[71:82]

                if fat_sz32 == 0 or root_clus < 2:
                    root_data = b''
                else:
                    first_data_sector = rsvd + (num_fats * fat_sz32)
                    root_dir_offset   = (
                        first_data_sector + (root_clus - 2) * spc
                    ) * bps
                    # Scan only the first cluster of the root directory.  The
                    # volume label, if present, is conventionally the first
                    # (or near-first) entry, and walking the full FAT32
                    # cluster chain requires parsing the FAT itself.
                    f.seek(root_dir_offset)
                    root_data = f.read(spc * bps)
            else:
                # FAT12/16: fixed-size root directory immediately after the
                # FATs.  BS_VolLab is at offset 43.
                bpb_label         = sector[43:54]
                first_root_sector = rsvd + (num_fats * fat_sz16)
                root_dir_offset   = first_root_sector * bps
                root_dir_size     = root_ent_cnt * 32
                if root_dir_size == 0:
                    root_data = b''
                else:
                    f.seek(root_dir_offset)
                    root_data = f.read(root_dir_size)

            for i in range(0, len(root_data), 32):
                entry = root_data[i:i + 32]
                if len(entry) < 32:
                    break
                first = entry[0]
                if first == 0x00:
                    break            # end-of-directory marker
                if first == 0xE5:
                    continue         # deleted entry
                attr = entry[11]
                if attr == _FAT_ATTR_LONG_NAME:
                    continue         # long filename fragment
                if (attr & (_FAT_ATTR_DIRECTORY | _FAT_ATTR_VOLUME_ID)
                        == _FAT_ATTR_VOLUME_ID):
                    label = _decode_fat_label(entry[0:11])
                    if label is not None:
                        return label

            return _decode_fat_label(bpb_label)
    except OSError:
        return None


# vim: ts=4 sw=4 et
