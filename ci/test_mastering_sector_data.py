"""
Tests for mastering-sector raw data display/download (Formaster/Traceback).

Covers the worker indicator payload, the xxd-style template filter, the
sector-download route (including visibility/restriction gating), and both the
artefact and raw-analysis views that surface the data.

Run:
    SQLALCHEMY_DATABASE_URI=sqlite:///:memory: SECRET_KEY=test WORKER_API_KEY=test \\
        python -m unittest ci.test_mastering_sector_data -v
"""

import json
import os
import sys
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-mastering-sector-test-key')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')

_FORMASTER_PAYLOAD = bytes(range(1, 6)) + b'Formaster\x00test\xff'
_TRACEBACK_PAYLOAD = b'$TRACEBACK\x99\x00hello\x00'
_RESTRICTED_MARKER = b'RESTRICTED-MASTERING-SECRET'


class TestMasteringWorkerPayload(unittest.TestCase):

    def test_traceback_indicator_includes_data_hex(self):
        from worker.arcworker.tools.hfe import _try_traceback
        ind = _try_traceback(_TRACEBACK_PAYLOAD, track=7, side=1)
        self.assertIsNotNone(ind)
        self.assertEqual(ind['type'], 'traceback')
        self.assertIn('hello', ind['fields'])
        self.assertEqual(ind['data_hex'], _TRACEBACK_PAYLOAD.hex())

    def test_formaster_indicator_includes_data_hex(self):
        from worker.arcworker.tools.hfe import _try_formaster
        data = bytearray(256)
        data[0:5] = bytes([0x01, 0x02, 0x03, 0x04, 0x05])
        data[14:20] = bytes([0x24, 0x12, 0x31, 0x23, 0x59, 0x58])
        data[0x17:0x27] = b'TESTFMT'.ljust(16, b' ')
        data[0x27:0x57] = b'Test Format'.ljust(48, b' ')
        data[0x5B:0x63] = b'SN123456'
        ind = _try_formaster(bytes(data), track=2, side=0,
                             declared_size=256, size_used=256,
                             size_was_overridden=False, crc_valid=True)
        self.assertIsNotNone(ind)
        self.assertEqual(ind['type'], 'formaster')
        self.assertEqual(ind['timestamp'], '24-12-31 23:59:58')
        self.assertEqual(ind['format_code'], 'TESTFMT')
        self.assertEqual(ind['data_hex'], bytes(data).hex())


class TestHexdumpFilter(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from myapp.app import create_app
        cls.app = create_app()

    def test_filter_registered_and_formats_rows(self):
        from myapp.utils.hexdump import format_hexdump
        self.assertIs(self.app.jinja_env.filters['hexdump'], format_hexdump)
        payload = bytes(range(0, 40))
        dump = format_hexdump(payload.hex())
        lines = dump.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith('0000  00 01 02 03 04 05 06 07  08 09 0a 0b 0c 0d 0e 0f'))
        self.assertTrue(lines[0].endswith('................'))
        self.assertTrue(lines[1].startswith('0010  '))
        self.assertTrue(lines[2].startswith('0020  '))

    def test_printable_ascii_and_invalid_input(self):
        from myapp.utils.hexdump import format_hexdump
        line = format_hexdump(b'\x00A~\x7f\xff'.hex())
        self.assertIn('00 41 7e 7f ff', line)
        self.assertTrue(line.endswith('.A~..'))
        self.assertEqual(format_hexdump('not valid hex'), 'not valid hex')
        self.assertEqual(format_hexdump(None), '')


class TestMasteringSectorDataWeb(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from arcology_shared.enums import ArtefactType
        from myapp.app import create_app
        from myapp.database import (
            Analysis,
            AnalysisStatus,
            AnalysisType,
            Artefact,
            ArtefactRestriction,
            Item,
            RestrictionType,
            User,
            UserPermission,
        )
        from myapp.extensions import db

        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['PUBLIC_MODE'] = False
        cls.client = cls.app.test_client()
        cls.db = db

        with cls.app.app_context():
            db.create_all()
            owner = User(username='master-owner', password_hash='x',
                         permission=UserPermission.READ_WRITE)
            viewer = User(username='master-viewer', password_hash='x',
                          permission=UserPermission.READ_ONLY)
            admin = User(username='master-admin', password_hash='x', is_admin=True,
                         permission=UserPermission.READ_WRITE)
            db.session.add_all([owner, viewer, admin])
            db.session.flush()
            cls.viewer_id = viewer.id
            cls.admin_id = admin.id

            item = Item(name='mastering-item', owner_id=owner.id)
            db.session.add(item)
            db.session.flush()

            def _make_artefact(label, restriction=None):
                art = Artefact(item_id=item.id, label=label,
                               artefact_type=ArtefactType.HFE,
                               original_filename=f'{label}.hfe',
                               storage_path=f'uploads/{label}.hfe',
                               owner_id=owner.id)
                db.session.add(art)
                db.session.flush()
                if restriction is not None:
                    db.session.add(ArtefactRestriction(
                        artefact_id=art.id, restriction_type=restriction,
                        reason='test'))
                payloads = [_FORMASTER_PAYLOAD, _TRACEBACK_PAYLOAD]
                if restriction is not None:
                    payloads = [_RESTRICTED_MARKER, _TRACEBACK_PAYLOAD]
                indicators = [
                    {'type': 'formaster', 'track': 1, 'side': 0,
                     'data_hex': payloads[0].hex()},
                    {'type': 'traceback', 'track': 2, 'side': 1,
                     'fields': ['hello'], 'data_hex': payloads[1].hex()},
                    {'type': 'formaster', 'track': 3, 'side': 0},
                    {'type': 'formaster', 'track': 4, 'side': 0,
                     'data_hex': 'zz'},
                ]
                analysis = Analysis(
                    artefact_id=art.id,
                    analysis_type=AnalysisType.DISC_MASTERING_DETECT,
                    status=AnalysisStatus.COMPLETED,
                    success=True,
                    details=json.dumps({'indicators': indicators}),
                )
                db.session.add(analysis)
                db.session.flush()
                return art, analysis

            art_ok, analysis_ok = _make_artefact('ok')
            art_restr, analysis_restr = _make_artefact(
                'restricted', RestrictionType.COPYRIGHT)
            db.session.commit()
            cls.art_ok_uuid = art_ok.uuid
            cls.art_restr_uuid = art_restr.uuid
            cls.analysis_ok_uuid = analysis_ok.uuid
            cls.analysis_restr_uuid = analysis_restr.uuid

    def _login(self, user_id):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(user_id)
            sess['_fresh'] = True

    def test_download_formaster_sector(self):
        self._login(self.viewer_id)
        r = self.client.get(
            f'/analysis/{self.analysis_ok_uuid}/sector/0/download')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, _FORMASTER_PAYLOAD)
        self.assertEqual(r.mimetype, 'application/octet-stream')
        self.assertIn('formaster_track01_side00.bin',
                      r.headers.get('Content-Disposition', ''))

    def test_download_traceback_sector(self):
        self._login(self.viewer_id)
        r = self.client.get(
            f'/analysis/{self.analysis_ok_uuid}/sector/1/download')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, _TRACEBACK_PAYLOAD)
        self.assertIn('traceback_track02_side01.bin',
                      r.headers.get('Content-Disposition', ''))

    def test_download_requires_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.get(
            f'/analysis/{self.analysis_ok_uuid}/sector/0/download')
        self.assertIn(r.status_code, (302, 401))

    def test_download_missing_or_malformed_hex_is_404(self):
        self._login(self.viewer_id)
        for idx in (2, 3, 99):
            with self.subTest(idx=idx):
                r = self.client.get(
                    f'/analysis/{self.analysis_ok_uuid}/sector/{idx}/download')
                self.assertEqual(r.status_code, 404, r.data)

    def test_download_restricted_artefact_is_403_without_bypass(self):
        self._login(self.viewer_id)
        r = self.client.get(
            f'/analysis/{self.analysis_restr_uuid}/sector/0/download')
        self.assertEqual(r.status_code, 403, r.data)
        self.assertNotIn(_RESTRICTED_MARKER, r.data)

    def test_download_restricted_artefact_allowed_for_admin(self):
        self._login(self.admin_id)
        r = self.client.get(
            f'/analysis/{self.analysis_restr_uuid}/sector/0/download')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, _RESTRICTED_MARKER)

    def test_analysis_view_renders_hexdump_and_download_link(self):
        self._login(self.viewer_id)
        r = self.client.get(f'/analysis/{self.analysis_ok_uuid}')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertIn('Mastering Sector Data', body)
        self.assertIn(
            f'/analysis/{self.analysis_ok_uuid}/sector/0/download', body)
        self.assertIn('0000', body)

    def test_restricted_analysis_view_withholds_sector_data(self):
        self._login(self.viewer_id)
        r = self.client.get(f'/analysis/{self.analysis_restr_uuid}')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertNotIn('Mastering Sector Data', body)
        self.assertNotIn(_RESTRICTED_MARKER.hex(), body)

    def test_artefact_view_renders_and_gates_sector_data(self):
        self._login(self.viewer_id)
        r = self.client.get(f'/artefacts/{self.art_ok_uuid}')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertIn('Mastering Data', body)
        self.assertIn(
            f'/analysis/{self.analysis_ok_uuid}/sector/0/download', body)
        self.assertIn(_FORMASTER_PAYLOAD[:8].hex(' '), body)

        r = self.client.get(f'/artefacts/{self.art_restr_uuid}')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertNotIn(_RESTRICTED_MARKER[:8].hex(' '), body)

        self._login(self.admin_id)
        r = self.client.get(f'/artefacts/{self.art_restr_uuid}')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn(_RESTRICTED_MARKER[:8].hex(' '),
                      r.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
