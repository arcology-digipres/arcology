"""FileCore format matrix and regressions from gh#772.

Fixtures describe on-disc records, not filename extensions or boot locations.
See doc/format_info/acorn32bit/filecore_guide.md, sections 1 and 2.
"""

import struct
import tempfile
import unittest
from pathlib import Path
from worker.arcworker.tools.partition import (
    _filecore_zone_check,
    _validate_filecore_boot_block_checksum,
    detect_acorn_adfs,
)


def _boot_checksum(block):
    total = carry = 0
    for byte in reversed(block[:511]):
        total += byte + carry
        carry = total >> 8
        total &= 255
    return total


def _old_map(size, directory_type='old', magic=b'Hugo'):
    header = bytearray(16384)
    header[0xFC:0xFF] = (size // 256).to_bytes(3, 'little')
    root, length = (0x200, 0x500) if directory_type == 'old' else (0x400, 0x800)
    header[root + 1:root + 5] = magic
    header[root + length - 5:root + length - 1] = magic
    return header


def _new_map(size=819200, spt=5, zones=1, big=False, sector_size=1024,
             density=2, boot=False):
    header = bytearray(16384)
    record = bytearray(60)
    record[:6] = bytes((sector_size.bit_length() - 1, spt, 2, density, 15, 7))
    record[9] = zones & 255
    record[0x2A] = zones >> 8
    struct.pack_into('<HII', record, 0xA, 32, 0x209, size & 0xFFFFFFFF)
    struct.pack_into('<I', record, 0x24, size >> 32)
    struct.pack_into('<I', record, 0x2C, int(big))
    if boot:
        header[0xDC0:0xDFC] = record
        header[0xDFF] = _boot_checksum(header[0xC00:0xE00])
    else:
        header[4:64] = record
        header[0] = _filecore_zone_check(header[:sector_size])
    return header


class TestADFSDetection(unittest.TestCase):
    def probe(self, header, size):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'disc.img'
            with path.open('wb') as image:
                image.write(header[:size])
                image.truncate(size)
            return detect_acorn_adfs(path)

    def test_old_map_matrix(self):
        for letter, size, kind in (
            ('S', 163840, 'old'), ('M', 327680, 'old'), ('L', 655360, 'old'),
            ('D', 819200, 'new'),
        ):
            for magic in ((b'Hugo', b'Nick') if kind == 'new' else (b'Hugo',)):
                with self.subTest(letter=letter, magic=magic):
                    result = self.probe(_old_map(size, kind, magic), size)
                    self.assertTrue(result['adfs_detected'])
                    self.assertEqual(result['adfs_variant'], 'old_map')
                    self.assertEqual(result['directory_type'], kind)
                    self.assertEqual(result['adfs_subformat'], letter)

    def test_new_map_floppy_matrix(self):
        for letter, size, spt, zones, boot in (
            ('E', 819200, 5, 1, False), ('F', 1638400, 10, 4, True),
        ):
            for big in (False, True):
                with self.subTest(letter=letter, big=big):
                    result = self.probe(_new_map(size, spt, zones, big, boot=boot), size)
                    self.assertEqual(result['adfs_subformat'], letter + ('+' if big else ''))
                    self.assertTrue(result['checksum_valid'])

    def test_boot_location_does_not_choose_letter(self):
        result = self.probe(_new_map(boot=True), 819200)
        self.assertEqual(result['boot_block_at'], 'C00')
        self.assertEqual(result['adfs_subformat'], 'E')

    def test_new_map_hugo_cannot_override_record(self):
        header = _new_map(boot=True)
        # An unrelated old-style directory signature in the probe window.
        header[0x201:0x205] = b'Hugo'
        header[0x6FB:0x6FF] = b'Hugo'
        result = self.probe(header, 819200)
        self.assertEqual(result['adfs_variant'], 'new_map')
        self.assertEqual(result['directory_type'], 'new')

    def test_zone_zero_supplies_big_directory_metadata(self):
        for root in (0, 0x209):
            with self.subTest(zone_zero_root=root):
                header = _new_map(big=True)
                struct.pack_into('<I', header, 4 + 0xC, root)
                header[0] = _filecore_zone_check(header[:1024])
                boot = _new_map(boot=True)
                header[0xC00:0xE00] = boot[0xC00:0xE00]
                result = self.probe(header, 819200)
                self.assertEqual(result['adfs_subformat'], 'E+')
                self.assertEqual(result['directory_type'], 'big')
                self.assertEqual(result['disc_record']['root_dir'], 0x209)

    def test_hard_disc_has_structural_description(self):
        size = 20 * 1024 * 1024
        for big in (False, True):
            result = self.probe(_new_map(size, 63, 8, big, 512, 0, True), size)
            self.assertIsNone(result['adfs_subformat'])
            self.assertEqual(result['directory_type'], 'big' if big else 'new')
            self.assertIn('new map', result['container_format'])

    def test_g_sector_sizes(self):
        for sector in (2048, 4096):
            with self.subTest(sector=sector):
                size = 32 * 1024 * 1024
                result = self.probe(_new_map(size, 63, 8, True, sector, 0, True), size)
                self.assertEqual(result['adfs_subformat'], 'G')

    def test_filestore_size_is_not_d_format(self):
        header = _old_map(62464)
        # The old-map ADFS area is small; the full hybrid is about 19 MB.
        result = self.probe(header, 19113984)
        self.assertTrue(result['adfs_detected'])
        self.assertIsNone(result['adfs_subformat'])
        self.assertEqual(result['declared_disc_size'], 62464)
        self.assertIn('old directories', result['container_format'])

    def test_truncated_or_nonstandard_size_is_not_rounded_up(self):
        for size in (100000, 200000, 700000):
            result = self.probe(_old_map(327680), size)
            self.assertTrue(result['adfs_detected'])
            self.assertIsNone(result['adfs_subformat'])
        result = self.probe(_old_map(819200), 819200)
        self.assertIsNone(result['adfs_subformat'])  # wrong directories for D

    def test_damaged_record_is_recoverable_without_letter(self):
        header = _new_map(boot=True)
        header[0xDFF] ^= 1
        result = self.probe(header, 819200)
        self.assertTrue(result['adfs_detected'])
        self.assertFalse(result['checksum_valid'])
        self.assertIsNone(result['adfs_subformat'])
        self.assertTrue(result['warnings'])

    def test_bad_boot_candidate_cannot_override_old_root(self):
        header = _old_map(163840)
        boot = _new_map(size=163840, boot=True)
        boot[0xDFF] ^= 1
        header[0xC00:0xE00] = boot[0xC00:0xE00]
        result = self.probe(header, 163840)
        self.assertEqual(result['adfs_variant'], 'old_map')
        self.assertEqual(result['adfs_subformat'], 'S')

    def test_bad_boot_candidate_cannot_override_valid_zone_zero(self):
        header = _new_map()
        boot = _new_map(size=163840, boot=True)
        boot[0xDFF] ^= 1
        header[0xC00:0xE00] = boot[0xC00:0xE00]
        result = self.probe(header, 819200)
        self.assertEqual(result['boot_block_at'], 'sector0')
        self.assertTrue(result['checksum_valid'])
        self.assertEqual(result['declared_disc_size'], 819200)
        self.assertEqual(result['adfs_subformat'], 'E')

    def test_stray_directory_markers_do_not_identify_a_filesystem(self):
        for offset, magic in ((0x201, b'Hugo'), (0x404, b'SBPr'), (0xBFB, b'Nick')):
            with self.subTest(offset=offset):
                header = bytearray(16384)
                header[offset:offset + 4] = magic
                self.assertFalse(self.probe(header, 819200)['adfs_detected'])

    def test_no_root_read_needed_for_big_directory_record(self):
        # The indirect root SIN is not a byte offset. The actual root may be
        # outside the probe window, and SBPr starts at directory +4, not +0.
        header = _new_map(big=True)
        self.assertNotIn(b'SBPr', header)
        result = self.probe(header, 819200)
        self.assertEqual(result['adfs_subformat'], 'E+')

    def test_empty_and_short_images(self):
        for size in (0, 1, 512):
            self.assertFalse(self.probe(bytes(size), size)['adfs_detected'])


class TestBootChecksum(unittest.TestCase):
    def test_carry_rollover_known_vector(self):
        block = bytearray(512)
        block[:3] = bytes((1, 255, 255))
        # HForm FNsum: 255 + 255 -> 254, carry 1; + 1 + carry -> 0.
        # The final carry is discarded, rather than folded back into the sum.
        block[-1] = 0
        self.assertTrue(_validate_filecore_boot_block_checksum(block))
        block[-1] = 1
        self.assertFalse(_validate_filecore_boot_block_checksum(block))


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
