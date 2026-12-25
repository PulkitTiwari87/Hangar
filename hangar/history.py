"""The workspace's history tools: blame, reflog, tags, bisect, worktrees and submodules.

Adding or removing worktrees and updating submodules write outside the folder or fetch from
addresses the folder chooses, so only the command line offers them.
"""

import os
import re
from pathlib import Path

from . import gitio
from .gitio import HangarError

MAX_LINES = 5000
_BLAMED = re.compile(r"([0-9a-f]{40,64}) \d+ (\d+)")
_SUBMODULE = {" ": "up to date", "-": "not initialised", "+": "at another commit",
              "U": "in conflict"}


class History:
    """Mixed into `workspace.Folder`."""

    def blame(self, path, ref="HEAD"):
        """Who last changed each line."""
        gitio.check_ref(ref)
        if not isinstance(path, str) or not path or "\0" in path:
            raise HangarError("name a file")
        with self._held():
            out = self._git("--literal-pathspecs", "blame", "--porcelain", "--no-textconv", ref,
                            "--", path, limit=gitio.MAX_BLOB * 4)[1]
        commits, lines, sha, number = {}, [], None, 0
        for line in out.decode("utf-8", "replace").split("\n"):
            header = _BLAMED.match(line)
            if line.startswith("\t"):
                lines.append({"number": number, "sha": sha, **commits[sha],
                              "text": line[1:].removesuffix("\r")})
            elif header:
                sha, number = header[1], int(header[2])
                commits.setdefault(sha, {})
            elif line.startswith("author "):
                commits[sha]["author"] = line[7:]
            elif line.startswith("summary "):
                commits[sha]["subject"] = line[8:]
        return {"lines": lines[:MAX_LINES], "cut": len(lines) > MAX_LINES}

    def reflog(self, limit=60):
        """Where HEAD has been, which is how to find a commit that seems lost."""
        with self._held():
            if not self._head():
                return []
            out = self._git("log", "-g", "-z", f"-n{int(limit)}", "--no-show-signature",
                            "--format=%H%x1f%gd%x1f%gs%x1f%s", "HEAD", "--")[1]
            return [dict(zip(("sha", "name", "what", "subject"), r.split("\x1f", 3)))
                    for r in out.decode("utf-8", "replace").split("\0") if r]

    # Tags

    def tags(self):
        with self._held():
            return self._tags()

    def _tags(self):
        out = self._git("for-each-ref", "--sort=-creatordate",
                        "--format=%(refname:lstrip=2)%09%(objectname)%09%(*objectname)%09"
                        "%(creatordate:iso8601-strict)%09%(contents:subject)", "refs/tags")[1]
        rows = (line.split("\t", 4) for line in out.decode("utf-8", "replace").splitlines())
        return [{"name": name, "sha": peeled or sha, "date": date, "subject": subject}
                for name, sha, peeled, date, subject in rows]

    def create_tag(self, name, message="", commit=None):
        gitio.check_ref(name)
        if not isinstance(message, str):
            raise HangarError("the message must be text")
        with self._held():
            target = self._commit_id(commit) if commit else "HEAD"
            if message:
                self._do("tag", "-a", "-F", "-", name, target, input=message.encode())
            else:
                self._do("tag", name, target)
            return self._tags()

    def delete_tag(self, name):
        gitio.check_ref(name)
        with self._held():
            commit = self._text("rev-parse", "--verify", f"refs/tags/{name}^{{commit}}")
            self._backup("commit", "deleted-tag", commit)
            self._do("tag", "-d", name)
            return self._tags()

    def push_tag(self, name):
        """Never forced: a tag already on the remote is not moved."""
        gitio.check_ref(name)
        with self._held():
            remote = self._need_remote(self._status()["branch"])
            self._do("push", remote, f"refs/tags/{name}:refs/tags/{name}")
            return self._tags()

    # Bisect: finding the commit that broke something. There is no `bisect run`.

    def bisect(self):
        with self._held():
            return self._bisect()

    def _bisect(self):
        if not (Path(self._text("rev-parse", "--absolute-git-dir")) / "BISECT_LOG").exists():
            return {"on": False}
        code, out = self._git("rev-parse", "--verify", "--quiet", "refs/bisect/bad", ok=(0, 1, 128))
        bad = None if code else out.decode().strip()
        good = self._text("for-each-ref", "--format=%(objectname)", "refs/bisect/good-*").split()
        left = (self._text("rev-list", bad, *(f"^{g}" for g in good)).split()
                if bad and good else [])
        found = bad if len(left) == 1 else None
        shown = found or self._head()
        return {"on": True, "head": self._head(), "left": max(len(left) - 1, 0), "found": found,
                "subject": self._text("log", "-1", "--format=%s", shown, "--")}

    def bisect_start(self, bad, good):
        with self._held():
            self._require_idle()
            self._do("bisect", "start", self._commit_id(bad), self._commit_id(good), "--")
            return self._bisect()

    def bisect_mark(self, mark):
        if mark not in ("good", "bad", "skip"):
            raise HangarError("say good, bad or skip")
        with self._held():
            if not self._bisect()["on"]:
                raise HangarError("no bisect is running", 409)
            self._do("bisect", mark)
            return self._bisect()

    def bisect_reset(self):
        with self._held():
            self._do("bisect", "reset")
            return self._bisect()

    # Worktrees and submodules

    def worktrees(self):
        with self._held():
            out = self._git("worktree", "list", "--porcelain")[1].decode("utf-8", "replace")
        trees = []
        for line in out.splitlines():
            word, _, value = line.partition(" ")
            if word == "worktree":
                trees.append({"path": value, "head": None, "branch": None})
            elif word == "HEAD":
                trees[-1]["head"] = value
            elif word == "branch":
                trees[-1]["branch"] = value.removeprefix("refs/heads/")
        return trees

    def worktree_add(self, path, branch):
        """A second working copy of this repository, on a branch that is created if need be."""
        gitio.check_ref(branch)
        target = os.path.abspath(path)
        with self._held():
            exists = not self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                                   ok=(0, 1, 128))[0]
            self._do("worktree", "add", *([target, branch] if exists else ["-b", branch, target]))
            return target

    def worktree_remove(self, path):
        with self._held():
            self._do("worktree", "remove", os.path.abspath(path))  # git refuses if it has changes

    def submodules(self):
        with self._held():
            out = self._git("submodule", "status")[1].decode("utf-8", "replace")
        found = []
        for line in out.splitlines():
            sha, _, rest = line[1:].partition(" ")
            found.append({"state": _SUBMODULE.get(line[0], line[0]), "sha": sha,
                          "path": rest.rsplit(" (", 1)[0]})
        return found

    def submodule_update(self):
        """Fetch what the submodules point at, from the addresses in `.gitmodules`."""
        with self._held():
            self._do("submodule", "update", "--init")
