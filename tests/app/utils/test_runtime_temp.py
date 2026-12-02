"""
Verify cleanup of abandoned release working directories.
"""

import errno
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep, time
from typing import BinaryIO
from unittest.mock import Mock

import pytest

from app.bot.application import run_bot
from app.core.config import Config, HikvisionConfig, HikvisionRecorder
from app.utils.runtime_temp import release_temp_directory

_MARKER_NAME = ".home-notify-workspace"
_RUN = """
import os
import sys
from pathlib import Path
from app.utils.runtime_temp import release_temp_directory

release = Path(sys.argv[1])
phase = sys.argv[2]
if phase == 'setup-crash':
    mkdir = os.mkdir

    def stop_after_creating_pending_directory(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if Path(path).name.startswith('.pending-'):
            print(release / 'tmp' / Path(path).name, flush=True)
            os._exit(0)

    os.mkdir = stop_after_creating_pending_directory
elif phase == 'cleanup-crash':
    rmdir = os.rmdir

    def stop_before_removing_workspace(path, *args, **kwargs):
        if Path(path).name.startswith('run-'):
            os._exit(0)
        rmdir(path, *args, **kwargs)

    os.rmdir = stop_before_removing_workspace

with release_temp_directory(release) as working:
    assert working is not None
    (working / 'fixture.mp4').write_bytes(b'test')
    print(working, flush=True)
    if phase == 'crash':
        os._exit(0)
    if phase == 'active':
        sys.stdin.read()
"""


def _age(entries: set[Path]) -> None:
    yesterday = time() - 25 * 60 * 60
    for path in entries:
        os.utime(path, (yesterday, yesterday))


def _abandon_run(release: Path, phase: str = "crash") -> Path:
    child = subprocess.run(
        [sys.executable, "-c", _RUN, str(release), phase],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return Path(child.stdout.strip())


def test_start_removes_stale_runs_and_preserves_active_work(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    abandoned = _abandon_run(tmp_path)
    recent = _abandon_run(tmp_path)
    foreign = root / "notes"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("keep", encoding="ascii")
    _age({foreign})

    with subprocess.Popen(
        [sys.executable, "-c", _RUN, str(tmp_path), "active"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            until = monotonic() + 10
            while monotonic() < until:
                active = [
                    p.parent
                    for p in root.glob("*/fixture.mp4")
                    if p.parent not in {abandoned, recent}
                ]
                if active:
                    break
                assert holder.poll() is None
                sleep(0.01)
            else:
                pytest.fail("The active process did not create its work file.")
            (active_run,) = active
            _age(
                {
                    abandoned,
                    abandoned / _MARKER_NAME,
                    active_run,
                    active_run / _MARKER_NAME,
                }
            )

            with release_temp_directory(tmp_path):
                assert not abandoned.exists()
                assert recent.exists()
                assert (active_run / "fixture.mp4").is_file()
                assert (foreign / "keep.txt").read_text(encoding="ascii") == "keep"
        finally:
            holder.communicate(timeout=10)
    assert holder.returncode == 0
    assert not active_run.exists()


def test_running_cleanup_removes_newly_expired_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    abandoned = _abandon_run(tmp_path)
    monkeypatch.setattr("app.utils.runtime_temp._CLEANUP_INTERVAL_SECONDS", 0.02)

    with release_temp_directory(tmp_path) as active:
        assert active is not None
        assert abandoned.is_dir()
        _age({abandoned, abandoned / _MARKER_NAME})
        until = monotonic() + 5
        while abandoned.exists() and monotonic() < until:
            sleep(0.01)

        assert not abandoned.exists()
        assert active.is_dir()


@pytest.mark.parametrize("replacement_marker", [False, True])
def test_cleanup_preserves_directory_substituted_after_a_crash(
    tmp_path: Path, replacement_marker: bool
) -> None:
    abandoned = _abandon_run(tmp_path)
    abandoned.rename(tmp_path / "moved")
    abandoned.mkdir()
    keep = abandoned / "unrelated.txt"
    keep.write_text("keep", encoding="ascii")
    age = {abandoned}
    if replacement_marker:
        marker = abandoned / _MARKER_NAME
        marker.write_bytes(b"another run")
        age.add(marker)
    _age(age)

    with release_temp_directory(tmp_path):
        assert keep.read_text(encoding="ascii") == "keep"


def test_setup_leaves_substituted_nonempty_workspace_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    substitutions: list[Path] = []
    open_file = os.open

    def add_before_marking(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        descriptor = open_file(path, flags, mode, dir_fd=dir_fd)
        if os.fsdecode(path).endswith(_MARKER_NAME) and flags & os.O_CREAT:
            (pending,) = (tmp_path / "tmp").glob(".pending-*")
            (pending / "keep.txt").write_text("keep", encoding="ascii")
            substitutions.append(pending)
        return descriptor

    monkeypatch.setattr(os, "open", add_before_marking)
    with pytest.raises(OSError, match="not empty"), release_temp_directory(tmp_path):
        pytest.fail("A replacement directory was accepted for media storage.")

    (replacement,) = substitutions
    keep = replacement / "keep.txt"
    assert keep.read_text(encoding="ascii") == "keep"
    assert not list((tmp_path / "tmp").glob("run-*"))
    _age({replacement, replacement / _MARKER_NAME})
    with release_temp_directory(tmp_path, prepare=False):
        assert keep.read_text(encoding="ascii") == "keep"


def test_setup_does_not_claim_files_added_while_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = os.rename
    keep_files: list[Path] = []

    def add_during_rename(
        src: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        dst: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        source = Path(os.fsdecode(src))
        destination = Path(os.fsdecode(dst))
        if source.name.startswith(".pending-"):
            root = tmp_path / "tmp"
            (root / source / "keep.txt").write_text("keep", encoding="ascii")
            keep_files.append(root / destination / "keep.txt")
        rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", add_during_rename)
    with pytest.raises(OSError, match="not empty"), release_temp_directory(tmp_path):
        pytest.fail("The workspace was activated with an unrelated file.")

    (keep,) = keep_files
    _age({keep.parent, keep.parent / _MARKER_NAME})
    with release_temp_directory(tmp_path, prepare=False):
        assert keep.read_text(encoding="ascii") == "keep"


def test_shutdown_ignores_an_unrelated_file_next_to_a_workspace(tmp_path: Path) -> None:
    with release_temp_directory(tmp_path) as run:
        assert run is not None
        outside = run.with_suffix(".lock")
        outside.write_text("keep", encoding="ascii")
    assert outside.read_text(encoding="ascii") == "keep"
    assert not run.exists()


@pytest.mark.skipif(os.name == "nt", reason="Requires renaming a locked marker.")
def test_shutdown_preserves_workspace_with_replaced_marker(tmp_path: Path) -> None:
    with release_temp_directory(tmp_path) as run:
        assert run is not None
        marker = run / _MARKER_NAME
        expected = marker.read_text(encoding="ascii")
        marker.rename(tmp_path / "saved marker")
        marker.write_text(expected, encoding="ascii")
        content = run / "foreign.txt"
        content.write_text("keep too", encoding="ascii")
    assert marker.read_text(encoding="ascii") == expected
    assert content.read_text(encoding="ascii") == "keep too"


@pytest.mark.skipif(os.name == "nt", reason="Requires renaming a locked marker.")
def test_cleanup_preserves_contents_when_locked_marker_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listdir = os.listdir
    swapped = False
    with release_temp_directory(tmp_path) as run:
        assert run is not None
        marker = run / _MARKER_NAME
        content = run / "data.txt"
        content.write_text("keep", encoding="ascii")

        def replace_after_lock(
            path: str | os.PathLike[str] | int | None = None,
        ) -> list[str]:
            nonlocal swapped
            if isinstance(path, int) and not swapped:
                marker.rename(tmp_path / "locked original")
                marker.write_text("keep marker", encoding="ascii")
                swapped = True
            return listdir(path)

        monkeypatch.setattr(os, "listdir", replace_after_lock)
    assert swapped
    assert marker.read_text(encoding="ascii") == "keep marker"
    assert content.read_text(encoding="ascii") == "keep"


def test_shutdown_preserves_directory_outside_release_if_tmp_is_replaced(
    tmp_path: Path,
) -> None:
    other = tmp_path / "another release"
    other.mkdir()
    root = tmp_path / "tmp"
    with release_temp_directory(tmp_path) as run:
        assert run is not None
        replacement = other / run.name
        replacement.mkdir()
        keep = replacement / "unrelated.txt"
        keep.write_text("keep", encoding="ascii")
        try:
            root.rename(tmp_path / "original tmp")
            root.symlink_to(other, target_is_directory=True)
        except OSError:
            pytest.skip("Replacing an open directory with a symlink is unavailable.")

    assert keep.read_text(encoding="ascii") == "keep"


@pytest.mark.skipif(os.name == "nt", reason="Requires a replaceable open directory.")
def test_removal_stays_in_open_workspace_when_tmp_is_replaced_mid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "another release"
    other.mkdir()
    root = tmp_path / "tmp"
    remove = shutil.rmtree
    swapped = False

    def remove_after_replacement(
        path: str | Path, *, dir_fd: int | None = None
    ) -> None:
        nonlocal swapped
        if not swapped:
            root.rename(tmp_path / "original tmp")
            root.symlink_to(other, target_is_directory=True)
            swapped = True
        remove(path, dir_fd=dir_fd)

    with release_temp_directory(tmp_path) as run:
        assert run is not None
        (run / "nested").mkdir()
        (run / "nested" / "fixture.mp4").write_bytes(b"work")
        replacement = other / run.name
        replacement.mkdir()
        keep = replacement / "keep.txt"
        keep.write_text("keep", encoding="ascii")
        monkeypatch.setattr(shutil, "rmtree", remove_after_replacement)

    assert swapped
    assert keep.read_text(encoding="ascii") == "keep"


@pytest.mark.skipif(os.name != "nt", reason="Checks Windows directory sharing.")
def test_windows_prevents_workspace_rename_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_children = Path.iterdir
    checked = False

    with release_temp_directory(tmp_path) as run:
        assert run is not None
        (run / "nested").mkdir()

        def check_guard(path: Path) -> Iterator[Path]:
            nonlocal checked
            if path == run / "nested":
                with pytest.raises(PermissionError):
                    run.rename(tmp_path / "unexpected move")
                with pytest.raises(PermissionError):
                    path.rename(tmp_path / "unexpected nested move")
                checked = True
            return read_children(path)

        monkeypatch.setattr(Path, "iterdir", check_guard)

    assert checked
    assert not run.exists()


@pytest.mark.skipif(os.name != "nt", reason="Uses Windows directory junctions.")
def test_windows_cleanup_does_not_follow_a_substituted_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep", encoding="ascii")
    lstat = Path.lstat
    swapped = False
    with release_temp_directory(tmp_path) as run:
        assert run is not None
        nested = run / "nested"
        nested.mkdir()

        def replace_after_stat(path: Path) -> os.stat_result:
            nonlocal swapped
            status = lstat(path)
            if path == nested and not swapped:
                nested.rename(tmp_path / "saved child")
                link = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(nested), str(outside)],
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
                if link.returncode != 0:
                    pytest.skip("Creating Windows junctions is unavailable.")
                swapped = True
            return status

        monkeypatch.setattr(Path, "lstat", replace_after_stat)
    assert swapped
    assert keep.read_text(encoding="ascii") == "keep"


@pytest.mark.parametrize("phase", ["setup-crash", "cleanup-crash"])
def test_cleanup_preserves_unmarked_workspace(tmp_path: Path, phase: str) -> None:
    abandoned = _abandon_run(tmp_path, phase)
    assert abandoned.is_dir()
    _age({abandoned})

    with release_temp_directory(tmp_path):
        assert list(abandoned.iterdir()) == []


def test_start_cleans_existing_temp_when_hikvision_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    abandoned = _abandon_run(tmp_path)
    _age({abandoned, abandoned / _MARKER_NAME})
    monkeypatch.chdir(tmp_path)
    application = Mock()
    monkeypatch.setattr(
        "app.bot.application.build_application", Mock(return_value=application)
    )
    run_bot(Config("123456:FAKE", (123,)))

    assert not abandoned.exists()
    application.run_polling.assert_called_once()


def test_text_mode_keeps_scheduled_cleanup_after_storage_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    abandoned = _abandon_run(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("app.utils.runtime_temp._CLEANUP_INTERVAL_SECONDS", 0.02)
    mkdir = os.mkdir

    def full(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        if Path(os.fsdecode(path)).name.startswith(".pending-"):
            raise OSError(errno.ENOSPC, "Fixture storage is full")
        mkdir(path, mode=mode, dir_fd=dir_fd)

    def poll(**kwargs: object) -> None:
        assert abandoned.exists()
        _age({abandoned, abandoned / _MARKER_NAME})
        until = monotonic() + 3
        while abandoned.exists() and monotonic() < until:
            sleep(0.01)
        assert not abandoned.exists()

    application = Mock()
    application.run_polling.side_effect = poll
    build = Mock(return_value=application)
    monkeypatch.setattr(os, "mkdir", full)
    monkeypatch.setattr("app.bot.application.build_application", build)
    config = Config(
        "123456:FAKE",
        (123,),
        hikvision=HikvisionConfig(
            HikvisionRecorder("recorder.example.invalid", "fixture-reader"),
            "fictional-password",
        ),
    )
    run_bot(config)
    build.assert_called_once_with(config, hikvision_media=False)


def test_marker_write_failure_discards_unpublished_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = os.write

    def fail_marker(fd: int, data: bytes) -> int:
        if data.startswith(b"initializing run-"):
            write(fd, data[:3])
            raise OSError(errno.ENOSPC, "Fixture storage is full during a marker write")
        return write(fd, data)

    monkeypatch.setattr(os, "write", fail_marker)
    with pytest.raises(OSError) as error, release_temp_directory(tmp_path):
        pytest.fail("The incomplete workspace was published.")

    assert error.value.errno == errno.ENOSPC
    assert list((tmp_path / "tmp").iterdir()) == []


def test_activation_write_failure_discards_unused_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fdopen = os.fdopen

    @contextmanager
    def fail_activation(descriptor: int, mode: str) -> Iterator[BinaryIO]:
        with fdopen(descriptor, mode) as stream:
            wrapped = Mock(wraps=stream)

            def partial_write(value: bytes) -> int:
                stream.write(value[:3])
                stream.flush()
                raise OSError(errno.ENOSPC, "Fixture storage is full during activation")

            wrapped.write.side_effect = partial_write
            yield wrapped

    monkeypatch.setattr(os, "fdopen", fail_activation)
    with pytest.raises(OSError) as error, release_temp_directory(tmp_path):
        pytest.fail("The incomplete workspace was activated.")

    assert error.value.errno == errno.ENOSPC
    assert list((tmp_path / "tmp").iterdir()) == []
