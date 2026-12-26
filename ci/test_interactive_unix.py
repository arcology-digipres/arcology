"""INTERACTIVE UNIX MBR/VTOC routing and aligned System V extraction."""

import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch
from ci.test_sysv_s5fs import FS_CLEAN_MAGIC, put_directory, put_inode

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'interactive-unix-test-secret')
os.environ.setdefault('WORKER_API_KEY', 'interactive-unix-test-worker')

SECTOR_SIZE = 512
MBR_START = 8
MBR_SIZE = 192
PDINFO = (MBR_START + 29) * SECTOR_SIZE
VTOC = PDINFO + 0x9c
SLICE_TABLE = VTOC + 60


def make_aligned_s5(label):
    block_size = 1024
    blocks = 32
    data = bytearray(blocks * block_size)
    sb = SECTOR_SIZE
    timestamp = 900000000
    struct.pack_into('<H2xI', data, sb, 4, blocks)
    struct.pack_into('<I4HIH6s6s', data, sb + 420, timestamp, 3, 8, 0, 0,
                     26, 29, label, b'c0t0')
    struct.pack_into('<III', data, sb + 500, FS_CLEAN_MAGIC - timestamp, 0xfd187e20, 2)
    put_inode(data, 2, 0o40755, 3 * 16, (4,), block_size=block_size,
              byteorder='little', nlink=2)
    put_inode(data, 3, 0o100644, len(label), (5,), block_size=block_size, byteorder='little')
    put_directory(data, 4, [(2, b'.'), (2, b'..'), (3, b'hello')], block_size=block_size,
                  byteorder='little')
    data[5 * block_size:5 * block_size + len(label)] = label
    return data


def make_interactive_disk():
    data = bytearray((MBR_START + MBR_SIZE) * SECTOR_SIZE)
    struct.pack_into('<B3xB3xII', data, 446, 0x80, 0x63, MBR_START, MBR_SIZE)
    data[510:512] = b'\x55\xaa'
    struct.pack_into('<II', data, PDINFO + 4, 0xca5e600d, 3)
    struct.pack_into('<I', data, PDINFO + 0x24, SECTOR_SIZE)
    struct.pack_into('<IH', data, PDINFO + 0x54, VTOC - MBR_START * SECTOR_SIZE, 252)
    struct.pack_into('<II8sH', data, VTOC, 0x600ddeee, 3, b'/dev/rds', 16)
    for slot, tag, flags, lba, sectors in (
        (0, 5, 0x201, MBR_START, MBR_SIZE),
        (1, 2, 0x220, 48, 64),
        (2, 3, 0x221, 112, 8),
        (3, 4, 0x220, 120, 64),
        (14, 1, 0x201, MBR_START, 34),
        (15, 9, 0x201, 184, 16),
    ):
        struct.pack_into('<HHII', data, SLICE_TABLE + slot * 12, tag, flags, lba, sectors)
    data[48 * SECTOR_SIZE:112 * SECTOR_SIZE] = make_aligned_s5(b'/root')
    data[120 * SECTOR_SIZE:184 * SECTOR_SIZE] = make_aligned_s5(b'/usr')
    return data


class TestInteractiveUnix(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.disk = self.work / 'disk.img'
        sfdisk = {'partitiontable': {'label': 'dos', 'sectorsize': SECTOR_SIZE, 'partitions': [
            {'start': MBR_START, 'size': MBR_SIZE, 'type': '63'},
        ]}}
        subprocess_result = CompletedProcess(['sfdisk'], 0, stdout=json.dumps(sfdisk))
        probe = patch('worker.arcworker.tools.partition.run_tool_with_output',
                      return_value=(subprocess_result, {}))
        self.addCleanup(probe.stop)
        probe.start()

    def test_partition_analysis_routes_s5_slices_and_retains_raw_slices(self):
        from worker.arcworker.analyses import partition
        from worker.arcworker.tools.sysv import extract_sysv

        self.disk.write_bytes(make_interactive_disk())
        worker = MagicMock()
        worker.get_input_path.return_value = self.disk
        worker._decompression_info = None
        worker.api.register_derived_artefact.side_effect = (
            lambda _id, _label, path, *_args, **_kwargs: {'artefact': {'uuid': path.stem}}
        )
        with patch.object(partition, 'detect_format_file_cmd', return_value={}), \
                patch.object(partition, 'probe_acorn_volumes', return_value={'success': False}):
            partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'disk'}, self.work)
        worker.fail_analysis.assert_not_called()
        worker.complete_analysis.assert_called_once()
        details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        self.assertEqual([p['index'] for p in details['partitions']], [1, 2, 3, 14, 15])
        self.assertEqual([call.args[:3] for call in worker.queue_file_extraction.call_args_list],
                         [('partition_1', 'sysv', 1), ('partition_3', 'sysv', 3)])
        self.assertEqual([call.kwargs['partition_start_byte']
                          for call in worker.queue_file_extraction.call_args_list],
                         [48 * SECTOR_SIZE, 120 * SECTOR_SIZE])
        self.assertEqual([call.args[0] for call in worker.api.register_file_listing.call_args_list],
                         ['partition_2', 'partition_14', 'partition_15'])

        for slot, label in [(1, '/root'), (3, '/usr')]:
            with self.subTest(slot=slot):
                output = self.work / f'extracted_{slot}'
                result = extract_sysv(self.work / f'partition_{slot}.img', output, salvage=False)
                self.assertTrue(result['success'], result)
                self.assertEqual(result['layout']['variant'], 'aligned')
                self.assertEqual(result['volume_label'], label)
                self.assertEqual(result['superblock']['pack_name'], 'c0t0')
                self.assertEqual(result['superblock']['tfree'], 26)
                self.assertEqual(result['superblock']['tinode'], 29)
                self.assertEqual(result['superblock']['time'], 900000000)
                self.assertTrue(result['superblock']['clean'])
                self.assertEqual((output / 'hello').read_bytes(), label.encode())

    def test_invalid_nested_table_keeps_the_outer_mbr_partition(self):
        from worker.arcworker.tools.partition import detect_partitions_sfdisk

        for name, offset, value in (
            ('bad magic', VTOC, 0),
            ('out-of-range pointer', PDINFO + 0x54, MBR_SIZE * SECTOR_SIZE),
            ('overlapping slice', SLICE_TABLE + 3 * 12 + 4, 119),
            ('slice outside parent', SLICE_TABLE + 3 * 12 + 4, MBR_START + MBR_SIZE),
        ):
            with self.subTest(name=name):
                data = make_interactive_disk()
                struct.pack_into('<I', data, offset, value)
                self.disk.write_bytes(data)
                partitions = detect_partitions_sfdisk(self.disk)['partitions']
                self.assertEqual([(p['index'], p['start_sector'], p['size_sectors'])
                                  for p in partitions], [(0, MBR_START, MBR_SIZE)])
                self.assertEqual(partitions[0]['partition_type']['scheme'], 'dos')


# vim: ts=4 sw=4 et
