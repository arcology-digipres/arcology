"""Anonymous synthetic evidence, partition declarations and dispatch regressions."""

import itertools
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZipFile
from arcology_shared.archive_formats import ArchiveType
from ci.test_acorn_extraction import ntfs_boot, volume
from worker.arcworker.analyses import extraction, metadata, partition
from worker.arcworker.exceptions import JobCancelledException
from worker.arcworker.tools import acorn
from worker.arcworker.tools import partition as layout
from worker.arcworker.tools.filesystems import (
    Candidate,
    EvidenceLevel,
    identify_filesystem,
    partition_hints,
    resolve,
)


class TestEvidenceResolution(unittest.TestCase):
    def test_strong_ntfs_beats_dfs_and_conflicting_hint_in_any_order(self):
        ntfs = Candidate(('ntfs',), EvidenceLevel.SIGNATURE, 'ntfs', ('boot',))
        dfs = Candidate(('dfs',), EvidenceLevel.HEURISTIC, 'dfs', ('empty catalogue',))
        for candidates in itertools.permutations((ntfs, dfs)):
            decision = resolve(candidates, ('dfs',))
            self.assertIs(decision.selected, ntfs)
            self.assertEqual(decision.backend, '7z')
            self.assertTrue(decision.details()['hint_mismatch'])
            self.assertEqual(decision.details()['candidates'][0]['disposition'], 'rejected')

    def test_equal_strong_conflicts_are_ambiguous_even_with_a_hint(self):
        candidates = [Candidate((fs,), EvidenceLevel.SIGNATURE, fs, ('header',))
                      for fs in ('ntfs', 'iso9660')]
        for order in itertools.permutations(candidates):
            decision = resolve(order, ('ntfs',))
            self.assertEqual(decision.status, 'ambiguous')
            self.assertIsNone(decision.backend)

    def test_only_declared_hybrid_is_compatible(self):
        adfs = Candidate(('adfs',), EvidenceLevel.VALIDATED, 'filecore', ('root',))
        afs = Candidate(('afs',), EvidenceLevel.VALIDATED, 'afs', ('root',))
        hybrid = Candidate(('adfs', 'afs'), EvidenceLevel.VALIDATED, 'acorn', ('hybrid',))
        self.assertEqual(resolve((adfs, afs)).status, 'ambiguous')
        for order in itertools.permutations((adfs, afs, hybrid)):
            self.assertIs(resolve(order).selected, hybrid)

    def test_bad_checksum_recovery_loses_to_ntfs_but_remains_usable_alone(self):
        recovery = Candidate(('adfs',), EvidenceLevel.RECOVERY, 'filecore', ('damaged checksum',))
        signature = Candidate(('ntfs',), EvidenceLevel.SIGNATURE, 'ntfs', ('boot',))
        self.assertEqual(resolve((recovery, signature)).filesystem, 'ntfs')
        self.assertEqual(resolve((recovery,)).filesystem, 'adfs')

    def test_broad_declarations_do_not_guess_a_filesystem(self):
        for hints in (partition_hints('dos', '0x07'), partition_hints('gpt',
                'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7')):
            self.assertEqual(resolve((), hints).status, 'unknown')
        self.assertEqual(partition_hints('dos', '11'), ('fat12',))
        self.assertEqual(resolve((), ('hfs',)).status, 'hinted')


class TestUnknownDiskIdentification(unittest.TestCase):
    def identify(self, image, expected_type='raw_sector', archive=None):
        worker = MagicMock()
        worker.get_input_path.return_value = image
        worker._decompression_info = None
        if archive is None:
            worker._sniff_archive_magic.side_effect = extraction._sniff_archive_magic
        else:
            worker._sniff_archive_magic.return_value = archive
        worker.api.update_artefact_type.return_value = {'artefact_type': expected_type}
        metadata.process_format_identify(worker, {'id': 1}, {'uuid': 'art'}, image.parent)
        return worker, json.loads(worker.complete_analysis.call_args.kwargs['details'])

    def test_complete_ntfs_beats_tentative_archive_match_without_running_disk_tools(self):
        boot = ntfs_boot()
        boot[48:56] = (1).to_bytes(8, 'little')
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            with image.open('wb') as stream:
                stream.write(boot)
                stream.seek(4096)
                stream.write(b'FILE')
                stream.truncate(32768 * 512)
            with patch.object(partition, 'probe_acorn_volumes') as acorn_probe, \
                    patch.object(partition, 'detect_partitions_sfdisk') as sfdisk:
                worker, details = self.identify(image, archive=ArchiveType.SPARK)
            self.assertEqual(details['detected'], 'ntfs')
            worker.api.update_artefact_type.assert_called_once_with('art', 'raw_sector')
            worker.api.queue_analysis.assert_called_once_with('art', 'partition_detect')
            acorn_probe.assert_not_called()
            sfdisk.assert_not_called()

    def test_recognised_zip_keeps_archive_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            with ZipFile(image, 'w') as archive:
                archive.writestr('example.txt', 'Example')
            with patch.object(metadata, 'probe_disk_layout') as disk_probe:
                worker, details = self.identify(image)
            self.assertEqual(details['detected'], 'zip')
            worker.api.queue_analysis.assert_called_once_with(
                'art', 'archive_extract', hints={'archive_type': 'zip'},
            )
            disk_probe.assert_not_called()

    def test_boot_headers_without_a_volume_stay_unknown(self):
        from ci.test_imd_geometry import _make_fat_bpb

        images = (ntfs_boot(), _make_fat_bpb(), bytes(0x8000) + b'\x01CD001\x01')
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            for index, data in enumerate(images):
                with self.subTest(index=index):
                    image.write_bytes(data)
                    with patch.object(partition, 'probe_acorn_volumes', return_value={'success': False}), \
                            patch.object(partition, 'detect_partitions_sfdisk', return_value={'success': False}):
                        worker, details = self.identify(image)
                    self.assertEqual(details['detected'], 'unknown')
                    self.assertTrue(details['incomplete_disk'])
                    worker.api.update_artefact_type.assert_not_called()
                    worker.api.queue_analysis.assert_not_called()

    def test_complete_iso_is_routed_as_optical_media(self):
        image_data = bytearray(20 * 2048)
        pvd = memoryview(image_data)[16 * 2048:17 * 2048]
        pvd[:7] = b'\x01CD001\x01'
        pvd[80:88] = (20).to_bytes(4, 'little') + (20).to_bytes(4, 'big')
        pvd[128:132] = (2048).to_bytes(2, 'little') + (2048).to_bytes(2, 'big')
        root = pvd[156:190]
        root[0] = 34
        root[2:10] = (18).to_bytes(4, 'little') + (18).to_bytes(4, 'big')
        root[10:18] = (2048).to_bytes(4, 'little') + (2048).to_bytes(4, 'big')
        root[25] = 2
        root[32:34] = b'\x01\x00'
        image_data[17 * 2048:17 * 2048 + 7] = b'\xffCD001\x01'
        image_data[18 * 2048:18 * 2048 + len(root)] = root
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            image.write_bytes(image_data)
            worker, details = self.identify(image, expected_type='iso')
        self.assertEqual(details['detected'], 'iso9660')
        self.assertEqual([call.args for call in worker.api.queue_analysis.call_args_list], [
            ('art', 'metadata_extract'), ('art', 'partition_detect'),
        ])

    def test_partition_extent_must_fit_for_automatic_promotion(self):
        table = {'partitiontable': {'label': 'dos', 'partitions': [
            {'start': 1, 'size': 2, 'type': '7'},
        ]}}
        output = subprocess.CompletedProcess([], 0, json.dumps(table).encode(), b'')
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            for sectors in (2, 3):
                with self.subTest(sectors=sectors):
                    image.write_bytes(bytes(512 * sectors))
                    with patch.object(partition, 'probe_acorn_volumes', return_value={'success': False}) as probe, \
                            patch.object(layout, 'run_tool_with_output', return_value=(output, {})) as sfdisk:
                        worker, details = self.identify(image)
                    self.assertLessEqual(probe.call_args.kwargs['timeout'], 5)
                    self.assertLessEqual(sfdisk.call_args.kwargs['timeout'], 5)
                    if sectors == 2:
                        self.assertEqual(details['detected'], 'unknown')
                        self.assertTrue(details['incomplete_disk'])
                        worker.api.queue_analysis.assert_not_called()
                    else:
                        self.assertEqual(details['detected'], 'partitioned_disk')
                        self.assertEqual(details['partition_scheme'], 'dos')
                        worker.api.queue_analysis.assert_called_once_with('art', 'partition_detect')

    def test_short_unknown_file_skips_disk_subprocesses(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            image.write_bytes(b'An unrecognised file')
            with patch.object(partition, 'probe_acorn_volumes') as acorn_probe, \
                    patch.object(partition, 'detect_partitions_sfdisk') as sfdisk:
                worker, details = self.identify(image)
            self.assertEqual(details['detected'], 'unknown')
            worker.api.queue_analysis.assert_not_called()
            acorn_probe.assert_not_called()
            sfdisk.assert_not_called()

    @unittest.skipUnless(shutil.which('acornfsextract'), 'acornfsextract is not installed')
    def test_nonempty_dfs_catalogue_is_verified_before_promotion(self):
        disk = bytearray(204800)
        disk[:8] = b'TESTDISC'
        disk[256:260] = b'    '
        disk[262:264] = (800).to_bytes(2, 'big')
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'upload'
            for populated in (False, True):
                with self.subTest(populated=populated):
                    if populated:
                        disk[261] = 8
                        disk[8:16] = b'HELLO  $'
                        disk[268:270] = (5).to_bytes(2, 'little')
                        disk[271] = 2
                        disk[512:517] = b'hello'
                    image.write_bytes(disk)
                    worker, details = self.identify(image)
                    if populated:
                        self.assertEqual(details['detected'], 'dfs')
                        self.assertTrue(details['dfs_catalogue_verified'])
                        worker.api.queue_analysis.assert_called_once_with('art', 'partition_detect')
                    else:
                        self.assertEqual(details['detected'], 'unknown')
                        worker.api.queue_analysis.assert_not_called()


class TestImageEvidence(unittest.TestCase):
    def test_rejected_acorn_hint_does_not_label_ntfs_as_acorn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(ntfs_boot())
            worker = MagicMock()
            worker._resolve_partition_image.return_value = image
            worker.api.register_file_listing.return_value = (None, {})
            worker._relative_output_path.return_value = 'extracted'
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                    patch.object(extraction, 'enumerate_extracted_files', return_value=[]), \
                    patch.object(extraction, 'extract_dos_7z', return_value={'success': True, 'tool': '7z'}):
                extraction.process_file_extraction(worker, {
                    'id': 1, 'hints': json.dumps({'filesystem': 'dfs', 'container_format': 'Acorn DFS'}),
                }, {'uuid': 'art', 'artefact_type': 'raw_sector'}, root)
            listing = worker.api.register_file_listing.call_args
            self.assertEqual(listing.args[2], 'ntfs')
            self.assertIsNone(listing.kwargs['container_format'])
            worker.complete_analysis.assert_called_once()

    def test_cancelled_probe_does_not_continue_to_another_extractor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(ntfs_boot())
            worker = MagicMock()
            worker._resolve_partition_image.return_value = image
            with patch.object(acorn, 'run_tool_with_output', side_effect=JobCancelledException), \
                    patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                    patch.object(extraction, 'extract_dos_7z') as seven:
                with self.assertRaises(JobCancelledException):
                    extraction.process_file_extraction(worker, {'id': 1}, {
                        'uuid': 'art', 'artefact_type': 'raw_sector',
                    }, root)
            seven.assert_not_called()
            with patch.object(acorn, 'run_tool_with_output', side_effect=JobCancelledException):
                with self.assertRaises(JobCancelledException):
                    acorn.extract_acorn(image, root / 'acorn-out')

    def test_probe_tool_failure_is_not_reported_as_unrecognised(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            image.write_bytes(ntfs_boot())
            for code, expected in ((2, 'no_match'), (1, 'error'), (-9, 'error')):
                with self.subTest(code=code):
                    completed = subprocess.CompletedProcess([], code, b'', b'probe diagnostic')
                    output = {'returncode': code, 'stderr': 'probe diagnostic'}
                    with patch.object(acorn, 'run_tool_with_output', return_value=(completed, output)):
                        decision = identify_filesystem(image)
                    self.assertEqual(decision.probes[-1]['status'], expected)
                    self.assertEqual(decision.probes[-1]['process_output'], output)
                    self.assertEqual(decision.filesystem, 'ntfs')

    def test_invalid_fat_geometry_does_not_become_signature_evidence(self):
        from ci.test_imd_geometry import _make_fat_bpb

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            # The old type-string shortcut accepted a volume with no sectors;
            # without a string, negative data-sector counts became FAT12.
            for label, total in ((b'FAT12   ', 0), (b'        ', 1)):
                with self.subTest(label=label):
                    boot = bytearray(_make_fat_bpb())
                    boot[54:62] = label
                    boot[19:21] = total.to_bytes(2, 'little')
                    image.write_bytes(boot)
                    with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}):
                        decision = identify_filesystem(image)
                    self.assertEqual(decision.status, 'unknown')

    def test_fat_type_string_cannot_override_geometry_or_supply_missing_fat(self):
        from ci.test_imd_geometry import _make_fat_bpb

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            boot = bytearray(_make_fat_bpb())
            boot[54:62] = b'FAT16   '  # This geometry actually describes FAT12.
            image.write_bytes(boot)
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}):
                self.assertEqual(identify_filesystem(image).filesystem, 'fat12')
                boot[22:24] = bytes(2)
                boot[82:90] = b'FAT32   '
                image.write_bytes(boot)
                self.assertEqual(identify_filesystem(image).status, 'unknown')

    def test_fat32_root_cluster_must_be_in_the_data_area(self):
        from ci.test_imd_geometry import _make_fat_bpb

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            boot = bytearray(_make_fat_bpb())
            boot[17:21] = bytes(4)  # FAT32 has no fixed root or 16-bit total.
            boot[22:24] = bytes(2)
            boot[32:36] = (70000).to_bytes(4, 'little')
            boot[36:40] = (600).to_bytes(4, 'little')
            for cluster, expected in ((2, 'fat32'), (0, 'unknown'), (70000, 'unknown')):
                with self.subTest(cluster=cluster):
                    boot[44:48] = cluster.to_bytes(4, 'little')
                    image.write_bytes(boot)
                    with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}):
                        self.assertEqual(identify_filesystem(image).filesystem, expected)

    def test_ntfs_with_plausible_dfs_is_identified_and_routed_consistently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'anonymous.img'
            # An NTFS boot sector followed by a zero catalogue sector resembles
            # an empty DFS disc to permissive catalogue probes.
            image.write_bytes(ntfs_boot() + bytes(3584))
            weak = {'success': True, 'volumes': [volume('DFS', 'DFS')]}
            with patch.object(acorn, 'probe_acorn_volumes', return_value=weak):
                decision = identify_filesystem(image, hints=('dfs',))
                self.assertEqual(decision.filesystem, 'ntfs')
                self.assertEqual({c.filesystems for c in decision.candidates}, {('dfs',), ('ntfs',)})
                worker = MagicMock()
                worker._resolve_partition_image.return_value = image
                with patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                        patch.object(extraction, 'extract_acorn') as extract_acorn, \
                        patch.object(extraction, 'extract_dos_7z', return_value={'success': False}) as seven:
                    extraction.process_file_extraction(worker, {
                        'id': 1, 'hints': json.dumps({'filesystem': 'dfs'}),
                    }, {'uuid': 'art', 'artefact_type': 'raw_sector'}, root)
                extract_acorn.assert_not_called()
                seven.assert_called_once()
                details = json.loads(worker.fail_analysis.call_args.kwargs['details'])
                self.assertEqual(details['identification'], decision.details())

    def test_missing_tool_is_reported_without_hiding_signature_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            image.write_bytes(ntfs_boot())
            with patch.object(acorn, 'run_tool_with_output', side_effect=FileNotFoundError):
                decision = identify_filesystem(image)
            self.assertEqual(decision.filesystem, 'ntfs')
            self.assertEqual(decision.probes[-1]['status'], 'unavailable')

    def test_polyglot_signatures_withhold_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(ntfs_boot() + bytes(0x8000 - 512) + b'\x01CD001\x01')
            worker = MagicMock()
            worker._resolve_partition_image.return_value = image
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                    patch.object(extraction, 'extract_acorn') as acorn_extract, \
                    patch.object(extraction, 'extract_dos_7z') as seven:
                extraction.process_file_extraction(worker, {'id': 1}, {
                    'uuid': 'art', 'artefact_type': 'raw_sector',
                }, root)
            worker.fail_analysis.assert_called_once()
            acorn_extract.assert_not_called()
            seven.assert_not_called()


class TestPartitionHints(unittest.TestCase):
    def test_extended_container_is_skipped_and_truncated_logical_partition_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            image.write_bytes(bytes(8192))
            payload = {'partitiontable': {'label': 'dos', 'sectorsize': 512, 'partitions': [
                {'start': 1, 'size': 100, 'type': 'f'},  # Container overlaps child.
                {'start': 2, 'size': 40, 'type': '7'},  # Present start, truncated end.
                {'start': 100, 'size': 1, 'type': '6'},  # Entirely outside image.
                {'start': 3, 'size': 0, 'type': '1'},
            ]}}
            completed = subprocess.CompletedProcess([], 0, json.dumps(payload).encode(), b'')
            with patch.object(layout, 'run_tool_with_output', return_value=(completed, {})):
                result = layout.detect_partitions_sfdisk(image)
            self.assertTrue(result['success'])
            self.assertEqual([p['index'] for p in result['partitions']], [1])
            self.assertEqual(result['partitions'][0]['size_bytes'], 40 * 512)
            self.assertEqual([p['index'] for p in result['dropped_partitions']], [2])

    def test_sfdisk_declarations_stay_hints_and_preserve_byte_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'disc.img'
            image.write_bytes(bytes(65536))
            for table_type, code, expected in (
                ('dos', '7', ('ntfs', 'hpfs', 'exfat')),
                ('dos', '11', ('fat12',)),
                ('gpt', 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7',
                 ('ntfs', 'fat12', 'fat16', 'fat32', 'exfat')),
            ):
                with self.subTest(table=table_type):
                    payload = {'partitiontable': {'label': table_type, 'sectorsize': 4096,
                               'partitions': [{'start': 2, 'size': 4, 'type': code}]}}
                    completed = subprocess.CompletedProcess([], 0, json.dumps(payload).encode(), b'')
                    with patch.object(layout, 'run_tool_with_output', return_value=(completed, {})):
                        result = layout.detect_partitions_sfdisk(image)
                    self.assertTrue(result['success'])
                    part = result['partitions'][0]
                    self.assertEqual((part['start_byte'], part['size_bytes']), (8192, 16384))
                    self.assertEqual(part['filesystem'], 'unknown')
                    self.assertEqual(part['filesystem_hints'], list(expected))
                    self.assertEqual(part['partition_type']['scheme'], table_type)
                    self.assertEqual(part['partition_type']['value'], code)
                    self.assertEqual(part['partition_type']['source'], 'type_field')
                    self.assertEqual(part['partition_type']['filesystem_hints'], list(expected))
                    self.assertEqual(part['type'], code)  # Original sfdisk field remains available.

    def test_carved_partition_bytes_override_wrong_layout_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(bytes(4096) + ntfs_boot() + bytes(3584))
            worker = MagicMock()
            worker.get_input_path.return_value = image
            worker._decompression_info = None
            worker.api.register_derived_artefact.return_value = {'artefact': {'uuid': 'derived'}}
            table = {'success': True, 'partitions': [{
                'index': 0, 'start_byte': 4096, 'size_bytes': 4096,
                'filesystem': 'fat12', 'filesystem_hints': ['fat12'],
                'container_format': 'DOS FAT12',
            }]}
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.object(partition, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.object(partition, 'detect_acorn_partitions', return_value={'detected': False}), \
                    patch.object(partition, 'detect_partitions_sfdisk', return_value=table), \
                    patch.object(partition, 'detect_format_file_cmd', return_value={}), \
                    patch.object(partition, 'queue_extraction_or_protection_remove') as queue:
                partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'art'}, root)
            self.assertEqual(queue.call_args.args[3], 'ntfs')
            self.assertIsNone(queue.call_args.kwargs['container_format'])
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertTrue(details['partitions'][0]['identification']['hint_mismatch'])
            self.assertIsNone(details['partitions'][0]['container_format'])
            self.assertEqual(details['partitions'][0]['start_byte'], 4096)


# vim: ts=4 sw=4 et
