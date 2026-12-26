"""Sybase 4.2 device inspection, schema publishing, and visible slice links."""

import csv
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'sybase-test-secret-not-for-production')
os.environ.setdefault('WORKER_API_KEY', 'sybase-test-key')

PAGE = 2048


def catalog_row(fixed_size, fields, values=None):
    row = bytearray(fixed_size)
    row[0] = len(fields)
    if values:
        fmt, offset, *args = values
        struct.pack_into(fmt, row, offset, *args)
    offsets = [len(row)]
    for field in fields:
        row.extend(field)
        offsets.append(len(row))
    row.extend((len(offsets), *reversed(offsets)))
    return row


def put_catalog(image, physical, logical, oid, rows, following=0, previous=0):
    page = memoryview(image)[physical * PAGE:(physical + 1) * PAGE]
    struct.pack_into('<4I', page, 0, logical, following, previous, oid)
    offset = 32
    for slot, row in enumerate(rows):
        page[offset:offset + len(row)] = row
        struct.pack_into('<H', page, PAGE - 2 * (slot + 1), offset)
        offset += len(row)
    struct.pack_into('<H4xH', page, 20, len(rows), offset)


def device_image(*, master=False):
    image = bytearray(80 * PAGE)
    bias = 4 if master else 0
    if master:
        struct.pack_into('<7I', image, 0, PAGE, 1, 0, 34, 2, 0, 5)
    struct.pack_into('<6I', image, bias * PAGE, 0, 3, 0, 99, 1, 1 if master else 4)
    catalogues = [(1, b'sysobjects', 1), (2, b'sysindexes', 24), (3, b'syscolumns', 48),
                  (4, b'systypes', 64)]
    if master:
        catalogues.extend([(30, b'sysdatabases', 65), (31, b'sysusages', 66), (35, b'sysdevices', 67)])
    objects = []
    for oid, name, _ in catalogues:
        row = catalog_row(66, [name], ('<HI', 2, 1, oid))
        row[60:62] = b'S '
        objects.append(row)
    item = catalog_row(66, [b'inventory'], ('<HI', 2, 1, 100))
    item[60:62] = b'U '
    put_catalog(image, bias + 1, 1, 1, [*objects, item])
    indexes = []
    for oid, _, first in catalogues:
        row = catalog_row(72, [b'catalog index'], ('<HI', 2, 1, oid))
        struct.pack_into('<I', row, 28, first)
        indexes.append(row)
    put_catalog(image, bias + 24, 24, 2, indexes)
    columns = [catalog_row(26, [b'=danger'], ('<IBBBBhH', 4, 100, 1, 8, 38, 2, -1, 6))]
    put_catalog(image, bias + 48, 48, 3, columns)
    put_catalog(image, bias + 64, 64, 4, [catalog_row(20, [b'smallint'], ('<H', 4, 6))])

    if master:
        put_catalog(image, bias + 65, 65, 30, [
            catalog_row(46, [b'acc4000'], ('<H', 2, 4)),
        ])
        put_catalog(image, bias + 66, 66, 31, [struct.pack('<BBHIIII', 0, 0, 4, 3, 0, 80, 8 << 24)])
        put_catalog(image, bias + 67, 67, 35, [
            catalog_row(16, [b'datadisk', b'/dev/rdsk/1s3'], ('<HIIH', 2, 2, 8 << 24, (8 << 24) + 79, 0)),
        ])
    return image


def log_image():
    image = bytearray(8 * PAGE)
    struct.pack_into('<6I', image, 0, 256, 4, 0, 99, 0, 4)
    for n in range(1, 4):
        struct.pack_into('<4I', image, n * PAGE, 256 + n, 0, 0, 8)
    return image


class TestSybaseReader(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        self.path = self.dir / 'device.img'

    def test_catalog_master_and_bounded_data(self):
        from worker.arcworker.tools.sybase import inspect_sybase_device

        self.path.write_bytes(device_image(master=True))
        master, columns = inspect_sybase_device(self.path)
        self.assertEqual((master['role'], master['database_id'], master['tables']), ('master', 1, 1))
        self.assertEqual(master['devices'][0]['allocations'], [
            {'database_id': 4, 'database': 'acc4000', 'start_page': 0,
             'pages': 80, 'device_page': 0, 'role': 'data'},
        ])
        self.assertEqual(columns, [(1, 'inventory', 100, 1, '=danger', 'smallint', 2, True, 38, -1)])

        master_image = device_image(master=True)
        struct.pack_into('<I', master_image, (4 + 66) * PAGE + 32 + 12, 81)
        self.path.write_bytes(master_image)
        partial, partial_columns = inspect_sybase_device(self.path)
        self.assertIn('outside its device', partial['catalog_error'])
        self.assertNotIn('devices', partial)
        self.assertEqual(partial_columns, columns)

        image = device_image()
        for following in (48, 81):
            with self.subTest(following=following):
                struct.pack_into('<I', image, 48 * PAGE + 4, following)
                self.path.write_bytes(image)
                result, columns = inspect_sybase_device(self.path)
                self.assertEqual(result['role'], 'data')
                self.assertIn('Catalog page', result['catalog_error'])
                self.assertEqual(columns, [])

    def test_log_signatures_and_false_positives(self):
        from worker.arcworker.tools.sybase import inspect_sybase_device

        image = log_image()
        self.path.write_bytes(image)
        self.assertEqual(inspect_sybase_device(self.path), ({
            'role': 'log', 'pages': 8, 'database_id': 4, 'start_page': 256,
        }, []))
        struct.pack_into('<I', image, 3 * PAGE + 12, 99)
        for invalid in (image, bytes(image[:-1]), bytes(8 * PAGE)):
            self.path.write_bytes(invalid)
            self.assertIsNone(inspect_sybase_device(self.path))

    def test_partition_analysis_publishes_escaped_schema_with_raw_device(self):
        from worker.arcworker.analyses import partition

        image = device_image()
        # Emulate a containing disk. The existing VTOC tests cover table parsing.
        self.path.write_bytes(bytes(512) + image)
        detected = [{'index': 3, 'vtoc_slice': 3, 'start_byte': 512, 'size_bytes': len(image),
                     'filesystem': 'unknown', 'extraction_skip_reason': 'Raw slice',
                     'partition_type': {'scheme': 'interactive_vtoc', 'value': '7'}}]
        worker = MagicMock()
        worker._decompression_info = None
        worker.get_input_path.return_value = self.path
        worker.api.register_derived_artefact.side_effect = (
            lambda _id, _label, path, *_args, **_kwargs: {'artefact': {'uuid': path.stem}}
        )
        with patch.object(partition, 'probe_disk_layout', return_value=(
                detected, None, {'acorn_partitions': {}, 'adfs': {}})), \
                patch.object(partition, 'detect_format_file_cmd', return_value={}):
            partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'disk'}, self.dir)
        worker.fail_analysis.assert_not_called()
        worker.queue_file_extraction.assert_not_called()
        worker.api.register_file_listing.assert_called_once()
        details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        sybase = details['partitions'][0]['sybase']
        self.assertEqual(sybase['raw_artefact_uuid'], 'partition_3')
        self.assertEqual(sybase['schema_artefact_uuid'], 'sybase_schema_3')
        self.assertEqual((self.dir / 'partition_3.img').read_bytes(), image)
        with (self.dir / 'sybase_schema_3.csv').open(newline='', encoding='utf-8') as source:
            row, = csv.DictReader(source)
        self.assertEqual((row['table'], row['column'], row['declared_type']),
                         ('inventory', "'=danger", 'smallint'))


class TestSybaseLinks(unittest.TestCase):
    def test_master_links_only_a_unique_visible_slice(self):
        from myapp.app import create_app
        from myapp.database import (
            Analysis,
            AnalysisStatus,
            AnalysisType,
            Artefact,
            ArtefactType,
            Item,
            User,
            UserPermission,
        )
        from myapp.extensions import db
        from myapp.services.sybase_devices import sybase_device_report

        app = create_app()
        with app.app_context():
            db.create_all()
            self.addCleanup(self._drop_tables, app, db)
            owner = User(username='sybase-owner', password_hash='x', permission=UserPermission.READ_WRITE)
            viewer = User(username='sybase-viewer', password_hash='x', permission=UserPermission.READ_ONLY)
            item = Item(name='Sybase fixture', owner=owner)
            db.session.add_all([item, viewer])
            db.session.flush()

            def add_disk(label, slot, metadata, *, private=False):
                disk = Artefact(item=item, owner=owner, is_private=private, label=label,
                                original_filename=f'{label}.img', storage_path=f'{label}.img',
                                artefact_type=ArtefactType.RAW_SECTOR, slug=label)
                analysis = Analysis(artefact=disk, analysis_type=AnalysisType.PARTITION_DETECT,
                                    status=AnalysisStatus.COMPLETED, success=True)
                raw = Artefact(item=item, owner=owner, parent_artefact=disk,
                               derived_from_analysis=analysis, label=f'{label} raw', is_private=private,
                               original_filename=f'{label}-raw.img', storage_path=f'{label}-raw.img',
                               artefact_type=ArtefactType.RAW_SECTOR)
                schema = Artefact(item=item, owner=owner, parent_artefact=disk,
                                  derived_from_analysis=analysis, label=f'{label} schema', is_private=private,
                                  original_filename=f'{label}.csv', storage_path=f'{label}.csv',
                                  artefact_type=ArtefactType.UNKNOWN)
                db.session.add_all([disk, analysis, raw, schema])
                db.session.flush()
                details = {'partitions': [{'vtoc_slice': slot, 'sybase': {
                    **metadata, 'raw_artefact_uuid': raw.uuid, 'schema_artefact_uuid': schema.uuid,
                }}]}
                analysis.details = json.dumps(details)
                return disk, raw, schema, {**details, '_analysis_uuid': analysis.uuid}

            disk, _, _, details = add_disk('master', 4, {
                'role': 'master', 'pages': 80, 'database_id': 1, 'start_page': 0,
                'devices': [{'number': 8, 'path': '/dev/rdsk/1s3', 'pages': 80, 'allocations': [
                    {'device_page': 0, 'start_page': 0, 'database_id': 4, 'database': 'acc4000',
                     'pages': 80, 'role': 'data'},
                ]}],
            })
            data = {'role': 'data', 'pages': 80, 'database_id': 4, 'start_page': 0}
            _, raw, schema, _ = add_disk('data', 3, data)
            add_disk('private clone', 3, data, private=True)
            db.session.commit()

            def match(user):
                return sybase_device_report(disk, details, user)[0]['related'][0]['source']

            self.assertEqual((match(None)['raw'], match(None)['schema']), (raw, schema))
            self.assertIsNone(match(owner))

            with app.test_client() as client:
                with client.session_transaction() as session:
                    session['_user_id'] = str(viewer.id)
                    session['_fresh'] = True
                response = client.get(f'/items/{item.url_id}/artefacts/{disk.url_slug}')
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'Sybase SQL Server devices', response.data)
            self.assertIn(b'data raw', response.data)
            self.assertIn(b'Schema CSV', response.data)
            self.assertNotIn(b'private clone raw', response.data)

    @staticmethod
    def _drop_tables(app, db):
        with app.app_context():
            db.session.remove()
            db.drop_all()


# vim: ts=4 sw=4 et
