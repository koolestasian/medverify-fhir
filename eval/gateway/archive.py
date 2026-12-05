"""Archive a directory with its metadata intact, for the auditor to judge.

The gateway archives the agent's output directory after the agent container has stopped, and
its own handoff directory, into tar files the verifier receives unchanged (Harbor copies a
single-file artifact byte for byte, while a directory artifact loses set-ID bits and escaping
links on the way). Nothing here decides what is acceptable: every entry is recorded as it is,
so the auditor's own checks (eval/auditor/sanitize.py) see a symbolic link as a link, a
set-user-ID file with its mode, and a hard-linked file with its link count.

The walk never resolves a path the agent could have changed. On Linux every directory is opened
relative to its already-open parent with O_DIRECTORY and O_NOFOLLOW, entries are examined with
fstatat without following links, and regular files are opened relative to their directory with
O_NOFOLLOW and O_NONBLOCK and must still be the inode the walk saw. A directory swapped for a
link between listing and descent therefore fails to open rather than leading outside the tree,
and an entry on another file system is refused. (Where the platform lacks these calls, as on
Windows test hosts, the walk uses paths; the gateway runs on Linux.) Each regular file's link
count goes into the PAX header `medverify.nlink`. If the tree exceeds the bounds or changes
while it is read, the archive holds only a marker and a global PAX header `medverify.refused`
says why; archiving never fails on anything the agent controls.
"""

from __future__ import annotations

import io
import os
import stat
import tarfile
from collections.abc import Iterator
from pathlib import Path

MAX_FILES = 4096
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_DEPTH = 16
NLINK = "medverify.nlink"
KIND = "medverify.kind"
REFUSED = "medverify.refused"
FILE_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
              | getattr(os, "O_BINARY", 0))
DIRECTORY_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                   | getattr(os, "O_CLOEXEC", 0))
RELATIVE = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.scandir in os.supports_fd


class Refusal(Exception):
    """The tree cannot be archived as it is; the archive says why and holds nothing."""


class _Reader(io.RawIOBase):
    """Exactly `size` bytes from an open descriptor; a short file is a refusal."""

    def __init__(self, fd: int, size: int) -> None:
        self.fd, self.left = fd, size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        if self.left <= 0:
            return 0
        data = os.read(self.fd, min(len(buffer), self.left))
        if not data:
            raise Refusal("a file shrank while it was archived")
        buffer[: len(data)] = data
        self.left -= len(data)
        return len(data)


def _info(name: str, status: os.stat_result) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.mode = stat.S_IMODE(status.st_mode)
    info.mtime = int(status.st_mtime)
    info.uid, info.gid = status.st_uid, status.st_gid
    return info


class _Walk:
    def __init__(self, tar: tarfile.TarFile, root: Path) -> None:
        self.tar, self.root = tar, root
        self.count = 0
        self.total = 0
        self.device = os.lstat(root).st_dev

    def _names(self, directory: int | Path) -> Iterator[str]:
        with os.scandir(directory) as entries:
            return iter(sorted(entry.name for entry in entries))

    def _stat(self, directory: int | Path, name: str) -> os.stat_result:
        if isinstance(directory, int):
            return os.stat(name, dir_fd=directory, follow_symlinks=False)
        return os.lstat(directory / name)

    def _open(self, directory: int | Path, name: str, flags: int) -> int:
        if isinstance(directory, int):
            return os.open(name, flags, dir_fd=directory)
        return os.open(directory / name, flags)

    def _readlink(self, directory: int | Path, name: str) -> str:
        if isinstance(directory, int):
            return os.readlink(name, dir_fd=directory)
        return os.readlink(directory / name)

    def walk(self, directory: int | Path, prefix: str, depth: int) -> None:
        for name in self._names(directory):
            relative = f"{prefix}{name}"
            status = self._stat(directory, name)
            if status.st_dev != self.device:
                raise Refusal(f"{relative} is on another file system")
            self.count += 1
            if self.count > MAX_FILES:
                raise Refusal("too many entries")
            if depth + 1 > MAX_DEPTH:
                raise Refusal(f"path too deep {relative!r}")
            mode = status.st_mode
            info = _info(relative, status)
            if stat.S_ISLNK(mode):
                info.type = tarfile.SYMTYPE
                info.linkname = self._readlink(directory, name)
                self.tar.addfile(info)
            elif stat.S_ISDIR(mode):
                info.type = tarfile.DIRTYPE
                self.tar.addfile(info)
                self._descend(directory, name, status, f"{relative}/", depth + 1)
            elif stat.S_ISREG(mode):
                self._file(directory, name, relative, status)
            else:
                info.type = tarfile.CHRTYPE if stat.S_ISCHR(mode) else tarfile.BLKTYPE if stat.S_ISBLK(mode) \
                    else tarfile.FIFOTYPE
                info.pax_headers = {KIND: "socket" if stat.S_ISSOCK(mode) else "special"}
                self.tar.addfile(info)

    def _descend(self, directory: int | Path, name: str, status: os.stat_result, prefix: str, depth: int) -> None:
        if not isinstance(directory, int):
            self.walk(directory / name, prefix, depth)
            return
        fd = self._open(directory, name, DIRECTORY_FLAGS)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (status.st_dev, status.st_ino) or not stat.S_ISDIR(opened.st_mode):
                raise Refusal(f"{prefix.rstrip('/')} changed while it was archived")
            self.walk(fd, prefix, depth)
        finally:
            os.close(fd)

    def _file(self, directory: int | Path, name: str, relative: str, status: os.stat_result) -> None:
        fd = self._open(directory, name, FILE_FLAGS)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (status.st_dev, status.st_ino) or not stat.S_ISREG(opened.st_mode):
                raise Refusal(f"{relative} changed while it was archived")
            self.total += opened.st_size
            if opened.st_size > MAX_FILE_BYTES or self.total > MAX_TOTAL_BYTES:
                raise Refusal("output too large")
            info = _info(relative, opened)
            info.type = tarfile.REGTYPE
            info.size = opened.st_size
            info.pax_headers = {NLINK: str(opened.st_nlink)}
            self.tar.addfile(info, io.BufferedReader(_Reader(fd, opened.st_size)))
        finally:
            os.close(fd)


def _write(destination: Path, root: Path | None, refused: str | None) -> None:
    temporary = destination.with_name(destination.name + ".partial")
    with open(temporary, "wb") as handle:
        headers = {REFUSED: refused} if refused else {}
        with tarfile.open(fileobj=handle, mode="w", format=tarfile.PAX_FORMAT, pax_headers=headers) as tar:
            if refused:
                # tar needs one member after a global header; this one is never extracted.
                marker = tarfile.TarInfo(".medverify-refused")
                marker.type, marker.pax_headers = tarfile.FIFOTYPE, {REFUSED: refused}
                tar.addfile(marker)
            if root is not None:
                walk = _Walk(tar, root)
                if RELATIVE:
                    fd = os.open(root, DIRECTORY_FLAGS)
                    try:
                        walk.walk(fd, "", 0)
                    finally:
                        os.close(fd)
                else:
                    walk.walk(root, "", 0)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, destination)


def refused_archive(destination: Path, reason: str) -> None:
    """An archive with no members whose global header says why the tree was not archived."""
    _write(destination, None, reason)


def archive_tree(root: Path, destination: Path) -> None:
    """Write `destination` atomically: a PAX tar of everything under `root`, as it is, or, if
    that cannot be done, a refused archive. Never raises for the tree's contents."""
    try:
        _write(destination, root, None)
    except (Refusal, OSError, ValueError) as error:
        refused_archive(destination, str(error) or type(error).__name__)
