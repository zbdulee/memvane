"""Retain a verified wiki card before replacement or retirement."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from memvane.kernel.atomic_rename import fsync_dir, rename_noreplace
from memvane.settings.api import compile_dir


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('invalid_archive_file')
    return info


def _publish(
    path: Path, data: bytes, directory: int, *, previous: os.stat_result | None = None,
) -> None:
    fd, temp = tempfile.mkstemp(prefix='.' + path.stem + '-', dir=path.parent)
    temp = Path(temp)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if previous is None:
            rename_noreplace(directory, temp.name, path.name)
        else:
            # A legacy archive can still change through its active name.
            current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
                    previous.st_dev, previous.st_ino, previous.st_ctime_ns):
                raise ValueError('archive_file_changed')
            os.replace(temp.name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        temp.unlink(missing_ok=True)


def archive_card(root: Path, card: Path, text: str, proof_hash: str) -> bool:
    """Durably retain old canonical bytes before retirement or replacement.

    The caller holds the card and wiki mutation locks and has compared the
    canonical bytes. An existing identical pair is reusable, and a copy
    replaces a legacy hard link before retirement can proceed.
    """
    archive = compile_dir(root, create=True)
    if archive is None:
        return False
    archive = archive / 'retired-wiki'
    archive.mkdir(mode=0o700, exist_ok=True)
    info = archive.lstat()
    if (archive.is_symlink() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        return False
    digest = hashlib.sha256((str(card.relative_to(root)) + '\0' +
                             proof_hash + '\0' + text).encode()).hexdigest()
    saved = archive / (digest + '.md')
    sidecar = archive / (digest + '.json')
    metadata = {'path': card.relative_to(root).as_posix(), 'proofHash': proof_hash}
    data = text.encode('utf-8')
    try:
        previous = _regular_file(saved)
        if previous is not None and saved.read_bytes() != data:
            return False
        sidecar_present = _regular_file(sidecar) is not None
        if sidecar_present and json.loads(sidecar.read_text(encoding='utf-8')) != metadata:
            return False
        directory = os.open(archive, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if previous is None or previous.st_nlink > 1:
                _publish(saved, data, directory, previous=previous)
            if not sidecar_present:
                _publish(sidecar, json.dumps(metadata, sort_keys=True).encode('utf-8'), directory)
            os.fsync(directory)
        finally:
            os.close(directory)
        fsync_dir(archive.parent)
    except (OSError, ValueError):
        return False
    return True
