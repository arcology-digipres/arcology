"""
Storage backend abstraction for Arcology.

Provides a unified interface for file storage with two implementations:
- LocalStorage: Files on local filesystem (default, zero-cost self-hosting)
- S3Storage: S3-compatible object storage (enables distributed workers)

Both the web application and analysis worker import from this module.
The backend is selected via the STORAGE_BACKEND configuration variable.
"""

import abc
import hashlib
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

# Ensure SVG is always mapped correctly — some Linux systems omit it.
mimetypes.add_type('image/svg+xml', '.svg')
# Time-based media Content-Types — guarantee them so transcoded outputs and
# passed-through media files play inline in an HTML5 <video>/<audio> element and
# carry the right Content-Type as S3 object metadata, regardless of whether the
# host (e.g. a minimal Alpine worker) ships a rich /etc/mime.types.  Stock
# `mimetypes` is platform-dependent for several of these.
for _media_mime, _media_ext in (
    ('video/mp4', '.mp4'),    # transcoded video + browser-native MP4
    ('video/mp4', '.m4v'),
    ('audio/mp4', '.m4a'),    # transcoded sound-only audio
    ('video/webm', '.webm'),
    ('audio/ogg', '.ogg'),
    ('audio/ogg', '.oga'),
    ('video/ogg', '.ogv'),
    ('audio/ogg', '.opus'),
    ('audio/flac', '.flac'),
    ('audio/aac', '.aac'),
):
    mimetypes.add_type(_media_mime, _media_ext)
del _media_mime, _media_ext


# Garage stores object keys in LMDB, whose keys are limited to 511 bytes.
# Garage prefixes object keys with the 32-byte bucket id, leaving 479 bytes
# for the key itself: https://git.deuxfleurs.fr/Deuxfleurs/garage/issues/778
MAX_S3_KEY_BYTES = 479
COMPACTED_STORAGE_PATH_ROOT = '__arcology_longpaths__'


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """Return *value* truncated to at most *max_bytes* UTF-8 bytes."""
    if len(value.encode('utf-8')) <= max_bytes:
        return value
    out = []
    used = 0
    for ch in value:
        b = ch.encode('utf-8')
        if used + len(b) > max_bytes:
            break
        out.append(ch)
        used += len(b)
    return ''.join(out) or '_'


def compact_storage_relpath(relative_path: str, max_relative_path_bytes: int) -> str:
    """Return a deterministic compact storage path for an extracted file.

    The input path is the logical path inside the extraction tree.  Short paths
    are returned unchanged.  Over-budget paths are replaced with a stable
    hash-prefixed name so database/UI paths can retain the archive's original
    layout while object storage stays under its key length limit.
    """
    relative_path = str(relative_path).lstrip('/')
    if len(relative_path.encode('utf-8')) <= max_relative_path_bytes:
        return relative_path

    digest = hashlib.sha256(relative_path.encode('utf-8')).hexdigest()[:24]
    marker = f'{COMPACTED_STORAGE_PATH_ROOT}/{digest}_'
    marker_bytes = len(marker.encode('utf-8'))
    if max_relative_path_bytes <= marker_bytes:
        message = (
            f"Object key prefix leaves {max_relative_path_bytes} bytes for "
            f"extracted paths, less than compacted path overhead {marker_bytes}"
        )
        log.error(message)
        raise OSError(message)

    basename = relative_path.rsplit('/', 1)[-1] or '_'
    tail = _truncate_utf8(basename, max_relative_path_bytes - marker_bytes)
    compacted = marker + tail
    if len(compacted.encode('utf-8')) > max_relative_path_bytes:
        message = (
            f"Compacted extracted path is still over the "
            f"{max_relative_path_bytes}-byte budget: {relative_path}"
        )
        log.error(message)
        raise OSError(message)
    return compacted


def compact_storage_key(prefix: str, relative_path: str,
                        max_key_bytes: int = MAX_S3_KEY_BYTES) -> str:
    """Build an object key under *prefix*, compacting *relative_path* if needed."""
    prefix = prefix.rstrip('/') + '/'
    max_relative_path_bytes = max_key_bytes - len(prefix.encode('utf-8'))
    rel = compact_storage_relpath(relative_path, max_relative_path_bytes)
    return prefix + rel


def _validate_s3_key(key: str) -> None:
    key_bytes = len(key.encode('utf-8'))
    if key_bytes > MAX_S3_KEY_BYTES:
        message = (
            f"S3 object key is {key_bytes} bytes, exceeding the "
            f"{MAX_S3_KEY_BYTES}-byte limit: {key}"
        )
        log.error(message)
        raise OSError(message)


def _mime_for_key(key: str) -> str:
    """Return the MIME type for a storage key based on its file extension."""
    mime, _ = mimetypes.guess_type(key)
    return mime or 'application/octet-stream'


# Characters that must never appear raw in a Content-Disposition value:
# control chars (incl. CR/LF), double-quote and backslash.  A user-supplied
# original filename can legitimately contain '"' and — because the upload-time
# sanitiser deliberately preserves most characters — even CR/LF.  Whatever
# bytes land in ResponseContentDisposition are reproduced verbatim by S3 in the
# response header, so an unsanitised filename is a header-injection vector
# (CWE-113).  Neutralise them here.
_CD_UNSAFE = re.compile(r'[\x00-\x1f\x7f"\\]')


def _content_disposition_attachment(filename: str) -> str:
    """Build a safe ``Content-Disposition: attachment`` value for *filename*.

    Produces an ASCII ``filename="..."`` with all unsafe characters replaced,
    plus an RFC 5987 ``filename*=UTF-8''...`` parameter (percent-encoded, so it
    never contains raw control characters) that carries the original name with
    full fidelity for browsers that support it.  The result is guaranteed to
    contain no raw CR/LF, NUL, quote or backslash, so it cannot inject or split
    HTTP response headers when echoed back by the storage backend.
    """
    ascii_name = _CD_UNSAFE.sub('_', filename)
    ascii_name = ascii_name.encode('ascii', 'ignore').decode('ascii').strip()
    if not ascii_name:
        ascii_name = 'download'
    encoded = quote(filename, safe='')
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"

# botocore exception base classes — imported here so the module loads even
# when boto3 is absent (LocalStorage users never import these).
try:
    from botocore.exceptions import BotoCoreError
    from botocore.exceptions import ClientError as BotoClientError
except ImportError:
    BotoCoreError = BotoClientError = Exception  # type: ignore[misc,assignment]


class _GarageHeaderParsingFilter(logging.Filter):
    """Suppress urllib3 HeaderParsingError warnings from Garage and similar
    S3-compatible backends whose HTTP responses trigger Python's email parser
    defect detection.  The operations succeed correctly; the warning is purely
    cosmetic but generates a full traceback per uploaded object."""
    def filter(self, record: logging.LogRecord) -> bool:
        return 'Failed to parse headers' not in record.getMessage()

log = logging.getLogger(__name__)


class StorageBackend(abc.ABC):
    """Abstract interface for file storage."""

    @abc.abstractmethod
    def put(self, key: str, source_path: Path) -> None:
        """Upload a local file to storage at the given key."""

    @abc.abstractmethod
    def get(self, key: str, dest_path: Path) -> None:
        """Download a storage object to a local file path."""

    @abc.abstractmethod
    def open_read(self, key: str) -> BinaryIO:
        """Return a file-like object for reading the stored object."""

    def read_prefix(self, key: str, limit: int) -> bytes:
        """Read at most the first limit bytes of a stored object."""
        if limit <= 0:
            return b''
        with self.open_read(key) as stream:
            return stream.read(limit)

    @abc.abstractmethod
    def delete(self, key: str) -> None:
        """Delete a single object by key.  No error if it doesn't exist."""

    @abc.abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        """Delete all objects under a key prefix.  Returns count deleted."""

    @abc.abstractmethod
    def exists(self, key: str) -> bool:
        """Check if an object exists."""

    @abc.abstractmethod
    def list_prefix(self, prefix: str) -> list[str]:
        """List all object keys under a prefix."""

    @abc.abstractmethod
    def presigned_url(self, key: str, expires: int = 3600, filename: str | None = None) -> str | None:
        """Return a pre-signed download URL, or None if not supported."""

    @abc.abstractmethod
    def put_tree(self, prefix: str, local_dir: Path,
                 progress_callback: Callable[[int, int], None] | None = None,
                 relpath_mapper: Callable[[str], str] | None = None) -> int:
        """Upload an entire directory tree under a prefix.  Returns file count.

        ``progress_callback(done, total)`` is invoked as the upload proceeds so
        a long-running tree upload (a large extraction with many thousands of
        files) reports live progress instead of appearing frozen at the
        previous phase's status line.

        ``relpath_mapper`` can rewrite each file's path relative to
        ``local_dir`` before building the storage key.  Callers use this for
        object-store key compaction while preserving logical on-disk paths.
        """

    @abc.abstractmethod
    def get_tree(self, prefix: str, dest_dir: Path) -> int:
        """Download all objects under a prefix into a local directory.  Returns file count."""

    def storage_key(self, storage_directory: str, storage_path: str) -> str:
        """Build a storage key from a StorageDirectory value and a storage_path.

        E.g. storage_key('uploads', 'abc123.img') -> 'uploads/abc123.img'
        """
        return f"{storage_directory}/{storage_path}"

    def move(self, src_key: str, dst_key: str) -> None:
        """Move an object from ``src_key`` to ``dst_key`` (no-op if equal).

        Default is download->upload->delete via a temp file, so it works on any
        backend; subclasses override with a native, server-side move (filesystem
        rename, S3 CopyObject) to avoid streaming the bytes through the client.
        Overwrites the destination if it already exists.
        """
        if src_key == dst_key:
            return
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / 'obj'
            self.get(src_key, local)
            self.put(dst_key, local)
        self.delete(src_key)

    def disk_usage(self) -> dict | None:
        """Return filesystem capacity for the backing volume, or None.

        Backends that sit on a real filesystem return a dict with integer
        ``total``/``used``/``free`` byte counts and a ``kind`` discriminator.
        Object stores (S3) have no meaningful free-space figure and return
        ``None``; callers derive capacity for those from stored-byte sums and an
        optional configured quota instead.
        """
        return None


class LocalStorage(StorageBackend):
    """Local filesystem storage backend.

    Keys are mapped to filesystem paths:
      uploads/<name>  ->  {uploads_dir}/<name>
      outputs/<name>  ->  {outputs_dir}/<name>
    """

    def __init__(self, uploads_dir: Path, outputs_dir: Path):
        self.uploads_dir = Path(uploads_dir)
        self.outputs_dir = Path(outputs_dir)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        """Resolve a storage key to a local filesystem path.

        Raises ValueError if the key would escape the storage directory
        (e.g. via ``..`` traversal).
        """
        if key.startswith('uploads/'):
            root = self.uploads_dir
            rel = key[len('uploads/'):]
        elif key.startswith('outputs/'):
            root = self.outputs_dir
            rel = key[len('outputs/'):]
        else:
            raise ValueError(f"Invalid storage key (must start with 'uploads/' or 'outputs/'): {key!r}")
        resolved = (root / rel).resolve()
        if not str(resolved).startswith(str(root.resolve()) + os.sep) and resolved != root.resolve():
            raise ValueError(f"Path traversal detected in storage key: {key!r}")
        return resolved

    def put(self, key: str, source_path: Path) -> None:
        dest = self._resolve(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = Path(source_path)
        # No-op if source and dest are the same file
        if source.resolve() == dest.resolve():
            return
        shutil.copy2(source, dest)

    def get(self, key: str, dest_path: Path) -> None:
        source = self._resolve(key)
        dest = Path(dest_path)
        if source.resolve() == dest.resolve():
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)

    def open_read(self, key: str) -> BinaryIO:
        return open(self._resolve(key), 'rb')

    def move(self, src_key: str, dst_key: str) -> None:
        src = self._resolve(src_key)
        dst = self._resolve(dst_key)
        if src.resolve() == dst.resolve():
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dst)  # atomic within a filesystem
        except OSError:
            # Cross-device rename (uploads/ and outputs/ on separate mounts):
            # fall back to copy + delete.
            shutil.copy2(src, dst)
            src.unlink()

    def delete(self, key: str) -> None:
        path = self._resolve(key)
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def delete_prefix(self, prefix: str) -> int:
        path = self._resolve(prefix)
        if not path.exists():
            return 0
        if path.is_dir():
            count = sum(1 for _ in path.rglob('*') if _.is_file())
            shutil.rmtree(path)
            return count
        # Single file
        path.unlink()
        return 1

    def exists(self, key: str) -> bool:
        return self._resolve(key).exists()

    def list_prefix(self, prefix: str) -> list[str]:
        base = self._resolve(prefix)
        if not base.exists():
            return []
        if base.is_file():
            return [prefix]
        # Walk directory and return keys
        results = []
        # Determine which root we're under to reconstruct keys
        if prefix.startswith('uploads/'):
            root_dir = self.uploads_dir.resolve()
            root_prefix = 'uploads/'
        else:
            root_dir = self.outputs_dir.resolve()
            root_prefix = 'outputs/'
        for path in base.rglob('*'):
            if path.is_file():
                rel = path.resolve().relative_to(root_dir)
                results.append(root_prefix + str(rel))
        return results

    def presigned_url(self, key: str, expires: int = 3600, filename: str | None = None) -> str | None:
        # Local storage doesn't support pre-signed URLs
        return None

    def put_tree(self, prefix: str, local_dir: Path,
                 progress_callback: Callable[[int, int], None] | None = None,
                 relpath_mapper: Callable[[str], str] | None = None) -> int:
        dest = self._resolve(prefix)
        local_dir = Path(local_dir)
        if local_dir.resolve() == dest.resolve():
            count = sum(1 for _ in local_dir.rglob('*') if _.is_file())
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            if relpath_mapper is None:
                shutil.copytree(local_dir, dest)
                count = sum(1 for _ in dest.rglob('*') if _.is_file())
            else:
                count = 0
                for path in local_dir.rglob('*'):
                    if not path.is_file():
                        continue
                    rel = str(path.relative_to(local_dir))
                    mapped_rel = relpath_mapper(rel)
                    target = dest / mapped_rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
                    count += 1
        # Local copies are fast and effectively atomic; report a single
        # completion tick so callers driving a progress bar still see 100%.
        if progress_callback is not None and count:
            progress_callback(count, count)
        return count

    def get_tree(self, prefix: str, dest_dir: Path) -> int:
        source = self._resolve(prefix)
        dest_dir = Path(dest_dir)
        if not source.exists():
            return 0
        if source.resolve() == dest_dir.resolve():
            return sum(1 for _ in source.rglob('*') if _.is_file())
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, dest_dir, dirs_exist_ok=True)
        return sum(1 for _ in dest_dir.rglob('*') if _.is_file())

    def local_path(self, key: str) -> Path:
        """Return the local filesystem path for a key (LocalStorage only)."""
        return self._resolve(key)

    def disk_usage(self) -> dict | None:
        """Return total/used/free bytes for the backing filesystem(s).

        Uploads and outputs may live on different volumes.  When they share a
        filesystem a single ``statvfs`` describes both; when they differ, report
        the more-constrained volume (least free space) so a near-full outputs
        disk isn't masked behind a near-empty uploads disk.  Cheap enough to
        call per request behind the short-lived navbar cache.
        """
        uploads = shutil.disk_usage(self.uploads_dir)
        try:
            same_volume = (os.stat(self.uploads_dir).st_dev ==
                           os.stat(self.outputs_dir).st_dev)
        except OSError:
            same_volume = True
        if same_volume:
            usage = uploads
        else:
            outputs = shutil.disk_usage(self.outputs_dir)
            # The volume with the least free space is the binding constraint.
            usage = uploads if uploads.free <= outputs.free else outputs
        return {
            'kind': 'local',
            'total': usage.total,
            'used': usage.used,
            'free': usage.free,
        }


class S3Storage(StorageBackend):
    """S3-compatible object storage backend.

    Works with any S3-compatible service: AWS S3, Garage, SeaweedFS, etc.
    Keys map directly to S3 object keys within a single bucket.
    """

    def __init__(self, endpoint_url: str, bucket: str,
                 access_key: str, secret_key: str, region: str = 'us-east-1',
                 public_url: str | None = None, upload_concurrency: int = 8):
        import boto3
        from botocore.config import Config as BotoConfig

        self.bucket = bucket
        # request_checksum_calculation / response_checksum_validation:
        # botocore ≥1.35 added default SHA256 checksums on all S3 requests.
        # Many S3-compatible backends (Garage, MinIO older versions, etc.)
        # don't handle these extra headers correctly and respond with
        # FlexibleChecksumError.  Setting 'when_required' / 'when_supported'
        # restores the pre-1.35 behaviour: only send/validate checksums when
        # the operation explicitly requires them.
        # Older botocore (<1.35) doesn't recognise these keys, so fall back.
        try:
            _cfg = BotoConfig(
                signature_version='s3v4',
                request_checksum_calculation='when_required',
                response_checksum_validation='when_supported',
            )
        except TypeError:
            _cfg = BotoConfig(signature_version='s3v4')
        self._client = boto3.client(
            's3',
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=_cfg,
        )
        # Presigned URLs must be signed against the hostname the browser
        # will use.  When S3 runs inside Docker (e.g. Garage at
        # http://garage:3900), that internal hostname is unreachable from
        # the browser.  A separate client configured with the public URL
        # ensures the signature matches the host the browser sends.
        if public_url and public_url != endpoint_url:
            self._public_client = boto3.client(
                's3',
                endpoint_url=public_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=_cfg,
            )
        else:
            self._public_client = self._client
        # Number of objects to upload in parallel in put_tree().  A large
        # extraction can be tens of thousands of small files; uploading them
        # one at a time over the network is the dominant cost of a
        # FILE_EXTRACTION on S3 and makes the job look stuck after the file
        # listing has been registered.  boto3 clients are thread-safe, so a
        # bounded thread pool turns this into a parallel transfer.
        try:
            self._upload_concurrency = max(1, int(upload_concurrency))
        except (TypeError, ValueError):
            self._upload_concurrency = 8
        log.info(f"S3 storage: endpoint={endpoint_url} bucket={bucket}")

        # Garage (and some other S3-compatible backends) produce HTTP responses
        # that trigger urllib3's HeaderParsingError warning on every PUT.  The
        # uploads succeed; the warning is cosmetic but emits a full traceback
        # per object, drowning real errors.  Install a one-time log filter.
        _urllib3_pool_log = logging.getLogger('urllib3.connectionpool')
        if not any(isinstance(f, _GarageHeaderParsingFilter)
                   for f in _urllib3_pool_log.filters):
            _urllib3_pool_log.addFilter(_GarageHeaderParsingFilter())

    def put(self, key: str, source_path: Path) -> None:
        _validate_s3_key(key)
        try:
            self._client.upload_file(
                str(source_path), self.bucket, key,
                ExtraArgs={'ContentType': _mime_for_key(key)},
            )
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(f"S3 upload failed for '{key}': {exc}") from exc

    def get(self, key: str, dest_path: Path) -> None:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._client.download_file(self.bucket, key, str(dest))
        except BotoClientError as exc:
            code = exc.response.get('Error', {}).get('Code', '')
            if code in ('404', 'NoSuchKey'):
                raise FileNotFoundError(f"S3 object not found: '{key}'") from exc
            raise OSError(f"S3 download failed for '{key}': {exc}") from exc
        except BotoCoreError as exc:
            raise OSError(f"S3 download failed for '{key}': {exc}") from exc

    def open_read(self, key: str) -> BinaryIO:
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=key)
            # Wrap the streaming body in a SpooledTemporaryFile so callers
            # get a seekable file-like object.
            spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)  # noqa: SIM115 - returned to the caller, who owns closing it
            for chunk in resp['Body'].iter_chunks(8192):
                spool.write(chunk)
            spool.seek(0)
            return spool
        except BotoClientError as exc:
            code = exc.response.get('Error', {}).get('Code', '')
            if code in ('404', 'NoSuchKey'):
                raise FileNotFoundError(f"S3 object not found: '{key}'") from exc
            raise OSError(f"S3 read failed for '{key}': {exc}") from exc
        except BotoCoreError as exc:
            raise OSError(f"S3 read failed for '{key}': {exc}") from exc

    def read_prefix(self, key: str, limit: int) -> bytes:
        if limit <= 0:
            return b''
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key, Range=f'bytes=0-{limit - 1}')
            with closing(response['Body']) as stream:
                return stream.read(limit)
        except BotoClientError as exc:
            code = exc.response.get('Error', {}).get('Code', '')
            if code in ('416', 'InvalidRange'):
                return b''
            if code in ('404', 'NoSuchKey'):
                raise FileNotFoundError(f"S3 object not found: '{key}'") from exc
            raise OSError(f"S3 read failed for '{key}': {exc}") from exc
        except BotoCoreError as exc:
            raise OSError(f"S3 read failed for '{key}': {exc}") from exc

    def move(self, src_key: str, dst_key: str) -> None:
        if src_key == dst_key:
            return
        _validate_s3_key(dst_key)
        try:
            # Server-side copy; MetadataDirective=REPLACE so the destination's
            # Content-Type is (re)derived from its key, not copied from source
            # (an output renamed to a new extension must render inline).
            self._client.copy_object(
                Bucket=self.bucket,
                CopySource={'Bucket': self.bucket, 'Key': src_key},
                Key=dst_key,
                ContentType=_mime_for_key(dst_key),
                MetadataDirective='REPLACE',
            )
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(
                f"S3 move failed for '{src_key}' -> '{dst_key}': {exc}") from exc
        self.delete(src_key)

    def delete(self, key: str) -> None:
        # S3 delete is idempotent — no error if key doesn't exist
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(f"S3 delete failed for '{key}': {exc}") from exc

    def delete_prefix(self, prefix: str) -> int:
        keys = self.list_prefix(prefix)
        if not keys:
            return 0
        # Delete in batches of 1000 (S3 limit)
        deleted = 0
        try:
            for i in range(0, len(keys), 1000):
                batch = keys[i:i + 1000]
                self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={'Objects': [{'Key': k} for k in batch], 'Quiet': True}
                )
                deleted += len(batch)
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(f"S3 delete_prefix failed for '{prefix}': {exc}") from exc
        return deleted

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as e:
            if e.response['Error']['Code'] in ('404', 'NoSuchKey'):
                return False
            raise

    def list_prefix(self, prefix: str) -> list[str]:
        keys = []
        paginator = self._client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get('Contents', []):
                keys.append(obj['Key'])
        return keys

    def presigned_url(self, key: str, expires: int = 3600, filename: str | None = None) -> str | None:
        params = {
            'Bucket': self.bucket,
            'Key': key,
            'ResponseContentType': _mime_for_key(key),
        }
        if filename:
            params['ResponseContentDisposition'] = _content_disposition_attachment(filename)
        return self._public_client.generate_presigned_url(
            'get_object',
            Params=params,
            ExpiresIn=expires,
        )

    def put_tree(self, prefix: str, local_dir: Path,
                 progress_callback: Callable[[int, int], None] | None = None,
                 relpath_mapper: Callable[[str], str] | None = None) -> int:
        local_dir = Path(local_dir)
        prefix = prefix.rstrip('/') + '/'
        files = []
        for path in local_dir.rglob('*'):
            if not path.is_file():
                continue
            rel = str(path.relative_to(local_dir))
            mapped_rel = relpath_mapper(rel) if relpath_mapper is not None else rel
            key = prefix + mapped_rel
            _validate_s3_key(key)
            files.append((path, key))
        total = len(files)
        if not total:
            return 0

        def _upload(path: Path, key: str) -> None:
            self._client.upload_file(
                str(path), self.bucket, key,
                ExtraArgs={'ContentType': _mime_for_key(key)},
            )

        count = 0
        try:
            if self._upload_concurrency <= 1 or total == 1:
                for path, key in files:
                    _upload(path, key)
                    count += 1
                    if progress_callback is not None:
                        progress_callback(count, total)
            else:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                workers = min(self._upload_concurrency, total)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_upload, p, k) for p, k in files]
                    for fut in as_completed(futures):
                        fut.result()  # re-raise any upload error
                        count += 1
                        if progress_callback is not None:
                            progress_callback(count, total)
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(f"S3 put_tree failed for prefix '{prefix}': {exc}") from exc
        return count

    def get_tree(self, prefix: str, dest_dir: Path) -> int:
        dest_dir = Path(dest_dir)
        prefix = prefix.rstrip('/') + '/'
        keys = self.list_prefix(prefix)
        count = 0
        try:
            for key in keys:
                rel = key[len(prefix):]
                if not rel:
                    continue
                dest = dest_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._client.download_file(self.bucket, key, str(dest))
                count += 1
        except (BotoCoreError, BotoClientError) as exc:
            raise OSError(f"S3 get_tree failed for prefix '{prefix}': {exc}") from exc
        return count


def create_storage(config: dict) -> StorageBackend:
    """Create a storage backend from configuration.

    Args:
        config: Dict with at least STORAGE_BACKEND key.
            For 'local': UPLOAD_FOLDER and OUTPUT_FOLDER (or defaults).
            For 's3': S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY, S3_SECRET_KEY,
                       and optionally S3_REGION.

    Returns:
        Configured StorageBackend instance.
    """
    backend = config.get('STORAGE_BACKEND', 'local').lower()

    if backend == 's3':
        endpoint = config.get('S3_ENDPOINT_URL')
        bucket = config.get('S3_BUCKET', 'arcology')
        access_key = config.get('S3_ACCESS_KEY')
        secret_key = config.get('S3_SECRET_KEY')
        region = config.get('S3_REGION', 'us-east-1')
        public_url = config.get('S3_PUBLIC_URL')
        upload_concurrency = config.get('S3_UPLOAD_CONCURRENCY', 8)

        if not all([endpoint, access_key, secret_key]):
            raise RuntimeError(
                "S3 storage requires S3_ENDPOINT_URL, S3_ACCESS_KEY, and S3_SECRET_KEY"
            )

        return S3Storage(
            endpoint_url=endpoint,
            bucket=bucket,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            public_url=public_url,
            upload_concurrency=upload_concurrency,
        )

    if backend != 'local':
        raise ValueError(
            f"Invalid STORAGE_BACKEND: {backend!r}. Must be 'local' or 's3'."
        )

    uploads = Path(config.get('UPLOAD_FOLDER', 'uploads'))
    outputs = Path(config.get('OUTPUT_FOLDER', 'outputs'))
    return LocalStorage(uploads_dir=uploads, outputs_dir=outputs)

# vim: ts=4 sw=4 et
