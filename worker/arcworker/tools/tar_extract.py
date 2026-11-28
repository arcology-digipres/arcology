"""Extract the files in a TAR archive inside the worker's write sandbox."""

import os
import re
import sys
import tarfile
from pathlib import Path


def validate_entry_path(name: str, fmt: str) -> None:
    """Reject absolute paths and parent traversal using either separator."""
    portable_name = name.replace('\\', '/')
    if (
        portable_name.startswith('/')
        or re.match(r'^[A-Za-z]:', portable_name)
        or '..' in portable_name.split('/')
    ):
        raise ValueError(f'Unsafe path in {fmt} archive: {name!r}')


class _TarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        # tarfile normally treats an invalid header after a valid one as EOF.
        try:
            return super().fromtarfile(archive)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError) as exc:
            raise tarfile.ReadError(str(exc)) from exc


def _destination(root: Path, name: str, *, link_target: bool = False) -> Path:
    validate_entry_path(name, 'TAR link target' if link_target else 'TAR')
    path = root / name
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f'TAR path crosses a symbolic link: {name!r}')
    return path


def _remove_leaf(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except IsADirectoryError:
        path.rmdir()


def _make_hardlink(path: Path, source: Path) -> None:
    if path != source:
        path.parent.mkdir(parents=True, exist_ok=True)
        _remove_leaf(path)
        os.link(source, path, follow_symlinks=False)


def _resolve_pending_links(
    pending: dict[Path, Path], files: set[Path], skipped: set[Path],
) -> int:
    """Resolve forward references, including chains, once their files exist."""
    skipped_count = 0
    while pending:
        path = next(iter(pending))
        chain = []
        while path in pending:
            chain.append(path)
            path = pending.pop(path)
        if path in files:
            for link in reversed(chain):
                _make_hardlink(link, path)
                files.add(link)
        elif path in skipped:
            skipped.update(chain)
            skipped_count += len(chain)
        else:
            raise ValueError(f'TAR hard link has no regular file target: {path}')
    return skipped_count


def _extract(input_path: Path, root: Path, mode: str) -> int:
    files: set[Path] = set()
    skipped: set[Path] = set()
    pending: dict[Path, Path] = {}
    skipped_count = 0
    with tarfile.open(input_path, mode, tarinfo=_TarInfo) as archive:
        for member in archive:
            path = _destination(root, member.name)
            pending.pop(path, None)
            if not (member.isdir() or member.isfile() or member.islnk()):
                # A filesystem backup can refer to its original root through
                # symlinks and can describe devices or FIFOs. Omit these entries
                # without leaving an older file at the same path.
                if path in files:
                    path.unlink()
                    files.remove(path)
                skipped.add(path)
                skipped_count += 1
                continue

            skipped.discard(path)
            if member.isdir():
                if path in files:
                    path.unlink()
                    files.remove(path)
                path.mkdir(parents=True, exist_ok=True)
                continue
            if path == root:
                raise ValueError(f'Invalid TAR file path: {member.name!r}')

            if member.islnk():
                source = _destination(root, member.linkname, link_target=True)
                if source in files:
                    _make_hardlink(path, source)
                    files.add(path)
                else:
                    _remove_leaf(path)
                    files.discard(path)
                    pending[path] = source
                continue

            path.parent.mkdir(parents=True, exist_ok=True)
            # Replace the directory entry before opening it for writing. Another
            # archived name may still refer to the previous inode via a hard link.
            _remove_leaf(path)
            archive.makefile(member, path)
            path.chmod((member.mode & 0o755) | 0o600)
            os.utime(path, (member.mtime, member.mtime))
            files.add(path)

        # The zero end marker can precede the compression footer. Read through
        # EOF so a truncated or corrupt compressed stream still fails.
        while archive.fileobj.read(1024 * 1024):
            pass
    return skipped_count + _resolve_pending_links(pending, files, skipped)


def main() -> int:
    input_path, output_dir, mode = sys.argv[1:]
    try:
        skipped_count = _extract(Path(input_path), Path(output_dir).resolve(strict=True), mode)
    except (tarfile.TarError, OSError, EOFError, ValueError, OverflowError, RuntimeError) as exc:
        print(f'Cannot extract TAR archive: {exc}', file=sys.stderr)
        return 1
    if skipped_count:
        print(f'Skipped {skipped_count} TAR entries (symbolic links, special files, or links to them)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
