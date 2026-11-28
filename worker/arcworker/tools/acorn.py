"""Structured, multi-volume Acorn filesystem extraction."""

import json
import subprocess
from pathlib import Path
from ..exceptions import JobCancelledException
from .base import exception_result, run_tool_with_output, tool_result
from .extraction import process_inf_sidecars
from .partition import detect_acorn_adfs, detect_non_acorn_filesystem


def acorn_volume_format(volume: dict) -> tuple[str, str]:
    """Return the catalogue filesystem and an evidence-based description."""
    fs = volume['filesystem']
    if fs == 'FileCore':
        if volume.get('adfs_subformat') in ('S', 'M', 'L', 'D', 'E', 'F', 'E+', 'F+', 'G'):
            return 'adfs', f"Acorn ADFS {volume['adfs_subformat']}"
        return 'adfs', (
            f"Acorn ADFS ({volume['map_type']} map, {volume['dir_type']} directories)"
        )
    if fs in ('AFS2', 'AFS3'):
        return 'afs', f'Acorn {fs}'
    if fs == 'DFS':
        return 'dfs', 'Acorn DFS'
    raise ValueError(f'Unsupported Acorn filesystem: {fs}')


def _volumes(stdout: str) -> list[dict]:
    volumes = json.loads(stdout)
    if not isinstance(volumes, list) or not volumes:
        raise ValueError('Expected a non-empty JSON volume list')
    labels = set()
    for volume in volumes:
        label = volume['partition']
        # Labels become directory components in multi-volume extractions.
        if label not in ('ADFS', 'AFS', 'DFS') or label in labels:
            raise ValueError(f'Invalid or duplicate volume label: {label!r}')
        labels.add(label)
        acorn_volume_format(volume)
    return volumes


def _identify_subformat(volumes: list[dict], input_path: Path, *,
                        reject_conflicts: bool = True) -> list[dict]:
    """Keep validated standard formats when the two parsers agree on structure."""
    if all(v['filesystem'] == 'DFS' for v in volumes):
        if reject_conflicts and detect_non_acorn_filesystem(input_path):
            raise ValueError('DFS heuristic conflicts with a recognised non-Acorn filesystem')
        for volume in volumes:
            sides = {'single-sided': 1, 'double-sided': 2}.get(volume['dir_type'])
            # DFS sector addresses and catalogue capacity have 11 bits per
            # side. Do not accept an arbitrary hard disc as an empty floppy.
            # Do not require exact catalogue/image size equality either:
            # trimmed dumps and Watford/padded images legitimately differ.
            limit = 2048 * 256 * sides if sides else 0
            declared = volume.get('disc_size')
            if (not isinstance(declared, int) or not 0 < declared <= limit
                    or input_path.stat().st_size > limit):
                raise ValueError('DFS heuristic exceeds its addressable disc capacity')
    if any(v['filesystem'] == 'FileCore' for v in volumes):
        detected = detect_acorn_adfs(input_path)
        for volume in volumes:
            if (volume['filesystem'] == 'FileCore'
                    and detected.get('adfs_subformat')
                    and detected.get('adfs_variant') == volume['map_type'] + '_map'
                    and detected.get('directory_type') == volume['dir_type']):
                volume['adfs_subformat'] = detected['adfs_subformat']
    return volumes


def probe_acorn_volumes(input_path: Path, *, timeout: int | None = None) -> dict:
    process_output = None
    try:
        result, process_output = run_tool_with_output([
            'acornfsextract', 'info', str(input_path), '--format', 'json',
        ], timeout=timeout, write_dirs=())
        if result.returncode:
            # The CLI reserves 2 for an unrecognised image. Operational
            # failures (including signals) must not masquerade as no evidence.
            return tool_result(False, tool='acornfsextract',
                               probe_status='no_match' if result.returncode == 2 else 'error',
                               error=('Unrecognised Acorn image' if result.returncode == 2
                                      else f'Acorn probe failed (exit {result.returncode})'),
                               process_output=process_output)
        return tool_result(True, tool='acornfsextract', process_output=process_output,
                           volumes=_identify_subformat(_volumes(result.stdout), input_path,
                                                       reject_conflicts=False))
    except JobCancelledException:
        raise
    except FileNotFoundError:
        return tool_result(False, tool='acornfsextract', probe_status='unavailable',
                           error='acornfsextract not installed')
    except (ValueError, KeyError, TypeError) as exc:
        return tool_result(False, tool='acornfsextract', probe_status='rejected',
                           error=str(exc), process_output=process_output)
    except Exception:
        result = exception_result('acornfsextract', 'Cannot inspect Acorn volumes',
                                  process_output=process_output)
        result['probe_status'] = 'error'
        return result


def verify_dfs_catalogue(input_path: Path, *, timeout: int) -> bool:
    """Require a non-empty DFS catalogue with every file readable."""
    try:
        result, _ = run_tool_with_output([
            'acornfsextract', 'verify', str(input_path), '--format', 'json',
        ], timeout=timeout, write_dirs=())
        if result.returncode:
            return False
        volumes = json.loads(result.stdout)
        return bool(volumes and all(
            volume['partition'] == 'DFS' and volume['unreadable'] == 0 for volume in volumes
        ) and any(volume['files'] > 0 for volume in volumes))
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return False


def extract_acorn(input_path: Path, output_dir: Path) -> dict:
    """Extract all volumes, preserving full-image addresses for ADFS/AFS hybrids."""
    output_dir.mkdir(parents=True, exist_ok=True)
    process_output = None
    try:
        result, process_output = run_tool_with_output([
            'acornfsextract', 'extract', str(input_path), '--output', str(output_dir),
            '--inf', '--format', 'json',
        ], write_dirs=(output_dir,))
        if result.returncode:
            return tool_result(False, tool='acornfsextract',
                               error='Acorn extraction failed', process_output=process_output)
        volumes = _identify_subformat(_volumes(result.stdout), input_path)
        all_metadata = {}
        for volume in volumes:
            root = output_dir / volume['partition'] if len(volumes) > 1 else output_dir
            metadata = process_inf_sidecars(root)
            for entry in metadata.values():
                # INF contains native FileCore flags; the catalogue stores
                # OS_File flags, as emitted by the previous extractor.
                raw = entry.get('attributes')
                if raw is not None:
                    attrs = int(raw, 16)
                    attrs = (attrs & 0x33) | ((attrs & 4) << 1) | (
                        ((attrs & 0x40) >> 4) if volume['dir_type'] == 'old' else 0
                    )
                    if volume['filesystem'] == 'DFS':
                        attrs |= 3  # DFS files are readable/writable unless locked.
                    entry['attributes'] = f'{attrs:02X}' if attrs else None
            volume['output_dir'] = str(root)
            volume['inf_metadata'] = metadata
            prefix = f"{volume['partition']}/" if len(volumes) > 1 else ''
            all_metadata.update({prefix + path: entry for path, entry in metadata.items()})
        return tool_result(True, tool='acornfsextract', process_output=process_output,
                           output_dir=str(output_dir), volumes=volumes,
                           inf_metadata=all_metadata,
                           file_count=sum(v['files_extracted'] for v in volumes))
    except JobCancelledException:
        raise
    except Exception:
        return exception_result('acornfsextract', 'Cannot extract Acorn volumes',
                                process_output=process_output)


# vim: ts=4 sw=4 et
