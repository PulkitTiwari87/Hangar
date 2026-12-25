"""Pages: a branch of a repository served as a web site on a host name of its own.

Off until a repository admin turns it on. **What is served can be read by anyone who can reach
the server, without signing in.** Each site has its own host name, which serves nothing else, so
a page's scripts never share an origin with Hangar. Files are read from git, not from a checkout,
so a symbolic link in the repository leads nowhere.
"""

import re

from . import gitio
from .gitio import HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    repo TEXT PRIMARY KEY, site TEXT NOT NULL UNIQUE, branch TEXT NOT NULL, folder TEXT NOT NULL);
"""
MAX_FILE = 20_000_000
SITE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# Spelled out: the system's table differs between machines, and Windows can get .js wrong.
TYPES = {
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8",
    "mjs": "text/javascript; charset=utf-8", "json": "application/json",
    "txt": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8",
    "xml": "application/xml", "svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "avif": "image/avif",
    "ico": "image/x-icon", "woff": "font/woff", "woff2": "font/woff2", "ttf": "font/ttf",
    "pdf": "application/pdf", "mp4": "video/mp4", "webm": "video/webm", "wasm": "application/wasm",
}


def site_name(repo):
    """A repository's name as one label of a host name."""
    return re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-")[:63].rstrip("-")


class Pages:
    """Mixed into LocalForge."""

    def pages_settings(self, repo):
        self.path(repo)
        with self._db() as db:
            row = db.execute("SELECT site, branch, folder FROM pages WHERE repo=?",
                             (repo,)).fetchone()
        if not row:
            return {"enabled": False, "site": site_name(repo), "branch": "main", "folder": ""}
        return {"enabled": True, **dict(row)}

    def set_pages(self, repo, enabled, branch="main", folder=""):
        self.path(repo)
        if enabled is not True:
            with self._db(write=True) as db:
                db.execute("DELETE FROM pages WHERE repo=?", (repo,))
            return self.pages_settings(repo)
        branch = gitio.check_ref(branch or "main")
        folder = gitio.check_path(folder)
        site = site_name(repo)
        if not site:
            raise HangarError("this repository's name cannot be used as a host name")
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM pages WHERE site=? AND repo<>?", (site, repo)).fetchone():
                raise HangarError(f"another repository already publishes as {site}", 409)
            db.execute("INSERT OR REPLACE INTO pages (repo, site, branch, folder) VALUES (?,?,?,?)",
                       (repo, site, branch, folder))
        return self.pages_settings(repo)

    def page(self, site, path):
        """(status, content type, body), ("redirect", path) or None, for a decoded URL path."""
        with self._db() as db:
            row = db.execute("SELECT repo, branch, folder FROM pages WHERE site=?",
                             (site,)).fetchone()
        parts = path.split("/")[1:]
        if (not row or "\\" in path or "\0" in path or "" in parts[:-1]
                or any(p in (".", "..") or p.lower() == ".git" for p in parts)):
            return None
        try:
            directory = self.path(row["repo"])
            sha = gitio.resolve(directory, f"refs/heads/{row['branch']}")
        except HangarError:
            return None

        def entry(*names):
            """(mode, kind, blob) of a path in the branch."""
            name = "/".join(filter(None, names))
            out = gitio.run(directory, "--literal-pathspecs", "ls-tree", "-z", sha, "--", name)[1]
            return out.split(b"\t", 1)[0].decode().split() if out else None

        def serve(status, found, name):
            if not found or found[0] not in ("100644", "100755"):  # not a link, not a submodule
                return None
            if int(gitio.text(directory, "cat-file", "-s", found[2])) > MAX_FILE:
                return None
            kind = TYPES.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream")
            return status, kind, gitio.run(directory, "cat-file", "blob", found[2])[1]

        folder, wanted = row["folder"], "/".join(filter(None, parts))
        result = None
        if not path.endswith("/") and wanted:
            found = entry(folder, wanted)
            if found and found[1] == "tree":
                return "redirect", path + "/"
            result = serve(200, found, wanted)
        else:
            result = serve(200, entry(folder, wanted, "index.html"), "index.html")
        return result or serve(404, entry(folder, "404.html"), "404.html")
