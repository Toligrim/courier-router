"""Serialize run mutations and stage filesystem changes on the same filesystem.

The lock is stable even if a run is deleted. This protocol compensates for
ordinary Python/SQLite/filesystem exceptions, not abrupt process or power loss.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


class StaleRoute(RuntimeError):
    """The client edited an earlier structural revision."""


class RouteRecoveryRequired(RuntimeError):
    """A previous publication did not finish its cleanup or compensation."""


@contextmanager
def route_lock(folder: Path):
    locks = folder.parent / ".route-locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(locks / folder.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # A killed worker or failed compensation may have left preimages.
        # Do not silently serve/overwrite a potentially mixed file set.
        if folder.is_dir() and any(folder.glob(".edit-rollback-*")):
            raise RouteRecoveryRequired("Route publication requires operator recovery")
        yield
    finally:
        os.close(fd)


def route_version(route: dict) -> int:
    value = route.get("edit_version", 0)
    if type(value) is not int or value < 0:
        raise ValueError("Invalid stored route version")
    return value


def check_version(route: dict, expected: int | None):
    if expected is not None and (type(expected) is not int or expected != route_version(route)):
        raise StaleRoute("Маршрут изменился. Обновите страницу.")


def stops_by_row(route: dict) -> dict:
    by_row = {}
    for visit in route["visits"]:
        stop = visit["stop"]
        row = stop["source_row"]
        if type(row) is not int or row <= 0 or row in by_row:
            raise ValueError("Invalid stored stop identity")
        by_row[row] = stop
    return by_row


def done_state(route: dict, by_row: dict) -> dict:
    # Remember completion even for stops removed by an earlier edit, so reset
    # restores the structure without resurrecting completed work as pending.
    state = dict(route.get("edit_done", {}))
    for row, stop in by_row.items():
        state[str(row)] = bool(stop.get("done"))
    return state


def write_json(path: Path, value: dict):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


@contextmanager
def publish_artifacts(folder: Path, staged: dict[str, Path | None]):
    """Replace staged files while holding route_lock; restore preimages on error.

    The caller may commit SQLite within the context. A commit exception restores
    the old files while the caller rolls back its transaction. None deletes a
    file. Keep preimages on disk if compensation itself fails.
    """
    rollback = Path(tempfile.mkdtemp(prefix=".edit-rollback-", dir=folder))
    previous = {}
    changed = []
    retain = False
    try:
        # Capture *all* preimages before changing a live file.
        for name in staged:
            target = folder / name
            if target.exists():
                backup = rollback / name
                shutil.copy2(target, backup)
                previous[name] = backup
            else:
                previous[name] = None
        # The manifest distinguishes previously absent artifacts from
        # missing/damaged preimages for operator-assisted recovery.
        write_json(rollback / "manifest.json", {
            "previously_present": {name: backup is not None for name, backup in previous.items()},
        })
        try:
            for name, source in staged.items():
                target = folder / name
                if source is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(source, target)
                changed.append(name)
            yield
        except BaseException:
            try:
                for name in reversed(changed):
                    target, backup = folder / name, previous[name]
                    if backup is None:
                        target.unlink(missing_ok=True)
                    else:
                        # Keep original preimages until compensation completes.
                        restored = rollback / (name + ".restore")
                        shutil.copy2(backup, restored)
                        os.replace(restored, target)
            except BaseException:
                retain = True
                raise RuntimeError("Route artifact compensation failed") from None
            raise
    finally:
        if not retain:
            shutil.rmtree(rollback, ignore_errors=True)


def mark_done(folder: Path, row: int, done: bool) -> bool:
    with route_lock(folder):
        route = json.loads((folder / "route.json").read_text(encoding="utf-8"))
        by_row = stops_by_row(route)
        if row not in by_row:
            return False
        state = done_state(route, by_row)
        by_row[row]["done"] = done
        state[str(row)] = done
        route["edit_done"] = state
        with tempfile.TemporaryDirectory(prefix=".edit-stage-", dir=folder) as directory:
            path = Path(directory) / "route.json"
            write_json(path, route)
            with publish_artifacts(folder, {"route.json": path}):
                pass
        return True
