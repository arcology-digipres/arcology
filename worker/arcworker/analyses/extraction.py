"""
File / archive extraction analysis handlers.

Covers FILE_EXTRACTION (disc/sector image → file tree) and ARCHIVE_EXTRACT
(extract a detected archive — at top level or nested).  Archive *detection* is
folded into registration here too: ``detect_and_queue_archives`` marks archives
and queues their extraction inline once files have DB ids.
"""

import json
import shutil
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from arcology_shared.archive_formats import ArchiveType, get_archive_info
from arcology_shared.artefact_types import COMPRESSED_RAW_SECTOR_BY_SUFFIX
from arcology_shared.bundle import BUNDLE_MARKER, is_sidecar_name
from arcology_shared.content_categories import (
    ContentCategory,
    present_content_categories,
)
from arcology_shared.enums import COMPRESSED_RAW_SECTOR_TYPES, AnalysisType, ArtefactType
from arcology_shared.hints import HintKey
from ..config import MAX_ARCHIVE_DEPTH, log
from ..tools import (
    decompress_single_file,
    enumerate_extracted_files,
    extract_7z,
    extract_acorn,
    extract_arj,
    extract_cpio,
    extract_dos_7z,
    extract_lha,
    extract_rar,
    extract_riscosarc,
    extract_tar,
    extract_tbafs,
    extract_xfiles,
    extract_zip,
    extract_zip_riscos,
    extract_zoo,
    has_riscos_zip_metadata,
    list_zip_member_names,
    parse_iso_riscos_filetypes,
    read_fat_volume_label,
    read_zip_comment,
)
from ..tools.acorn import acorn_volume_format
from ..tools.cpio_extract import sniff_cpio
from ..tools.extraction import convert_fcfs_to_raw
from ..tools.filesystems import Candidate, EvidenceLevel, identify_filesystem, resolve
from ..tools.iso9660 import parse_iso9660_pvd
from ..tools.sysv import extract_sysv
from ..tools.ufs import extract_ufs
from ._common import analysis_handler, find_extraction_path, resolve_extraction_file


def _resolve_ddrescue_map(worker, artefact: dict, work_dir: Path) -> Path | None:
    """Find a bundled ddrescue mapfile sidecar for this artefact's image."""
    try:
        sidecars = worker.api.get_sidecars(artefact['uuid'])
    except Exception as exc:
        log.warning(f"Could not query sidecars for {artefact.get('uuid')}: {exc}")
        return None
    if not isinstance(sidecars, list):
        return None
    for sidecar in sidecars:
        if not isinstance(sidecar, dict):
            continue
        name = str(sidecar.get('original_filename') or sidecar.get('label') or '')
        if not name.lower().endswith(('.map', '.ddrescue', '.mapfile')):
            continue
        try:
            return worker.get_sidecar_path(sidecar, work_dir)
        except Exception as exc:
            log.warning(f"Could not fetch ddrescue map sidecar {name}: {exc}")
            continue
    return None


def _register_acorn_volumes(worker, analysis_id, artefact, result, extract_dir,
                            partition_index, started_at, build_details):
    """Keep file paths and follow-ups scoped to each logical volume."""
    total = 0
    summaries = []
    volume_details = []
    for offset, volume in enumerate(result['volumes']):
        root = Path(volume['output_dir'])
        fs_type, description = acorn_volume_format(volume)
        files = enumerate_extracted_files(
            root, acorn=True, inf_metadata=volume['inf_metadata'],
            extraction_started_at=started_at,
            progress_callback=lambda done, count: worker.progress.start(
                total=count, label='Hashing extracted files').update(done),
        )
        # Upload removes this local tree in S3 mode, so enumerate first.
        # Scope the upload to the same volume root used by downloads and
        # follow-ups: long-key compaction hashes paths relative to this root.
        worker._upload_extraction_tree(root)
        partition, path_to_id = worker.api.register_file_listing(
            artefact['uuid'], files, fs_type,
            label=volume.get('disc_name') or volume['partition'],
            container_format=description, partition_index=partition_index + offset,
            progress_callback=lambda posted, count: worker.progress.start(
                total=count, label='Registering files').update(posted),
        )
        if not partition:
            worker.fail_analysis(analysis_id, 'Could not register Acorn volume',
                                 tool_name='acornfsextract', details=build_details())
            return
        relative = worker._relative_output_path(root)
        detect_and_queue_archives(worker, artefact['uuid'], files, path_to_id,
                                  partition['uuid'], extraction_path=relative)
        worker.queue_partition_follow_ups(
            artefact['uuid'], partition['uuid'], extraction_path=relative,
            categories=present_content_categories(files),
        )
        file_count = sum(not f.get('is_directory') for f in files)
        total += file_count
        summaries.append(f"{volume['partition']}: {file_count} files")
        volume_details.append({
            **{k: v for k, v in volume.items() if k not in ('inf_metadata', 'output_dir')},
            'partition_uuid': partition['uuid'],
            'output_subdir': root.relative_to(extract_dir).as_posix(),
        })
    worker.complete_analysis(
        analysis_id, tool_name='acornfsextract',
        output_path=worker._relative_output_path(extract_dir),
        summary=f"Extracted {total} files ({'; '.join(summaries)})",
        details=build_details({'volumes': volume_details}),
    )


def _apply_pling_renames(extract_dir: Path, rename_map: dict[str, str]) -> None:
    """
    Rename ISO 9660 pling-mapped entries in the extraction directory so that
    physical filenames match the pling-corrected DB paths.

    ISO 9660 forbids '!' so Acorn mastering tools store application
    directories (and occasionally files) as '_NAME'.  This function renames
    them to '!NAME' so that subsequent lookups (module parser, archive
    extraction, FORMAT_CONVERT) can find files using their DB paths directly.

    ``rename_map`` maps lowercase raw ISO 9660 paths to pling-corrected
    display paths (e.g. ``'_arcfs/arcfs'`` → ``'!ARCFS/ARCFS'``).
    The function derives the set of unique directory renames from these
    entries and applies them shallowest-first so that parent renames happen
    before any child entries are processed.
    """
    # Collect directory renames: src_rel → dst_rel.
    # For each file path in rename_map, walk the components and identify
    # every component where '_' was replaced with '!' (a pling entry).
    dir_renames: dict[str, str] = {}

    for _raw_lower, display_path in rename_map.items():
        display_parts = display_path.split('/')
        for i, dp in enumerate(display_parts[:-1]):  # skip the filename itself
            if not dp.startswith('!'):
                continue
            # This directory component has a pling.  Reconstruct its on-disk
            # name: '_' + everything after '!' in the display name.  ISO 9660
            # directory names are uppercase and the display name preserves that
            # case, so '_' + dp[1:] gives the exact on-disk name.
            raw_component = '_' + dp[1:]
            # Build the src path using the already-pling-corrected parent
            # components (since we process shallowest first, parents are renamed
            # before we need to reference them in deeper entries).
            src_rel = '/'.join(display_parts[:i] + [raw_component])
            dst_rel = '/'.join(display_parts[:i + 1])
            dir_renames[src_rel] = dst_rel

    # Also handle pling on the filename itself (unusual but possible).
    for _raw_lower, display_path in rename_map.items():
        display_parts = display_path.split('/')
        fname = display_parts[-1]
        if fname.startswith('!'):
            raw_fname = '_' + fname[1:]
            src_rel = '/'.join(display_parts[:-1] + [raw_fname])
            dst_rel = display_path
            dir_renames[src_rel] = dst_rel

    # Sort by depth (shallowest first) so parent renames precede child renames.
    for src_rel, dst_rel in sorted(dir_renames.items(), key=lambda x: x[0].count('/')):
        src = extract_dir / src_rel
        dst = extract_dir / dst_rel
        if src.exists() and not dst.exists():
            try:
                src.rename(dst)
                log.debug(f"Pling rename: {src_rel!r} → {dst_rel!r}")
            except OSError as e:
                log.warning(f"Could not pling-rename {src_rel!r} to {dst_rel!r}: {e}")


# Extracted files with these extensions are promoted to derived artefacts
# so they get their own analysis pipeline (e.g. an ISO inside a ZIP gets
# FILE_EXTRACTION queued automatically).  Keep in sync with EXTENSION_MAP
# in arcology_shared/artefact_types.py.  Bound to AnalysisWorker as a class
# attribute so handler bodies can reference self._PROMOTABLE_EXTENSIONS.
_PROMOTABLE_EXTENSIONS = {
    '.scp': ArtefactType.SCP,
    '.dfi': ArtefactType.DFI,
    '.a2r': ArtefactType.A2R,
    '.imd': ArtefactType.IMD,
    '.hfe': ArtefactType.HFE,
    '.adf': ArtefactType.RAW_SECTOR,
    '.img': ArtefactType.RAW_SECTOR,
    '.ima': ArtefactType.RAW_SECTOR,
    '.dsk': ArtefactType.RAW_SECTOR,
    '.dd':  ArtefactType.RAW_SECTOR,
    '.iso': ArtefactType.ISO,
}

# Raw-sector base extensions eligible for the compressed-image promotion above.
_RAW_SECTOR_PROMOTABLE = frozenset(
    ext for ext, atype in _PROMOTABLE_EXTENSIONS.items()
    if atype == ArtefactType.RAW_SECTOR
)


def _promotable_artefact_type(filename: str):
    """Resolve an extracted file's name to a promotable ArtefactType, or None.

    Compound compressed disk-image names (``drive.dd.zst``, ``disk.img.gz`` …)
    map to the matching compressed raw-sector type so they are decompressed and
    analysed like a directly-uploaded compressed image.  A compressor suffix on
    anything that is not a raw-sector image (``notes.txt.gz``, ``data.tar.gz``)
    is ignored.  Plain extensions fall back to ``_PROMOTABLE_EXTENSIONS``.
    """
    p = Path(filename.lower())
    compressor_type = COMPRESSED_RAW_SECTOR_BY_SUFFIX.get(p.suffix)
    if compressor_type is not None:
        if Path(p.stem).suffix in _RAW_SECTOR_PROMOTABLE:
            return compressor_type
        return None
    return _PROMOTABLE_EXTENSIONS.get(p.suffix)


def _is_compressed_disk_image(filename: str) -> bool:
    """True for a compressed raw-sector image (``drive.dd.zst``, ``disk.img.gz``).

    These are promoted to a disk-image artefact and decompressed transiently
    during their own analysis, so archive detection must NOT also treat them as
    a generic single-file compressor — doing so would extract a full,
    uncompressed copy of the image into storage.
    """
    return _promotable_artefact_type(filename) in COMPRESSED_RAW_SECTOR_TYPES


def _image_base_name(filename: str) -> str:
    """Base name of a (compressed) disk image: ``drive.dd.zst`` → ``drive``."""
    p = Path(filename.lower())
    if p.suffix in COMPRESSED_RAW_SECTOR_BY_SUFFIX:
        p = Path(p.stem)
    return p.stem


def _disk_image_bundle_member(zip_path: Path) -> str | None:
    """Return the disk-image member if *zip_path* is an Arcology bundle, else None.

    The (destructive) bundle transform replaces the uploaded artefact's bytes and
    drops the zip, so it only fires when the CLI-written archive-comment marker is
    present — a zip the user did not explicitly mark is never transformed, even if
    its shape happens to match.  Checking the marker first (a cheap EOCD read)
    also avoids parsing the central directory of every non-bundle zip.

    The marked zip must still have exactly one compressed disk-image member and
    only sidecar files, so a corrupt or mis-marked zip is left to normal
    extraction rather than mangled.
    """
    if read_zip_comment(zip_path) != BUNDLE_MARKER:
        return None
    names = list_zip_member_names(zip_path)
    if not names:
        return None
    members = [n for n in names if not n.endswith('/')]
    images = [n for n in members if _is_compressed_disk_image(n)]
    if len(images) != 1:
        return None
    image = images[0]
    base = _image_base_name(image)
    others = [n for n in members if n != image]
    if all(is_sidecar_name(Path(n).name, base) for n in others):
        return image
    return None


def _sniff_archive_magic(file_path: Path):
    """Sniff the first bytes of a file to detect mis-labelled archives.

    Returns the detected ArchiveType, or ``None`` when the format is
    unrecognised.  Used both for top-level artefacts (ZIP that is
    really Spark) and nested archives (``&DDC`` file that is really
    ZIP).

    Recognised signatures:
      ArcFS: ``Archive\\0`` or ``\\x1Aarchive``
      Spark: ``\\x1A`` followed by ``\\x00``, ``\\x80``–``\\x89``, or ``\\xFF``
      ZIP:   ``PK\\x03\\x04``
    """

    try:
        with open(file_path, 'rb') as fh:
            header = fh.read(8)
    except OSError:
        return None

    if len(header) < 2:
        return None

    # ArcFS: "Archive\0" or "\x1aarchive"
    if header[:8] == b'Archive\x00':
        return ArchiveType.ARCFS
    if len(header) >= 8 and header[0] == 0x1A and header[1:8] == b'archive':
        return ArchiveType.ARCFS

    # Spark: 0x1A followed by a valid method byte.
    # Methods 0x01-0x09 cover stored, packed, squeezed, and crunch variants.
    # Methods 0x80-0x89 cover Squash/ArcFS compatibility entries.
    # 0x00 = end-of-archive marker; 0xFF = directory entry.
    if header[0] == 0x1A:
        second = header[1]
        if second == 0x00 or (0x01 <= second <= 0x09) or (0x80 <= second <= 0x89) or second == 0xFF:
            return ArchiveType.SPARK

    # ZIP: PK\x03\x04
    if len(header) >= 4 and header[:4] == b'PK\x03\x04':
        return ArchiveType.ZIP

    # TBAFS: "TAFS" followed by 0xC8
    if len(header) >= 5 and header[:4] == b'TAFS' and header[4] == 0xC8:
        return ArchiveType.TBAFS

    # X-Files: "XFIL" magic at offset 0
    if len(header) >= 4 and header[:4] == b'XFIL':
        return ArchiveType.XFILES

    # CPIO: old/new ASCII or binary, optionally wrapped in Unix compress (.Z).
    if sniff_cpio(file_path) is not None:
        return ArchiveType.CPIO

    return None


def _is_riscos_zip(file_path: Path) -> bool:
    """Check whether a ZIP archive contains RISC OS metadata.

    Delegates to :func:`has_riscos_zip_metadata` which scans the
    central directory extra fields for the Acorn/SparkFS header ID
    (0x4341).  Used to upgrade ``ArchiveType.ZIP`` to ``ZIP_RISCOS``
    for plain ``.zip`` uploads that have no RISC OS filetype metadata.
    """
    return has_riscos_zip_metadata(file_path)


# RISC OS archive types whose files are routinely mis-sniffed as plain ZIP
# (SparkFS uses filetype &DDC for both Spark and ZIP): a ZIP sniff on one of
# these means the archive is really a RISC OS ZIP.
_RISCOS_ARCHIVE_TYPES = (
    ArchiveType.ARCFS, ArchiveType.SPARK, ArchiveType.PACKDIR,
    ArchiveType.TBAFS, ArchiveType.CFS, ArchiveType.SQUASH,
    ArchiveType.ZIP_RISCOS,
)

# Extractor dispatch shared by top-level and nested archive extraction.
_BASE_EXTRACTORS = {
    ArchiveType.SPARK:      extract_riscosarc,
    ArchiveType.ARCFS:      extract_riscosarc,
    ArchiveType.PACKDIR:    extract_riscosarc,
    ArchiveType.CFS:        extract_riscosarc,
    ArchiveType.SQUASH:     extract_riscosarc,
    ArchiveType.TBAFS:      extract_tbafs,
    ArchiveType.XFILES:     extract_xfiles,
    ArchiveType.ZIP_RISCOS: extract_zip_riscos,
    ArchiveType.ZIP:        extract_zip,
    ArchiveType.TAR:        partial(extract_tar, archive_type=ArchiveType.TAR.value),
    ArchiveType.TARGZ:      partial(extract_tar, archive_type=ArchiveType.TARGZ.value),
    ArchiveType.TARBZ2:     partial(extract_tar, archive_type=ArchiveType.TARBZ2.value),
    ArchiveType.TARXZ:      partial(extract_tar, archive_type=ArchiveType.TARXZ.value),
    ArchiveType.CPIO:       extract_cpio,
    ArchiveType.RAR:        extract_rar,
    ArchiveType.SEVENZ:     extract_7z,
    ArchiveType.LHA:        extract_lha,
    ArchiveType.ARJ:        extract_arj,
    ArchiveType.ZOO:        extract_zoo,
}

# Nested extraction additionally handles DOS disc images found inside a
# partition and single-file compressors (the output file keeps the name
# minus the compression extension).  Top-level uploads of these types take
# different routes (FILE_EXTRACTION / the compressed-raw-sector pipeline).
_NESTED_EXTRACTORS = {
    **_BASE_EXTRACTORS,
    ArchiveType.DOSDISC: extract_dos_7z,
    **{
        ctype: partial(
            (lambda ap, tod, _v: decompress_single_file(ap, tod / ap.stem, _v)),
            _v=ctype.value,
        )
        for ctype in (ArchiveType.GZIP, ArchiveType.BZIP2,
                      ArchiveType.XZ, ArchiveType.ZSTD)
    },
}


def _resolve_archive_type(self, path: Path, archive_type):
    """Correct *archive_type* from the file's actual contents.

    Applies, in order:
    1. Magic-byte sniff override (filetype/extension detection can be wrong —
       &DDC is used for both Spark and ZIP on RISC OS).  A ZIP sniff on a
       RISC OS-detected type upgrades to ZIP_RISCOS so Acorn ,xxx suffixes
       are parsed correctly.
    2. Acorn extra-field (0x4341) check: a plain ZIP whose members carry
       RISC OS metadata upgrades to ZIP_RISCOS so the CP437→RISC OS Latin-1
       filename fix runs during extraction.

    Returns ``(archive_type, archive_info, sniff_overrode)``.
    """
    sniff_overrode = False
    sniffed = self._sniff_archive_magic(path)
    if sniffed is not None and sniffed != archive_type:
        log.info(f"Magic-byte sniff overrides {archive_type.value} → {sniffed.value}")
        if sniffed == ArchiveType.ZIP and archive_type in _RISCOS_ARCHIVE_TYPES:
            sniffed = ArchiveType.ZIP_RISCOS
        archive_type = sniffed
        sniff_overrode = True

    if archive_type == ArchiveType.ZIP and self._is_riscos_zip(path):
        log.info("ZIP contains Acorn extra-field (0x4341) metadata — upgrading to ZIP_RISCOS")
        archive_type = ArchiveType.ZIP_RISCOS

    return archive_type, get_archive_info(archive_type), sniff_overrode


def _spark_zip_fallback(result, archive_type, path: Path, out_dir: Path):
    """Retry a failed Spark extraction as RISC OS ZIP.

    SparkFS filetypes ZIP files as &DDC (Archive), which is also used for
    Spark, so a Spark-detected file may really be a ZIP.  Only replaces the
    result when the ZIP fallback succeeds; otherwise the riscosarc error is
    kept so the reported tool and details are correct.

    Returns ``(result, archive_type, archive_info)``.
    """
    if not result['success'] and archive_type == ArchiveType.SPARK:
        zip_result = extract_zip_riscos(path, out_dir)
        if zip_result['success']:
            result = zip_result
            archive_type = ArchiveType.ZIP_RISCOS
    return result, archive_type, get_archive_info(archive_type)


def _extract_top_level_archive(
    self, analysis, artefact, work_dir,
    archive_type, archive_info,
    extract_zip, extract_tar, extract_rar, extract_7z,
):
    """Handle ARCHIVE_EXTRACT for a top-level artefact (no partition).

    Extracts the artefact file directly, creates a partition for the
    extracted files, queues follow-on analyses, and promotes any
    recognised disc images to derived artefacts.
    """
    import json
    from ..config import OUTPUT_DIR
    from ..utils.paths import get_output_path, reset_output_dir

    analysis_id = analysis['id']
    item = artefact.get('item', {'uuid': 'default', 'slug': 'default'})

    # User-supplied default RISC OS filetype for untyped files (HostFS/NFS
    # dumps carry no ,xxx suffix on plain files).  Applies to this archive's
    # own files only — not recursed into nested archives, which either carry
    # their own RISC OS metadata or fall to content-based detection.
    hints = json.loads(analysis.get('hints') or '{}')
    default_filetype = hints.get(HintKey.ACORN_DEFAULT_FILETYPE)

    # Rebuild clean: the path is deterministic per analysis, so a re-run must
    # not merge into the previous run's tree (see reset_output_dir).
    extract_dir = reset_output_dir(
        get_output_path(OUTPUT_DIR, item, artefact, analysis, partition=None)
    )
    input_path = self.get_input_path(artefact, work_dir)

    # get_input_path() runs decompress_if_needed() which may have already
    # stripped the outer compression wrapper (e.g. .tar.gz → .tar), or
    # the file may be mis-labelled (named .tar.gz but actually plain tar).
    # In either case, downgrade to plain TAR so extract_tar() doesn't try
    # to decompress again.  This is safe because:
    #   - If decompression succeeded, the file is now a plain tar.
    #   - If decompression was skipped (not actually compressed), the file
    #     was already a plain tar despite the extension.
    _COMPRESSED_TAR_TYPES = {
        ArchiveType.TARGZ: ArchiveType.TAR,
        ArchiveType.TARBZ2: ArchiveType.TAR,
        ArchiveType.TARXZ: ArchiveType.TAR,
    }
    if archive_type in _COMPRESSED_TAR_TYPES:
        old_type = archive_type
        archive_type = _COMPRESSED_TAR_TYPES[archive_type]
        archive_info = get_archive_info(archive_type)
        log.info(f"Post-decompression: using {archive_type.value} (was {old_type.value})")

    archive_type, archive_info, sniff_overrode = _resolve_archive_type(
        self, input_path, archive_type)
    if sniff_overrode:
        # Correct the artefact type in the DB so the UI badge reflects
        # the true format. ArchiveType and ArtefactType share string values
        # for ARC (arcfs→arc) and ZIP; the mapping is explicit for ARC.
        _ARCHIVE_TO_ARTEFACT = {
            ArchiveType.ARCFS.value: ArtefactType.ARC.value,
            ArchiveType.SPARK.value: ArtefactType.ARC.value,
        }
        corrected_artefact_type = _ARCHIVE_TO_ARTEFACT.get(
            archive_type.value, archive_type.value
        )
        self.api.update_artefact_type(artefact['uuid'], corrected_artefact_type)

    # Disk-image bundle: a plain ZIP of exactly one compressed disk image plus
    # sidecars (ddrescue .map, readme, checksums).  Store the image as a single
    # disk-image artefact rather than extracting a generic archive tree.  (Our
    # bundles are plain ZIPs, never upgraded to ZIP_RISCOS.)
    if archive_type == ArchiveType.ZIP:
        image_member = _disk_image_bundle_member(input_path)
        if image_member:
            log.info(f"Detected disk-image bundle; primary image: {image_member}")
            self._handle_disk_image_bundle(
                analysis, artefact, work_dir, input_path, image_member
            )
            return

    # Dispatch to the correct extraction tool
    extractor = _BASE_EXTRACTORS.get(archive_type)
    if extractor is None:
        self.fail_analysis(
            analysis_id,
            f'Top-level extraction not supported for archive type: {archive_type.value}'
        )
        return

    extraction_started_at = datetime.now(timezone.utc)
    result = extractor(input_path, extract_dir)
    result, archive_type, archive_info = _spark_zip_fallback(
        result, archive_type, input_path, extract_dir)

    if not result['success']:
        shutil.rmtree(extract_dir, ignore_errors=True)
        self.fail_analysis(
            analysis_id,
            result.get('error', 'Archive extraction failed'),
            tool_name=result.get('tool'),
            details=json.dumps({'process_output': result.get('process_output')}),
        )
        return

    files = enumerate_extracted_files(
        extract_dir, acorn='auto',
        inf_metadata=result.get('inf_metadata'),
        extraction_started_at=extraction_started_at,
        default_filetype=default_filetype,
    )

    partition, path_to_id = self.api.register_file_listing(
        artefact['uuid'], files, 'archive',
        container_format=archive_info['name'],
        archive_comment=result.get('archive_comment'),
    )

    # Promote extracted files with recognised extensions to derived
    # artefacts so they get their own analysis pipeline.
    derived_count = 0
    for file_path in extract_dir.rglob('*'):
        if not file_path.is_file():
            continue
        artefact_type = _promotable_artefact_type(file_path.name)
        if artefact_type is None:
            continue
        resp = self.api.register_derived_artefact(
            analysis_id,
            label=file_path.name,
            source_path=file_path,
            artefact_type=artefact_type,
            logical_name=str(file_path.relative_to(extract_dir)),
        )
        if resp:
            derived_count += 1
            log.info(f"Promoted {file_path.name} to derived {artefact_type.value} artefact")

    # Upload extraction tree to storage (no-op in local mode)
    self._upload_extraction_tree(extract_dir)
    rel_output_path = self._relative_output_path(extract_dir)

    # Queue follow-ups before completing: a crash after complete_analysis()
    # would lose them forever (no retry happens for a completed job), while
    # a crash after queueing is safe — the server dedupes PENDING/RUNNING
    # analyses when the retried job queues them again.
    if partition:
        detect_and_queue_archives(
            self, artefact['uuid'], files, path_to_id, partition.get('uuid'),
            extraction_path=rel_output_path,
        )
        self.queue_partition_follow_ups(
            artefact['uuid'],
            partition.get('uuid'),
            extraction_path=rel_output_path,
            categories=present_content_categories(files),
        )

    self.complete_analysis(
        analysis_id,
        tool_name=result['tool'],
        output_path=rel_output_path,
        summary=f"Extracted {len(files)} files from {archive_info['name']}"
                + (f" ({derived_count} promoted to artefacts)" if derived_count else ""),
        details=json.dumps({
            'file_count': len(files),
            'archive_type': archive_type.value,
            'derived_artefacts': derived_count,
        }),
    )


def _handle_disk_image_bundle(
    self, analysis, artefact, work_dir, input_path, image_member
):
    """Store a disk-image bundle's image as the artefact; attach its sidecars.

    Replaces the uploaded ZIP artefact's file with the (compressed) disk image it
    wraps, then registers the remaining files (ddrescue .map, readme, checksums)
    as small SIDECAR child artefacts of the image.  Nothing is duplicated — the
    image is stored once, and each sidecar once.
    """
    analysis_id = analysis['id']

    # Unpack the bundle into a scratch dir.  The image stays compressed; sidecars
    # are tiny.  Nothing here is persisted directly — the image is uploaded to the
    # artefact's own storage and each sidecar is registered as a child artefact.
    scratch = work_dir / 'bundle'
    result = extract_zip(input_path, scratch)
    if not result.get('success'):
        self.fail_analysis(
            analysis_id,
            result.get('error', 'Failed to unpack disk-image bundle'),
            tool_name=result.get('tool'),
        )
        return

    image_src = scratch / image_member
    if not image_src.is_file():
        self.fail_analysis(analysis_id, f'Bundle image member missing: {image_member}')
        return

    artefact_type = _promotable_artefact_type(image_member)

    # Attach every other member as a SIDECAR child artefact, BEFORE the transform.
    # The transform is the irreversible step (it drops the zip and makes any
    # re-run a no-op via the idempotency guard), so the sidecars must be durably
    # committed first — otherwise a crash between transform and this loop would
    # lose them with no recovery.  Registration is idempotent on retry (the
    # deterministic per-(analysis, file) key dedups server-side).
    sidecar_count = 0
    for path in sorted(scratch.rglob('*')):
        if not path.is_file() or path == image_src:
            continue
        if self.api.register_derived_artefact(
            analysis_id, label=path.name, source_path=path,
            artefact_type=ArtefactType.SIDECAR, auto_analyse=False,
        ):
            sidecar_count += 1

    # Transform the artefact in place: its stored file becomes the disk image,
    # the old zip is dropped, and the disk-image analyses are queued server-side.
    resp = self.api.transform_to_disk_image(
        artefact['uuid'], analysis_id, image_src, artefact_type,
        original_filename=Path(image_member).name,
    )
    if not resp:
        self.fail_analysis(analysis_id, 'Failed to transform bundle into disk image')
        return

    self.complete_analysis(
        analysis_id,
        tool_name='bundle',
        summary=f"Stored disk-image bundle as {artefact_type.value}"
                + (f" with {sidecar_count} sidecar(s)" if sidecar_count else ""),
        details=json.dumps({
            'image_member': image_member,
            'artefact_type': artefact_type.value,
            'sidecar_count': sidecar_count,
        }),
    )


@analysis_handler("file extraction", AnalysisType.FILE_EXTRACTION)
def process_file_extraction(self, analysis: dict, artefact: dict, work_dir: Path):
    """
    Process FILE_EXTRACTION analysis.
    Extracts files from a disc/sector image to persistent storage,
    registers the file listing in the database, and queues archive detection.
    Only works on raw sector images (IMG) - not HFE or IMD formats.

    When a 'partition_image_path' hint is provided (set by PARTITION_DETECT),
    uses that file directly instead of re-decompressing the original artefact.
    """
    from ..config import OUTPUT_DIR
    from ..utils.paths import get_output_path, reset_output_dir

    analysis_id = analysis['id']
    artefact_type = artefact.get('artefact_type', '')

    # Only raw sector images can be processed by 7z and DIM
    # HFE is an emulator container format, IMD is track-based with metadata
    # These need to be converted to IMG first via flux_decode
    supported_types = (
        ArtefactType.ISO.value,
        ArtefactType.RAW_SECTOR.value,
        ArtefactType.DD_ZST.value,
        ArtefactType.DD_GZ.value,
        ArtefactType.DD_BZ2.value,
    )
    if artefact_type not in supported_types:
        self.fail_analysis(
            analysis_id,
            f'File extraction not supported for {artefact_type} format. Only raw sector images are supported.',
            details=json.dumps({
                'artefact_type': artefact_type,
                'supported_types': list(supported_types),
            })
        )
        return

    hints = json.loads(analysis.get('hints') or '{}')
    filesystem = hints.get(HintKey.FILESYSTEM, '').lower()
    partition_index = hints.get(HintKey.PARTITION_INDEX, 0)
    hint_container_format = hints.get(HintKey.CONTAINER_FORMAT, '')

    # Use cached partition image from PARTITION_DETECT when available,
    # avoiding redundant decompression of the original artefact.
    input_path = self._resolve_partition_image(
        hints.get(HintKey.PARTITION_IMAGE_PATH), artefact, work_dir)

    # Get Item for hierarchical path
    item = artefact.get('item', {'uuid': 'default', 'slug': 'default'})

    # Use hierarchical output path for persistent storage.  Start from a clean
    # directory: the path is deterministic per analysis UUID, so a re-run must
    # not merge a fresh extraction into the previous run's tree (see
    # reset_output_dir).
    extract_dir = reset_output_dir(get_output_path(
        OUTPUT_DIR,
        item,
        artefact,
        analysis,
        partition=None
    ))

    # Track every tool attempted so all process_output ends up in details.
    all_results: dict[str, dict] = {}

    # Timestamp marking the start of extraction.  Files whose mtime lands at or
    # after this instant carry a date the extraction tool fabricated because the
    # source filesystem stored none (BBC DFS, non-date-stamped ADFS, …); they
    # are dropped to "unknown" by enumerate_extracted_files().
    extraction_started_at = datetime.now(timezone.utc)

    route_hints = [filesystem]
    if artefact_type == ArtefactType.ISO.value:
        route_hints.append('iso9660')
    if (not filesystem or filesystem == 'unknown') and hint_container_format:
        container_lower = hint_container_format.lower()
        if 'adfs' in container_lower:
            route_hints.append('adfs')
        elif 'dfs' in container_lower:
            route_hints.append('dfs')
        elif 'acorn' in container_lower:
            route_hints.append('acorn')

    sysv_geometry = hints.get(HintKey.SYSV_GEOMETRY)
    identification = identify_filesystem(
        input_path, hints=route_hints,
        declared_torch_size=(sysv_geometry or {}).get('declared_torch_size'))
    fs_type = identification.filesystem
    # Recovery has selected a specific independently readable view, rather than
    # claiming that other filesystems cannot coexist in these bytes. Require
    # fresh UFS byte evidence and let the checked reader validate that view;
    # otherwise a surviving ADFS boot record can hide a recovered BSD root.
    recovery_ufs = bool(hints.get(HintKey.RECOVERY_VIEW) and filesystem == 'ufs')
    observed_identification = identification.details()
    if recovery_ufs:
        ufs_candidates = [c for c in identification.candidates
                          if c.filesystems == ('ufs',) and c.level >= EvidenceLevel.SIGNATURE]
        identification = resolve(ufs_candidates)
        fs_type = identification.filesystem

    # Use the same evidence resolver as partition detection. Never fall back
    # from a recognised Acorn filesystem to an embedded ZIP recognised by 7z.
    is_acorn = False
    log.info(f"file_extraction: FS is '{fs_type}' on a {artefact_type} artefact")
    if recovery_ufs and identification.backend != 'ufsreader':
        result = {'success': False, 'error': 'Recovered UFS view no longer has matching filesystem bytes'}
    elif identification.status == 'ambiguous':
        result = {'success': False, 'error': 'Ambiguous filesystem evidence; extraction withheld'}
    elif identification.backend == 'acornfsextract':
        result = extract_acorn(input_path, extract_dir)
        all_results['acornfsextract'] = result
        is_acorn = True
    elif identification.backend == 'ufsreader':
        reader_format = hints.get(HintKey.UFS_READER_FORMAT, 'riscix')
        if reader_format != 'riscix':
            result = extract_ufs(input_path, extract_dir, reader_format=reader_format)
        else:
            result = extract_ufs(input_path, extract_dir)
        all_results['ufsreader'] = result
        if recovery_ufs and result['success']:
            identification = resolve([Candidate(
                ('ufs',), EvidenceLevel.VALIDATED, 'ufsreader_recovered_view',
                ('Checked traversal and content extraction of the selected historical view',),
            )])
    elif identification.backend == 'sysv':
        ddrescue_map = _resolve_ddrescue_map(self, artefact, work_dir)
        try:
            map_offset = int(hints.get(HintKey.PARTITION_START_BYTE, 0) or 0)
        except (TypeError, ValueError):
            map_offset = 0
        result = extract_sysv(
            input_path, extract_dir,
            ddrescue_map=ddrescue_map,
            map_offset=map_offset,
            damaged_fill=hints.get(HintKey.DAMAGED_BLOCK_FILL),
            map_geometry=sysv_geometry,
        )
        all_results['sysv'] = result
    elif identification.backend == 'cpio':
        result = extract_cpio(input_path, extract_dir)
        all_results['cpio'] = result
    else:
        result = extract_dos_7z(input_path, extract_dir)
        all_results['7z'] = result

    def _build_details(extra: dict | None = None) -> str:
        d: dict = {'identification': identification.details()}
        if recovery_ufs:
            d['source_identification'] = observed_identification
            d['recovery_view'] = hints[HintKey.RECOVERY_VIEW]
        if extra:
            d.update(extra)
        for tool_key, tool_result in all_results.items():
            po = tool_result.get('process_output')
            if po:
                d[tool_key] = {'process_output': po}
            if tool_result.get('recovery'):
                d[f'{tool_key}_recovery'] = tool_result['recovery']
            if tool_result.get('layout'):
                d[f'{tool_key}_layout'] = tool_result['layout']
            if tool_result.get('ddrescue_map'):
                d[f'{tool_key}_ddrescue_map'] = tool_result['ddrescue_map']
            if tool_result.get('superblock'):
                d[f'{tool_key}_superblock'] = tool_result['superblock']
            if tool_result.get('integrity'):
                d[f'{tool_key}_integrity'] = tool_result['integrity']
            if tool_result.get('dump'):
                d[f'{tool_key}_dump'] = tool_result['dump']
        return json.dumps(d)

    if not result['success']:
        shutil.rmtree(extract_dir, ignore_errors=True)
        self.fail_analysis(
            analysis_id,
            result.get('error', 'Extraction failed'),
            tool_name=result.get('tool'),
            details=_build_details()
        )
        return

    if is_acorn:
        _register_acorn_volumes(self, analysis_id, artefact, result, extract_dir,
                                partition_index, extraction_started_at, _build_details)
        return

    # For ISO 9660 artefacts: parse the ARCHIMEDES extension to obtain
    # per-file RISC OS filetypes from load/exec addresses.  Also enable
    # acorn='auto' so that any files whose names already carry a ',xxx'
    # suffix (e.g. from Rock Ridge NM entries preserved by 7z) are handled
    # by the existing suffix-parsing logic.
    iso_filetype_map: dict[str, str] = {}
    if artefact_type == ArtefactType.ISO.value:
        iso_filetype_map, iso_rename_map = parse_iso_riscos_filetypes(input_path)
        log.info(
            f"ISO ARCHIMEDES parser found {len(iso_filetype_map)} filetype entries, "
            f"{len(iso_rename_map)} pling renames"
        )
        # Rename '_NAME' directories/files to '!NAME' on disk so that
        # physical paths match the pling-corrected paths stored in the DB.
        # This lets the module parser, archive extractor, and FORMAT_CONVERT
        # locate files directly without any reverse-lookup logic.
        if iso_rename_map:
            _apply_pling_renames(extract_dir, iso_rename_map)

    # DOS/ISO extraction does not produce INF sidecars.
    inf_metadata = result.get('inf_metadata', {})

    # Enumerate extracted files to build file listing.
    # ISO artefacts use acorn='auto' to catch ',xxx' suffix filenames;
    # Acorn disc images (is_acorn=True) always parse the suffix.
    acorn_mode: bool | str
    if artefact_type == ArtefactType.ISO.value:
        acorn_mode = 'auto'
    else:
        acorn_mode = is_acorn
    files = result['files'] if 'files' in result else enumerate_extracted_files(
        extract_dir,
        acorn=acorn_mode,
        filetype_map=iso_filetype_map,
        inf_metadata=inf_metadata,
        progress_callback=lambda done, total: self.progress.start(
            total=total, label='Hashing extracted files').update(done),
        extraction_started_at=extraction_started_at,
    )

    # Write ISO metadata sidecar AFTER enumerate_extracted_files so it is
    # not included in the file listing.  FORMAT_CONVERT reads this to detect
    # viewable types without re-parsing the ISO image.
    if iso_filetype_map:
        import json as _json
        sidecar_path = extract_dir / '_arcology_iso_meta.json'
        try:
            with open(sidecar_path, 'w', encoding='utf-8') as _sf:
                _json.dump({'filetype_map': iso_filetype_map}, _sf)
        except OSError as _e:
            log.warning(f"Could not write ISO metadata sidecar: {_e}")

    # Acorn volume metadata was handled above; DOS/ISO labels come from media.
    disc_name = None
    container_format = None

    # For DOS/FAT images, read the volume label straight from the boot
    # sector / root directory.  7z does not surface this information, so
    # the label would otherwise be lost.
    _FAT_FS_TYPES = {'fat', 'fat12', 'fat16', 'fat32', 'dos', 'msdos'}
    if disc_name is None and fs_type in _FAT_FS_TYPES:
        try:
            disc_name = read_fat_volume_label(input_path)
        except Exception as exc:  # pragma: no cover - defensive
            log.warning(f"FAT volume label read failed: {exc}")
            disc_name = None

    # For ISO 9660 images, use the volume identifier from the Primary
    # Volume Descriptor as the partition label.
    if disc_name is None and fs_type == 'iso9660':
        disc_name = parse_iso9660_pvd(input_path).get('volume_identifier')

    # Traditional Unix (s5fs) filesystems carry a volume label in the superblock.
    if disc_name is None and fs_type == 'sysv':
        disc_name = result.get('volume_label')

    if (hint_container_format and filesystem in ('', 'unknown', fs_type)
            and not identification.details()['hint_mismatch']):
        container_format = hint_container_format

    # Prefer a specific probed container label (e.g. AT&T UNIX PC System V or
    # CPIO Archive) when no partition hint supplied one.  Keep the generic
    # "System V" label going through the legacy Torch fallback below.
    if (not container_format and identification.selected
            and identification.selected.container_format not in (None, 'System V')):
        container_format = identification.selected.container_format

    # For DOS/FAT filesystems processed by 7z, construct a human-readable
    # container_format so the UI hover tooltip is populated.
    if not container_format:
        _iso_and_fat_labels = {
            'iso9660': 'ISO 9660',
            'ufs': 'UFS1/FFS (RISC iX)',
            'sysv': 'System V (Torch Unix)',
            'archive': 'CPIO Archive',
            'fat12': 'DOS FAT12',
            'fat16': 'DOS FAT16',
            'fat32': 'DOS FAT32',
            'fat':   'DOS FAT',
            'dos':   'DOS',
            'msdos': 'MS-DOS',
        }
        container_format = _iso_and_fat_labels.get(fs_type)

    # Register partition and file listing in the database
    partition, path_to_id = self.api.register_file_listing(
        artefact['uuid'],
        files,
        fs_type,
        label=disc_name,
        container_format=container_format,
        partition_index=partition_index,
        progress_callback=lambda posted, total: self.progress.start(
            total=total, label='Registering files').update(posted),
    )

    # Upload extraction tree to storage (no-op in local mode)
    self._upload_extraction_tree(extract_dir)
    rel_output_path = self._relative_output_path(extract_dir)

    # Detect nested archives and queue the standard follow-ups.  Queued before
    # completing so a crash in between cannot lose them (the server dedupes
    # PENDING/RUNNING analyses on retry).
    if partition:
        detect_and_queue_archives(
            self, artefact['uuid'], files, path_to_id, partition.get('uuid'),
            extraction_path=rel_output_path,
        )
        self.queue_partition_follow_ups(
            artefact['uuid'],
            partition.get('uuid'),
            extraction_path=rel_output_path,
            categories=present_content_categories(files),
        )

    self.complete_analysis(
        analysis_id,
        tool_name=result['tool'],
        summary=f'Extracted {len(files)} files ({fs_type})',
        output_path=rel_output_path,
        details=_build_details({'file_count': len(files)})
    )


def detect_and_queue_archives(
    self,
    artefact_uuid: str,
    files: list[dict],
    path_to_id: dict[str, int],
    partition_uuid: str,
    *,
    extraction_path: str | None = None,
    path_prefix: str = '',
):
    """Mark archives among freshly-registered files and queue their extraction.

    Replaces the former ARCHIVE_DETECT analysis.  Archive detection is a pure
    metadata operation (RISC OS filetype / extension → archive type), so it runs
    inline right after registration, over the just-enumerated ``files`` and the
    DB ids ``path_to_id`` returned by registration — marking each archive and
    queueing one ARCHIVE_EXTRACT per archive, exactly as ARCHIVE_DETECT did but
    without the separate job and its re-fetch of the whole partition listing.

    Idempotent: on a retried extraction the files already exist, mark_archive is
    a no-op, and the server dedupes the re-queued ARCHIVE_EXTRACT jobs.
    """
    from arcology_shared.archive_formats import (
        get_archive_by_extension,
        get_archive_by_filetype,
        get_archive_info,
        is_compressor_format,
    )

    for f in files:
        if f.get('is_directory') or f.get('entry_type', 'regular') != 'regular':
            continue
        path = f.get('path', '')
        filename = Path(path).name
        filetype = f.get('risc_os_filetype')

        # A compressed disk image (drive.dd.zst, disk.img.gz) is promoted to a
        # disk-image artefact and decompressed transiently during its own
        # analysis.  Skip it here so it is not also extracted as a generic
        # compressor, which would store a full uncompressed copy of the image.
        if _is_compressed_disk_image(filename):
            continue

        # RISC OS filetype first, then extension (for PC archives).
        archive_type = (get_archive_by_filetype(filetype) if filetype else None) \
            or get_archive_by_extension(filename)
        if not archive_type:
            continue

        file_id = path_to_id.get(path)
        if file_id is None:
            # Registration did not report an id for this path (shouldn't happen);
            # skip rather than queue an extraction with no target file.
            log.warning(f"No registered id for archive {path}; skipping detection")
            continue

        archive_info = get_archive_info(archive_type)
        current_depth = f.get('extraction_depth', 0) or 0

        # Mark as an archive so the UI shows it as a virtual directory.
        self.api.post(f"/files/{file_id}/mark_archive", {
            'is_archive': True,
            'archive_format': archive_info['name'],
        })

        # At the depth cap, mark but do not recurse.
        if current_depth >= MAX_ARCHIVE_DEPTH:
            continue

        extract_hints = {
            HintKey.FILE_ID: file_id,
            HintKey.PARTITION_UUID: partition_uuid,
            HintKey.ARCHIVE_TYPE: archive_type.value,
            # archive_format / is_compressor are informational extras carried for
            # logging; the ARCHIVE_EXTRACT handler does not read them back.
            'archive_format': archive_info['name'],
            'is_compressor': is_compressor_format(archive_type),
            HintKey.EXTRACTION_DEPTH: current_depth + 1,
        }
        if extraction_path:
            extract_hints[HintKey.EXTRACTION_PATH] = extraction_path
        if path_prefix:
            extract_hints[HintKey.PATH_PREFIX] = path_prefix
        self.api.queue_analysis(
            artefact_uuid,
            AnalysisType.ARCHIVE_EXTRACT.value,
            hints=extract_hints,
        )


@analysis_handler("archive extraction", AnalysisType.ARCHIVE_EXTRACT)
def process_archive_extract(self, analysis: dict, artefact: dict, work_dir: Path):
    """
    Process ARCHIVE_EXTRACT analysis.
    Extracts a specific archive file and registers the extracted files.

    When partition_uuid is present in hints, extracts an archive found
    inside a disc image (the original flow).  When partition_uuid is
    absent, the artefact itself is the archive (top-level upload) and
    the handler creates a new partition for the extracted files.
    """
    import json
    from arcology_shared.archive_formats import (
        ArchiveType,
        get_archive_info,
    )
    from ..config import OUTPUT_DIR
    from ..utils.paths import get_output_path, reset_output_dir

    analysis_id = analysis['id']

    hints = json.loads(analysis.get('hints') or '{}')

    file_id = hints.get(HintKey.FILE_ID)
    partition_uuid = hints.get(HintKey.PARTITION_UUID)
    archive_type_str = hints.get(HintKey.ARCHIVE_TYPE)
    extraction_depth = hints.get(HintKey.EXTRACTION_DEPTH, 1)
    hinted_extraction_path = hints.get(HintKey.EXTRACTION_PATH)
    path_prefix = hints.get(HintKey.PATH_PREFIX, '')

    # ── Top-level artefact archive ──────────────────────────────────
    # When no partition_uuid is provided, the artefact itself is the
    # archive (uploaded directly, not found inside a disc image).
    # Derive the archive type from the artefact type and delegate to
    # the shared extraction logic below after creating a partition.
    if not partition_uuid:
        artefact_type = artefact.get('artefact_type', '')
        # Idempotency: a disk-image bundle transforms the artefact from ZIP to a
        # compressed raw-sector type in place.  If the bundle ARCHIVE_EXTRACT is
        # re-run after that transform already committed (e.g. the worker crashed
        # between transform and complete_analysis, and the stale-job sweeper
        # reset it to PENDING), the artefact is no longer an archive.  Treat the
        # re-run as a successful no-op rather than failing on an unknown archive
        # type.
        if artefact_type in {t.value for t in COMPRESSED_RAW_SECTOR_TYPES}:
            self.complete_analysis(
                analysis_id,
                tool_name='bundle',
                summary='Disk-image bundle already transformed; nothing to extract',
            )
            return
        if not archive_type_str:
            # Map ArtefactType value → ArchiveType value.  Most share
            # the same string values (zip, tar_gz, rar).  ARC needs
            # explicit mapping since ArtefactType.ARC ("arc") covers
            # both ArcFS and Spark; default to ArcFS and let the
            # magic-byte sniff in _extract_top_level_archive correct
            # it to Spark when appropriate.
            _ARTEFACT_TO_ARCHIVE = {
                ArtefactType.ARC.value: ArchiveType.ARCFS.value,
            }
            archive_type_str = _ARTEFACT_TO_ARCHIVE.get(
                artefact_type, artefact_type
            )

    # Get ArchiveType enum from string
    try:
        archive_type = ArchiveType(archive_type_str)
        archive_info = get_archive_info(archive_type)
    except (ValueError, KeyError):
        self.fail_analysis(analysis_id, f'Unknown archive type: {archive_type_str}')
        return

    # ── Top-level artefact archive (continued) ──────────────────────
    # Extract the artefact file directly and create a new partition
    # for the extracted files, then return.
    if not partition_uuid:
        self._extract_top_level_archive(
            analysis, artefact, work_dir,
            archive_type, archive_info,
            extract_zip, extract_tar, extract_rar, extract_7z,
        )
        return

    # Get partition and item metadata from API
    partition_resp = self.api.get(f"/partitions/{partition_uuid}")
    if not partition_resp:
        self.fail_analysis(analysis_id, 'Failed to get partition info')
        return

    partition = partition_resp.get('partition', {})

    target_file = self.api.get(f"/files/{file_id}")
    if not target_file:
        self.fail_analysis(analysis_id, f'File {file_id} not found')
        return

    # Determine extraction path: prefer value passed through hints (set by
    # detect_and_queue_archives when it queued this job at registration time).
    # Fall back to searching analyses only for jobs created before this fix.
    extraction_path = hinted_extraction_path
    if not extraction_path:
        extraction_path = find_extraction_path(self, artefact.get('uuid'))

    if not extraction_path:
        self.fail_analysis(analysis_id, 'Could not determine extraction path for files')
        return

    # Construct full path to archive file.  Downloads only the single file
    # needed — not the entire extraction tree.  In S3 mode this avoids
    # downloading thousands of files just to read one archive.
    db_path = target_file['path']
    archive_path, disk_relative_path = resolve_extraction_file(
        self, extraction_path, db_path, work_dir,
        path_prefix=path_prefix,
        risc_os_filetype=target_file.get('risc_os_filetype'),
    )
    if not archive_path:
        self.fail_analysis(
            analysis_id,
            f'Archive file not found: {disk_relative_path} '
            f'(extraction_path={extraction_path})',
        )
        return

    # Get item for hierarchical path
    item = artefact.get('item', {'uuid': 'default', 'slug': 'default'})

    # Extract archive to temporary directory first
    temp_output_dir = work_dir / 'archive_contents'

    archive_type, archive_info, _sniff_overrode = _resolve_archive_type(
        self, archive_path, archive_type)

    extraction_started_at = datetime.now(timezone.utc)

    # Choose extraction method based on archive type.
    # FCFS requires a conversion step with a different source path,
    # so handle it before the general dispatch table.
    if archive_type == ArchiveType.FCFS:
        raw_path = work_dir / 'converted.img'
        conv_result = convert_fcfs_to_raw(archive_path, raw_path)
        if not conv_result['success']:
            result = conv_result
        else:
            # Extract the converted image
            result = extract_acorn(raw_path, temp_output_dir)
    else:
        extractor = _NESTED_EXTRACTORS.get(archive_type)
        if extractor is None:
            self.fail_analysis(analysis_id, f'Unsupported archive type: {archive_type.value}')
            return

        result = extractor(archive_path, temp_output_dir)
        result, archive_type, archive_info = _spark_zip_fallback(
            result, archive_type, archive_path, temp_output_dir)

    if not result['success']:
        self.fail_analysis(
            analysis_id,
            result.get('error', 'Extraction failed'),
            tool_name=result.get('tool'),
            details=json.dumps({'process_output': result.get('process_output')})
        )
        return

    # Create persistent output directory only after successful extraction
    persistent_output = get_output_path(
        OUTPUT_DIR,
        item,
        artefact,
        analysis,
        partition
    )

    # Move extracted files from temp to persistent storage.  Clear any prior
    # run's tree first so a re-run replaces rather than merges into it (see
    # reset_output_dir).
    if temp_output_dir.exists():
        reset_output_dir(persistent_output).mkdir(parents=True, exist_ok=True)
        shutil.copytree(temp_output_dir, persistent_output, dirs_exist_ok=True)

    # Scan extracted files from persistent storage.
    # Paths are stored relative to the extraction output.  The API
    # will automatically prefix them with the archive's path when
    # registering (based on parent_file_id).
    archive_display_path = target_file['path']

    # RISC OS archive extractors preserve ,xxx filetype suffixes on
    # filenames.  Parse these to populate risc_os_filetype and strip
    # the suffix from display paths (same logic as FILE_EXTRACTION).
    is_acorn_archive = archive_type in (
        ArchiveType.ARCFS, ArchiveType.SPARK, ArchiveType.ZIP_RISCOS,
        ArchiveType.PACKDIR, ArchiveType.TBAFS, ArchiveType.CFS,
        ArchiveType.SQUASH, ArchiveType.FCFS,
    )

    files = enumerate_extracted_files(
        persistent_output,
        acorn=is_acorn_archive,
        parent_file_id=file_id,
        extraction_depth=extraction_depth,
        inf_metadata=result.get('inf_metadata'),
        progress_callback=lambda done, total: self.progress.start(
            total=total, label='Hashing extracted files').update(done),
        extraction_started_at=extraction_started_at,
    )

    # Register extracted files in the same partition with parent_file_id
    path_to_id = {}
    if files:
        path_to_id = self.api.post_file_records(
            partition_uuid, files,
            progress_callback=lambda posted, total: self.progress.start(
                total=total, label='Registering files').update(posted),
        )

    # If the archive carried a comment (e.g. ZIP archive-wide comment),
    # attach it to the outer ExtractedFile so the UI can show it next to
    # the archive entry.
    archive_comment = result.get('archive_comment')
    if archive_comment:
        self.api.post(
            f"/files/{file_id}/mark_archive",
            {
                'is_archive': True,
                'archive_format': archive_info['name'],
                'archive_comment': archive_comment,
            },
        )

    # Upload extraction tree to storage (no-op in local mode) BEFORE
    # queueing follow-up analyses.  Otherwise workers can claim the
    # queued jobs and fail to fetch files from S3 that have not been
    # uploaded yet.
    self._upload_extraction_tree(persistent_output)
    rel_output_path = self._relative_output_path(persistent_output)

    # Which follow-on content kinds the archive actually contains — gate the
    # per-kind follow-ups so an archive with no nested archives / no
    # Sprite-Draw-Text / no modules does not spawn jobs that scan and find
    # nothing.  PRODUCT_RECOGNITION is hash-based and always re-queued.
    present = present_content_categories(files)

    # Detect nested archives and queue their extraction inline (depth-capped
    # inside the helper).  Pass the archive's display path as path_prefix so the
    # nested ARCHIVE_EXTRACT jobs can strip it to locate files on disk.
    detect_and_queue_archives(
        self, artefact['uuid'], files, path_to_id, partition_uuid,
        extraction_path=rel_output_path,
        path_prefix=archive_display_path,
    )

    # Re-queue PRODUCT_RECOGNITION so the newly-extracted files are
    # included in folder matching.  The first PRODUCT_RECOGNITION run
    # (queued after the outer extraction) fires before this archive's
    # contents are registered, so it cannot see them.
    self.api.queue_analysis(
        artefact['uuid'],
        AnalysisType.PRODUCT_RECOGNITION.value,
        hints={HintKey.PARTITION_UUID: partition_uuid},
    )

    # Queue FORMAT_CONVERT to scan for and convert any Sprite/Draw/Text files.
    # Pass path_prefix so that source_file values in analysis.details match
    # ExtractedFile.path in the database (which has the archive's display
    # path prepended for nested archives).
    if ContentCategory.CONVERTIBLE in present:
        self.api.queue_analysis(
            artefact['uuid'],
            AnalysisType.FORMAT_CONVERT.value,
            hints={
                HintKey.EXTRACTION_PATH: rel_output_path,
                HintKey.PATH_PREFIX: archive_display_path,
                HintKey.PARTITION_UUID: partition_uuid,
            },
        )

    # Queue RISCOS_MODULE_PARSE for modules inside the archive.
    # The initial parse (queued by queue_partition_follow_ups after
    # FILE_EXTRACTION) runs before archive contents are registered,
    # so it never sees files inside archives.
    # Pass path_prefix so the handler can strip the archive prefix when
    # building on-disk paths (DB paths include the prefix, disk paths don't).
    if ContentCategory.RISCOS_MODULE in present:
        self.api.queue_analysis(
            artefact['uuid'],
            AnalysisType.RISCOS_MODULE_PARSE.value,
            hints={
                HintKey.PARTITION_UUID: partition_uuid,
                HintKey.EXTRACTION_PATH: rel_output_path,
                HintKey.PATH_PREFIX: archive_display_path,
            },
        )

    tool_key = result.get('tool', 'tool').lower().replace(' ', '_')
    po = result.get('process_output')
    details: dict = {
        'file_count': len(files),
        'extraction_depth': extraction_depth,
        'archive_type': archive_type.value,
    }
    if po:
        details[tool_key] = {'process_output': po}

    self.complete_analysis(
        analysis_id,
        tool_name=result['tool'],
        output_path=rel_output_path,
        summary=f"Extracted {len(files)} files from {archive_info['name']} archive",
        details=json.dumps(details)
    )
# vim: ts=4 sw=4 et
