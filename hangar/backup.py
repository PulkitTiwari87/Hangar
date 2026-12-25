"""Backup and restore: the database, the repositories and the package files.

A backup holds private code and the hashes of passwords and tokens: keep it as safe as the server.
"""

import contextlib
import hashlib
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import gitio
from .gitio import HangarError

MARKER = "hangar-backup.json"


def _database(path):
    return contextlib.closing(sqlite3.connect(path))


def _copy_repo(source, target):
    # Objects are written before the ref that names them, so copying the refs first means every
    # copied ref has its objects, also while someone is pushing.
    shutil.copytree(source, target,
                    ignore=lambda folder, names: ["objects"] if Path(folder) == source else [])
    shutil.copytree(source / "objects", target / "objects")


def _packages(home):
    with _database(home / "hangar.db") as db:
        return db.execute("SELECT repo, filename, sha256, stored FROM packages").fetchall()


def verify(home):
    """What is damaged or missing, as a list of names. Empty when all is well."""
    problems = []
    for repo in sorted((home / "repos").glob("*.git")):
        if gitio.run(repo, "fsck", "--connectivity-only", "--no-dangling", ok=range(256))[0]:
            problems.append(f"repository {repo.stem}")
    for repo, filename, sha256, stored in _packages(home):
        file = home / "packages" / stored
        digest = hashlib.sha256()
        if file.is_file():
            with file.open("rb") as source:
                for chunk in iter(lambda: source.read(1 << 20), b""):
                    digest.update(chunk)
        if digest.hexdigest() != sha256:
            problems.append(f"package file {filename} of {repo}")
    return problems


def _copy(source, target):
    """The three things Hangar keeps, from one home folder to another."""
    with _database(source / "hangar.db") as old, _database(target / "hangar.db") as new:
        old.backup(new)  # consistent even while the server is writing
    (target / "repos").mkdir(exist_ok=True)
    for repo in (source / "repos").glob("*.git"):
        _copy_repo(repo, target / "repos" / repo.name)
    (target / "packages").mkdir(exist_ok=True)
    for _, _, _, stored in _packages(target):
        file = source / "packages" / stored
        if file.is_file():
            shutil.copyfile(file, target / "packages" / stored)


def _count(home):
    return len(list((home / "repos").glob("*.git")))


def backup(home, destination):
    """Copy everything into an empty folder, and check the copy. Returns how many repositories."""
    home, destination = Path(home), Path(destination)
    if destination.resolve().is_relative_to(home.resolve()):
        raise HangarError("put the backup outside Hangar's own folder")
    if destination.exists() and any(destination.iterdir()):
        raise HangarError(f"{destination} is not empty")
    destination.mkdir(parents=True, exist_ok=True)
    _copy(home, destination)
    problems = verify(destination)
    if problems:
        raise HangarError("the copy is not whole (was something being changed?), so run it again "
                          "into a new folder: " + ", ".join(problems))
    made = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (destination / MARKER).write_text(json.dumps({"version": 1, "made": made}), "utf-8")
    return _count(destination)


def restore(source, home):
    """Put a backup into an empty home folder. Nothing is ever overwritten."""
    source, home = Path(source), Path(home)
    if not (source / MARKER).is_file():
        raise HangarError(f"{source} is not a Hangar backup")
    if home.exists() and any(home.iterdir()):
        raise HangarError(f"{home} is already in use: restore into an empty folder "
                          "(set HANGAR_HOME)")
    problems = verify(source)
    if problems:
        raise HangarError("this backup is damaged: " + ", ".join(problems))
    home.mkdir(parents=True, exist_ok=True)
    _copy(source, home)
    return _count(home)
