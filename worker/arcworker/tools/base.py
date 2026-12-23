"""
Base utilities for running external tools.
"""

import contextlib
import hashlib
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import BinaryIO, TypedDict
from ..config import TOOL_TIMEOUT, log
from ..exceptions import JobCancelledException
from ..utils.text import TEXT_PROBE_LIMIT, detect_text_encoding, sanitize_filename
from .process import sandboxed_process

# Upper bound on how many bytes any single helper will pull into RAM at once.
# Disc images are gigabytes; the parsers that legitimately read a whole file
# (sprites, RISC OS modules, IMD floppies, text) all operate on inherently small
# files, so this cap turns an unexpectedly huge input (corrupt metadata, a
# hostile upload, a misdetected type) into a clean error instead of an OOM/DoS.
# 256 MiB is far above any legitimate such file yet well under a worker's budget.
MAX_INMEM_BYTES = 256 * 1024 * 1024


class FileTooLargeError(OSError):
    """A file exceeds the in-memory read cap (MAX_INMEM_BYTES).

    Subclasses OSError so the existing ``except OSError`` handlers in the
    small-file parsers treat an over-cap file like any other unreadable file
    (skip / error result) rather than crashing.
    """

# Module-level cancellation event.  Set by the monitoring thread in AnalysisWorker
# when it detects that the current job has been deleted or is no longer running.
# Cleared at the start of each job so stale signals don't carry over.
# Safe as module-level state because each worker *process* handles one job at a time.
_cancel_event = threading.Event()


def set_cancel_event() -> None:
    """Signal that the current job should be aborted."""
    _cancel_event.set()


def clear_cancel_event() -> None:
    """Reset the cancel signal before starting a new job."""
    _cancel_event.clear()


def is_cancelled() -> bool:
    """True if cancellation has been requested for the current job."""
    return _cancel_event.is_set()


def run_tool(cmd: list[str], timeout: int | None = None, cwd: str | None = None,
             *, write_dirs: tuple[Path, ...], stdout_file: BinaryIO | None = None,
             stderr_file: BinaryIO | None = None) -> subprocess.CompletedProcess:
    """
    Run a tool command with logging.

    Args:
        cmd: Command and arguments to run
        timeout: Maximum execution time in seconds
        cwd: Working directory for the command (optional)
        write_dirs: Explicit writable output directories; () for stdout-only tools.
        stdout_file, stderr_file: Optional files for output streams instead of in-memory capture.

    Returns:
        CompletedProcess with stdout, stderr, and returncode

    Raises:
        JobCancelledException: If the job was cancelled while the tool was running.
        subprocess.TimeoutExpired: If the tool exceeded the timeout.
    """
    if timeout is None:
        timeout = TOOL_TIMEOUT
    log.debug(f"Running: {' '.join(cmd)}" + (f" (cwd={cwd})" if cwd else ""))

    # Check before spawning the process so we don't start work we'll immediately cancel.
    if _cancel_event.is_set():
        raise JobCancelledException(f"Job cancelled before subprocess started: {' '.join(cmd)}")

    output_options = {}
    if stdout_file is not None:
        output_options['stdout_file'] = stdout_file
    if stderr_file is not None:
        output_options['stderr_file'] = stderr_file
    with sandboxed_process(cmd, write_dirs=write_dirs, cwd=cwd, **output_options) as proc:
        deadline = time.monotonic() + timeout
        while True:
            if _cancel_event.is_set():
                raise JobCancelledException(
                    f"Job cancelled while running: {' '.join(cmd)}"
                )
            try:
                stdout, stderr = proc.communicate(timeout=1.0)
                break  # process finished normally
            except subprocess.TimeoutExpired:
                # This 1-second tick timeout is an implementation detail; only
                # surface a TimeoutExpired once the real wall-clock deadline passes.
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout) from None
                # Still within wall-clock limit — loop and re-check cancel.

    result = subprocess.CompletedProcess(cmd, proc.returncode, stdout or b'', stderr or b'')
    if result.returncode != 0 and stderr_file is None:
        log.warning(f"Tool returned {result.returncode}: {result.stderr.decode(errors='replace')[:500]}")
    return result


def get_process_output(result: subprocess.CompletedProcess, cmd: list[str],
                       duration: float | None = None, max_output_len: int = 50000) -> dict:
    """
    Extract process output information from a CompletedProcess for storage.

    Args:
        result: The CompletedProcess object from subprocess.run()
        cmd: The command that was executed
        duration: Execution time in seconds (optional)
        max_output_len: Maximum length to store for stdout/stderr (default 50KB)

    Returns:
        Dict containing command, returncode, stdout, stderr, and duration
    """
    stdout = result.stdout.decode(errors='replace')
    stderr = result.stderr.decode(errors='replace')

    # Sanitize the command string: paths containing raw Latin-1 bytes (e.g.
    # Acorn hard space 0xA0) are represented in Python as surrogate-escaped
    # characters (\udca0).  These cannot be UTF-8 encoded and would cause
    # UnicodeEncodeError when the stored JSON is later rendered in the web UI.
    # Convert them to their Unicode equivalents (e.g. U+00A0) for safe storage.
    command_str = sanitize_filename(' '.join(cmd))

    # Truncate if too long (keep first and last portions)
    if len(stdout) > max_output_len:
        half = max_output_len // 2
        stdout = stdout[:half] + f"\n\n... [truncated {len(stdout) - max_output_len} bytes] ...\n\n" + stdout[-half:]
    if len(stderr) > max_output_len:
        half = max_output_len // 2
        stderr = stderr[:half] + f"\n\n... [truncated {len(stderr) - max_output_len} bytes] ...\n\n" + stderr[-half:]

    output = {
        'command': command_str,
        'returncode': result.returncode,
        'stdout': stdout,
        'stderr': stderr,
    }

    if duration is not None:
        output['duration_seconds'] = round(duration, 2)

    return output


def run_tool_with_output(cmd: list[str], timeout: int | None = None, cwd: str | None = None,
                         *, write_dirs: tuple[Path, ...]) -> tuple[subprocess.CompletedProcess, dict]:
    """
    Run a tool command and return both the result and structured output info.

    This is a convenience wrapper that combines run_tool() with get_process_output()
    and also tracks execution time.

    Args:
        cmd: Command and arguments to run
        timeout: Maximum execution time in seconds
        cwd: Working directory for the command (optional)
        write_dirs: Explicit writable output directories; () for stdout-only tools.

    Returns:
        Tuple of (CompletedProcess, process_output_dict)
    """
    start_time = time.time()
    result = run_tool(cmd, timeout, cwd=cwd, write_dirs=write_dirs)
    duration = time.time() - start_time

    output = get_process_output(result, cmd, duration)
    return result, output


class ToolResult(TypedDict, total=False):
    """Shape of every tool-wrapper result dict in the worker.

    ``success`` and ``tool`` are always present (see :func:`tool_result`,
    which is the only sanctioned way to build one).  The optional keys are
    included when relevant:

    - ``error``: failure message (failures only)
    - ``process_output``: structured subprocess output
    - ``output_path`` / ``output_dir``: produced file or tree
    - ``output_type``: ArtefactType value of a produced file
    - ``summary``: one-line human-readable outcome
    - ``file_count``: number of files an extractor produced
    - plus tool-specific extras (``inf_metadata``, ``archive_comment``,
      ``format``, ``warnings``, ``exception_trace``, ...)
    """
    success: bool
    tool: str
    error: str
    process_output: dict | str
    output_path: str
    output_dir: str
    output_type: str
    summary: str
    file_count: int


def tool_result(
    success: bool,
    *,
    tool: str,
    error: str | None = None,
    process_output: dict | str | None = None,
    **extra,
) -> ToolResult:
    """
    Build a standard tool-wrapper result dict.

    Every tool wrapper in the worker returns a dict with at least ``success``
    and ``tool`` keys. Optional fields (``error`` on failure, ``process_output``
    from :func:`run_tool_with_output`, and any tool-specific extras such as
    ``output_path``, ``output_type``, ``summary``, ``file_count``) are included
    when provided.

    Args:
        success: True on success, False on failure.
        tool: Name of the tool that produced this result.
        error: Error message (only relevant when success=False).
        process_output: Structured subprocess output dict from
            :func:`get_process_output`, or a plain string.
        **extra: Any additional caller-specific keys.
    """
    result: ToolResult = {'success': success, 'tool': tool}
    if error is not None:
        result['error'] = error
    if process_output is not None:
        result['process_output'] = process_output
    result.update(extra)
    return result


def run_and_build_result(
    cmd: list[str],
    *,
    tool: str,
    output_path: Path,
    summary: str,
    timeout: int | None = None,
    cwd: str | None = None,
    stderr_truncate: int = 1000,
    **extras,
) -> dict:
    """
    Run a subprocess and build a standard success/failure result dict.

    Captures the "returncode == 0 AND output file exists" idiom used across
    flux.py, extraction.py and partition.py. On success, returns a result dict
    with ``output_path``, ``summary``, ``process_output`` and any additional
    ``**extras`` (e.g. ``output_type``, ``gw_format``). On failure, returns a
    result dict with ``error`` (truncated stderr) and the same extras.

    Args:
        cmd: Command list to execute.
        tool: Tool name for the result dict.
        output_path: Required output file; its existence is part of the
            success check.
        summary: Human-readable summary (included on success only).
        timeout: Subprocess timeout in seconds.
        cwd: Working directory.
        stderr_truncate: Characters of stderr to include in the error message.
        **extras: Additional keys included in both success and failure result
            dicts (e.g. ``output_type``, ``gw_format``, ``heads``).
    """
    result, process_output = run_tool_with_output(cmd, timeout=timeout, cwd=cwd, write_dirs=(output_path.parent,))

    if result.returncode == 0 and output_path.exists():
        return tool_result(
            True,
            tool=tool,
            output_path=str(output_path),
            summary=summary,
            process_output=process_output,
            **extras,
        )

    return tool_result(
        False,
        tool=tool,
        error=result.stderr.decode(errors='replace')[:stderr_truncate],
        process_output=process_output,
        **extras,
    )


def exception_result(
    tool: str,
    error_prefix: str,
    *,
    process_output: dict | None = None,
    trace_truncate: int = 2000,
    **extra,
) -> dict:
    """
    Build a failure result dict from inside an ``except`` clause.

    Captures the current exception and its traceback, producing the same
    shape as :func:`tool_result` plus an ``exception_trace`` key. Use this
    for the catch-all ``except Exception`` blocks in tool wrappers where
    the error message is "{prefix}: {exception}" and the traceback should
    be preserved for later diagnosis.

    Args:
        tool: Tool name for the result dict.
        error_prefix: Human-readable prefix for the error message.
        process_output: Subprocess output captured before the exception
            (may be ``None`` if the exception fired before the subprocess ran).
        trace_truncate: Maximum characters of traceback to retain.
        **extra: Additional keys to include in the result dict.
    """
    exc = sys.exc_info()[1]
    return tool_result(
        False,
        tool=tool,
        error=f'{error_prefix}: {exc}',
        process_output=process_output,
        exception_trace=traceback.format_exc()[:trace_truncate],
        **extra,
    )


def compute_file_hash(filepath: Path) -> tuple[str, str, int]:
    """
    Compute the ``(md5, sha256, file_size)`` dedup identity for a file.

    This is what the blob/dedup paths need — content is keyed on
    ``(file_size, sha256)``.  When the full digest set (incl. SHA-1) must be
    recorded on the artefact, use :func:`compute_file_hash_full`.
    """
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    size = 0

    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            md5.update(chunk)
            sha256.update(chunk)
            size += len(chunk)

    return md5.hexdigest(), sha256.hexdigest(), size


def compute_file_hash_full(filepath: Path) -> tuple[str, str, str, int]:
    """
    Compute ``(md5, sha1, sha256, file_size)`` in a single streaming pass.

    The full digest set recorded on an artefact by CHECKSUM_COMPUTE.  SHA-1 is
    always computed — it is part of the artefact's stored hashes, not optional.
    """
    hashes, _ = compute_file_hashes_and_text(filepath, probe_text=False)
    return hashes


def compute_file_hashes_and_text(
    filepath: Path, *, probe_text: bool = True,
) -> tuple[tuple[str, str, str, int], str | None]:
    """Hash a file and optionally identify its text encoding in the same pass."""
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    sha256 = hashlib.sha256()
    size = 0
    text_bytes = bytearray() if probe_text else None

    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            md5.update(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
            size += len(chunk)
            if text_bytes is not None:
                if size <= TEXT_PROBE_LIMIT:
                    text_bytes.extend(chunk)
                else:
                    text_bytes = None

    encoding = detect_text_encoding(text_bytes) if text_bytes is not None else None
    return (md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest(), size), encoding


def read_file_capped(path: Path, max_bytes: int = MAX_INMEM_BYTES) -> bytes:
    """Read an entire file into memory, refusing inputs larger than *max_bytes*.

    Use for the small-file parsers (sprite, RISC OS module, IMD, text) that must
    materialise the whole file but whose formats are inherently small.  An
    unexpectedly huge file (corrupt header, hostile upload, type misdetection)
    would otherwise OOM the worker; instead this raises :class:`FileTooLargeError`
    (an OSError) which their existing error handling already covers.
    """
    size = os.stat(path).st_size
    if size > max_bytes:
        raise FileTooLargeError(
            f"Refusing to read {path} into memory: {size} bytes exceeds the "
            f"{max_bytes}-byte cap"
        )
    with open(path, 'rb') as f:
        return f.read()


@contextlib.contextmanager
def open_sector_reader(path: Path):
    """Open *path* and yield a :class:`SectorReader` over it.

    Random read-only access to a (potentially multi-GB) file via seek/read,
    without mmapping it or loading it into RAM.  Use for disc images whose
    parsers index/slice the buffer at scattered offsets but only ever touch a
    handful of sectors (e.g. the ARMlock FileCore-chain probe).
    """
    with open(path, 'rb') as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(0)
        yield SectorReader(f, size)


class SectorReader:
    """Read-only random-access view over an open file using seek/read.

    Supports ``len()``, integer indexing (``buf[i]`` -> int) and slice indexing
    (``buf[a:b]`` -> bytes), reading only the requested range from disk.  This
    lets buffer-oriented parsers address a huge file with a few sector-sized
    reads instead of holding the whole thing in memory.

    Single-threaded use only: it seeks a shared file handle, so concurrent
    access would interleave seeks.  ``struct.unpack_from`` does NOT accept a
    SectorReader (no buffer protocol) — slice first, then unpack the bytes.
    """

    __slots__ = ('_f', '_size')

    def __init__(self, f, size: int):
        self._f = f
        self._size = size

    def __len__(self) -> int:
        return self._size

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(self._size)
            if start >= stop:
                return b''
            self._f.seek(start)
            data = self._f.read(stop - start)
            return data if step == 1 else data[::step]
        if key < 0:
            key += self._size
        if not 0 <= key < self._size:
            raise IndexError('SectorReader index out of range')
        self._f.seek(key)
        return self._f.read(1)[0]

# vim: ts=4 sw=4 et
