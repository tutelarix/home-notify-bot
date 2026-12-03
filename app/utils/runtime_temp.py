"""
Keep a bot process's working files in its own release directory.
"""

import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from importlib import import_module
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISREG
from threading import Event, Thread
from time import time
from typing import BinaryIO
from uuid import uuid4

from app.utils.logging import LOGGER_NAME

_LOGGER = logging.getLogger(LOGGER_NAME)
_PRIVATE_DIRECTORY_MODE = 0o700
_RETENTION_SECONDS = 24 * 60 * 60
_CLEANUP_INTERVAL_SECONDS = 60 * 60
_TEMP_VARIABLES = ("TMPDIR", "TEMP", "TMP")
_WORKSPACE_NAME = re.compile(r"run-[0-9a-f]{32}")
_WORKSPACE_MARKER = ".home-notify-workspace"
_WINDOWS_LIST_DIRECTORY = 0x00000001
_WINDOWS_SHARE_READ_WRITE = 0x00000003
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_OPEN_DIRECTORY = 0x02000000
_WINDOWS_OPEN_REPARSE_POINT = 0x00200000

type _DirectoryIdentity = tuple[int, int]


@contextmanager
def release_temp_directory(
    release: Path, *, prepare: bool = True
) -> Iterator[Path | None]:
    """
    Set a private working directory for one bot process and its children.

    :param release: Root of the launched release.
    :param prepare: Create a workspace for this process as well as cleaning old ones.
    :yields: This process's working directory, or None for cleanup only.
    :raises OSError: If the release cannot provide a safe temporary directory.
    """
    root = release.absolute() / "tmp"
    if prepare:
        root.mkdir(mode=_PRIVATE_DIRECTORY_MODE, exist_ok=True)
    try:
        status = root.lstat()
    except FileNotFoundError:
        if prepare:
            raise
        yield None
        return
    if not _ordinary_directory(status):
        raise OSError(
            "The release temporary directory must be a directory, not a link."
        )
    if os.name != "nt" and status.st_mode & 0o022:
        raise OSError("The release temporary directory is writable by other users.")
    root_identity = (status.st_dev, status.st_ino)

    _remove_stale_runs(root, root_identity)
    with _scheduled_cleanup(root, root_identity):
        if not prepare:
            yield None
        else:
            with (
                _working_directory(root, root_identity) as working,
                _temporary_environment(working),
            ):
                yield working


@contextmanager
def _working_directory(root: Path, root_identity: _DirectoryIdentity) -> Iterator[Path]:
    working = root / f"run-{uuid4().hex}"
    identity = _publish_workspace(working, root_identity)
    initializing_marker = None
    owner = None
    try:
        with (
            _pinned_directory(root, root_identity) as root_fd,
            _pinned_directory(working, identity, parent_fd=root_fd) as work_fd,
            _locked_marker(working, work_fd, initializing=True) as lease,
        ):
            if lease is None:
                raise OSError("Could not reserve the release temporary directory.")
            if os.listdir(working if work_fd is None else work_fd) != [
                _WORKSPACE_MARKER
            ]:
                raise OSError("The new release temporary directory is not empty.")
            status = os.fstat(lease.fileno())
            initializing_marker = (status.st_dev, status.st_ino)
            if not _marker_is_current(working, work_fd, initializing_marker):
                raise OSError("The release temporary directory has changed.")
            lease.seek(0)
            lease.write(_marker_value(working.name))
            lease.truncate()
            lease.flush()
            owner = initializing_marker
            yield working
    finally:
        if owner is not None:
            _clean_workspace(working, identity, root_identity, owner=owner)
        elif initializing_marker is not None:
            with suppress(OSError), _pinned_directory(root, root_identity) as root_fd:
                _discard_initializing_workspace(
                    working, identity, root_fd, initializing_marker
                )


@contextmanager
def _temporary_environment(working: Path) -> Iterator[None]:
    previous_directory = tempfile.tempdir
    previous_environment = {key: os.environ.get(key) for key in _TEMP_VARIABLES}
    try:
        tempfile.tempdir = str(working)
        for key in _TEMP_VARIABLES:
            os.environ[key] = str(working)
        yield
    finally:
        tempfile.tempdir = previous_directory
        for key, value in previous_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def _scheduled_cleanup(root: Path, identity: _DirectoryIdentity) -> Iterator[None]:
    stopped = Event()
    cleanup = Thread(target=_run_cleanup, args=(root, identity, stopped), daemon=True)
    cleanup.start()
    try:
        yield
    finally:
        stopped.set()
        cleanup.join()


def _run_cleanup(root: Path, identity: _DirectoryIdentity, stopped: Event) -> None:
    while not stopped.wait(_CLEANUP_INTERVAL_SECONDS):
        _remove_stale_runs(root, identity)


def _directory_identity(path: Path) -> _DirectoryIdentity:
    status = path.lstat()
    if not _ordinary_directory(status):
        raise OSError("The release temporary directory has changed.")
    return status.st_dev, status.st_ino


def _is_reparse_point(status: os.stat_result) -> bool:
    return bool(getattr(status, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def _ordinary_directory(status: os.stat_result) -> bool:
    return S_ISDIR(status.st_mode) and not _is_reparse_point(status)


def _publish_workspace(
    working: Path, root_identity: _DirectoryIdentity
) -> _DirectoryIdentity:
    # An incomplete setup is invisible to the stale-workspace scan.
    root = working.parent
    pending = root / f".pending-{uuid4().hex}"
    with _pinned_directory(root, root_identity) as root_fd:
        os.mkdir(
            pending if root_fd is None else pending.name,
            mode=_PRIVATE_DIRECTORY_MODE,
            dir_fd=root_fd,
        )
        identity = _directory_identity(pending)
        marker_identity = None
        try:
            with _pinned_directory(pending, identity, parent_fd=root_fd) as work_fd:
                directory = pending if work_fd is None else work_fd
                descriptor = os.open(
                    _marker_path(pending, work_fd),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                    dir_fd=work_fd,
                )
                try:
                    status = os.fstat(descriptor)
                    marker_identity = (status.st_dev, status.st_ino)
                    if os.listdir(directory) != [_WORKSPACE_MARKER]:
                        raise OSError(
                            "The new release temporary directory is not empty."
                        )
                    marker = _marker_value(working.name, initializing=True)
                    if os.write(descriptor, marker) != len(marker):
                        raise OSError("Could not write the temporary workspace marker.")
                finally:
                    os.close(descriptor)
                if os.listdir(directory) != [_WORKSPACE_MARKER]:
                    raise OSError("The new release temporary directory is not empty.")
            if _directory_identity(pending) != identity or os.path.lexists(working):
                raise OSError("The release temporary directory has changed.")
            os.rename(
                pending if root_fd is None else pending.name,
                working if root_fd is None else working.name,
                src_dir_fd=root_fd,
                dst_dir_fd=root_fd,
            )
        except OSError:
            _discard_initializing_workspace(pending, identity, root_fd, marker_identity)
            raise
    return identity


def _discard_initializing_workspace(
    pending: Path,
    identity: _DirectoryIdentity,
    root_fd: int | None,
    marker_identity: _DirectoryIdentity | None,
) -> None:
    with suppress(OSError):
        with _pinned_directory(pending, identity, parent_fd=root_fd) as work_fd:
            directory = pending if work_fd is None else work_fd
            if (
                marker_identity is not None
                and os.listdir(directory) == [_WORKSPACE_MARKER]
                and _marker_is_current(pending, work_fd, marker_identity)
            ):
                os.unlink(_marker_path(pending, work_fd), dir_fd=work_fd)
        if _directory_identity(pending) == identity:
            os.rmdir(pending if root_fd is None else pending.name, dir_fd=root_fd)


def _marker_path(working: Path, work_fd: int | None) -> str | Path:
    return working / _WORKSPACE_MARKER if work_fd is None else _WORKSPACE_MARKER


def _marker_value(name: str, *, initializing: bool = False) -> bytes:
    return (b"initializing " if initializing else b"") + name.encode("ascii")


def _marker_is_current(
    working: Path, work_fd: int | None, identity: _DirectoryIdentity
) -> bool:
    try:
        status = os.stat(
            _marker_path(working, work_fd), dir_fd=work_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return False
    return (
        S_ISREG(status.st_mode)
        and not _is_reparse_point(status)
        and (status.st_dev, status.st_ino) == identity
    )


@contextmanager
def _locked_marker(
    working: Path,
    work_fd: int | None,
    *,
    stale_before: float | None = None,
    initializing: bool = False,
) -> Iterator[BinaryIO | None]:
    marker = _marker_path(working, work_fd)
    try:
        status = os.stat(marker, dir_fd=work_fd, follow_symlinks=False)
        flags = (
            os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        descriptor = (
            os.open(marker, flags, dir_fd=work_fd)
            if S_ISREG(status.st_mode) and not _is_reparse_point(status)
            else None
        )
    except FileNotFoundError:
        descriptor = None
    if descriptor is None:
        yield None
        return
    with os.fdopen(descriptor, "r+b") as lease:
        opened = os.fstat(lease.fileno())
        expected = _marker_value(working.name, initializing=initializing)
        if (
            not S_ISREG(opened.st_mode)
            or _is_reparse_point(opened)
            or not os.path.samestat(status, opened)
            or (stale_before is not None and opened.st_mtime > stale_before)
            or not _try_lock(lease)
        ):
            yield None
        else:
            lease.seek(0)
            yield lease if lease.read(len(expected) + 1) == expected else None


@contextmanager
def _pinned_directory(
    path: Path, identity: _DirectoryIdentity, *, parent_fd: int | None = None
) -> Iterator[int | None]:
    if sys.platform == "win32":
        with _windows_directory_handle(path):
            if _directory_identity(path) != identity:
                raise OSError("The release temporary directory has changed.")
            yield None
    else:
        name = path.name if parent_fd is not None else path
        descriptor = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
        try:
            status = os.fstat(descriptor)
            if (status.st_dev, status.st_ino) != identity:
                raise OSError("The release temporary directory has changed.")
            yield descriptor
        finally:
            os.close(descriptor)


@contextmanager
def _windows_directory_handle(path: Path) -> Iterator[None]:
    ctypes = import_module("ctypes")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create.restype = ctypes.c_void_p
    close = kernel.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close.restype = ctypes.c_int
    # Excluding delete sharing pins the directory while its contents are removed.
    handle = create(
        str(path),
        _WINDOWS_LIST_DIRECTORY,
        _WINDOWS_SHARE_READ_WRITE,
        None,
        _WINDOWS_OPEN_EXISTING,
        _WINDOWS_OPEN_DIRECTORY | _WINDOWS_OPEN_REPARSE_POINT,
        None,
    )
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error()) from None
    try:
        yield
    finally:
        close(handle)


def _try_lock(lease: BinaryIO) -> bool:
    # The lock is released when the file closes, including on process exit.
    try:
        if os.name == "nt":
            msvcrt = import_module("msvcrt")
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl = import_module("fcntl")
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _remove_stale_runs(root: Path, identity: _DirectoryIdentity) -> None:
    deadline = time() - _RETENTION_SECONDS
    try:
        if _directory_identity(root) != identity:
            return
        for working in root.iterdir():
            if not _WORKSPACE_NAME.fullmatch(working.name):
                continue
            _remove_stale_run(working, deadline, identity)
    except OSError:
        _LOGGER.warning("Could not inspect the release temporary directory.")


def _remove_stale_run(
    working: Path, deadline: float, root_identity: _DirectoryIdentity
) -> None:
    try:
        status = working.lstat()
        if not _ordinary_directory(status) or status.st_mtime > deadline:
            return
        _clean_workspace(
            working,
            (status.st_dev, status.st_ino),
            root_identity,
            stale_before=deadline,
        )
    except FileNotFoundError:
        pass
    except OSError:
        _LOGGER.warning("Could not inspect a release temporary directory.")


def _clean_workspace(
    working: Path,
    identity: _DirectoryIdentity,
    root_identity: _DirectoryIdentity,
    *,
    owner: _DirectoryIdentity | None = None,
    stale_before: float | None = None,
) -> None:
    try:
        with _pinned_directory(working.parent, root_identity) as root_fd:
            with _pinned_directory(working, identity, parent_fd=root_fd) as work_fd:
                with _locked_marker(
                    working, work_fd, stale_before=stale_before
                ) as lease:
                    if lease is None:
                        return
                    status = os.fstat(lease.fileno())
                    marker_identity = (status.st_dev, status.st_ino)
                    if owner is not None and marker_identity != owner:
                        return
                    for name in os.listdir(working if work_fd is None else work_fd):
                        if name == _WORKSPACE_MARKER:
                            continue
                        if not _marker_is_current(working, work_fd, marker_identity):
                            return
                        with suppress(FileNotFoundError):
                            if work_fd is None:
                                _remove_windows_child(working / name)
                            else:
                                status = os.stat(
                                    name, dir_fd=work_fd, follow_symlinks=False
                                )
                                if S_ISDIR(status.st_mode):
                                    shutil.rmtree(name, dir_fd=work_fd)
                                else:
                                    os.unlink(name, dir_fd=work_fd)
                if not _marker_is_current(working, work_fd, marker_identity):
                    return
                os.unlink(_marker_path(working, work_fd), dir_fd=work_fd)
            path = working if root_fd is None else working.name
            status = os.stat(path, dir_fd=root_fd, follow_symlinks=False)
            if (status.st_dev, status.st_ino) != identity:
                return
            os.rmdir(path, dir_fd=root_fd)
    except FileNotFoundError:
        pass
    except OSError:
        _LOGGER.warning("Could not remove a release temporary directory.")


def _remove_windows_child(path: Path) -> None:
    status = path.lstat()
    if _ordinary_directory(status):
        identity = (status.st_dev, status.st_ino)
        # Keep each ancestor pinned until its contents have been removed.
        with _pinned_directory(path, identity):
            for child in path.iterdir():
                with suppress(FileNotFoundError):
                    _remove_windows_child(child)
        if _directory_identity(path) == identity:
            path.rmdir()
    elif S_ISDIR(status.st_mode):
        path.rmdir()
    else:
        path.unlink()
