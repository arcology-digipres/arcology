# Torch Unix partitioning

Torch Unix discs start with the `XpArTiTiOnS` partition header (`struct
dsc_frmt`). Arcology decodes the header and extracts System V filesystems; see
[System V/Torch extraction](../../SYSV_EXTRACTION.md) for the filesystem layout
and real-image results.

| Offset | Size | Meaning |
|---|---:|---|
| `0x00` | 14 | Magic `ea 0c 58 70 41 72 54 69 54 69 4f 6e 53 00` |
| `0x0e` | 132 | 33 big-endian sector bounds (512-byte sectors) |
| `0x92` | 32 | Per-slot permission bytes (`0x80` read, `0x40` write) |
| `0xb2` | 78 | Controller configuration bytes |

Partition `i` is `bounds[i]..bounds[i + 1]`; repeated trailing bounds mark
unused slots. Arcology preserves slot numbers and permission/config metadata,
warns about non-monotonic or out-of-image slots, clips truncated extents, and
leaves unidentified slots as raw downloadable data. Filesystem identity is
decided only by probing the carved partition's bytes.
