"""Original and PDF downloads for extracted Impression and Writer documents."""

import json
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from flask import url_for
from arcology_shared.enums import AnalysisStatus, AnalysisType, ArtefactType
from arcology_shared.storage import LocalStorage
from myapp import create_app, db
from myapp.database import (
    Analysis,
    Artefact,
    ExtractedFile,
    ExtractedFileRestriction,
    FilesystemType,
    Item,
    Partition,
    RestrictionType,
)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-document-pdf-download-test-secret')

_PDF = b'%PDF-1.7\nDocument PDF\n'
_ORIGINAL = b'Original document bytes'


class TestDocumentPdfDownload(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.outputs = Path(temp.name) / 'outputs'
        app = create_app()
        app.config.update(TESTING=True, PUBLIC_MODE=True, PUBLIC_DOWNLOADS=True, OUTPUT_FOLDER=str(self.outputs))
        app.storage = LocalStorage(uploads_dir=Path(temp.name) / 'uploads', outputs_dir=self.outputs)
        context = app.app_context()
        context.push()
        self.addCleanup(context.pop)
        db.create_all()
        self.addCleanup(db.drop_all)
        self.app, self.client = app, app.test_client()
        self.item = Item(name='Document disc')
        db.session.add(self.item)
        db.session.flush()
        self.artefact = Artefact(item_id=self.item.id, label='Documents', artefact_type=ArtefactType.RAW_SECTOR,
                                 original_filename='disc.adf', storage_path='disc.adf')
        db.session.add(self.artefact)
        db.session.flush()
        self.partition = Partition(artefact_id=self.artefact.id, partition_index=0, filesystem=FilesystemType.UNKNOWN)
        db.session.add(self.partition)
        self.layout = f'{self.item.uuid}/{self.artefact.uuid}'
        db.session.add(Analysis(artefact_id=self.artefact.id, analysis_type=AnalysisType.FILE_EXTRACTION,
                                status=AnalysisStatus.COMPLETED, success=True,
                                output_path=f'{self.layout}/extraction'))
        db.session.commit()

    def _document(self, path, filetype, title, *, document_directory=False):
        row = ExtractedFile(partition_id=self.partition.id, filename=Path(path).name,
                            path=path, risc_os_filetype=filetype, file_size=len(_ORIGINAL))
        db.session.add(row)
        db.session.flush()
        source = self.outputs / f'{self.layout}/extraction/{path},{filetype}'
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(_ORIGINAL)
        filename = f'{self.layout}/{row.id}_document.pdf'
        (self.outputs / filename).write_bytes(_PDF)
        db.session.add(Analysis(artefact_id=self.artefact.id, analysis_type=AnalysisType.FORMAT_CONVERT,
                                status=AnalysisStatus.COMPLETED, success=True, details=json.dumps({
                                    'partition_uuid': self.partition.uuid,
                                    'outputs': [{'type': 'document_pdf', 'filename': filename, 'name': title,
                                                 'source_directory': document_directory,
                                                 'source_file': path, 'source_file_id': row.id}],
                                })))
        db.session.commit()
        with self.app.test_request_context():
            original = url_for('myapp_blueprints_artefacts.download_file', uuid=row.uuid)
            pdf = url_for('myapp_blueprints_artefacts.get_output_file', filename=filename, download=title)
            listing = url_for('myapp_blueprints_artefacts.view', item_id=self.item.uuid,
                              artefact_id=self.artefact.uuid, path=path.rpartition('/')[0] + '/')
        return original, pdf, listing

    def test_file_list_offers_distinct_original_and_pdf_downloads(self):
        for path, filetype, title in (('Docs/Example', 'bc5', 'Example.pdf'), ('Docs/Guide', 'd01', 'Guide.pdf')):
            with self.subTest(filetype=filetype):
                original, pdf, listing = self._document(path, filetype, title)
                with self.client.get(listing, follow_redirects=True) as response:
                    self.assertIn(f'href="{original}"', response.text)
                    self.assertRegex(
                        response.text,
                        rf'<a href="{re.escape(pdf)}"\s+[^>]*aria-label="Download PDF"[^>]*>'
                        r'<i class="bi bi-file-earmark-pdf"'
                        r' aria-hidden="true"></i></a>',
                    )
                with self.client.get(original) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, _ORIGINAL)
                with self.client.get(pdf) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, _PDF)
                    self.assertEqual(response.mimetype, 'application/pdf')
                    self.assertEqual(response.headers['Content-Disposition'], f'attachment; filename={title}')

    def test_single_file_compression_has_one_row_and_two_downloads(self):
        for filetype, name, label in (('fca', 'Labels', 'Squash'), ('d96', 'Report', 'CFS')):
            compressed = ExtractedFile(
                partition_id=self.partition.id, filename=name, path=f'Docs/{name}',
                risc_os_filetype=filetype, is_archive=True, file_size=10,
            )
            db.session.add(compressed)
            db.session.flush()
            payload = ExtractedFile(
                partition_id=self.partition.id, filename=name,
                path=f'Docs/{name}/{name}', parent_file_id=compressed.id, extraction_depth=1,
                risc_os_filetype='d88', file_size=len(_ORIGINAL),
            )
            db.session.add(payload)
            db.session.add(Analysis(
                artefact_id=self.artefact.id, analysis_type=AnalysisType.ARCHIVE_EXTRACT,
                status=AnalysisStatus.COMPLETED, success=True,
                hints=json.dumps({'file_id': compressed.id, 'partition_uuid': self.partition.uuid}),
                output_path=f'{self.layout}/{name}-expanded',
            ))
            db.session.commit()
            original_path = self.outputs / self.layout / 'extraction' / f'Docs/{name},{filetype}'
            original_path.parent.mkdir(parents=True, exist_ok=True)
            original_path.write_bytes(b'compressed')
            payload_path = self.outputs / self.layout / f'{name}-expanded' / f'{name},d88'
            payload_path.parent.mkdir(parents=True)
            payload_path.write_bytes(_ORIGINAL)

            with self.app.test_request_context():
                listing = url_for('myapp_blueprints_artefacts.view', item_id=self.item.uuid,
                                  artefact_id=self.artefact.uuid, path='Docs/')
                original_url = url_for('myapp_blueprints_artefacts.download_file', uuid=compressed.uuid)
                payload_url = url_for('myapp_blueprints_artefacts.download_file', uuid=payload.uuid)
            response = self.client.get(listing, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn(f'id="file-row-{compressed.id}"', response.text)
            self.assertNotIn(f'id="file-row-{payload.id}"', response.text)
            self.assertIn(f'>{label}</span>', response.text)
            self.assertIn('aria-label="Download decompressed file"', response.text)
            self.assertIn('aria-label="Download compressed original"', response.text)
            self.assertIn(f'href="{original_url}"', response.text)
            self.assertIn(f'href="{payload_url}"', response.text)
            self.assertEqual(self.client.get(original_url).data, b'compressed')
            self.assertEqual(self.client.get(payload_url).data, _ORIGINAL)
            filtered = self.client.get(f'{listing}&filetype=d88&sort=size', follow_redirects=True)
            self.assertIn(f'id="file-row-{compressed.id}"', filtered.text)
            self.assertNotIn(f'id="file-row-{payload.id}"', filtered.text)

            db.session.add(ExtractedFileRestriction(
                extracted_file_id=payload.id, restriction_type=RestrictionType.COPYRIGHT,
            ))
            db.session.commit()
            for url in (payload_url, original_url):
                blocked = self.client.get(url, follow_redirects=True)
                self.assertEqual(blocked.history[0].status_code, 302)
                self.assertIn('File download restricted: Copyright', blocked.text)


    def test_impression_pdf_respects_companion_restrictions(self):
        original, pdf, listing = self._document('Book/!DocData', 'd87', 'Book.pdf', document_directory=True)
        story = ExtractedFile(partition_id=self.partition.id, filename='Story1', path='Book/Chapter1/Story1')
        db.session.add(story)
        db.session.flush()
        db.session.add(ExtractedFileRestriction(extracted_file_id=story.id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        with self.client.get(listing, follow_redirects=True) as response:
            self.assertIn(f'href="{original}"', response.text)
            self.assertNotIn(f'href="{pdf}"', response.text)
        with self.client.get(pdf) as response:
            self.assertEqual(response.status_code, 403)
