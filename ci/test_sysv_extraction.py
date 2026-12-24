"""System V filesystem identification, bounded extraction and Torch Unix routing."""

import hashlib
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'sysv-tests-secret-key')
os.environ.setdefault('WORKER_API_KEY', 'sysv-tests-worker-key')

BLOCK = 1024
FSIZE = 48
ISIZE = 4


def set_inode(data, number, mode, size, ptrs=(), *, nlink=1, uid=1000, gid=100, mtime=900000000):
    offset = 0x800 + (number - 1) * 64
    struct.pack_into('>HHHHI', data, offset, mode, nlink, uid, gid, size)
    for index, pointer in enumerate(ptrs):
        data[offset + 12 + index * 3:offset + 15 + index * 3] = pointer.to_bytes(3, 'big')
    struct.pack_into('>III', data, offset + 0x34, mtime - 100, mtime, mtime + 50)


def set_directory(data, block, entries):
    offset = block * BLOCK
    data[offset:offset + BLOCK] = bytes(BLOCK)
    for index, (number, name) in enumerate(entries):
        struct.pack_into('>H14s', data, offset + index * 16, number, name)


def make_sysv_image():
    data = bytearray(FSIZE * BLOCK)
    # Primary superblock in block 0 at offset 0x200.
    sb = 0x200
    struct.pack_into('>HI', data, sb, ISIZE, FSIZE)
    data[sb + 0x1f8:sb + 0x1fc] = bytes.fromhex('fd187e20')
    struct.pack_into('>I', data, sb + 0x1fc, 2)

    set_inode(data, 2, 0o40755, 13 * 16, (4,), nlink=3)
    set_inode(data, 3, 0o100644, 5, (5,), nlink=2)
    set_inode(data, 4, 0o20600, 0, (0x0202,))
    set_inode(data, 5, 0o120777, 5, (6,))
    set_inode(data, 6, 0o60600, 0, (0x0801,))
    set_inode(data, 7, 0o140600, 0, ())
    set_inode(data, 8, 0o10600, 0, ())
    set_inode(data, 9, 0o100600, 10 * BLOCK + 5, tuple(range(10, 20)) + (20, 0, 0))
    set_inode(data, 10, 0o100600, 2 * BLOCK, (22, 0))
    set_inode(data, 11, 0o40755, 3 * 16, (23,), nlink=2)
    text = 'RISC iX — welcome\n'.encode()
    set_inode(data, 12, 0o100644, len(text), (24,))
    set_inode(data, 13, 0o100644, 5, (25,))

    root_entries = [
        (2, b'.'), (2, b'..'), (3, b'file'), (3, b'alias'), (4, b'device'),
        (5, b'link'), (6, b'blockdev'), (7, b'socket'), (8, b'fifo'),
        (9, b'big'), (10, b'hole'), (11, b'subdir'), (12, b'text'),
    ]
    set_directory(data, 4, root_entries)
    set_directory(data, 23, [(11, b'.'), (2, b'..'), (13, b'bad\xff.txt')])

    data[5 * BLOCK:5 * BLOCK + 5] = b'hello'
    data[6 * BLOCK:6 * BLOCK + 5] = b'/bad\xff'
    for offset, block in enumerate(range(10, 20)):
        data[block * BLOCK:(block + 1) * BLOCK] = bytes([65 + offset]) * BLOCK
    # Indirect block 20 points at data block 21 as logical block 10.
    data[20 * BLOCK:20 * BLOCK + 4] = (21).to_bytes(4, 'big')
    data[21 * BLOCK:21 * BLOCK + 5] = b'world'
    data[22 * BLOCK:(22 * BLOCK) + BLOCK] = b'H' * BLOCK
    data[24 * BLOCK:24 * BLOCK + len(text)] = text
    data[25 * BLOCK:25 * BLOCK + 5] = b'bytes'
    return data


def expected_big_content():
    content = b''.join(bytes([65 + offset]) * BLOCK for offset in range(10))
    return content + b'world'


class TestSysVIdentification(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / 'image'

    def test_matches_primary_superblock_and_geometry(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        self.image.write_bytes(make_sysv_image())
        candidates, probes = signature_candidates(self.image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertEqual(candidates[0].container_format, 'System V')
        self.assertIn({'probe': 'sysv_superblock', 'status': 'match'}, probes)
        volume_candidates, _ = signature_candidates(self.image, require_volume=True)
        self.assertEqual([c.filesystems for c in volume_candidates], [('sysv',)])

    def test_zeroed_root_is_incomplete_for_volume_validation_only(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        data = make_sysv_image()
        data[4 * BLOCK:5 * BLOCK] = bytes(BLOCK)
        self.image.write_bytes(data)
        candidates, probes = signature_candidates(self.image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        volume_candidates, volume_probes = signature_candidates(self.image, require_volume=True)
        self.assertEqual(volume_candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'incomplete'}, volume_probes)

    def test_truncated_geometry_is_not_accepted(self):
        from worker.arcworker.tools.filesystems import identify_filesystem, signature_candidates
        self.image.write_bytes(make_sysv_image()[:40 * BLOCK])
        candidates, probes = signature_candidates(self.image)
        self.assertEqual(candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'invalid'}, probes)
        volume_candidates, volume_probes = signature_candidates(self.image, require_volume=True)
        self.assertEqual(volume_candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'incomplete'}, volume_probes)
        self.assertNotEqual(identify_filesystem(self.image).filesystem, 'sysv')

    def test_invalid_geometry_and_stale_secondary_copy_do_not_match(self):
        from worker.arcworker.tools.filesystems import identify_filesystem, signature_candidates
        data = make_sysv_image()
        struct.pack_into('>HI', data, 0x200, 2, FSIZE)
        self.image.write_bytes(data)
        self.assertEqual(signature_candidates(self.image)[0], [])
        self.assertNotEqual(identify_filesystem(self.image).filesystem, 'sysv')

        data = make_sysv_image()
        # Move the superblock to the documented stale 0x400 copy; the
        # authoritative offset 0x200 now holds only zeros.  That copy is not
        # a backup superblock and must not be accepted by the signature probe.
        data[0x400:0x600] = data[0x200:0x400]
        data[0x200:0x400] = bytes(0x200)
        self.image.write_bytes(data)
        candidates, probes = signature_candidates(self.image)
        self.assertEqual(candidates, [])
        self.assertFalse(any(p['probe'] == 'sysv_superblock' for p in probes))

    def test_identifies_backup_superblock_and_carved_inode_table(self):
        from worker.arcworker.tools.filesystems import EvidenceLevel, identify_filesystem
        data = make_sysv_image()
        data[30 * BLOCK:30 * BLOCK + 0x200] = data[0x200:0x400]
        data[0x200:0x400] = bytes(0x200)
        self.image.write_bytes(data)
        decision = identify_filesystem(self.image)
        self.assertEqual(decision.filesystem, 'sysv')
        self.assertEqual(decision.selected.level, EvidenceLevel.RECOVERY)
        self.assertIn({'probe': 'sysv_backup_superblock', 'status': 'match'}, decision.probes)

        data = make_sysv_image()
        data[0x200:0x400] = bytes(512)
        self.image.write_bytes(data)
        decision = identify_filesystem(self.image)
        self.assertEqual(decision.filesystem, 'sysv')
        self.assertEqual(decision.selected.probe, 'sysv_carved')
        self.assertIn({'probe': 'sysv_carved', 'status': 'match'}, decision.probes)

    def test_backup_and_carved_superblocks_require_valid_geometry(self):
        from worker.arcworker.tools.filesystems import identify_filesystem
        data = make_sysv_image()
        # A truncated copy elsewhere is not a usable backup superblock.
        data[30 * BLOCK:30 * BLOCK + 0x200] = data[0x200:0x400]
        struct.pack_into('>I', data, 30 * BLOCK + 2, FSIZE + 100)
        data[0x200:0x400] = bytes(0x200)
        self.image.write_bytes(data)
        decision = identify_filesystem(self.image)
        self.assertEqual(decision.filesystem, 'sysv')
        self.assertEqual(decision.selected.probe, 'sysv_carved')

    def test_valid_backup_superblock_recovers_from_invalid_primary(self):
        from worker.arcworker.tools.filesystems import identify_filesystem, signature_candidates
        data = make_sysv_image()
        data[30 * BLOCK:30 * BLOCK + 0x200] = data[0x200:0x400]
        # Keep the primary magic/version, but make its geometry invalid.
        struct.pack_into('>HI', data, 0x200, 2, FSIZE)
        self.image.write_bytes(data)
        candidates, probes = signature_candidates(self.image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertEqual(candidates[0].probe, 'sysv_backup_superblock')
        self.assertIn({'probe': 'sysv_superblock', 'status': 'invalid'}, probes)
        self.assertIn({'probe': 'sysv_backup_superblock', 'status': 'match'}, probes)
        decision = identify_filesystem(self.image)
        self.assertEqual(decision.filesystem, 'sysv')
        self.assertEqual(decision.selected.probe, 'sysv_backup_superblock')


class TestSysVExtraction(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / 'image'
        self.image.write_bytes(make_sysv_image())
        self.output = self.root / 'out'

    def test_extracts_all_entry_types_and_metadata(self):
        from worker.arcworker.tools.sysv import extract_sysv
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(len(records), 12)

        regular = records['file']
        self.assertEqual(regular['entry_type'], 'regular')
        self.assertEqual(regular['size'], 5)
        self.assertEqual(regular['md5'], hashlib.md5(b'hello').hexdigest())
        self.assertEqual(regular['sha1'], hashlib.sha1(b'hello').hexdigest())
        self.assertEqual(regular['sha256'], hashlib.sha256(b'hello').hexdigest())
        self.assertEqual((self.output / 'file').read_bytes(), b'hello')
        self.assertEqual((self.output / 'alias').read_bytes(), b'hello')
        self.assertEqual(regular['unix_metadata']['inode'], 3)
        self.assertEqual(regular['unix_metadata']['nlink'], 2)
        self.assertEqual(regular['unix_metadata']['mode'], 0o100644)
        self.assertEqual(regular['unix_metadata']['uid'], 1000)
        self.assertEqual(regular['unix_metadata']['gid'], 100)
        self.assertEqual(regular['unix_metadata']['path_encoding'], 'unix-bytes-v1')
        self.assertEqual(regular['unix_metadata']['path_hex'], b'/file'.hex())
        self.assertEqual(regular['unix_metadata']['atime'], 900000000 - 100)
        self.assertIn('mtime', regular['unix_metadata'])
        self.assertIn('ctime', regular['unix_metadata'])
        self.assertIn('modified_time', regular)

        big = records['big']
        self.assertEqual(big['size'], len(expected_big_content()))
        self.assertEqual(big['sha256'], hashlib.sha256(expected_big_content()).hexdigest())
        self.assertEqual((self.output / 'big').read_bytes(), expected_big_content())

        hole = records['hole']
        self.assertEqual(hole['size'], 2 * BLOCK)
        self.assertEqual((self.output / 'hole').read_bytes(), b'H' * BLOCK + bytes(BLOCK))

        text = records['text']
        self.assertEqual(text['unix_metadata']['text_encoding'], 'utf-8')
        self.assertEqual((self.output / 'text').read_text(encoding='utf-8'), 'RISC iX — welcome\n')

        link = records['link']
        self.assertEqual(link['entry_type'], 'symlink')
        self.assertIsNone(link['size'])
        self.assertNotIn('sha256', link)
        self.assertEqual(link['unix_metadata']['symlink_target'], '/bad\\xff')
        self.assertEqual(link['unix_metadata']['symlink_target_hex'], b'/bad\xff'.hex())
        self.assertFalse((self.output / 'link').exists())

        char = records['device']
        self.assertEqual(char['entry_type'], 'character')
        self.assertEqual(char['unix_metadata']['device_major'], 2)
        self.assertEqual(char['unix_metadata']['device_minor'], 2)
        block = records['blockdev']
        self.assertEqual(block['entry_type'], 'block')
        self.assertEqual(block['unix_metadata']['device_major'], 8)
        self.assertEqual(block['unix_metadata']['device_minor'], 1)
        self.assertEqual(records['socket']['entry_type'], 'socket')
        self.assertEqual(records['fifo']['entry_type'], 'fifo')
        self.assertFalse((self.output / 'device').exists())
        self.assertFalse((self.output / 'fifo').exists())

        self.assertEqual(records['subdir']['entry_type'], 'directory')
        self.assertTrue(records['subdir']['is_directory'])
        byte_name = b'bad\xff.txt'
        from arcology_shared.unix_paths import storage_component
        mapped = 'subdir/' + storage_component(byte_name)
        self.assertIn(mapped, records)
        self.assertEqual(records[mapped]['unix_metadata']['path_hex'], (b'/subdir/' + byte_name).hex())
        self.assertEqual((self.output / mapped).read_bytes(), b'bytes')
        self.assertFalse((self.output / 'link').is_symlink())
        self.assertEqual(len([p for p in self.output.rglob('*') if p.is_file()]), 6)

    def test_zeroed_root_recovers_orphaned_tree_under_lost_found(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        data[4 * BLOCK:5 * BLOCK] = bytes(BLOCK)
        self.image.write_bytes(data)
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery']['mode'], 'salvage')
        self.assertEqual(result['recovery']['superblock_source'], 'primary')
        self.assertEqual(result['recovery']['superblock_offset'], 0x200)
        self.assertGreater(result['recovery']['orphaned_inodes'], 0)
        records = {row['path']: row for row in result['files']}
        self.assertIn('lost+found', records)
        self.assertTrue(records['lost+found/inode_3']['unix_metadata']['recovered'])
        self.assertEqual((self.output / 'lost+found/inode_3').read_bytes(), b'hello')
        self.assertEqual(records['lost+found/inode_11']['entry_type'], 'directory')
        self.assertTrue((self.output / 'lost+found/inode_11').is_dir())
        children = [path for path in records
                    if path.startswith('lost+found/inode_11/') and records[path]['entry_type'] == 'regular']
        self.assertEqual(len(children), 1)
        self.assertEqual((self.output / children[0]).read_bytes(), b'bytes')
        self.assertEqual((self.output / 'lost+found/inode_12').read_text(encoding='utf-8'),
                         'RISC iX — welcome\n')

        # Strict mode still refuses to publish a partial tree.
        strict_output = self.root / 'strict-out'
        strict = extract_sysv(self.image, strict_output, salvage=False)
        self.assertFalse(strict['success'])
        self.assertIn('root directory', strict['error'])
        self.assertFalse(strict_output.exists())

    def test_damaged_file_is_relocated_under_lost_found_with_marker(self):
        from worker.arcworker.tools.sysv import DAMAGED_FILL_PATTERN, extract_sysv
        data = make_sysv_image()
        pointer = 0x800 + (3 - 1) * 64 + 12
        data[pointer:pointer + 3] = (999).to_bytes(3, 'big')
        self.image.write_bytes(data)
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertFalse((self.output / 'file').exists())
        self.assertEqual((self.output / 'lost+found/file').read_bytes(),
                         DAMAGED_FILL_PATTERN[:5])
        moved = records['lost+found/file']
        self.assertEqual(moved['unix_metadata']['damaged_blocks'], 1)
        self.assertEqual(moved['unix_metadata']['original_path'], 'file')
        self.assertTrue(moved['unix_metadata']['recovered'])
        self.assertEqual(result['recovery']['relocated_damaged_files'], 2)
        self.assertEqual((self.output / 'big').read_bytes(), expected_big_content())

    def test_damaged_nested_file_preserves_original_path_under_lost_found(self):
        from arcology_shared.unix_paths import storage_component
        from worker.arcworker.tools.sysv import DAMAGED_FILL_PATTERN, extract_sysv
        data = make_sysv_image()
        pointer = 0x800 + (13 - 1) * 64 + 12
        data[pointer:pointer + 3] = (999).to_bytes(3, 'big')
        self.image.write_bytes(data)
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        mapped = 'subdir/' + storage_component(b'bad\xff.txt')
        relocated = 'lost+found/' + mapped
        records = {row['path']: row for row in result['files']}
        self.assertFalse((self.output / mapped).exists())
        self.assertIn('lost+found/subdir', records)
        self.assertEqual((self.output / relocated).read_bytes(), DAMAGED_FILL_PATTERN[:5])
        self.assertEqual(records[relocated]['unix_metadata']['original_path'], mapped)
        self.assertEqual(records[relocated]['unix_metadata']['path_hex'], (b'/subdir/bad\xff.txt').hex())

    def test_damaged_block_fill_hint_can_request_nulls(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        pointer = 0x800 + (3 - 1) * 64 + 12
        data[pointer:pointer + 3] = (999).to_bytes(3, 'big')
        self.image.write_bytes(data)
        result = extract_sysv(self.image, self.output, damaged_fill='null')
        self.assertTrue(result['success'], result)
        self.assertEqual((self.output / 'lost+found/file').read_bytes(), bytes(5))

    def test_ddrescue_map_marks_and_fills_damaged_blocks(self):
        from worker.arcworker.tools.sysv import DAMAGED_FILL_PATTERN, extract_sysv
        data = make_sysv_image()
        self.image.write_bytes(data)
        mapfile = self.root / 'disc.map'
        mapfile.write_text(
            '# Mapfile. Created by GNU ddrescue version 1.27\n'
            '# current_pos  current_status  current_pass\n'
            '0x00000000 / 1\n'
            '# pos size status\n'
            '0x00000000 0x00001400 +\n'
            '0x00001400 0x00000400 -\n'
            '0x00001800 0x0000A800 +\n'
        )
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile)
        self.assertTrue(result['success'], result)
        self.assertTrue(result['ddrescue_map']['used'])
        self.assertEqual(result['ddrescue_map']['bad_ranges'], 1)
        records = {row['path']: row for row in result['files']}
        self.assertNotIn('file', records)
        self.assertEqual((self.output / 'lost+found/file').read_bytes(),
                         DAMAGED_FILL_PATTERN[:5])
        self.assertEqual(records['lost+found/file']['unix_metadata']['original_path'], 'file')
        self.assertEqual((self.output / 'text').read_text(encoding='utf-8'),
                         'RISC iX — welcome\n')

    def test_ddrescue_map_offsets_translate_for_partition_slices(self):
        from worker.arcworker.tools.sysv import DAMAGED_FILL_PATTERN, extract_sysv
        data = make_sysv_image()
        self.image.write_bytes(data)
        base = 0x10000
        mapfile = self.root / 'disc.map'
        mapfile.write_text(
            '# pos size status\n'
            f'0x{base + 5 * BLOCK:08x} 0x{BLOCK:08x} -\n'
        )
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile, map_offset=base)
        self.assertTrue(result['success'], result)
        self.assertEqual((self.output / 'lost+found/file').read_bytes(),
                         DAMAGED_FILL_PATTERN[:5])
        # With the wrong map offset the damage lands elsewhere.
        other = self.root / 'other-out'
        result = extract_sysv(self.image, other, ddrescue_map=mapfile, map_offset=base + 4096)
        self.assertTrue(result['success'], result)
        self.assertEqual((other / 'file').read_bytes(), b'hello')

    def test_ddrescue_map_damaged_directory_block_is_not_parsed(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.image.write_bytes(make_sysv_image())
        mapfile = self.root / 'disc.map'
        mapfile.write_text(
            '# pos size status\n'
            f'0x{23 * BLOCK:08x} 0x{BLOCK:08x} -\n'
        )
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(records['subdir']['entry_type'], 'directory')
        self.assertIn('directory inode 11 has an unreadable data block',
                      result['recovery']['warnings'])
        self.assertFalse(any('references unusable inode' in warning
                             for warning in result['recovery']['warnings']))
        self.assertEqual((self.output / 'lost+found/inode_13').read_bytes(), b'bytes')

    def test_ddrescue_map_preserves_directory_entries_in_readable_sector(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        # The second sector contains a surviving entry for an allocated inode.
        # Name bytes from the lost sector must not be used, even if nonzero.
        entries = [(2, b'.'), (2, b'..'), (3, b'lost-name')]
        entries.extend([(0, b'')] * (32 - len(entries)))
        entries.append((12, b'surviving-name'))
        set_directory(data, 4, entries)
        set_inode(data, 2, 0o40755, len(entries) * 16, (4,), nlink=2)
        self.image.write_bytes(data)
        mapfile = self.root / 'disc.map'
        mapfile.write_text(f'{4 * BLOCK:#x} 0x200 -\n')
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertIn('surviving-name', records)
        self.assertIn('lost+found/inode_3', records)
        self.assertNotIn('lost-name', records)

    def test_malformed_ddrescue_map_does_not_break_extraction(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.image.write_bytes(make_sysv_image())
        mapfile = self.root / 'disc.map'
        mapfile.write_text('not a ddrescue map\n')
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile)
        self.assertTrue(result['success'], result)
        self.assertFalse(result['ddrescue_map']['used'])
        self.assertIn('error', result['ddrescue_map'])
        self.assertEqual((self.output / 'file').read_bytes(), b'hello')

    def test_damaged_subdirectory_keeps_healthy_tree_and_recovers_orphans(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        data[23 * BLOCK:24 * BLOCK] = bytes(BLOCK)
        self.image.write_bytes(data)
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(records['file']['size'], 5)
        self.assertEqual(records['subdir']['entry_type'], 'directory')
        self.assertEqual((self.output / 'lost+found/inode_13').read_bytes(), b'bytes')
        self.assertGreater(result['recovery']['warning_count'], 0)

    def test_backup_superblock_and_carved_extraction_recover_full_tree(self):
        from worker.arcworker.tools.sysv import extract_sysv
        original = make_sysv_image()
        for source, expected_offset in (('backup', 30 * BLOCK), ('carved', None)):
            with self.subTest(source=source):
                data = bytearray(original)
                if source == 'backup':
                    data[30 * BLOCK:30 * BLOCK + 0x200] = data[0x200:0x400]
                data[0x200:0x400] = bytes(0x200)
                output = self.root / f'{source}-out'
                self.image.write_bytes(data)
                result = extract_sysv(self.image, output)
                self.assertTrue(result['success'], result)
                self.assertEqual(result['recovery']['superblock_source'], source)
                self.assertEqual(result['recovery']['superblock_offset'], expected_offset)
                self.assertEqual((output / 'file').read_bytes(), b'hello')
                self.assertEqual((output / 'big').read_bytes(), expected_big_content())

    def test_truncated_image_fails_without_partial_tree(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.image.write_bytes(make_sysv_image()[:40 * BLOCK])
        result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertIn('truncated', result['error'])
        self.assertFalse(self.output.exists())

    def test_clipped_torch_partition_recovers_named_files(self):
        from worker.arcworker.analyses.partition import _identify_partition
        from worker.arcworker.tools.sysv import DAMAGED_FILL_PATTERN, extract_sysv
        data = make_sysv_image()
        set_inode(data, 12, 0o100644, 5, (45,))
        self.image.write_bytes(data[:40 * BLOCK])
        partition = {
            'partition_type': {'scheme': 'torch'},
            'declared_size_bytes': FSIZE * BLOCK,
        }
        _identify_partition(partition, self.image, '')
        self.assertEqual(partition['filesystem'], 'sysv')
        self.assertNotIn('extraction_skip_reason', partition)
        result = extract_sysv(self.image, self.output, map_geometry=partition['sysv_geometry'])
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery']['truncated_bytes'], 8 * BLOCK)
        self.assertEqual((self.output / 'file').read_bytes(), b'hello')
        self.assertEqual((self.output / 'lost+found/text').read_bytes(), DAMAGED_FILL_PATTERN[:5])

    def test_clipped_torch_primary_takes_precedence_over_smaller_backup(self):
        from worker.arcworker.analyses.partition import _identify_partition
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        backup_offset = 30 * BLOCK
        data[backup_offset:backup_offset + 512] = data[0x200:0x400]
        struct.pack_into('>I', data, backup_offset + 2, 36)
        set_inode(data, 12, 0o100644, 5, (38,))
        data[38 * BLOCK:38 * BLOCK + 5] = b'hello'
        self.image.write_bytes(data[:40 * BLOCK])
        partition = {
            'partition_type': {'scheme': 'torch'},
            'declared_size_bytes': FSIZE * BLOCK,
        }
        _identify_partition(partition, self.image, '')
        self.assertIn({'probe': 'sysv_backup_superblock', 'status': 'match'},
                      partition['identification']['probes'])
        self.assertIn('sysv_geometry', partition)
        mapfile = self.root / 'disc.map'
        mapfile.write_text(f'{backup_offset:#x} 0x200 -\n')
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile,
                              map_geometry=partition['sysv_geometry'])
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery']['superblock_source'], 'primary')
        self.assertEqual((self.output / 'text').read_bytes(), b'hello')

    def test_clipped_torch_primary_takes_precedence_over_stale_v7_geometry(self):
        from worker.arcworker.analyses.partition import _identify_partition
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        struct.pack_into('>HI', data, BLOCK, ISIZE, 36)
        set_inode(data, 9, 0o100600, 5, (10,))
        set_inode(data, 14, 0o100644, 5, (38,))
        data[38 * BLOCK:38 * BLOCK + 5] = b'hello'
        self.image.write_bytes(data[:40 * BLOCK])
        partition = {
            'partition_type': {'scheme': 'torch'},
            'declared_size_bytes': FSIZE * BLOCK,
        }
        _identify_partition(partition, self.image, '')
        self.assertIn({'probe': 'v7_superblock', 'status': 'match'},
                      partition['identification']['probes'])
        self.assertIn('sysv_geometry', partition)
        result = extract_sysv(self.image, self.output, map_geometry=partition['sysv_geometry'])
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery']['superblock_source'], 'primary')
        self.assertEqual((self.output / 'lost+found/inode_14').read_bytes(), b'hello')

    def test_clipped_directory_record_is_excluded_from_integrity_audit(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        entries = [(2, b'.'), (2, b'..'), (12, b'text'), (3, b'partial')]
        set_inode(data, 2, 0o40755, len(entries) * 16, (40,), nlink=2)
        set_directory(data, 40, entries)
        self.image.write_bytes(data[:40 * BLOCK + 3 * 16 + 6])
        result = extract_sysv(self.image, self.output, damaged_fill='null',
                              map_geometry={'declared_torch_size': FSIZE * BLOCK})
        self.assertTrue(result['success'], result)
        self.assertTrue((self.output / 'text').is_file())
        self.assertTrue((self.output / 'lost+found/inode_3').is_file())
        self.assertIn(3, result['integrity']['orphan_inodes'])
        self.assertNotIn(12, result['integrity']['orphan_inodes'])
        self.assertIn('directory inode 2 has an unreadable data span',
                      result['integrity']['issues'])

    def test_clipped_torch_salvage_budgets_all_regular_file_output(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        capture_size = 40 * BLOCK
        declared_size = 128 * BLOCK
        struct.pack_into('>I', data, 0x202, 128)
        set_inode(data, 3, 0o100644, 24 * BLOCK, (5,), nlink=2)
        set_inode(data, 9, 0o100644, 72 * BLOCK, ())
        self.image.write_bytes(data[:capture_size])
        result = extract_sysv(self.image, self.output,
                              map_geometry={'declared_torch_size': declared_size})
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(records['file']['size'], 24 * BLOCK)
        self.assertNotIn('alias', records)
        self.assertNotIn('big', records)
        self.assertIn('text', records)
        self.assertLessEqual(sum(row['size'] or 0 for row in records.values()), capture_size)
        self.assertIn('inode 9 exceeds the salvage output byte budget',
                      result['recovery']['warnings'])

    def test_clipped_torch_audit_rejects_unreadable_indirect_and_free_list_blocks(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        set_inode(data, 9, 0o100600, 10 * BLOCK + 5, tuple(range(10, 20)) + (45,))
        struct.pack_into('>HI', data, 0x206, 1, 46)
        self.image.write_bytes(data[:40 * BLOCK])
        for fill in ('pattern', 'null'):
            with self.subTest(fill=fill):
                result = extract_sysv(self.image, self.root / fill, damaged_fill=fill,
                                      map_geometry={'declared_torch_size': FSIZE * BLOCK})
                self.assertTrue(result['success'], result)
                issues = result['integrity']['issues']
                self.assertTrue(any('unreadable indirect block 45' in issue for issue in issues))
                self.assertTrue(any('unreadable free-list block 46' in issue for issue in issues))
                self.assertFalse(any('indirect data (slot' in issue or 'free-list block 46 count' in issue
                                     for issue in issues))

    def test_clipped_torch_primary_requires_map_readable_root_inode(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.image.write_bytes(make_sysv_image()[:40 * BLOCK])
        mapfile = self.root / 'disc.map'
        # Only the last timestamp byte is marked bad. The raw root inode still
        # looks plausible, including its type, size and first block pointer.
        mapfile.write_text(f'{2 * BLOCK + 127:#x} 0x1 -\n')
        result = extract_sysv(self.image, self.output, ddrescue_map=mapfile,
                              map_geometry={'declared_torch_size': FSIZE * BLOCK})
        self.assertFalse(result['success'], result)
        self.assertFalse(self.output.exists())

    def test_clipped_torch_audit_does_not_rewalk_shared_indirect_subtrees(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_sysv_image()
        set_inode(data, 9, 0o100600, 10 * BLOCK, (0,) * 11 + (28,))
        struct.pack_into('>II', data, 28 * BLOCK, 27, 27)
        struct.pack_into('>I', data, 27 * BLOCK, 29)
        self.image.write_bytes(data[:40 * BLOCK])
        result = extract_sysv(self.image, self.output,
                              map_geometry={'declared_torch_size': FSIZE * BLOCK})
        self.assertTrue(result['success'], result)
        issues = result['integrity']['issues']
        self.assertIn('inode 9 references already-used block 27', issues)
        self.assertNotIn('inode 9 references already-used block 29', issues)

    def test_storage_collision_is_rejected_before_publication(self):
        from worker.arcworker.tools.sysv import extract_sysv
        with patch('worker.arcworker.tools.sysv.storage_component', return_value='collision'):
            result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertIn('collision', result['error'])
        self.assertFalse(self.output.exists())

    def test_nonempty_destination_is_preserved(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.output.mkdir()
        existing = self.output / 'existing'
        existing.write_bytes(b'keep me')
        result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertEqual(existing.read_bytes(), b'keep me')

    def test_extraction_handler_routes_sysv_and_uses_records(self):
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        records = [
            {'path': 'file', 'entry_type': 'regular', 'size': 5,
             'md5': 'a', 'sha1': 'b', 'sha256': 'c'},
            {'path': 'device', 'entry_type': 'character', 'size': None},
        ]
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.image
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path', return_value=self.root / 'out'), \
                patch.object(extraction, 'extract_sysv', return_value={
                    'success': True, 'tool': 'sysv_extract', 'files': records}) as extractor, \
                patch.object(extraction, 'extract_dos_7z') as seven, \
                patch.object(extraction, 'enumerate_extracted_files') as enumerate_files:
            extraction.process_file_extraction(worker, {'id': 1}, {
                'uuid': 'art', 'artefact_type': 'raw_sector'}, self.root)
        extractor.assert_called_once()
        seven.assert_not_called()
        enumerate_files.assert_not_called()
        self.assertEqual(worker.api.register_file_listing.call_args.args[1:3], (records, 'sysv'))
        self.assertEqual(
            worker.api.register_file_listing.call_args.kwargs['container_format'],
            'System V (Torch Unix)')
        worker.complete_analysis.assert_called_once()
        worker.fail_analysis.assert_not_called()

    def test_extraction_handler_passes_sidecar_map_and_fill_hints(self):
        import json
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        mapfile = self.root / 'disc.map'
        mapfile.write_text('# pos size status\n')
        sidecar = {
            'uuid': 'sidecar', 'original_filename': 'disc.map',
            'label': 'disc.map', 'storage_path': 'blobs/map', 'storage_directory': 'outputs',
        }
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.image
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        worker.api.get_sidecars.return_value = [sidecar]
        worker.get_sidecar_path.return_value = mapfile
        hints = {
            'filesystem': 'sysv', 'partition_start_byte': 0x16000,
            'damaged_block_fill': 'null',
        }
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path', return_value=self.root / 'out'), \
                patch.object(extraction, 'extract_sysv', return_value={
                    'success': True, 'tool': 'sysv_extract', 'files': []}) as extractor:
            extraction.process_file_extraction(worker, {'id': 1, 'hints': json.dumps(hints)}, {
                'uuid': 'art', 'artefact_type': 'raw_sector'}, self.root)
        self.assertEqual(extractor.call_args.kwargs['ddrescue_map'], mapfile)
        self.assertEqual(extractor.call_args.kwargs['map_offset'], 0x16000)
        self.assertEqual(extractor.call_args.kwargs['damaged_fill'], 'null')
        worker.api.get_sidecars.assert_called_once_with('art')
        worker.get_sidecar_path.assert_called_once_with(sidecar, self.root)

    def test_extraction_handler_records_salvage_recovery_details(self):
        import json
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        recovery = {
            'mode': 'salvage', 'superblock_offset': 0x200,
            'superblock_source': 'primary', 'orphaned_inodes': 2,
            'warning_count': 0, 'warnings': [],
        }
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.image
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path', return_value=self.root / 'out'), \
                patch.object(extraction, 'extract_sysv', return_value={
                    'success': True, 'tool': 'sysv_extract', 'files': [],
                    'recovery': recovery}):
            extraction.process_file_extraction(worker, {'id': 1}, {
                'uuid': 'art', 'artefact_type': 'raw_sector'}, self.root)
        details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        self.assertEqual(details['sysv_recovery'], recovery)


class TestSysVEnum(unittest.TestCase):
    def test_sysv_filesystem_enum_value(self):
        from myapp.enums import FilesystemType
        self.assertEqual(FilesystemType('sysv'), FilesystemType.SYSV)
        self.assertEqual(FilesystemType.SYSV.value, 'sysv')


if __name__ == '__main__':
    unittest.main()
