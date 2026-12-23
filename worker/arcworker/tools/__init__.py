"""
Analysis tools package.

Contains wrappers for external analysis tools.
"""

from .acorn import extract_acorn
from .archives import (
    decompress_single_file,
    extract_7z,
    extract_arj,
    extract_cpio,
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
    read_zip_comment,
)
from .armovie import ArmovieParseError, file_has_armovie_magic, parse_armovie_header
from .base import (
    FileTooLargeError,
    SectorReader,
    compute_file_hash,
    compute_file_hash_full,
    exception_result,
    get_process_output,
    open_sector_reader,
    read_file_capped,
    run_and_build_result,
    run_tool,
    run_tool_with_output,
    tool_result,
)
from .documents import (
    html_to_text,
    pdf_to_text,
    ppt_to_text,
    riscos_impression_to_text,
    riscos_techwriter_to_text,
    rtf_to_text,
    word_to_text,
    xls_to_text,
)
from .extraction import (
    enumerate_extracted_files,
    extract_dos_7z,
    extract_iso_7z,
    parse_acorn_filename,
    process_inf_sidecars,
)
from .flux import (
    a2r_to_scp_gw,
    dfi_to_scp_hxcfe,
    flux_to_hfe_hxcfe,
    flux_to_imd_hxcfe,
    flux_visualisation_fluxfox,
    flux_visualisation_hxcfe,
    sector_image_to_raw_greaseweazle,
    sector_image_to_raw_greaseweazle_one_side,
)
from .fs_iso_riscos import parse_iso_riscos_filetypes
from .fs_riscos_armlock import detect_armlock, remove_armlock
from .images_acorn import (
    convert_draw,
    convert_replay_poster_sprite,
    convert_sprite,
    drawfile_used_fonts,
)
from .iso9660 import parse_iso9660_pvd
from .media_transcode import (
    extract_media_poster,
    probe_media,
    transcode_media_to_audio,
    transcode_media_to_mp4,
)
from .partition import (
    detect_acorn_adfs,
    detect_acorn_partitions,
    detect_fat_filesystem,
    detect_format_file_cmd,
    detect_partitions_sfdisk,
    read_fat_volume_label,
)
from .replay_transcode import transcode_armovie_to_audio, transcode_armovie_to_mp4
from .riscos_module import HelpParseError, ModuleParseError, decode_module

__all__ = [
    'ArmovieParseError',
    'parse_armovie_header',
    'file_has_armovie_magic',
    'word_to_text',
    'riscos_impression_to_text',
    'riscos_techwriter_to_text',
    'pdf_to_text',
    'xls_to_text',
    'ppt_to_text',
    'rtf_to_text',
    'html_to_text',
    'run_tool',
    'run_tool_with_output',
    'get_process_output',
    'compute_file_hash',
    'compute_file_hash_full',
    'open_sector_reader',
    'SectorReader',
    'read_file_capped',
    'FileTooLargeError',
    'tool_result',
    'run_and_build_result',
    'exception_result',
    'flux_visualisation_fluxfox',
    'flux_visualisation_hxcfe',
    'flux_to_imd_hxcfe',
    'flux_to_hfe_hxcfe',
    'dfi_to_scp_hxcfe',
    'a2r_to_scp_gw',
    'sector_image_to_raw_greaseweazle',
    'sector_image_to_raw_greaseweazle_one_side',
    'extract_acorn',
    'extract_dos_7z',
    'extract_iso_7z',
    'enumerate_extracted_files',
    'process_inf_sidecars',
    'parse_acorn_filename',
    'parse_iso_riscos_filetypes',
    'parse_iso9660_pvd',
    'detect_partitions_sfdisk',
    'detect_acorn_adfs',
    'detect_acorn_partitions',
    'detect_format_file_cmd',
    'detect_fat_filesystem',
    'read_fat_volume_label',
    'extract_riscosarc',
    'extract_tbafs',
    'extract_xfiles',
    'extract_zip',
    'extract_zip_riscos',
    'has_riscos_zip_metadata',
    'list_zip_member_names',
    'read_zip_comment',
    'extract_tar',
    'extract_cpio',
    'extract_rar',
    'extract_7z',
    'extract_lha',
    'extract_arj',
    'extract_zoo',
    'decompress_single_file',
    'detect_armlock',
    'remove_armlock',
    'convert_sprite',
    'convert_replay_poster_sprite',
    'convert_draw',
    'drawfile_used_fonts',
    'transcode_armovie_to_mp4',
    'transcode_armovie_to_audio',
    'probe_media',
    'transcode_media_to_mp4',
    'transcode_media_to_audio',
    'extract_media_poster',
    'decode_module',
    'HelpParseError',
    'ModuleParseError',
]

# vim: ts=4 sw=4 et
