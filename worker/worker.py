#!/usr/bin/env python3
"""
Arcology Analysis Worker

Runs inside a Docker container with analysis tools installed.
Polls the Arcology API for pending jobs and processes them.

Tools required in container:
- imgviz (Fluxfox) - flux visualisation
- hxcfe (HxC Floppy Emulator) - flux conversion and visualisation
- gw (Greaseweazle) - sector image conversion
- acornfsextract - Acorn DFS/ADFS/AFS filesystem extraction
- 7z - DOS/ISO file extraction
- zstd, gzip, bzip2 - decompression

This script is the entry point. The actual implementation is in the
arcworker package which provides a modular, maintainable structure.
"""

import os as _os
import sys as _sys

# Ensure the repo root (parent of this file's directory) is on sys.path so
# that 'arcology_shared' is importable when running the worker outside Docker.
_repo_root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _repo_root not in _sys.path:
    _sys.path.insert(0, _repo_root)
del _os, _sys, _repo_root

# Suppress spurious urllib3 header-parsing warnings from S3/Garage responses.
# The underlying requests succeed; urllib3's assert_header_parsing() is
# overly strict about HTTP responses that parse correctly in practice.
import logging as _logging

_logging.getLogger('urllib3.connection').setLevel(_logging.ERROR)
del _logging

from arcworker import ARCOLOGY_API, OUTPUT_DIR, UPLOAD_DIR, WORKER_ANALYSIS_TYPES, WORKER_API_KEY, AnalysisWorker
from arcworker.config import configure_logging, validate_config
from arcworker.tools.process import check_sandbox


def main():
    configure_logging()
    validate_config()
    check_sandbox()
    worker = AnalysisWorker(
        api_url=ARCOLOGY_API,
        upload_dir=UPLOAD_DIR,
        output_dir=OUTPUT_DIR,
        api_key=WORKER_API_KEY,
        analysis_types=WORKER_ANALYSIS_TYPES or None,
    )
    worker.run()


if __name__ == '__main__':
    main()

# vim: ts=4 sw=4 et
