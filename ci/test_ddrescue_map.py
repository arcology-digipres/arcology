"""ddrescue mapfile parsing, damaged-byte fill and sidecar discovery."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ddrescue-tests-secret-key')
os.environ.setdefault('WORKER_API_KEY', 'ddrescue-tests-worker-key')


class TestDdrescueMap(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_parses_only_finished_as_good_and_merges_ranges(self):
        from worker.arcworker.tools.ddrescue import parse_ddrescue_map
        path = self.root / 'disc.map'
        path.write_text(
            '# Mapfile. Created by GNU ddrescue version 1.27\n'
            '# current_pos  current_status  current_pass\n'
            '0x00000100 / 1\n'
            '# pos size status\n'
            '0x00000000 0x00000100 +\n'
            '0x00000100 0x00000100 -\n'
            '0x00000200 0x00000100 /\n'
            '0x00000300 0x00000100 ?\n'
            '0x00000400 0x00000100 *\n'
            '0x00000500 0x00000200 +\n'
        )
        damage = parse_ddrescue_map(path)
        self.assertEqual(damage.entries, 6)
        self.assertEqual(damage.skipped_lines, 1)
        self.assertEqual(damage.bad_ranges, [(0x100, 0x500)])
        self.assertEqual(damage.bad_bytes, 0x400)
        clipped = damage.clipped(0x180, 0x100)
        self.assertEqual(clipped.bad_ranges, [(0, 0x100)])

    def test_apply_replaces_only_damaged_bytes_with_fill(self):
        from worker.arcworker.tools.ddrescue import DdrescueMap
        damage = DdrescueMap([(3, 5), (8, 10)])
        data, changed = damage.apply(b'abcdefghij', 0, b'XY')
        self.assertTrue(changed)
        self.assertEqual(data, b'abcXYfghXY')
        unchanged, changed = damage.apply(b'abc', 0, b'XY')
        self.assertFalse(changed)
        self.assertEqual(unchanged, b'abc')

    def test_invalid_map_rejected(self):
        from worker.arcworker.tools.ddrescue import parse_ddrescue_map
        path = self.root / 'bad.map'
        path.write_text('not a map\n')
        with self.assertRaises(ValueError):
            parse_ddrescue_map(path)


class TestSidecarDiscoveryAPI(unittest.TestCase):
    def setUp(self):
        from myapp.app import create_app
        from myapp.database import Artefact, ArtefactType, Item, StorageDirectory
        from myapp.extensions import db
        self.app = create_app()
        self.app.config.update(TESTING=True, LOGIN_DISABLED=True, WTF_CSRF_ENABLED=False)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        item = Item(name='Bundle item')
        db.session.add(item)
        db.session.flush()
        self.root_art = Artefact(
            item_id=item.id, label='disk image',
            artefact_type=ArtefactType.RAW_SECTOR, original_filename='disc.dd',
            storage_path='uploads/disc.dd',
        )
        db.session.add(self.root_art)
        db.session.flush()
        self.partition_art = Artefact(
            item_id=item.id, label='partition 1',
            artefact_type=ArtefactType.RAW_SECTOR, original_filename='partition_1.img',
            storage_path='derived/partition_1.img',
            storage_directory=StorageDirectory.OUTPUTS,
            parent_artefact_id=self.root_art.id,
        )
        self.map_art = Artefact(
            item_id=item.id, label='disc.map',
            artefact_type=ArtefactType.SIDECAR, original_filename='disc.map',
            storage_path='blobs/map/disc.map',
            storage_directory=StorageDirectory.OUTPUTS,
            parent_artefact_id=self.root_art.id,
        )
        self.other_sidecar = Artefact(
            item_id=item.id, label='unrelated.map',
            artefact_type=ArtefactType.SIDECAR, original_filename='unrelated.map',
            storage_path='blobs/map/unrelated.map',
            storage_directory=StorageDirectory.OUTPUTS,
        )
        db.session.add_all([self.partition_art, self.map_art, self.other_sidecar])
        db.session.commit()
        self.client = self.app.test_client()
        self.headers = {'X-API-Key': self.app.config['WORKER_API_KEY']}

    def tearDown(self):
        from myapp.extensions import db
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_partition_lists_ancestor_sidecars_with_storage(self):
        response = self.client.get(
            f'/api/artefacts/{self.partition_art.uuid}/sidecars', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        rows = response.get_json()['sidecars']
        self.assertEqual([row['uuid'] for row in rows], [self.map_art.uuid])
        self.assertEqual(rows[0]['original_filename'], 'disc.map')
        self.assertEqual(rows[0]['storage_path'], 'blobs/map/disc.map')
        self.assertEqual(rows[0]['storage_directory'], 'outputs')

    def test_ordinary_api_key_cannot_list_sidecar_storage(self):
        response = self.client.get(f'/api/artefacts/{self.partition_art.uuid}/sidecars')
        self.assertEqual(response.status_code, 401)


if __name__ == '__main__':
    unittest.main()
