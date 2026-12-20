"""Torch XpArTiTiOnS partition header detection and worker integration."""

import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from worker.arcworker.tools.filesystems import Identification, partition_type_metadata
from worker.arcworker.tools.partition import (
    _detect_torch_partitions,
    detect_acorn_partitions,
)

MAGIC = b'\xea\x0cXpArTiTiOnS\x00'


def make_torch_image(path, bounds, perms=None, *, size_bytes=None, config=None):
    header = bytearray(256)
    header[:14] = MAGIC
    struct.pack_into('>33I', header, 14, *bounds)
    if perms is not None:
        header[0x92:0xb2] = bytes(perms)
    if config is not None:
        header[0xb2:0xb2 + len(config)] = config
    if size_bytes is None:
        size_bytes = 256
    with path.open('wb') as image:
        image.truncate(size_bytes)
        image.write(header[:min(256, size_bytes)])
    return header


class TestTorchPartitions(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'disc.img'

    def test_detects_bounds_permissions_and_trailing_sentinels(self):
        bounds = (2, 10, 20, 30) + (30,) * 29
        perms = [0x00, 0x80, 0x40] + [0xff] * 29
        config = bytes(range(1, 14))
        make_torch_image(self.path, bounds, perms, size_bytes=30 * 512, config=config)

        result = detect_acorn_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual(result['scheme'], 'torch')
        self.assertEqual(result['sector_size'], 512)
        self.assertEqual(result['config']['controller_type'], 2)
        self.assertEqual(result['config']['command_byte'], 3)
        self.assertEqual(result['config']['config_command_hex'], bytes(range(4, 14)).hex())
        self.assertEqual(result['warnings'], [])
        self.assertEqual(
            [(p['index'], p['start_byte'], p['size_bytes']) for p in result['partitions']],
            [(0, 2 * 512, 8 * 512), (1, 10 * 512, 10 * 512), (2, 20 * 512, 10 * 512)],
        )
        first, second, third = result['partitions']
        self.assertEqual(first['unix_permissions'], 0x00)
        self.assertTrue(first['read_only'])
        self.assertEqual(first['partition_type']['scheme'], 'torch')
        self.assertEqual(first['partition_type']['source'], 'permissions_byte')
        self.assertEqual(first['partition_type']['description'], 'Torch partition (no Unix access)')
        self.assertEqual(second['unix_permissions'], 0x80)
        self.assertTrue(second['read_only'])
        self.assertEqual(second['partition_type']['description'], 'Torch Unix read-only')
        self.assertEqual(third['unix_permissions'], 0x40)
        self.assertFalse(third['read_only'])
        self.assertEqual(third['partition_type']['description'], 'Torch permissions 0x40')

    def test_non_monotonic_bounds_warn_and_skip_only_bad_slot(self):
        bounds = (2, 100, 50, 200) + (200,) * 29
        make_torch_image(self.path, bounds, size_bytes=300 * 512)

        result = _detect_torch_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual([p['index'] for p in result['partitions']], [0, 2])
        self.assertEqual(result['partitions'][0]['size_bytes'], 98 * 512)
        self.assertEqual(result['partitions'][1]['start_byte'], 50 * 512)
        self.assertEqual(result['partitions'][1]['size_bytes'], 150 * 512)
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('non-monotonic', result['warnings'][0])

    def test_out_of_image_ranges_are_clipped_or_ignored_with_warnings(self):
        bounds = (2, 100, 700, 800) + (800,) * 29
        make_torch_image(self.path, bounds, size_bytes=600 * 512)

        result = _detect_torch_partitions(self.path)
        self.assertEqual([p['index'] for p in result['partitions']], [0, 1])
        first, second = result['partitions']
        self.assertEqual((first['start_byte'], first['size_bytes']), (2 * 512, 98 * 512))
        self.assertEqual(second['start_byte'], 100 * 512)
        self.assertEqual(second['size_bytes'], 500 * 512)
        self.assertEqual(second['declared_size_bytes'], 600 * 512)
        self.assertEqual(len(result['warnings']), 2)
        self.assertIn('extends past the end', result['warnings'][0])
        self.assertIn('starts beyond the end', result['warnings'][1])

    def test_truncated_or_absent_header(self):
        self.path.write_bytes(MAGIC)
        result = _detect_torch_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual(result['scheme'], 'torch')
        self.assertEqual(result['partitions'], [])
        self.assertIn('truncated', result['warnings'][0])

        # Bounds and permissions are present without any configuration bytes.
        bounds = (2, 10) + (10,) * 31
        header = bytearray(0xb2)
        header[:14] = MAGIC
        struct.pack_into('>33I', header, 14, *bounds)
        header[0x92:0xb2] = bytes([0xff] * 32)
        self.path.write_bytes(header)
        result = _detect_torch_partitions(self.path)
        self.assertEqual(result['partitions'], [])
        self.assertIsNone(result['config']['req_config'])
        self.assertEqual(result['config']['raw_hex'], '')
        self.assertIn('shorter than 256 bytes', result['warnings'][0])

        self.path.write_bytes(b'not a Torch partition table')
        self.assertFalse(_detect_torch_partitions(self.path)['detected'])

    def test_torch_takes_priority_and_supplies_partition_layout(self):
        from worker.arcworker.analyses.partition import probe_disk_layout

        bounds = (2, 10, 20) + (20,) * 30
        make_torch_image(self.path, bounds, size_bytes=20 * 512)
        partitions, identification, results = probe_disk_layout(self.path)
        self.assertIsNone(identification)
        self.assertEqual(results['acorn_partitions']['scheme'], 'torch')
        self.assertEqual([(p['index'], p['start_byte'], p['size_bytes']) for p in partitions],
                         [(0, 2 * 512, 8 * 512), (1, 10 * 512, 10 * 512)])
        self.assertEqual(results['acorn_partitions']['scheme'], 'torch')

    def test_unknown_torch_partition_gets_raw_only_skip_reason(self):
        from worker.arcworker.analyses.partition import _identify_partition

        self.path.write_bytes(bytes(1024 * 1024))
        partition = {
            'index': 0, 'start_byte': 0, 'size_bytes': self.path.stat().st_size,
            'filesystem': 'unknown',
            'partition_type': partition_type_metadata('torch', '00', source='permissions_byte'),
        }
        with patch('worker.arcworker.analyses.partition.identify_filesystem',
                   return_value=Identification('unknown', None, [])):
            _identify_partition(partition, self.path, '')
        self.assertEqual(partition['filesystem'], 'unknown')
        self.assertIn('Torch', partition['extraction_skip_reason'])
        self.assertIn('supported filesystem', partition['extraction_skip_reason'])


if __name__ == '__main__':
    unittest.main()
