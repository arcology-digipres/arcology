"""Automatic, read-only recovery of independently validated historical views."""

import json
import time
from pathlib import Path
from arcology_shared.enums import AnalysisType, ArtefactType
from arcology_shared.hints import HintKey
from ..compression import extract_partition_range
from ..exceptions import JobCancelledException
from ..tools.base import is_cancelled
from ..tools.recovery import discover_tables, validate_ufs
from ._common import analysis_handler


@analysis_handler('historical filesystem recovery', AnalysisType.FILESYSTEM_RECOVERY)
def process_filesystem_recovery(self, analysis: dict, artefact: dict, work_dir: Path):
    image = self.get_input_path(artefact, work_dir)
    hints = json.loads(analysis.get('hints') or '{}')
    normal = hints.get(HintKey.NORMAL_VIEWS, [])
    def progress(done, total, label):
        if is_cancelled() or self.progress.start(total=total, label=label).update(done) is False:
            raise JobCancelledException('Historical filesystem recovery cancelled')

    report = discover_tables(image, progress=lambda done, total: progress(
        done, total, 'Scanning historical partition tables'))
    candidates = {}
    # Independently probe byte zero, even if another filesystem won the normal
    # whole-device resolver. Its own observed extent defines this extra view.
    candidates[(0, image.stat().st_size)] = []
    for table in report['tables']:
        for interpretation in table['interpretations']:
            for entry in interpretation['entries']:
                if entry['status'] != 'candidate':
                    continue
                key = entry['start_byte'], entry['size_bytes']
                candidates.setdefault(key, []).append(dict(
                    table_hash=table['hash'], copies=table['copies'],
                    block_size=interpretation['block_size'], entry=entry))
    views = []
    carved_bytes = 0
    validation_deadline = time.monotonic() + 900
    for number, ((offset, size), provenance) in enumerate(sorted(candidates.items())):
        progress(number, len(candidates), 'Validating historical views')
        remaining = validation_deadline - time.monotonic()
        if number >= 128 or remaining <= 0:
            report['validation_limited'] = True
            views.append(dict(start_byte=offset, size_bytes=size, provenance=provenance,
                              validation=None, status='unresolved', reason='Validation budget exhausted'))
            continue
        validation = validate_ufs(image, offset, size, budget=min(180, remaining))
        view = dict(start_byte=offset, size_bytes=size, provenance=provenance,
                    probe_size_bytes=size, extent_source='table' if provenance else 'source_image',
                    validation=validation, status='unreadable')
        views.append(view)
        if not validation or validation['status'] != 'validated':
            if validation and validation['status'] != 'unreadable':
                view['status'] = 'unresolved'
            continue
        # A byte-zero signature has no table-declared bounds. Retain the whole
        # input claim separately and carve only its self-described filesystem.
        if not provenance:
            size = validation['observed_size']
            view['size_bytes'] = size
            view['extent_source'] = 'filesystem_superblock'
        view['observed_size'] = validation['observed_size']
        if any(p.get('filesystem') == 'ufs' and p.get('start_byte') == offset
               and p.get('reader_format', 'riscix') == validation['reader_format']
               and p.get('size_bytes') in (size, image.stat().st_size) for p in normal):
            view['status'] = 'normal_pipeline'
            continue
        index = 1000 + number
        if carved_bytes + size > 64 * 1024**3:
            view.update(status='unresolved', reason='Recovery output byte budget exhausted')
            report['validation_limited'] = True
            continue
        path = work_dir / f'recovered_{offset}_{size}.img'
        extract_partition_range(image, path, offset, size)
        label = f'{artefact.get("label", "Disc")} (recovered UFS at {offset:#x}, {validation["reader_format"]})'
        derived = self.api.register_derived_artefact(
            analysis['id'], label, path, ArtefactType.RAW_SECTOR, auto_analyse=False)
        if not derived:
            raise RuntimeError('Failed to register recovered filesystem')
        uuid = derived['artefact']['uuid']
        carved_bytes += size
        self.api.queue_analysis(uuid, AnalysisType.FILE_EXTRACTION.value, hints={
            HintKey.FILESYSTEM: 'ufs', HintKey.PARTITION_INDEX: index,
            HintKey.CONTAINER_FORMAT: f'UFS1/FFS ({validation["reader_format"]})',
            HintKey.UFS_READER_FORMAT: validation['reader_format'],
            HintKey.RECOVERY_VIEW: f'{offset}:{size}:{validation["reader_format"]}',
        })
        view.update(status='extraction_queued', artefact_uuid=uuid, index=index)
    readable = [(i, v) for i, v in enumerate(views)
                if v['status'] in ('extraction_queued', 'normal_pipeline')]
    for view in views:
        start, end = view['start_byte'], view['start_byte'] + view['size_bytes']
        view['overlaps'] = [i for i, other in readable if other is not view
                            and view['status'] in ('extraction_queued', 'normal_pipeline')
                            and start < other['start_byte'] + other['size_bytes']
                            and other['start_byte'] < end]
        view['normal_overlaps'] = [i for i, other in enumerate(normal)
                                    if start < other['start_byte'] + other['size_bytes']
                                    and other['start_byte'] < end
                                    and not (view['status'] == 'normal_pipeline'
                                             and other.get('filesystem') == 'ufs'
                                             and start == other['start_byte'])]
    report['views'] = views
    self.complete_analysis(analysis['id'], tool_name='scsidm_recovery,ufsreader',
                           summary=f'Historical recovery: {sum(v["status"] == "extraction_queued" for v in views)} additional filesystem view(s)',
                           details=json.dumps(report))


# vim: ts=4 sw=4 et
