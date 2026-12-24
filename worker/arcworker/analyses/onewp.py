"""Prepare 1st Word Plus PDF outputs and their Sprite dependencies."""

import subprocess
from collections import defaultdict
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from arcology_shared.artefact_types import viewable_artefact_type
from arcology_shared.enums import ArtefactType
from arcology_shared.onewp import MAX_DOCUMENT_BYTES, convert_document, sprite_reference_paths
from ..tools import convert_sprite, read_file_capped
from ..tools.document_pdf import render_onewp_pdf
from ._common import resolve_extraction_file

_MAX_SPRITE_BYTES = 8 * 1024 * 1024
_MAX_SPRITE_REFERENCES = 32


def onewp_sprite_catalogue(worker, scan):
    """Index Sprites in the same extraction, including files in other batches."""
    params = {'show_known': 'true'}
    if scan.path_prefix:
        params['path_prefix'] = scan.path_prefix
    else:
        params['extraction_depth'] = 0
    sprites = defaultdict(list)
    for item in worker.api.get_partition_files(scan.partition_uuid, **params):
        if (item.get('has_file_content', not item.get('is_directory'))
                and viewable_artefact_type(item['filename'], item.get('risc_os_filetype')) == ArtefactType.ACORN_SPRITE):
            sprites[item.get('parent_file_id'), item['path'].lower()].append(item)
    partition = {} if scan.path_prefix else worker.api.get(f'/partitions/{scan.partition_uuid}') or {}
    return sprites, partition.get('label')


def onewp_sprite_loader(worker, scan, document, catalogue, work_dir, dependencies):
    sprites, volume = catalogue
    parent = document.get('parent_file_id')
    prefix = PurePosixPath(scan.path_prefix or '.')
    source = PurePosixPath(document['path']).relative_to(prefix)
    pictures = {}
    remaining = _MAX_SPRITE_BYTES

    def resolve(reference, origin):
        for candidate in sprite_reference_paths(reference, source, origin=origin, volume=volume if not parent else None):
            path = (prefix / candidate).as_posix().lower()
            matches = sprites.get((parent, path), []) + sprites.get((parent, path + ',ff9'), [])
            if not matches:
                continue
            dependencies.update(item['path'] for item in matches)
            if len(matches) != 1 or remaining <= 0:
                return None
            sprite = matches[0]
            with TemporaryDirectory(dir=work_dir, prefix='onewp-sprite-') as temp:
                directory = Path(temp)
                path, _ = resolve_extraction_file(worker, scan.extraction_path, sprite['path'], directory,
                                                  path_prefix=scan.path_prefix,
                                                  risc_os_filetype=sprite.get('risc_os_filetype'))
                if path is None:
                    return None
                result = convert_sprite(path, directory, 'onewp')
                if result['success'] and result['sprites']:
                    with result['sprites'][0]['path'].open('rb') as stream:
                        return stream.read(remaining + 1)
            return None
        return None

    def load(reference, origin):
        nonlocal remaining
        key = (reference, origin)
        if key not in pictures:
            if len(pictures) >= _MAX_SPRITE_REFERENCES:
                raise ValueError('Too many distinct Sprite references in 1st Word Plus document.')
            data = resolve(reference, origin)
            pictures[key] = data if data is not None and len(data) <= remaining else None
        data = pictures[key]
        if data is not None and len(data) <= remaining:
            remaining -= len(data)
            return data
        return None

    return load


def append_onewp_pdf(worker, source, title, work_dir, output_subdir, analysis_uuid, file_index,
                     outputs, warnings, *, load_sprite=None, dependencies=()):
    """Keep the indexed text even if rendering a PDF fails."""
    name = f'{analysis_uuid}_{file_index}_onewp.pdf'
    try:
        data = read_file_capped(source, max_bytes=MAX_DOCUMENT_BYTES)
        html, picture_warnings = convert_document(data, title, load_sprite)
        warnings.extend(picture_warnings)
        path = work_dir / name
        render_onewp_pdf(html, path)
        saved = worker.save_output_file(path, name, subdir=output_subdir)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        warnings.append(f'1st Word Plus PDF export failed: {exc}')
        return
    outputs.append({'type': 'document_pdf', 'filename': saved, 'name': f'{title}.pdf',
                    'tool': 'onewp', 'source_dependencies': sorted(dependencies)})
