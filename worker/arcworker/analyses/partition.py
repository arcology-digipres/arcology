"""
Partition / filesystem detection handler.

Detects partitions and filesystem types in raw disc images, registers
each partition as a derived artefact (or carves the whole image as a
single partition), and queues FILE_EXTRACTION (or ARMLOCK_REMOVE for
ARMlock-protected ADFS discs) on the resulting partitions.
"""

import json
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from arcology_shared.enums import AnalysisType, ArtefactType
from arcology_shared.hints import HintKey
from ..cache_keys import partition_cache_relpath, partition_image_filename
from ..compression import extract_partition_range, is_region_uniform
from ..config import log
from ..tools import (
    detect_acorn_adfs,
    detect_acorn_partitions,
    detect_format_file_cmd,
    detect_partitions_sfdisk,
)
from ..tools.acorn import acorn_volume_format, probe_acorn_volumes, verify_dfs_catalogue
from ..tools.filesystems import EvidenceLevel, Identification, identify_filesystem, signature_candidates
from ..tools.partition import extract_unixpc_logical_slice
from ..tools.sybase import inspect_sybase_device, write_sybase_schema
from ._common import analysis_handler
from ._protections import queue_extraction_or_protection_remove


def _partition_download_filename(artefact_label: str, index: int, suffix: str) -> str:
    base = re.sub(r'[^A-Za-z0-9._-]+', '_', artefact_label or 'partition').strip('._')
    base = base or 'partition'
    if suffix and not suffix.startswith('.'):
        suffix = '.' + suffix
    tail = f'_partition_{index}{suffix}'
    max_base = max(1, 255 - len(tail))
    base = base[:max_base].rstrip('._') or 'partition'[:max_base]
    return f'{base}{tail}'


def _identify_partition(partition: dict, image_path: Path, filesystem_hint: str) -> None:
    declared_type = partition.get('partition_type', {})
    scheme = declared_type.get('scheme')
    if scheme == 'interactive_vtoc' and partition.get('extraction_skip_reason'):
        return
    riscix_type = declared_type.get('value') if scheme == 'riscix' else None
    previous_fs = partition.get('filesystem', 'unknown')
    torch_size = (partition.get('declared_size_bytes')
                  if scheme == 'torch' else None)
    decision = identify_filesystem(image_path, hints=(
        *partition.get('filesystem_hints', ()), previous_fs, filesystem_hint,
    ), declared_torch_size=torch_size)
    if decision.selected and decision.selected.probe == 'sysv_truncated_torch':
        partition['sysv_geometry'] = {'declared_torch_size': torch_size}
    if (partition.get('extraction_skip_reason') and riscix_type in ('unix', 'swap')
            and (not decision.selected or decision.selected.level < EvidenceLevel.SIGNATURE)):
        # Keep weak candidates for diagnostics, without publishing a selected
        # filesystem/backend that contradicts the raw-only routing decision.
        if decision.selected:
            decision = replace(decision, status='unknown', selected=None)
    partition['filesystem'] = decision.filesystem
    partition['identification'] = decision.details()
    if (riscix_type in ('unix', 'swap') and decision.backend
            and decision.selected and decision.selected.level >= EvidenceLevel.SIGNATURE
            and decision.status == 'identified'):
        partition.pop('extraction_skip_reason', None)
    if (scheme == 'torch' and decision.status == 'unknown'
            and not partition.get('extraction_skip_reason')):
        partition['extraction_skip_reason'] = (
            'Torch partition contents were not identified as a supported filesystem.')
    if (scheme == 'unixpc' and decision.status == 'unknown'
            and not partition.get('extraction_skip_reason')):
        partition['extraction_skip_reason'] = (
            'UNIX PC partition contents were not identified as a supported filesystem.')
    if scheme == 'interactive_vtoc' and decision.status == 'unknown':
        partition['extraction_skip_reason'] = (
            'Unix VTOC slice contents were not identified as a supported filesystem.')
    # A declaration's old filesystem caption must not outlive contradictory
    # byte evidence. Prefer the probed format (including its ADFS subformat).
    if decision.filesystem != previous_fs or (decision.selected and decision.selected.container_format):
        partition['container_format'] = decision.selected.container_format if decision.selected else None
    if decision.filesystem == 'archive' and decision.selected:
        # Archive containers carry a download suffix for the raw partition
        # artefact (e.g. a CPIO/compress slice).  This lets the derived raw
        # slice download as .cpio / .cpio.Z instead of .img.
        suffix = decision.selected.raw_container_suffix
        if suffix:
            partition['download_suffix'] = suffix


# FORMAT_IDENTIFY also runs on light workers and on uploads with no disk evidence.
_FORMAT_PROBE_TIMEOUT = 5


def probe_disk_layout(input_path: Path, filesystem_hint: str = '', *,
                      unknown_upload: bool = False) -> tuple[list[dict], Identification | None, dict]:
    """Check partition tables and whole-volume filesystems without carving or registering files."""
    results = {}
    detected_partitions = []

    # 1. Try Acorn partition schemes (HCCS, Simtec, etc.) first.
    # These check for specific magic bytes at known boot block offsets
    # and must run before sfdisk, which would report stale MBR partition
    # tables left behind when a PC disc is reformatted as Acorn.
    # This does NOT depend on ADFS signature detection — the boot block
    # checksum can fail even on a valid HCCS disc (e.g. if the checksum
    # byte is missing or the first sector contains a stale MBR).
    acorn_result = detect_acorn_partitions(input_path)
    results['acorn_partitions'] = acorn_result

    if acorn_result['detected'] and acorn_result.get('partitions'):
        # Fully decoded scheme (e.g. HCCS) with partition list
        detected_partitions = acorn_result['partitions']

    # 2. Check for ADFS filesystem signatures.
    # Always run for metadata (signatures are useful in the summary),
    # but only use for partitioning if no Acorn scheme was found above.
    adfs_result = detect_acorn_adfs(input_path)
    results['adfs'] = adfs_result

    identification = None
    if not detected_partitions:
        signatures = signature_candidates(input_path, require_volume=unknown_upload)
        if unknown_upload:
            if input_path.stat().st_size < 512 or (signatures[0] and not adfs_result.get('adfs_detected')):
                volume_result = {'success': False, 'probe_status': 'skipped'}
            else:
                volume_result = probe_acorn_volumes(input_path, timeout=_FORMAT_PROBE_TIMEOUT)
        else:
            volume_result = probe_acorn_volumes(input_path)
        results['acorn_volumes'] = volume_result
        identification = identify_filesystem(
            input_path, hints=(filesystem_hint,), adfs_result=adfs_result,
            volume_result=volume_result, signatures=signatures,
            require_volume=unknown_upload,
        )
        results['identification'] = identification.details()

    # A table describes address ranges, never a filesystem. Whole-volume
    # signature/structural evidence can disprove an apparent stale PC table.
    if (identification is not None
            and not (identification.selected and identification.selected.level >= EvidenceLevel.SIGNATURE)):
        if unknown_upload:
            size = input_path.stat().st_size
            if size < 512:
                return detected_partitions, identification, results
            try:
                sfdisk_result = detect_partitions_sfdisk(input_path, timeout=_FORMAT_PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                sfdisk_result = {'success': False, 'error': 'Partition table probe timed out'}
            if sfdisk_result['success'] and any(
                p['start_byte'] <= 0
                or p['start_byte'] + p.get('declared_size_bytes', p['size_bytes']) > size
                for p in sfdisk_result['partitions']
            ):
                sfdisk_result = {**sfdisk_result, 'success': False, 'incomplete': True}
        else:
            sfdisk_result = detect_partitions_sfdisk(input_path)
        results['sfdisk'] = sfdisk_result
        if sfdisk_result['success']:
            detected_partitions = sfdisk_result['partitions']
            results['layout_decision'] = {
                'source': 'sfdisk',
                'reason': 'Accepted partition boundaries take priority over weak whole-image evidence',
            }
        elif unknown_upload and identification.filesystem == 'dfs':
            volumes = results['acorn_volumes']['volumes']
            if all(not v.get('directory_warnings') for v in volumes):
                results['dfs_catalogue_verified'] = verify_dfs_catalogue(input_path, timeout=_FORMAT_PROBE_TIMEOUT)

    return detected_partitions, identification, results


@analysis_handler("partition detection", AnalysisType.PARTITION_DETECT)
def process_partition_detect(self, analysis: dict, artefact: dict, work_dir: Path):
    """
    Process PARTITION_DETECT analysis.
    Detects partitions and filesystem types in raw disc images.

    Specific Acorn layouts take precedence over stale PC partition tables.
    Filesystem probes contribute evidence to a shared resolver. Validated
    whole-volume structures take precedence over stale layout bytes; otherwise
    a usable PC table takes precedence over heuristic DFS catalogues.

    Fully-decoded schemes (Nexus, HCCS) provide per-partition metadata
    including disc names and access information.  Signature-only
    schemes (Simtec) are noted but fall through to whole-disc handling.

    All partition schemes normalise to byte-based offsets (start_byte /
    size_bytes) so the carving and gap-detection code below is
    addressing-mode agnostic.

    When multiple partitions are detected (or a single partition that
    doesn't span the whole disc), each partition is extracted and
    registered as a derived artefact with FILE_EXTRACTION queued
    against it.  Any unpartitioned gaps between/around partitions are
    also preserved as derived artefacts unless the gap is uniform
    (every byte the same value), in which case it is omitted with a
    note in the summary.

    For single-partition whole-disc images (ADFS, no partition table),
    FILE_EXTRACTION is queued against the original artefact.  When the
    original file was compressed, a decompressed copy is cached so
    that FILE_EXTRACTION doesn't have to decompress again.
    """
    analysis_id = analysis['id']

    input_path = self.get_input_path(artefact, work_dir)
    decompression_info = self._decompression_info  # Capture before it's overwritten
    hints = json.loads(analysis.get('hints') or '{}')
    filesystem_hint = hints.get(HintKey.FILESYSTEM, '').lower()
    damaged_fill = hints.get(HintKey.DAMAGED_BLOCK_FILL)

    detected_partitions, identification, results = probe_disk_layout(input_path, filesystem_hint)
    acorn_result = results['acorn_partitions']
    adfs_result = results['adfs']
    logical_volumes = False

    if not detected_partitions:
        selected = identification.selected
        if selected and selected.volumes:
            logical_volumes = True
            for index, volume in enumerate(selected.volumes):
                fs, description = acorn_volume_format(volume)
                detected_partitions.append({
                    'index': index, 'start_byte': 0,
                    'size_bytes': input_path.stat().st_size,
                    'filesystem': fs, 'description': description,
                    'container_format': description, 'disc_name': volume.get('disc_name'),
                    'volume': volume['partition'],
                    'identification': identification.details(),
                })
        else:
            detected_partitions = [{
                'index': 0, 'start_byte': 0, 'size_bytes': input_path.stat().st_size,
                'filesystem': identification.filesystem,
                'description': 'No partition table detected (whole disc)',
                'container_format': selected.container_format if selected else None,
                'identification': identification.details(),
            }]

    # 4. Use file command for additional format info
    file_result = detect_format_file_cmd(input_path)
    results['file'] = file_result

    # Offset partition indices by partition_index_base when set.  This is used
    # by the independent-sides split (FLUX_DECODE): each physical side becomes
    # its own single-sided artefact, but because they share the parent disc's
    # partition list in the UI they would all show as "partition 0" and be
    # indistinguishable.  Numbering side 1's partition(s) from base 1 makes the
    # aggregated list read "partition 0" / "partition 1" (i.e. side 0 / side 1).
    partition_index_base = hints.get(HintKey.PARTITION_INDEX_BASE, 0)
    if partition_index_base:
        for _p in detected_partitions:
            _p['index'] += partition_index_base

    # -----------------------------------------------------------------
    # Decide how to persist partition images for FILE_EXTRACTION
    # -----------------------------------------------------------------
    disc_size = input_path.stat().st_size
    is_compressed = decompression_info is not None

    # Register partitions as derived artefacts when there are multiple
    # partitions, or a single partition that doesn't span the whole disc.
    # This also lets us extract and preserve unpartitioned space (gaps).
    # All partition schemes normalise to start_byte / size_bytes so the
    # logic below is addressing-mode agnostic.
    should_register_derived = False
    if logical_volumes:
        pass  # Logical volumes must not be carved into independently addressed images.
    elif len(detected_partitions) > 1:
        should_register_derived = True
    elif len(detected_partitions) == 1:
        p = detected_partitions[0]
        p_start = p.get('start_byte', 0)
        p_end = p_start + p.get('size_bytes', disc_size)
        if p_start > 0 or p_end < disc_size:
            should_register_derived = True

    unpartitioned_notes: list[str] = []
    partition_image_paths: dict[int, str] = {}
    artefact_label = artefact.get('label', 'Unknown')

    if should_register_derived:
        # ---- Extract each partition as a derived artefact ----
        for partition in detected_partitions:
            idx = partition['index']
            fs = partition.get('filesystem', 'unknown')
            start_byte = partition.get('start_byte', 0)
            size_bytes = partition.get('size_bytes', 0)

            partition_path = work_dir / f"partition_{idx}.img"
            geometry = partition.get('vhb_geometry')
            if (geometry and (geometry.get('usable_sectors_per_track')
                              != geometry.get('sectors_per_track')
                              or geometry.get('bad_blocks'))):
                extract_unixpc_logical_slice(
                    input_path, partition_path, geometry,
                    start_track=geometry['start_track'],
                    end_track=geometry['end_track'],
                    logical_size_bytes=partition.get('logical_size_bytes'),
                )
            else:
                extract_partition_range(input_path, partition_path, start_byte, size_bytes)

            if not partition.get('nexus_flags', {}).get('printer', False):
                _identify_partition(partition, partition_path, filesystem_hint)
                fs = partition['filesystem']

            declared_type = partition.get('partition_type', {})
            sybase = None
            if (declared_type.get('scheme'), declared_type.get('value')) == ('interactive_vtoc', '7'):
                sybase = inspect_sybase_device(partition_path)
                if sybase:
                    device, _ = sybase
                    partition['disc_name'] = f"Sybase {device['role']} device"
                    partition['container_format'] = 'Sybase SQL Server (raw device)'

            # Use the resolved filesystem in the derived artefact's label.
            disc_name = partition.get('disc_name')
            if disc_name:
                part_label = f"{artefact_label} (partition {idx}: {disc_name}, {fs})"
            else:
                part_label = f"{artefact_label} (partition {idx}, {fs})"
            download_suffix = partition.get('download_suffix')
            download_name = None
            if download_suffix:
                download_name = _partition_download_filename(
                    artefact_label, idx, download_suffix)

            register_kwargs = {}
            if download_name:
                register_kwargs['original_filename'] = download_name
            derived = self.api.register_derived_artefact(
                analysis_id,
                part_label,
                partition_path,
                ArtefactType.RAW_SECTOR,
                auto_analyse=False,
                **register_kwargs,
            )
            if derived:
                derived_uuid = derived['artefact']['uuid']
                part_cf = partition.get('container_format')
                if sybase:
                    device, columns = sybase
                    device['raw_artefact_uuid'] = derived_uuid
                    partition['sybase'] = device
                    if columns:
                        schema_name = _partition_download_filename(f'{artefact_label}_sybase_schema', idx, '.csv')
                        # Use a stable local/derivation name and keep the download filename descriptive.
                        schema_path = work_dir / f'sybase_schema_{idx}.csv'
                        write_sybase_schema(schema_path, device['database_id'], columns)
                        schema = self.api.register_derived_artefact(
                            analysis_id, f'Sybase schema (partition {idx}, database {device["database_id"]})',
                            schema_path, ArtefactType.UNKNOWN, auto_analyse=False,
                            original_filename=schema_name,
                        )
                        if not schema:
                            raise RuntimeError(f'Failed to register the Sybase schema for partition {idx}')
                        device['schema_artefact_uuid'] = schema['artefact']['uuid']
                # Nexus printer partitions are not Filecore formatted; skip
                # FILE_EXTRACTION so they are only registered as downloadable
                # raw artefacts (see issue #89).
                is_nexus_printer = partition.get('nexus_flags', {}).get('printer', False)
                if partition.get('extraction_skip_reason'):
                    self.api.register_file_listing(
                        derived_uuid, [], filesystem=fs, label=disc_name,
                        partition_index=idx, container_format=part_cf,
                    )
                elif not is_nexus_printer and partition.get('identification', {}).get('status') != 'ambiguous':
                    queue_extraction_or_protection_remove(
                        self, derived_uuid, partition_path, fs, idx,
                        container_format=part_cf,
                        partition_start_byte=start_byte,
                        damaged_fill=damaged_fill,
                        sysv_geometry=partition.get('sysv_geometry', partition.get('vhb_geometry')),
                    )
            else:
                log.error(f"Failed to register partition {idx} as derived artefact")

        # ---- Handle unpartitioned space (gaps) ----
        sorted_parts = sorted(
            detected_partitions,
            key=lambda p: p.get('start_byte', 0)
        )

        gaps: list[dict] = []
        # Space before first partition.
        # On Nexus discs this region contains the disc sharer firmware.
        first_start = sorted_parts[0].get('start_byte', 0)
        if first_start > 0:
            if acorn_result.get('scheme') == 'nexus':
                pre_label = 'Nexus firmware'
            elif acorn_result.get('scheme') == 'torch':
                pre_label = 'Torch partition header'
            elif acorn_result.get('scheme') == 'unixpc':
                pre_label = 'UNIX PC volume header / reserved area'
            else:
                pre_label = 'Pre-partition space'
            gaps.append({'start': 0, 'size': first_start, 'label': pre_label})
        # Track the union of covered ranges: nested/overlapping Unix slices
        # must not turn already-covered bytes into spurious gaps.
        covered_end = first_start
        previous_index = sorted_parts[0]['index']
        for part in sorted_parts:
            start_next = part.get('start_byte', 0)
            if start_next > covered_end:
                gaps.append({
                    'start': covered_end, 'size': start_next - covered_end,
                    'label': f'Gap between partitions {previous_index} and {part["index"]}',
                })
            end = start_next + part.get('size_bytes', 0)
            if end > covered_end:
                covered_end, previous_index = end, part['index']
        # Space after last partition
        last_end = covered_end
        if last_end < disc_size:
            gaps.append({
                'start': last_end, 'size': disc_size - last_end,
                'label': 'Post-partition space',
            })

        for gap in gaps:
            uniform, fill_byte = is_region_uniform(input_path, gap['start'], gap['size'])
            if uniform:
                note = (
                    f'{gap["label"]} ({gap["size"]:,} bytes) omitted: '
                    f'uniform fill 0x{fill_byte:02X}'
                )
                unpartitioned_notes.append(note)
                log.info(f"Skipping {note}")
            else:
                gap_path = work_dir / f"unpartitioned_{gap['start']:#x}.img"
                extract_partition_range(input_path, gap_path, gap['start'], gap['size'])
                self.api.register_derived_artefact(
                    analysis_id,
                    f"{artefact_label} ({gap['label']})",
                    gap_path,
                    ArtefactType.UNKNOWN,
                    auto_analyse=False
                )
    else:
        # Single partition covering the whole disc (ADFS, no partition
        # table, or sfdisk single-partition spanning entire image).
        # For compressed files, cache the decompressed image so
        # FILE_EXTRACTION doesn't have to decompress again.
        if is_compressed:
            cache_dir = self.outputs / '.cache' / artefact['uuid']
            cache_dir.mkdir(parents=True, exist_ok=True)
            for partition in detected_partitions[:1] if logical_volumes else detected_partitions:
                idx = partition['index']
                image_name = partition_image_filename(idx)
                partition_path = cache_dir / image_name
                shutil.copy(input_path, partition_path)
                # Upload cached partition to storage (no-op in local mode)
                cache_key = self.storage.storage_key(
                    'outputs', partition_cache_relpath(artefact['uuid'], image_name))
                self.storage.put(cache_key, partition_path)
                partition_image_paths[idx] = str(partition_path)
                log.info(f"Cached decompressed image as {partition_path}")

        # Queue FILE_EXTRACTION (or ARMLOCK_REMOVE if protected) against
        # the original artefact.
        for partition in detected_partitions[:1] if logical_volumes else detected_partitions:
            idx = partition['index']
            if partition.get('nexus_flags', {}).get('printer', False):
                continue
            fs = partition.get('filesystem', 'unknown')
            if 'identification' not in partition:
                _identify_partition(partition, input_path, filesystem_hint)
                fs = partition['filesystem']
            if partition['identification']['status'] == 'ambiguous':
                continue
            part_cf = partition.get('container_format')
            cached = partition_image_paths.get(idx)
            image_path = Path(cached) if cached else input_path
            queue_extraction_or_protection_remove(
                self, artefact['uuid'], image_path, fs, idx,
                container_format=part_cf,
                partition_image_path=cached,
                partition_start_byte=partition.get('start_byte', 0),
                damaged_fill=damaged_fill,
                sysv_geometry=partition.get('sysv_geometry', partition.get('vhb_geometry')),
            )

    # -----------------------------------------------------------------
    # Build summary and details
    # -----------------------------------------------------------------
    fs_types = [p.get('filesystem', 'unknown') for p in detected_partitions]
    summary = ''

    if decompression_info:
        summary += (
            f'Decompressed {decompression_info["compressed_name"]} → '
            f'{decompression_info["decompressed_name"]} '
            f'({decompression_info["decompressed_size"]:,} bytes). '
        )

    summary += f'Detected {len(detected_partitions)} partition(s): {", ".join(fs_types)}'

    # Acorn partition scheme info
    if acorn_result.get('detected'):
        scheme = acorn_result.get('scheme', 'unknown')
        if acorn_result.get('partitions'):
            summary += f' [{scheme.upper()} partitioning]'
            # Include disc names in summary
            names = [p.get('disc_name', '') for p in acorn_result['partitions'] if p.get('disc_name')]
            if names:
                summary += f' (volumes: {", ".join(names)})'
        elif acorn_result.get('description'):
            summary += f'. {acorn_result["description"]}'

    if adfs_result.get('adfs_detected') and not acorn_result.get('detected'):
        summary += f' (ADFS signatures: {", ".join(adfs_result.get("signatures", []))})'

    if file_result.get('file_type'):
        summary += f' [file: {file_result["file_type"][:200]}]'

    if unpartitioned_notes:
        summary += '. ' + '; '.join(unpartitioned_notes)

    # Store each tool's result at the top level so the template's Process Logs
    # section can find process_output for sfdisk and file (adfs detection is
    # pure-Python and produces no subprocess output).
    details: dict = {'partitions': detected_partitions}
    details.update(results)
    if decompression_info:
        details['decompression'] = decompression_info
    if partition_image_paths:
        details['cached_partitions'] = partition_image_paths
    if unpartitioned_notes:
        details['unpartitioned_notes'] = unpartitioned_notes

    # Recovery runs independently at low priority; ordinary extraction need not
    # wait for a whole-image scan. Preserve the normal views for deduplication.
    # Torch and UNIX PC handle distinct Unix layouts and share the Acorn probe
    # registry only for dispatch; their partitions are already identified directly.
    acorn_layout = (acorn_result.get('detected')
                    and acorn_result.get('scheme') not in ('torch', 'unixpc'))
    if input_path.stat().st_size >= 4 * 1024 * 1024 and (
        acorn_layout or adfs_result.get('adfs_detected')
        or any(p.get('filesystem') == 'ufs' for p in detected_partitions)
    ):
        self.api.queue_analysis(
            artefact['uuid'], AnalysisType.FILESYSTEM_RECOVERY.value,
            hints={HintKey.NORMAL_VIEWS: [
                {key: p.get(key) for key in ('start_byte', 'size_bytes', 'filesystem')}
                for p in detected_partitions
            ]},
        )

    self.complete_analysis(
        analysis_id,
        tool_name='sfdisk,adfs_detect,acornfsextract,file',
        summary=summary,
        details=json.dumps(details)
    )
# vim: ts=4 sw=4 et
