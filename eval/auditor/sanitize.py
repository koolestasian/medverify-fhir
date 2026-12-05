"""Check every handoff before the auditor opens any of it.

Agent artifacts arrive as a tar archive the gateway wrote after the agent stopped (or, outside
Harbor, as a directory); trusted runner material may arrive as a tar archive. In both cases the whole input is inspected first, and
nothing is extracted, copied or opened unless every member is a plain directory or a regular
file without set-user-ID, set-group-ID or sticky bits, with one link, a relative path inside
the destination, and sizes within bounds. Symbolic links, hard links, devices, FIFOs and
sockets are refused, so a crafted handoff can neither redirect a read nor smuggle a privileged
executable into the verifier.

Tar keeps no link count, so the gateway records each regular file's in the PAX header
`medverify.nlink`: an agent archive must carry it on every file, and any value other than 1 is
refused. A gateway that would not archive an output tree (too large or too deep) says why in
the global PAX header `medverify.refused`, and that archive is refused whole.
"""

from __future__ import annotations

import os
import shutil
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_FILES = 4096
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_DEPTH = 16
SPECIAL_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX
NLINK = "medverify.nlink"
REFUSED = "medverify.refused"


class HandoffRejected(ValueError):
    """The handoff holds something the auditor must not open."""


@dataclass(frozen=True)
class Member:
    path: str
    directory: bool
    size: int


def _check_relative(name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in ("..", "") for part in path.parts) or "\\" in name:
        raise HandoffRejected(f"unsafe path {name!r}")
    if len(path.parts) > MAX_DEPTH:
        raise HandoffRejected(f"path too deep {name!r}")
    return path.as_posix()


def _bounds(members: list[Member]) -> None:
    if len(members) > MAX_FILES:
        raise HandoffRejected("too many entries")
    if any(m.size > MAX_FILE_BYTES for m in members) or sum(m.size for m in members) > MAX_TOTAL_BYTES:
        raise HandoffRejected("handoff too large")


def inspect_tree(root: Path) -> list[Member]:
    """lstat every entry under root without following anything; refuse what is not plain."""
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise HandoffRejected(f"{root.name} is not a plain directory")
    members: list[Member] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            relative = _check_relative(Path(entry.path).relative_to(root).as_posix())
            # A full lstat: on Windows the cached scandir result reports no link count.
            info = os.lstat(entry.path)
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                raise HandoffRejected(f"symbolic link {relative}")
            if mode & SPECIAL_BITS:
                raise HandoffRejected(f"set-user-ID, set-group-ID or sticky bit on {relative}")
            if stat.S_ISDIR(mode):
                members.append(Member(relative, True, 0))
                pending.append(Path(entry.path))
            elif stat.S_ISREG(mode):
                if info.st_nlink != 1:
                    raise HandoffRejected(f"hard-linked file {relative}")
                members.append(Member(relative, False, info.st_size))
            else:
                raise HandoffRejected(f"special file {relative}")
            _bounds(members)
    return sorted(members, key=lambda m: m.path)


def copy_tree(source: Path, destination: Path) -> list[Member]:
    """Inspect `source` completely, then copy its plain files into a new `destination`."""
    members = inspect_tree(source)
    destination.mkdir(mode=0o700)
    for member in members:
        target = destination / member.path
        if member.directory:
            target.mkdir(mode=0o700)
            continue
        with (source / member.path).open("rb") as reader:
            opened = os.fstat(reader.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_mode & SPECIAL_BITS or opened.st_size != member.size:
                raise HandoffRejected(f"{member.path} changed during the copy")
            with open(target, "xb") as writer:
                shutil.copyfileobj(reader, writer)
        os.chmod(target, 0o600)
    return members


def inspect_archive(archive: Path, *, agent_output: bool = False) -> list[Member]:
    """Read only the tar headers; refuse the archive if any member is not plain. For the agent's
    output, every regular file must carry the link count the gateway recorded."""
    members: list[Member] = []
    try:
        with tarfile.open(archive, "r:*") as tar:
            infos, headers = tar.getmembers(), dict(tar.pax_headers)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise HandoffRejected(f"unreadable archive: {error}") from error
    refused = headers.get(REFUSED) or next(
        (info.pax_headers[REFUSED] for info in infos if REFUSED in info.pax_headers), None)
    if refused is not None:
        raise HandoffRejected(f"the gateway refused the output: {refused}")
    for info in infos:
        name = _check_relative(info.name.rstrip("/"))
        if info.issym() or info.islnk():
            raise HandoffRejected(f"link member {name}")
        if info.mode & SPECIAL_BITS:
            raise HandoffRejected(f"set-user-ID, set-group-ID or sticky bit on {name}")
        if info.isdir():
            members.append(Member(name, True, 0))
        elif info.isreg():
            links = info.pax_headers.get(NLINK)
            if links is None and agent_output:
                raise HandoffRejected(f"no recorded link count for {name}")
            if links is not None and links != "1":
                raise HandoffRejected(f"hard-linked file {name}")
            members.append(Member(name, False, info.size))
        else:
            raise HandoffRejected(f"special member {name}")
        _bounds(members)
    names = [m.path for m in members]
    if len(names) != len(set(names)):
        raise HandoffRejected("repeated member name")
    return sorted(members, key=lambda m: m.path)


def extract_archive(archive: Path, destination: Path, *, agent_output: bool = False) -> list[Member]:
    """Inspect every header first, then write plain files with private modes into a new directory."""
    members = inspect_archive(archive, agent_output=agent_output)
    destination.mkdir(mode=0o700)
    by_name = {m.path: m for m in members}
    with tarfile.open(archive, "r:*") as tar:
        for info in tar.getmembers():
            name = info.name.rstrip("/")
            member = by_name[name]
            target = destination / name
            if member.directory:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = tar.extractfile(info)
            if source is None:
                raise HandoffRejected(f"unreadable member {name}")
            with source, open(target, "xb") as writer:
                shutil.copyfileobj(source, writer)
            os.chmod(target, 0o600)
    return members
