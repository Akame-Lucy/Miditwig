# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""Editor-only storage. No Qt or MIDI dependencies."""
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from miditwig import __version__, engine

ERRORS = (OSError, ValueError, TypeError, RecursionError, OverflowError)


def read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def config(obj):
    """What the editor accepts as a config: as lenient as the engine, which skips bad mappings one by one."""
    if not isinstance(obj, dict) or not isinstance(obj.get("mappings", []), list):
        raise ValueError('expected an object with a "mappings" list')
    return {"version": 1, "mappings": [], "layouts": {}, **obj}


def validate(data):
    if (not isinstance(data, dict) or data.get("format") != "miditwig-backup"
            or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("profiles"), dict)
            or not isinstance(data.get("created"), str) or not isinstance(data.get("app_version"), str)):
        raise ValueError("Expected a Miditwig version 1 backup")
    datetime.fromisoformat(data["created"])
    cfg = config(data.get("config"))
    for name, profile in data["profiles"].items():
        if (not isinstance(name, str) or not name.endswith(".json") or "/" in name
                or "\\" in name or "\0" in name or not isinstance(profile, dict)):
            raise ValueError(f"Invalid profile {name!r}")
        name.encode("utf-8")
    json.dumps(data, allow_nan=False)
    return cfg, data["profiles"]


def history():
    folder = Path(engine.STATE_DIR) / "backups"
    try:
        return sorted((p for p in folder.iterdir() if re.fullmatch(r"backup-\d{8}-\d{6}\.json", p.name)
                       and not p.is_symlink() and p.is_file()), reverse=True)
    except FileNotFoundError:
        return []


def save(cfg, folder, destination=None):
    folder = Path(folder)
    try:
        files = list(folder.iterdir())
    except FileNotFoundError:
        files = []
    profiles = {}
    for p in files:
        if p.name.endswith(".json"):
            try:
                profiles[p.name] = read(p)
            except ERRORS:
                pass  # a broken profile is skipped by the editor too; it must not block the backup
    now = datetime.now().astimezone()
    data = dict(format="miditwig-backup", version=1, created=now.isoformat(),
                app_version=__version__, config=config(cfg), profiles=profiles)
    current = validate(data)
    if destination is not None:
        engine.write_json(destination, data)
        return
    old = history()
    if old:
        try:
            previous = validate(read(old[0]))
        except ERRORS:
            previous = None
        if previous is not None and json.dumps(previous, sort_keys=True) == json.dumps(current, sort_keys=True):
            for path in old[10:]:
                path.unlink()
            return
    stamp = now.replace(tzinfo=None, microsecond=0)
    if old:
        stamp = max(stamp, datetime.strptime(old[0].stem, "backup-%Y%m%d-%H%M%S") + timedelta(seconds=1))
    path = Path(engine.STATE_DIR) / "backups" / stamp.strftime("backup-%Y%m%d-%H%M%S.json")
    engine.write_json(path, data)
    for path in old[9:]:
        path.unlink()


def install(cfg, profiles, folder):
    """Keep originals on the same filesystem until the config commits last."""
    targets = [(Path(folder) / name, obj) for name, obj in profiles.items()]
    targets.append((Path(engine.CONFIG), config(cfg)))
    undo, failures = [], []
    try:
        for path, obj in targets:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                raise ValueError(f"Refusing to replace symbolic link {path}")
            original = None
            if path.exists():
                if not path.is_file():
                    raise ValueError(f"Expected a regular file at {path}")
                original = Path(tempfile.mkdtemp(dir=path.parent)) / "original"
                try:
                    os.link(path, original)
                except OSError:
                    original.parent.rmdir()
                    raise
            undo.append((path, original))
            engine.write_json(path, obj)
    except BaseException as error:
        for path, original in reversed(undo):
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                elif not path.exists() or not original.samefile(path):
                    os.replace(original, path)
                engine.sync_dir(path.parent)
            except OSError as e:
                failures.append(str(e))
        if failures:
            raise OSError(f"{error}. Rollback incomplete: {', '.join(failures)}") from error
        raise
    finally:
        for path, original in undo:
            if original is not None:
                try:
                    if original.exists() and path.exists() and original.samefile(path):
                        original.unlink()
                    elif original.exists() and not failures:
                        original.unlink()
                    original.parent.rmdir()
                except OSError:
                    pass


def restore(path, current, folder, before=None):
    cfg, profiles = validate(read(path))
    if before:
        before()
    save(current, folder)
    install(cfg, profiles, folder)
    return cfg
