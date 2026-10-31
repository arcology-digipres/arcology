"""Anonymous synthetic evidence, partition declarations and dispatch regressions."""

import itertools
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from ci.test_acorn_extraction import ntfs_boot, volume
from worker.arcworker.analyses import extraction, partition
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


class TestImageEvidence(unittest.TestCase):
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
                'filesystem': 'unknown', 'filesystem_hints': ['fat12'],
            }]}
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.object(partition, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.object(partition, 'detect_acorn_partitions', return_value={'detected': False}), \
                    patch.object(partition, 'detect_partitions_sfdisk', return_value=table), \
                    patch.object(partition, 'detect_format_file_cmd', return_value={}), \
                    patch.object(partition, 'queue_extraction_or_protection_remove') as queue:
                partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'art'}, root)
            self.assertEqual(queue.call_args.args[3], 'ntfs')
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertTrue(details['partitions'][0]['identification']['hint_mismatch'])
            self.assertEqual(details['partitions'][0]['start_byte'], 4096)


# vim: ts=4 sw=4 et
