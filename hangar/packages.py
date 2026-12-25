"""Packages: files published under a repository as a name and a version.

A published file never changes, so whoever pinned a version keeps getting the same bytes. Files
are stored under random names beside the database, never under a name from a request.
"""

import hashlib
import re
import secrets
import sqlite3

from .gitio import HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
    repo TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL, filename TEXT NOT NULL,
    size INTEGER NOT NULL, sha256 TEXT NOT NULL, stored TEXT NOT NULL, author TEXT NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY (repo, name, version, filename));
"""
MAX_PACKAGE_MB = 200
_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_ONE = " FROM packages WHERE repo=? AND name=? AND version=? AND filename=?"


def _part(value):
    if (not isinstance(value, str) or not _PART.fullmatch(value) or ".." in value
            or value.endswith(".")):
        raise HangarError(f"not a valid package name, version or file name: {value!r}")
    return value


class Packages:
    """Mixed into LocalForge, which sets `max_package`."""

    def list_packages(self, repo):
        self.path(repo)
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT name, version, filename, size, sha256, author, created FROM packages "
                "WHERE repo=? ORDER BY created DESC, name, version, filename", (repo,))]

    def publish_package(self, repo, name, version, filename, stream, size, author):
        """Read exactly `size` bytes from `stream` and keep them."""
        self.path(repo)
        key = (repo, _part(name), _part(version), _part(filename))
        if not 0 <= size <= self.max_package:
            raise HangarError(f"a package file may be at most {self.max_package // 1048576} MB", 413)
        taken = HangarError(f"{name} {version} already has {filename}: a published file never "
                            "changes, so publish a new version", 409)
        with self._db() as db:
            if db.execute("SELECT 1" + _ONE, key).fetchone():
                raise taken
        folder = self.home / "packages"
        folder.mkdir(exist_ok=True)
        stored = secrets.token_hex(16)
        part = folder / f"{stored}.part"
        digest = hashlib.sha256()
        try:
            with part.open("wb") as out:
                left = size
                while left:
                    chunk = stream.read(min(left, 65536))
                    if not chunk:
                        raise HangarError("the upload stopped early")
                    out.write(chunk)
                    digest.update(chunk)
                    left -= len(chunk)
            with self._db(write=True) as db:
                try:
                    db.execute(
                        "INSERT INTO packages (repo, name, version, filename, size, sha256, stored,"
                        " author, created) VALUES (?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ'))",
                        (*key, size, digest.hexdigest(), stored, author))
                except sqlite3.IntegrityError:  # published by someone else meanwhile
                    raise taken from None
                part.replace(folder / stored)
        finally:
            part.unlink(missing_ok=True)
        return {"name": name, "version": version, "filename": filename, "size": size,
                "sha256": digest.hexdigest()}

    def package_file(self, repo, name, version, filename):
        """(path on disk, size, sha256)."""
        self.path(repo)
        with self._db() as db:
            row = db.execute("SELECT stored, size, sha256" + _ONE,
                             (repo, name, version, filename)).fetchone()
        if not row:
            raise HangarError(f"no such package file: {name} {version} {filename}", 404)
        return self.home / "packages" / row["stored"], row["size"], row["sha256"]

    def delete_package(self, repo, name, version):
        self.path(repo)
        if not self._remove_packages("repo=? AND name=? AND version=?", (repo, name, version)):
            raise HangarError(f"no such package: {name} {version}", 404)
        return self.list_packages(repo)

    def _remove_packages(self, where, values):
        with self._db(write=True) as db:
            stored = [r["stored"] for r in
                      db.execute(f"SELECT stored FROM packages WHERE {where}", values)]
            db.execute(f"DELETE FROM packages WHERE {where}", values)
        for name in stored:
            (self.home / "packages" / name).unlink(missing_ok=True)
        return len(stored)
