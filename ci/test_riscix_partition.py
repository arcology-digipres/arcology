"""Source-derived RISC iX layouts and detection-only worker integration."""

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from worker.arcworker.analyses import partition as handler
from worker.arcworker.tools import acorn
from worker.arcworker.tools.filesystems import Candidate, EvidenceLevel, partition_type_metadata, resolve
from worker.arcworker.tools.partition import (
    _detect_riscix_partitions,
    _validate_filecore_boot_block_checksum,
    detect_acorn_partitions,
)


def checksum(block):
    """Transcribe HForm FNsum, independently of the production validator."""
    total = carry = 0
    for offset in range(510, -1, -1):
        total += block[offset] + carry
        carry = int(total >= 256)
        total &= 255
    return total


def make_image(path, entries=None, *, format_id=2, sector_log2=9, sequenced=False):
    # Four cylinders of 2 heads * 8 sectors precede Unix; entries are absolute.
    unix_start = 4 * 2 * 8 * (1 << sector_log2)
    size = unix_start + 128 * 512
    boot = bytearray(512)
    boot[0x1C0:0x1C6] = bytes((sector_log2, 8, 1 if sequenced else 2, 0, 15, 10))
    boot[0x1C8] = 0x40 if sequenced else 0
    struct.pack_into('<I', boot, 0x1D0, unix_start)
    boot[0x1D6:0x1E0] = b'RISCOS    '
    boot[0x1FC] = format_id
    struct.pack_into('<H', boot, 0x1FD, 4)
    boot[511] = checksum(boot)
    table = bytearray(232)
    struct.pack_into('<II', table, 0, 0x4A657320, 123456)
    if entries is None:
        entries = {
            0: (unix_start // 512, 80, 3, b'Root'),
            6: (unix_start // 512 + 80, 48, 1, b'Swap'),
            7: (0, size // 512, 1, b'All'),
        }
    for slot, entry in entries.items():
        struct.pack_into('<III16s', table, 8 + slot * 28, *entry)
    with path.open('wb') as image:
        image.truncate(size)
        image.seek(0xC00)
        image.write(boot)
        image.seek(unix_start)
        image.write(table)
    return unix_start, size


class TestRiscixPartitions(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'disc.img'

    def test_scsi_and_st506_absolute_extents(self):
        for format_id in (1, 2):
            with self.subTest(format_id=format_id):
                start, size = make_image(self.path, format_id=format_id)
                result = detect_acorn_partitions(self.path)
                self.assertEqual(result['scheme'], 'riscix')
                self.assertEqual(result['format_id'], format_id)
                self.assertEqual(result['description'], 'RISC iX ST506' if format_id == 1 else 'RISC iX SCSI')
                self.assertEqual(result['timestamp'], 123456)
                adfs, root, swap = result['partitions']
                self.assertEqual((adfs['index'], adfs['start_byte'], adfs['size_bytes']), (8, 0, start))
                self.assertEqual((root['start_byte'], root['size_bytes']), (start, 80 * 512))
                self.assertTrue(root['read_only'])
                self.assertEqual(swap['start_byte'] + swap['size_bytes'], size)
                self.assertEqual(swap['partition_type']['value'], 'swap')
                self.assertEqual(swap['partition_type']['source'], 'slot_and_name')
                self.assertEqual(result['entries'][7]['status'], 'whole_disc_alias')
                self.assertEqual(result['warnings'], [])

    def test_4corn_121_whole_device_disc_record(self):
        # Structural metadata from riscix121chdimage.zip/hdimage; no payload
        # is copied. Its FileCore size includes the Unix region, and Boot is
        # another Unix slice rather than an alias of the ADFS volume.
        size, unix_start = 270749696, 62976000
        boot = bytearray(512)
        boot[0x1C0:0x1C6] = bytes((9, 125, 2, 0, 13, 10))
        struct.pack_into('<I', boot, 0x1D0, size)
        boot[0x1D6:0x1E0] = b'2508_0807 '
        boot[0x1FC] = 2
        struct.pack_into('<H', boot, 0x1FD, 492)
        boot[511] = checksum(boot)
        table = bytearray(232)
        struct.pack_into('<II', table, 0, 0x4A657320, 998726848)
        for slot, values in {
            0: (123001, 364800, 1, b'Root'),
            1: (487802, 41004, 1, b'Boot'),
            7: (0, 528808, 1, b'All'),
        }.items():
            struct.pack_into('<III16s', table, 8 + slot * 28, *values)
        with self.path.open('wb') as image:
            image.truncate(size)
            image.seek(0xC00)
            image.write(boot)
            image.seek(unix_start)
            image.write(table)
        result = detect_acorn_partitions(self.path)
        self.assertEqual(result['scheme'], 'riscix')
        self.assertEqual(result['filecore_disc_size'], size)
        self.assertEqual(result['unix_start_byte'], unix_start)
        self.assertEqual([(p['index'], p['start_byte'], p['size_bytes']) for p in result['partitions']], [
            (8, 0, unix_start), (0, 62976512, 186777600), (1, 249754624, 20994048),
        ])
        self.assertEqual(result['entries'][7]['status'], 'whole_disc_alias')
        self.assertEqual(result['warnings'], [])

    def test_optional_boot_alias_is_only_carved_once(self):
        make_image(self.path, entries={
            0: (64, 128, 1, b'Root'), 1: (0, 64, 3, b'Boot'),
            7: (0, 192, 1, b'All'),
        })
        result = _detect_riscix_partitions(self.path)
        self.assertEqual([p['index'] for p in result['partitions']], [1, 0])
        self.assertEqual(result['entries'][1]['status'], 'adfs_alias')
        self.assertTrue(result['partitions'][0]['read_only'])

    def test_valid_bit_required_and_invalid_entries_preserved(self):
        make_image(self.path, entries={
            0: (64, 128, 1, b'Root'), 1: (80, 10, 2, b'Not valid'),
            2: (190, 10, 1, b'Too long'), 3: (65, 0, 1, b'Empty'),
            4: (0, 10, 1, b'Before Unix'),
        })
        result = _detect_riscix_partitions(self.path)
        self.assertEqual([p['index'] for p in result['partitions']], [8, 0])
        self.assertEqual(result['entries'][1]['status'], 'unused')
        self.assertEqual([result['entries'][i]['status'] for i in (2, 3, 4)], ['invalid'] * 3)
        self.assertEqual(len(result['warnings']), 3)

    def test_full_width_name_and_unknown_flags_preserved(self):
        make_image(self.path, entries={0: (64, 128, 0x80000001, b'1234567890abcdef')})
        result = _detect_riscix_partitions(self.path)
        self.assertEqual(result['partitions'][1]['disc_name'], '1234567890abcdef')
        self.assertEqual(result['partitions'][1]['riscix_flags'], 0x80000001)

    def test_overlapping_entries_are_reported(self):
        make_image(self.path, entries={0: (64, 120, 1, b'Root'), 2: (80, 20, 1, b'Usr')})
        result = _detect_riscix_partitions(self.path)
        self.assertEqual(len(result['partitions']), 3)
        self.assertIn('overlap', result['warnings'][0])

    def test_missing_or_truncated_table_preserves_foreign_region(self):
        for truncate in (False, True):
            with self.subTest(truncate=truncate):
                start, size = make_image(self.path)
                with self.path.open('r+b') as image:
                    if truncate:
                        image.truncate(start + 100)
                        size = start + 100
                    else:
                        image.seek(start)
                        image.write(b'bad!')
                result = _detect_riscix_partitions(self.path)
                raw = result['partitions'][1]
                self.assertEqual((raw['index'], raw['start_byte'], raw['size_bytes']), (9, start, size - start))
                self.assertEqual(result['table_status'], 'unrecognised')
                self.assertTrue(raw['extraction_skip_reason'])

    def test_empty_table_preserves_foreign_region(self):
        make_image(self.path, entries={})
        result = _detect_riscix_partitions(self.path)
        self.assertEqual(result['table_status'], 'decoded')
        self.assertEqual(result['partitions'][1]['index'], 9)

    def test_sequenced_heads_and_non512_geometry(self):
        for log2 in (8, 9, 10):
            with self.subTest(log2=log2):
                start, _ = make_image(self.path, sector_log2=log2, sequenced=True)
                result = _detect_riscix_partitions(self.path)
                self.assertEqual(result['unix_start_byte'], start)
                self.assertEqual(result['geometry']['heads'], 2)
                self.assertEqual(result['table_status'], 'decoded' if log2 in (9, 10) else 'unrecognised')

    def test_tnmoc_cp30200_native_1024_byte_blocks(self):
        # Structural fields only from the TNMOC CP30200. Absolute table
        # extents and All are device blocks, while the boot block is 512 bytes.
        size, unix_start = 213047296, 8396800
        boot = bytearray(512)
        boot[0x1C0:0x1C6] = bytes((10, 50, 4, 0, 13, 10))
        struct.pack_into('<I', boot, 0x1D0, size)
        boot[0x1FC] = 2
        struct.pack_into('<H', boot, 0x1FD, 41)
        boot[511] = checksum(boot)
        table = bytearray(232)
        struct.pack_into('<II', table, 0, 0x4A657320, 733747968)
        for slot, entry in {0: (8201, 183466, 1, b'Root'),
                            1: (191668, 16384, 1, b'<unnamed>'),
                            7: (0, 208054, 1, b'All')}.items():
            struct.pack_into('<III16s', table, 8 + slot * 28, *entry)
        with self.path.open('wb') as image:
            image.truncate(size)
            image.seek(0xC00)
            image.write(boot)
            image.seek(unix_start)
            image.write(table)
        result = detect_acorn_partitions(self.path)
        self.assertEqual(result['table_block_size'], 1024)
        self.assertEqual(result['table_status'], 'decoded')
        self.assertEqual([(p['index'], p['start_byte'], p['size_bytes']) for p in result['partitions']], [
            (8, 0, unix_start), (0, 8397824, 187869184), (1, 196268032, 16777216)])
        self.assertEqual(result['entries'][7]['status'], 'whole_disc_alias')
        self.assertEqual(result['warnings'], [])

    def test_bad_checksum_geometry_and_descriptor_rejected(self):
        for offset, value in ((511, 0), (0x1C0, 255), (0x1C1, 0), (0x1C2, 0),
                              (0x1FC, 9), (0x1FD, 0), (0x1FE, 255)):
            with self.subTest(offset=offset):
                make_image(self.path)
                with self.path.open('r+b') as image:
                    image.seek(0xC00)
                    boot = bytearray(image.read(512))
                    boot[offset] = value
                    if offset != 511:
                        boot[511] = checksum(boot)
                    else:
                        boot[511] = checksum(boot) ^ 1
                    image.seek(0xC00)
                    image.write(boot)
                self.assertFalse(_detect_riscix_partitions(self.path)['detected'])

    def test_short_image(self):
        self.path.write_bytes(bytes(100))
        self.assertFalse(_detect_riscix_partitions(self.path)['detected'])

    def test_adfs_extent_must_contain_boot_block(self):
        make_image(self.path)
        with self.path.open('r+b') as image:
            image.seek(0xC00)
            boot = bytearray(image.read(512))
            struct.pack_into('<I', boot, 0x1D0, 1)
            boot[511] = checksum(boot)
            image.seek(0xC00)
            image.write(boot)
        self.assertFalse(_detect_riscix_partitions(self.path)['detected'])

    def test_checksum_final_carry_matches_formatters(self):
        # Reverse traversal adds 1, then 255 at byte zero. Writers return 0,
        # discarding the final carry; an immediate-carry fold returns 1.
        boot = bytearray(512)
        boot[0], boot[1], boot[511] = 255, 1, 0
        self.assertTrue(_validate_filecore_boot_block_checksum(boot))
        boot[511] = 1
        self.assertFalse(_validate_filecore_boot_block_checksum(boot))


class TestRiscixPipeline(unittest.TestCase):
    def test_unix_and_swap_declarations_require_strong_evidence_for_extraction(self):
        for declared in ('unix', 'swap'):
            for level in (EvidenceLevel.HINT, EvidenceLevel.HEURISTIC, EvidenceLevel.SIGNATURE):
                with self.subTest(declared=declared, level=level):
                    part = {
                        'filesystem': 'unknown',
                        'partition_type': partition_type_metadata('riscix', declared),
                        'extraction_skip_reason': 'Unsupported RISC iX slice',
                    }
                    decision = resolve([Candidate(('ntfs',), level, 'test', ('fixture',))])
                    with patch.object(handler, 'identify_filesystem', return_value=decision) as probe:
                        handler._identify_partition(part, Path('slice.img'), 'dfs')
                    probe.assert_called_once()
                    strong = level >= EvidenceLevel.SIGNATURE
                    self.assertEqual(part['filesystem'], 'ntfs' if strong else 'unknown')
                    self.assertEqual('extraction_skip_reason' in part, not strong)
                    self.assertEqual(part['identification']['filesystem'], part['filesystem'])
                    self.assertEqual(part['identification']['backend'], '7z' if strong else None)

    def test_raw_rows_no_generic_extraction_and_union_gap_ranges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            start, size = make_image(image, entries={
                0: (64, 120, 1, b'Root'), 2: (80, 20, 1, b'Usr'),
                6: (184, 8, 1, b'Swap'),
            })
            worker = MagicMock()
            worker.get_input_path.return_value = image
            worker._decompression_info = None
            worker.api.register_derived_artefact.side_effect = [
                {'artefact': {'uuid': f'part{i}'}} for i in range(4)
            ]
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.object(handler, 'detect_format_file_cmd', return_value={}), \
                    patch.object(handler, 'detect_partitions_sfdisk') as sfdisk, \
                    patch.object(handler, 'is_region_uniform') as gaps, \
                    patch.object(handler, 'queue_extraction_or_protection_remove') as queue:
                handler.process_partition_detect(worker, {'id': 1}, {'uuid': 'art'}, root)
            sfdisk.assert_not_called()
            gaps.assert_not_called()  # Root covers Usr: no false gap after Usr.
            queue.assert_called_once()
            self.assertEqual(queue.call_args.args[1], 'part0')  # ADFS only.
            rows = worker.api.register_file_listing.call_args_list
            self.assertEqual([c.kwargs['partition_index'] for c in rows], [0, 2, 6])
            self.assertTrue(all(c.args[1] == [] for c in rows))
            self.assertEqual([c.kwargs['filesystem'] for c in rows], ['unknown'] * 3)
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertEqual(len(details['partitions']), 4)
            self.assertEqual(details['partitions'][1]['start_byte'], start)
            self.assertEqual((root / 'partition_0.img').stat().st_size, 120 * 512)
            self.assertEqual((root / 'partition_6.img').stat().st_size, size - 184 * 512)


# vim: ts=4 sw=4 et
