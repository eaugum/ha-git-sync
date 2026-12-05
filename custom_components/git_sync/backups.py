"""Install backups, and the contained file writes shared by Install and Restore."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from .const import BACKUPS_KEPT
from .errors import GitSyncError
from .scope import is_denied

BACKUPS_DIR = (".git_sync", "backups")
MANIFEST = "manifest.json"
# Backed-up file contents live under this subdirectory, so a synced path can
# never collide with the manifest.
FILES_DIR = "files"
_NAME = re.compile(r"(\d{8}-\d{6})(?:-(\d+))?")
MODE_FILE = 0o100644
MODE_EXECUTABLE = 0o100755


# -- contained writes ---------------------------------------------------------


def _check_dirs(root: Path, parts: Iterable[str]) -> None:
    """Raise unless every existing directory in `parts` below root is a real dir."""
    current = root
    for part in parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return  # the rest will be created
        if stat.S_ISLNK(st.st_mode):
            raise GitSyncError(f"refusing to write through symlink {current}")
        if not stat.S_ISDIR(st.st_mode):
            raise GitSyncError(f"{current} is not a directory")


def check_path(root: Path, rel: str) -> Path:
    """Validate that `rel` can be written or deleted safely; return its path.

    The path must be relative, free of `..`/`.`/empty segments, not denied,
    and neither it nor any existing parent directory may be a symlink or a
    non-directory where a directory is needed.
    """
    parts = rel.split("/")
    if (
        not rel
        or rel.startswith("/")
        or "\\" in rel
        or "\x00" in rel
        or any(p in ("", ".", "..") for p in parts)
    ):
        raise GitSyncError(f"unsafe path {rel!r}")
    if is_denied(rel):
        raise GitSyncError(f"refusing to touch denied path {rel!r}")
    _check_dirs(root, parts[:-1])
    target = root.joinpath(*parts)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return target
    if stat.S_ISLNK(st.st_mode):
        raise GitSyncError(f"refusing to replace symlink {target}")
    if not stat.S_ISREG(st.st_mode):
        raise GitSyncError(f"{target} is not a regular file")
    return target


def _atomic_write(target: Path, data: bytes, executable: bool) -> None:
    """Write via a temp file in the same directory, fsync, then rename."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.git_sync-tmp")
    # The umask applies to this mode, as for any file the user creates.
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o777 if executable else 0o666
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_file(root: Path, rel: str, data: bytes, executable: bool = False) -> None:
    """Write a working-tree file safely (see `check_path`)."""
    _atomic_write(check_path(root, rel), data, executable)


def delete_file(root: Path, rel: str) -> None:
    """Delete a working-tree file, then parent directories it left empty."""
    target = check_path(root, rel)
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    parent = target.parent
    while parent != root:
        try:
            os.rmdir(parent)  # only succeeds on an empty directory
        except OSError:
            break
        parent = parent.parent


# -- backups ------------------------------------------------------------------


def _backups_root(root: Path) -> Path:
    _check_dirs(root, BACKUPS_DIR)
    return root.joinpath(*BACKUPS_DIR)


def _sort_key(name: str) -> tuple[str, int]:
    m = _NAME.fullmatch(name)
    assert m is not None
    return m.group(1), int(m.group(2) or 1)


def list_names(root: Path) -> list[str]:
    """Return complete backup names, newest first."""
    base = _backups_root(root)
    try:
        entries = list(os.scandir(base))
    except FileNotFoundError:
        return []
    names = [
        e.name
        for e in entries
        if _NAME.fullmatch(e.name)
        and e.is_dir(follow_symlinks=False)
        and os.path.isfile(os.path.join(e.path, MANIFEST))
        and not os.path.islink(os.path.join(e.path, MANIFEST))
    ]
    return sorted(names, key=_sort_key, reverse=True)


def create(
    root: Path,
    files: Iterable[str],
    old_sha: str,
    new_sha: str,
    now: datetime,
) -> str:
    """Copy `files` as they are now into a new backup; return its name."""
    paths = sorted(set(files))
    targets = {rel: check_path(root, rel) for rel in paths}
    base = _backups_root(root)
    base.mkdir(parents=True, exist_ok=True)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    stamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    name, n = stamp, 1
    while True:
        try:
            os.mkdir(base / name)
            break
        except FileExistsError:
            n += 1
            name = f"{stamp}-{n}"
    dest = base / name
    entries = []
    for rel in paths:
        try:
            data = targets[rel].read_bytes()
            executable = bool(os.lstat(targets[rel]).st_mode & stat.S_IXUSR)
        except FileNotFoundError:
            entries.append({"path": rel, "existed": False})
            continue
        _atomic_write(dest / FILES_DIR / rel, data, executable=False)
        mode = MODE_EXECUTABLE if executable else MODE_FILE
        entries.append({"path": rel, "existed": True, "mode": mode})
    manifest = {
        "old_sha": old_sha,
        "new_sha": new_sha,
        "created": now.isoformat(),
        "files": entries,
    }
    # Written last: a backup without a manifest is incomplete and not listed.
    _atomic_write(dest / MANIFEST, json.dumps(manifest, indent=2).encode(), False)
    return name


def prune(root: Path, keep: int = BACKUPS_KEPT) -> None:
    """Delete all but the newest `keep` backups."""
    base = _backups_root(root)
    for name in list_names(root)[keep:]:
        shutil.rmtree(base / name)


def _resolve(root: Path, name: str | None) -> str:
    """The name of an existing backup (the latest if `name` is None)."""
    names = list_names(root)
    if name is None:
        if not names:
            raise GitSyncError("no backups to restore")
        return names[0]
    if "/" in name or "\\" in name or name not in names:
        raise GitSyncError(f"unknown backup {name!r}")
    return name


def _records(root: Path, name: str) -> list[tuple[str, bool, int | None]]:
    """The (path, existed, mode) entries of a listed backup's manifest.

    `mode` is None for files that did not exist, and for manifests written
    before modes were recorded.
    """
    try:
        manifest = json.loads((_backups_root(root) / name / MANIFEST).read_bytes())
        records = [
            (f["path"], bool(f["existed"]), f.get("mode")) for f in manifest["files"]
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        raise GitSyncError(f"backup {name!r} has an invalid manifest") from err
    if not all(isinstance(rel, str) for rel, _, _ in records):
        raise GitSyncError(f"backup {name!r} has an invalid path")
    if not all(mode in (None, MODE_FILE, MODE_EXECUTABLE) for _, _, mode in records):
        raise GitSyncError(f"backup {name!r} has an invalid file mode")
    return records


def manifest_files(root: Path, name: str) -> list[tuple[str, bool]]:
    """The (path, existed before the install) entries of backup `name`."""
    return [(rel, existed) for rel, existed, _ in _records(root, _resolve(root, name))]


def restore(
    root: Path,
    name: str | None = None,
    allowed: Callable[[str], bool] | None = None,
) -> list[str]:
    """Put back the files of a backup (the latest by default).

    Every path is validated before anything is written; a path for which
    `allowed` returns False is refused. Returns the paths whose content on
    disk changed.
    """
    name = _resolve(root, name)
    src = _backups_root(root) / name
    records = _records(root, name)

    plan: list[tuple[str, Path, bytes | None, int | None]] = []
    for rel, existed, mode in records:
        if allowed is not None and not allowed(rel):
            raise GitSyncError(f"{rel!r} is outside the sync scope")
        target = check_path(root, rel)
        data = None
        if existed:
            _check_dirs(src, (FILES_DIR, *rel.split("/")[:-1]))
            source = src / FILES_DIR / rel
            if not source.is_file() or source.is_symlink():
                raise GitSyncError(f"backup {name!r} is missing {rel!r}")
            data = source.read_bytes()
        plan.append((rel, target, data, mode))

    changed: list[str] = []
    for rel, target, data, mode in plan:
        try:
            current = target.read_bytes()
            current_exec = bool(os.lstat(target).st_mode & stat.S_IXUSR)
        except FileNotFoundError:
            current, current_exec = None, False
        # Without a recorded mode (older manifests) the current mode is kept.
        executable = current_exec if mode is None else mode == MODE_EXECUTABLE
        if current == data and (data is None or executable == current_exec):
            continue
        if data is None:
            delete_file(root, rel)
        else:
            write_file(root, rel, data, executable)
        changed.append(rel)
    return sorted(changed)
