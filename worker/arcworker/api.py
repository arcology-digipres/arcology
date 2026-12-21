"""
API client for communicating with the Arcology server.

Handles all HTTP requests to the REST API including job claiming,
status updates, and artefact registration.
"""

import hashlib
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlencode
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from arcology_shared.enums import AnalysisStatus, ArtefactType
from arcology_shared.hints import CONVERSION_BATCH_WORKER_HEADER, HintKey
from .config import API_RETRIES, API_TIMEOUT, WORKER_ID, log
from .tools import compute_file_hash


class ArcologyAPI:
    """Client for the Arcology REST API."""

    def __init__(self, api_url: str, upload_dir: Path, output_dir: Path,
                 api_key: str = '', storage=None):
        """
        Initialize the API client.

        Args:
            api_url: Base URL for the Arcology API
            upload_dir: Directory where uploaded files are stored
            output_dir: Directory where derived/output files are stored
            api_key: Worker API key for authentication
            storage: StorageBackend instance for file storage
        """
        self.api = api_url.rstrip('/')
        self.uploads = upload_dir
        self.outputs = output_dir
        self.storage = storage
        self._auth = {'Authorization': f'Bearer {api_key}'} if api_key else {}
        # Identify this worker process so the server can count live workers
        # (heavy-job fairness cap).  Sent on every request, including idle polls.
        self._auth['X-Worker-Id'] = WORKER_ID
        self._auth[CONVERSION_BATCH_WORKER_HEADER] = '1'
        # requests.Session is not guaranteed thread-safe and the cancellation
        # monitor thread uses this client concurrently with the job thread,
        # so each thread gets its own session.
        self._local = threading.local()

    @property
    def _session(self) -> requests.Session:
        """Per-thread Session for connection reuse.

        The worker makes many short requests to the same host, so a Session
        avoids a TCP/TLS handshake per call.  Transparent retries with
        backoff are restricted to GET: it is the only method this client
        uses that is safe to repeat blindly.  Mutating requests (PUT claim,
        POST queue, PATCH) are not retried here — their duplicate-side-effect
        handling belongs to the caller and the server's idempotency guards.
        """
        session = getattr(self._local, 'session', None)
        if session is None:
            session = requests.Session()
            retry = Retry(
                total=API_RETRIES,
                backoff_factor=1,           # 0s, 2s, 4s between attempts
                status_forcelist=(502, 503, 504),
                allowed_methods=frozenset({'GET'}),
                raise_on_status=False,      # let raise_for_status() report 5xx
            )
            adapter = HTTPAdapter(max_retries=retry)
            session.mount('http://', adapter)
            session.mount('https://', adapter)
            self._local.session = session
        return session

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        data: dict | list | None = None,
        expect_json: bool = True,
        log_errors: bool = True,
    ):
        """Perform a worker API request with shared timeout/auth handling."""
        try:
            resp = self._request_response(method, endpoint, data=data)
            resp.raise_for_status()
            if not expect_json:
                return resp
            return resp.json()
        except Exception as exc:
            if log_errors:
                log.error(f"API {method.upper()} {endpoint} failed: {exc}")
            return None

    def _request_response(self, method: str, endpoint: str, *, data: dict | list | None = None):
        """Perform a worker API request and return the raw response object."""
        return self._session.request(
            method,
            f"{self.api}{endpoint}",
            json=data,
            headers=self._auth,
            timeout=API_TIMEOUT,
        )

    def get(self, endpoint: str) -> dict | None:
        """
        GET request to API.

        Args:
            endpoint: API endpoint path (e.g., '/analysis/pending')

        Returns:
            JSON response as dict, or None on error
        """
        return self._request('get', endpoint)

    def put(self, endpoint: str, data: dict) -> dict | None:
        """
        PUT request to API.

        Args:
            endpoint: API endpoint path
            data: JSON data to send

        Returns:
            JSON response as dict, or None on error
        """
        return self._request('put', endpoint, data=data)

    def post(self, endpoint: str, data: dict) -> dict | None:
        """
        POST request to API.

        Args:
            endpoint: API endpoint path
            data: JSON data to send

        Returns:
            JSON response as dict, or None on error
        """
        return self._request('post', endpoint, data=data)

    def patch(self, endpoint: str, data: dict) -> dict | None:
        """
        PATCH request to API.

        Args:
            endpoint: API endpoint path
            data: JSON data to send

        Returns:
            JSON response as dict, or None on error
        """
        return self._request('patch', endpoint, data=data)

    def get_sidecars(self, artefact_uuid: str) -> list[dict]:
        """List sidecar artefacts attached to an artefact or its ancestors."""
        resp = self.get(f"/artefacts/{artefact_uuid}/sidecars")
        if not resp or not isinstance(resp.get('sidecars'), list):
            return []
        return resp['sidecars']

    def get_partition_files(self, partition_uuid: str, per_page: int = 10000,
                            **params) -> list[dict]:
        """Fetch all file records in a partition, handling pagination.

        Extra keyword arguments become query parameters (e.g. show_known='true',
        path_prefix=..., extraction_depth=0, is_archive='false').

        Raises:
            RuntimeError: If any page fails to fetch.  A partial file list must
                never be processed as if it were complete — handlers rely on
                the @analysis_handler decorator to convert this into a clean
                job failure.
        """
        files: list[dict] = []
        page = 1
        while True:
            query = urlencode({**params, 'per_page': per_page, 'page': page})
            resp = self.get(f"/partitions/{partition_uuid}/files?{query}")
            if resp is None:
                raise RuntimeError(
                    f'Failed to fetch partition files for {partition_uuid} (page {page})'
                )
            files.extend(resp.get('files', []))
            if page >= resp.get('pages', 1):
                break
            page += 1
        return files

    def update_artefact_type(self, artefact_uuid: str, artefact_type: str) -> dict | None:
        """Correct the artefact type when magic-byte sniffing overrides the extension guess.

        Skipped server-side if the type has been manually set (type_overridden=True).
        """
        return self.patch(f"/artefacts/{artefact_uuid}", {'artefact_type': artefact_type})

    def update_artefact_hashes(self, artefact_uuid: str, md5: str, sha256: str,
                               sha1: str | None = None, tlsh: str | None = None):
        """Write computed MD5/SHA256 (and optional SHA1/TLSH) back to the artefact."""
        payload = {'md5': md5, 'sha256': sha256}
        if sha1 is not None:
            payload['sha1'] = sha1
        if tlsh is not None:
            payload['tlsh'] = tlsh
        self.patch(f"/artefacts/{artefact_uuid}", payload)

    def update_artefact_media_metadata(self, artefact_uuid: str, metadata: dict):
        """
        Write format-specific metadata back to the artefact record.

        The server merges the supplied dict into any existing media_metadata
        JSON so callers can populate one section at a time (e.g. just
        ``iso9660``) without clobbering others.
        """
        self.patch(f"/artefacts/{artefact_uuid}", {'media_metadata': metadata})

    def get_transcode_cache(self, sha256: str, tool_version: str,
                            ext: str) -> dict | None:
        """Look up a previously transcoded output for identical source content.

        Media transcoding is content-keyed: a file is transcoded once and the
        output stored under a content-addressed path keyed on the *source*
        file's SHA-256.  Returns ``{'mp4_output_path', 'poster_path'}`` (the
        shared output paths) when the server has a registered OutputBlob for
        this ``(sha256, tool_version, ext)``, else ``None`` — a cache miss, for
        which the caller should transcode normally.

        A 404 is the ordinary miss and is deliberately not logged as an error;
        any transport failure also returns ``None`` so a flaky lookup degrades
        to a (correct, if redundant) re-transcode rather than a job failure.
        """
        query = urlencode({
            'sha256': sha256, 'tool_version': tool_version, 'ext': ext,
        })
        try:
            resp = self._request_response('get', f'/transcode-cache?{query}')
        except Exception as exc:
            log.warning(f"transcode-cache lookup failed (treating as miss): {exc}")
            return None
        if resp.status_code != 200:
            if resp.status_code != 404:
                log.warning(
                    f"transcode-cache lookup HTTP {resp.status_code} "
                    f"(treating as miss)"
                )
            return None
        try:
            return resp.json()
        except Exception:
            return None

    def update_analysis(self, analysis_id: int, **kwargs) -> bool:
        """
        Update analysis record in API.

        Args:
            analysis_id: ID of the analysis to update
            **kwargs: Fields to update (status, success, error_message, etc.)

        Returns:
            True if the update was applied.  False is the distinct "gone"
            signal: the analysis row no longer exists server-side (deleted by
            a re-analyse race), so the result was discarded.  Handlers that
            keep working after reporting progress can check this and abort
            cleanly rather than producing derived artefacts for a job the
            server has forgotten.

        Raises:
            RuntimeError: If the API call fails (e.g. network error, server
                error, or the server rejected the data).  Callers that want
                the job to be marked as failed rather than left stuck in
                'running' state should let this propagate to the
                analysis_handler decorator, which will catch it and attempt
                a minimal failure report.
        """
        try:
            resp = self._request_response('put', f'/analysis/{analysis_id}', data=kwargs)
            if resp.status_code == 404:
                log.warning(
                    f"Analysis {analysis_id} no longer exists on the server "
                    f"(it was probably deleted by a re-analyse). Discarding result."
                )
                return False
            resp.raise_for_status()
            return True
        except requests.HTTPError as e:
            raise RuntimeError(
                f"update_analysis failed for analysis {analysis_id}: {e}"
            ) from e
        except Exception as e:
            raise RuntimeError(
                f"update_analysis failed for analysis {analysis_id} "
                f"(API returned no response — see worker log for details)"
            ) from e

    def _put_and_hash(self, storage_name: str, directory: str, source_path: Path):
        """Store *source_path* under *directory*/*storage_name* and hash it.

        Returns ``(md5, sha256, file_size)``.  Falls back to a direct copy into
        the matching local dir when no storage backend is configured.
        """
        if self.storage:
            self.storage.put(self.storage.storage_key(directory, storage_name), source_path)
            return compute_file_hash(source_path)
        local_dir = self.uploads if directory == 'uploads' else self.outputs
        dest = local_dir / storage_name
        shutil.copy(source_path, dest)
        return compute_file_hash(dest)

    def register_derived_artefact(
        self,
        analysis_id: int,
        label: str,
        source_path: Path,
        artefact_type: ArtefactType,
        auto_analyse: bool = True,
        skip_analyses: list[str] | None = None,
        analysis_hints: dict | None = None,
        logical_name: str | None = None,
        original_filename: str | None = None,
    ) -> dict | None:
        """
        Register a derived artefact produced by an analysis.
        Stores file via storage backend and calls API.

        Args:
            analysis_id: ID of the analysis that produced this artefact
            label: Human-readable label for the artefact
            source_path: Path to the generated file
            artefact_type: Type of the artefact
            auto_analyse: Whether to auto-queue follow-on analyses (default True).
                Set to False when the caller will explicitly queue specific analyses.
            skip_analyses: List of AnalysisType values (strings) to suppress when
                auto-queuing follow-on analyses.  Used to prevent ping-pong: e.g.
                HFE/IMD siblings produced by FLUX_DECODE carry skip_analyses=['FLUX_DECODE']
                so they don't re-trigger the decode.
            analysis_hints: Optional dict merged into the hints of the follow-on
                analyses queued for this derived artefact (on top of the parent
                analysis's hints).  Used to pass per-artefact context that the
                parent analysis's shared hints cannot express — e.g. the
                independent-sides split tags each side with
                {'partition_index_base': <side>} so its partition is numbered
                by side rather than always 0.
            original_filename: Optional download filename (and blob suffix) to
                record instead of source_path.name, e.g. a raw CPIO slice
                downloaded as ``.cpio`` / ``.cpio.Z``.

        Returns:
            API response dict, or None on error
        """
        # Derived artefact content is stored under a global content-addressed
        # output key. Separate Artefact rows retain lineage, labels and privacy.
        md5, sha256, file_size = compute_file_hash(source_path)
        stored_name = original_filename or source_path.name
        # Keep the final suffix so S3 stores a useful Content-Type and workers
        # can still recognise compressed inputs. Deduplication remains keyed by
        # (file_size, sha256), so suffix differences do not duplicate blob rows.
        blob_storage_name = f"blobs/{sha256[:2]}/{sha256}{Path(stored_name).suffix}"
        if self.storage:
            key = self.storage.storage_key('outputs', blob_storage_name)
            if not self.storage.exists(key):
                self.storage.put(key, source_path)
        else:
            dest = self.outputs / blob_storage_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copy(source_path, dest)

        # Use logical_name (e.g. a subdir-relative path) when provided so that
        # files sharing a basename in different subdirectories get distinct
        # storage_names and do not collide on uq_artefact_analysis_storage_path.
        name_for_hash = logical_name if logical_name is not None else source_path.name
        derivation_hash = hashlib.sha256(name_for_hash.encode()).hexdigest()[:24]
        storage_name = f"derived/{analysis_id}/{derivation_hash}"

        payload = {
            'label': label,
            'original_filename': stored_name,
            'storage_path': storage_name,
            'blob_storage_path': blob_storage_name,
            'storage_directory': 'outputs',
            'artefact_type': artefact_type.value,
            'file_size': file_size,
            'md5': md5,
            'sha256': sha256,
            'auto_analyse': auto_analyse,
        }
        if skip_analyses:
            payload['skip_analyses'] = skip_analyses
        if analysis_hints:
            payload['hints'] = analysis_hints

        # Register via API - derived artefacts use 'outputs' storage directory
        return self.post(f"/analysis/{analysis_id}/produce-artefact", payload)

    def transform_to_disk_image(
        self,
        artefact_uuid: str,
        analysis_id: int,
        image_path: Path,
        artefact_type: ArtefactType,
        original_filename: str,
    ) -> dict | None:
        """Replace a disk-image-bundle ZIP artefact's stored file with its image.

        Uploads the extracted image to a fresh uploads key, then asks the web app
        to atomically repoint the artefact at it (type → compressed raw-sector),
        drop the old zip object, and queue the disk-image analyses.  Returns the
        API response, or None on error.
        """
        import mimetypes

        # Deterministic name so a retry after a partial failure reuses the same
        # key rather than orphaning a copy.  Only the trailing compression
        # suffix is kept (mirroring direct uploads); the inner extension is
        # recovered from original_filename during analysis.
        #
        # If the put() succeeds but the POST below fails, the image is left under
        # this deterministic key: a retry overwrites it (no accumulation), and we
        # deliberately do NOT delete on failure — a POST timeout can mask a
        # success, and deleting then would destroy the artefact's new bytes.
        name_hash = hashlib.sha256(
            f"{analysis_id}:bundle-image".encode()
        ).hexdigest()[:24]
        storage_name = f"{name_hash}{Path(original_filename).suffix}"

        md5, sha256, file_size = self._put_and_hash(storage_name, 'uploads', image_path)

        mime_type, _ = mimetypes.guess_type(original_filename)
        payload = {
            'analysis_id': analysis_id,
            'storage_path': storage_name,
            'original_filename': original_filename,
            'artefact_type': artefact_type.value,
            'file_size': file_size,
            'md5': md5,
            'sha256': sha256,
            'mime_type': mime_type,
        }
        return self.post(f"/artefacts/{artefact_uuid}/transform-to-disk-image", payload)

    def register_file_listing(
        self,
        artefact_uuid: str,
        files: list[dict],
        filesystem: str = 'unknown',
        label: str | None = None,
        container_format: str | None = None,
        partition_index: int = 0,
        archive_comment: str | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ):
        """
        Register extracted file listing in API.

        Args:
            artefact_uuid: UUID of the artefact containing the files
            files: List of file dicts with path, size, md5, sha1, sha256, etc.
            filesystem: Filesystem type (e.g., 'fat', 'adfs')
            label: Optional partition label (e.g., disc name for ADFS)
            container_format: Optional detailed format info (e.g., "Acorn ADFS E")
            partition_index: Partition index within the parent disc image

        Returns:
            Partition dict.

        Raises:
            RuntimeError: If the partition cannot be created or any file-record
                batch fails to post.  An extraction analysis must not complete
                "successfully" with a missing or partial file listing — handlers
                rely on the @analysis_handler decorator to convert this into a
                clean, retryable job failure.
        """
        # First create partition.  total_files is intentionally not sent: the
        # web app derives it from the file records posted below (seeding it here
        # as well would double-count the listing).
        partition_data = {
            'partition_index': partition_index,
            'filesystem': filesystem,
        }
        if label:
            partition_data['label'] = label
        if container_format:
            partition_data['container_format'] = container_format
        if archive_comment:
            partition_data['archive_comment'] = archive_comment

        partition_resp = self.post(f"/artefacts/{artefact_uuid}/partitions", partition_data)

        if not partition_resp:
            raise RuntimeError(
                f"Failed to create partition for artefact {artefact_uuid}"
            )

        partition_uuid = partition_resp.get('uuid')

        path_to_id = self.post_file_records(
            partition_uuid, files, progress_callback=progress_callback)

        return partition_resp, path_to_id

    def post_file_records(
        self,
        partition_uuid: str,
        files: list[dict],
        batch_size: int = 100,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> dict[str, int]:
        """
        Convert a file list from enumerate_extracted_files() into API records
        and POST them to /partitions/{partition_uuid}/files in batches.

        Args:
            partition_uuid: UUID of the target partition (must already exist).
            files: List of file dicts as returned by enumerate_extracted_files().
            batch_size: Number of records per POST request (default 100).
            progress_callback: Optional ``callback(posted, total)`` invoked after
                each batch is posted, for live progress on large listings.

        Returns:
            A mapping of each input file's ``path`` to its database ExtractedFile
            id (covering both freshly-created and pre-existing rows), so callers
            can fold archive detection into registration.

        Raises:
            RuntimeError: If any batch fails to post.  A silently dropped batch
                would leave the partition's listing permanently incomplete while
                the analysis reports success.
        """
        total = 0
        path_to_id: dict[str, int] = {}
        for i in range(0, len(files), batch_size):
            batch = files[i:i + batch_size]
            file_records = []
            for f in batch:
                path = f.get('path', '')
                file_records.append({
                    'path': path,
                    'filename': Path(path).name,
                    'extension': Path(path).suffix.lstrip('.').lower() or None,
                    'file_size': f.get('size'),
                    'modified_time': f.get('modified_time'),
                    'md5': f.get('md5'),
                    'sha1': f.get('sha1'),
                    'sha256': f.get('sha256'),
                    'is_directory': f.get('is_directory', False),
                    'entry_type': f.get('entry_type'),
                    'unix_metadata': f.get('unix_metadata'),
                    'risc_os_filetype': f.get('risc_os_filetype'),
                    'load_address': f.get('load_address'),
                    'exec_address': f.get('exec_address'),
                    'attributes': f.get('attributes'),
                    'parent_file_id': f.get('parent_file_id'),
                    'extraction_depth': f.get('extraction_depth', 0),
                })
            # The endpoint is idempotent: it filters out paths already present
            # in the partition, so re-posting a batch never duplicates rows.
            # That makes it safe to retry, which matters because a large disc
            # is many sequential batches and a single transient stall (a busy
            # web worker, a brief lock wait) would otherwise fail the entire
            # extraction with no recovery.
            resp = None
            for attempt in range(API_RETRIES + 1):
                resp = self.post(f"/partitions/{partition_uuid}/files", {'files': file_records})
                if resp is not None:
                    break
                if attempt < API_RETRIES:
                    backoff = 2 ** attempt
                    log.warning(
                        f"Retrying file-record batch for partition {partition_uuid} "
                        f"(batch starting at record {i}) in {backoff}s "
                        f"(attempt {attempt + 1}/{API_RETRIES})"
                    )
                    time.sleep(backoff)
            if resp is None:
                raise RuntimeError(
                    f"Failed to post file records to partition {partition_uuid} "
                    f"(batch starting at record {i}, {len(batch)} records)"
                )
            for entry in resp.get('files', []):
                path_to_id[entry['path']] = entry['id']
            total += len(batch)
            if progress_callback is not None:
                progress_callback(total, len(files))
        return path_to_id

    def queue_analysis(
        self,
        artefact_uuid: str,
        analysis_type: str,
        hints: dict | None = None
    ) -> dict:
        """
        Queue a new analysis for an artefact.

        Args:
            artefact_uuid: UUID of the artefact to analyze
            analysis_type: Type of analysis (e.g., 'archive_extract')
            hints: Optional hints dict (will be JSON-encoded)

        Returns:
            Analysis dict.

        Raises:
            RuntimeError: If the analysis could not be queued.  A silently
                lost follow-up means a pipeline stage (e.g. FILE_EXTRACTION
                after PARTITION_DETECT) simply never runs, with no failure
                recorded anywhere.  Handlers queue follow-ups *before*
                calling complete_analysis(), so the raise fails the job
                cleanly via @analysis_handler and a retry re-queues — the
                server deduplicates PENDING/RUNNING analyses, so re-queuing
                on retry is safe.
        """
        import json
        data = {'analysis_type': analysis_type}
        if hints:
            data['hints'] = json.dumps(hints)

        endpoint = f"/artefacts/{artefact_uuid}/analysis"
        if analysis_type == 'format_convert' and hints and HintKey.CONVERSION_FILE_IDS in hints:
            # An older web server returns 404 before it can enqueue a job
            # that its worker polling endpoint cannot safely dispatch.
            endpoint += '/conversion-batch'
        resp = self.post(endpoint, data)
        if resp is None:
            raise RuntimeError(
                f'Failed to queue {analysis_type} analysis for artefact {artefact_uuid}'
            )
        return resp

    def get_pending_analyses(self, analysis_types: list[str] | None = None) -> list[dict]:
        """
        Get list of pending analysis jobs.

        Args:
            analysis_types: Optional list of AnalysisType names to restrict to.
                            When provided, only jobs of those types are returned.

        Returns:
            List of analysis dicts, or empty list on error
        """
        url = '/analysis/pending'
        if analysis_types:
            url += '?types=' + ','.join(analysis_types)
        response = self.get(url)
        if not response:
            return []
        return response.get('analyses', [])

    def reset_stale_analyses(self) -> int:
        """
        Ask the server to reset any RUNNING jobs older than the stale timeout
        back to PENDING.  Called on worker startup to recover from a previous crash.

        Returns:
            Number of jobs reset, or 0 on error.
        """
        try:
            resp = self._request_response('post', '/analysis/reset-stale', data={})
            resp.raise_for_status()
            count = resp.json().get('reset', 0)
            if count:
                log.info(f'Recovered {count} stale analysis job(s) left by a previous worker crash')
            return count
        except Exception as e:
            log.warning(f'Failed to reset stale analyses on startup: {e}')
            return 0

    def claim_analysis(self, analysis_id: int) -> bool:
        """
        Attempt to claim an analysis job for processing.

        Uses atomic database-level claiming to prevent race conditions
        when multiple workers try to claim the same job.

        Returns False (instead of logging an error) when the analysis no
        longer exists — this happens normally when an item is deleted while
        its analyses are still pending.

        Args:
            analysis_id: ID of the analysis to claim

        Returns:
            True if successfully claimed, False otherwise
        """
        try:
            resp = self._request_response(
                'put',
                f'/analysis/{analysis_id}',
                data={'status': AnalysisStatus.RUNNING.value, 'claim_worker': True},
            )
            if resp.status_code == 404:
                log.debug(
                    f"Analysis {analysis_id} no longer exists (deleted), skipping"
                )
                return False
            resp.raise_for_status()
            return resp.json().get('claimed', False)
        except Exception as e:
            log.error(f"Failed to claim analysis {analysis_id}: {e}")
            return False

# vim: ts=4 sw=4 et
