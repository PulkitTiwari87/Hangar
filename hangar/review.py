"""Reviews and protected branches.

A comment can sit on one line of a pull request's diff. A protected branch changes only by
merging a pull request, for everyone, and can require approvals and passing checks first.
Pushing straight to a repository's folder on disk goes round all of this.
"""

import re

from . import gitio
from .gitio import HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS comment_anchors (
    comment_id INTEGER PRIMARY KEY, repo TEXT NOT NULL, sha TEXT NOT NULL, path TEXT,
    side TEXT, line INTEGER, text TEXT);
CREATE TABLE IF NOT EXISTS protections (
    repo TEXT NOT NULL, branch TEXT NOT NULL, approvals INTEGER NOT NULL, checks INTEGER NOT NULL,
    PRIMARY KEY (repo, branch));
"""
MAX_APPROVALS = 6
_HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)")
# Git takes ids in either case.
_COMMAND = re.compile(rb"([0-9a-fA-F]{40,64}) ([0-9a-fA-F]{40,64}) ([^\0\n]+)")


def diff_lines(diff):
    """{(path, side, line number): text} for the lines a unified diff shows. File names are read
    the way `parseDiff` in the web page reads them."""
    lines, path, old, new = {}, None, None, None
    for line in diff.removesuffix("\n").split("\n"):
        if line.startswith("diff --git "):
            path, old = line[line.index(" b/") + 3:], None
            continue
        hunk = _HUNK.match(line)
        if hunk:
            old, new = int(hunk[1]), int(hunk[2])
        elif old is not None and line[:1] in ("+", "-", " "):
            text = line[1:].removesuffix("\r")
            if line[0] != "+":
                lines[path, "old", old] = text
                old += 1
            if line[0] != "-":
                lines[path, "new", new] = text
                new += 1
    return lines


def pushed_refs(stream):
    """The (old, new, ref) commands at the start of a push request."""
    commands = []
    while True:
        head = stream.read(4)
        length = int(head, 16) if head else 0
        if length < 4:
            return commands
        found = _COMMAND.match(stream.read(length - 4))
        if found:
            commands.append(tuple(p.decode("utf-8", "surrogateescape") for p in found.groups()))


def protection_options(rules, commands):
    """git settings that make this push refuse to touch a protected branch. Case is ignored,
    since on some file systems `Main` and `main` are one file."""
    protected = {f"refs/heads/{rule['branch']}".casefold() for rule in rules}
    return [word for _, _, ref in commands if ref.casefold() in protected
            for word in ("-c", f"receive.hideRefs={ref}")]


class Review:
    """Mixed into LocalForge."""

    def line_comment(self, repo, number, path, side, line, body, sha=None):
        """`sha` is the commit that was shown: the comment belongs to those lines."""
        item = self.get_item(repo, "pr", number)
        if not item["head_sha"] or sha not in (None, item["head_sha"]):
            raise HangarError("the pull request changed since this was shown: reload it", 409)
        text = diff_lines(item["diff"]).get((path, side, line))
        if text is None or type(line) is not int:
            raise HangarError("that line is not part of this pull request's changes")
        if not isinstance(body, str) or not body.strip():
            raise HangarError("body is required")
        author = self.identity()[0]
        with self._db(write=True) as db:
            added = db.execute(
                "INSERT INTO comments (repo, number, author, body, verdict, created) VALUES "
                "(?,?,?,?,NULL,strftime('%Y-%m-%dT%H:%M:%SZ'))",
                (repo, int(number), author, body.strip()))
            db.execute("INSERT INTO comment_anchors (comment_id, repo, sha, path, side, line, text)"
                       " VALUES (?,?,?,?,?,?,?)",
                       (added.lastrowid, repo, item["head_sha"], path, side, line, text))
        return self.get_item(repo, "pr", number)

    def _line_comments(self, db, repo, number, diff):
        shown = diff_lines(diff)
        rows = db.execute(
            "SELECT c.author, c.body, c.created, a.path, a.side, a.line, a.text FROM comments c "
            "JOIN comment_anchors a ON a.comment_id=c.id "
            "WHERE c.repo=? AND c.number=? AND a.path IS NOT NULL ORDER BY c.id",
            (repo, int(number)))
        # A line that has moved or changed is no longer the one that was talked about.
        return [{**dict(r), "outdated": shown.get((r["path"], r["side"], r["line"])) != r["text"]}
                for r in rows]

    # Protected branches

    def protections(self, repo):
        self.path(repo)
        with self._db() as db:
            return [{"branch": r["branch"], "approvals": r["approvals"], "checks": bool(r["checks"])}
                    for r in db.execute("SELECT * FROM protections WHERE repo=? ORDER BY branch",
                                        (repo,))]

    def protect(self, repo, branch, approvals=0, checks=False):
        directory = self.path(repo)
        gitio.resolve(directory, "refs/heads/" + gitio.check_ref(branch))  # it has to exist
        if type(approvals) is not int or not 0 <= approvals <= MAX_APPROVALS:
            raise HangarError(f"approvals is a number from 0 to {MAX_APPROVALS}")
        with self._db(write=True) as db:
            db.execute("INSERT OR REPLACE INTO protections (repo, branch, approvals, checks) "
                       "VALUES (?,?,?,?)", (repo, branch, approvals, int(checks is True)))
        return self.protections(repo)

    def unprotect(self, repo, branch):
        self.path(repo)
        with self._db(write=True) as db:
            if not db.execute("DELETE FROM protections WHERE repo=? AND branch=?",
                              (repo, branch)).rowcount:
                raise HangarError(f"{branch} is not protected", 404)
        return self.protections(repo)

    def merge_block(self, db, item, head):
        """Why a pull request may not be merged into its base branch yet, or None."""
        repo, base = item["repo"], item["base"]
        rule = db.execute("SELECT approvals, checks FROM protections WHERE repo=? AND branch=?",
                          (repo, base)).fetchone()
        if not rule:
            return None
        if rule["approvals"]:
            latest = {}  # each reviewer's last word
            for r in db.execute(
                    "SELECT c.author, c.verdict, a.sha FROM comments c LEFT JOIN comment_anchors a "
                    "ON a.comment_id=c.id WHERE c.repo=? AND c.number=? AND c.verdict IS NOT NULL "
                    "ORDER BY c.id", (repo, item["number"])):
                latest[r["author"]] = (r["verdict"], r["sha"])
            latest.pop(item["author"], None)
            if any(verdict == "request_changes" for verdict, _ in latest.values()):
                return "changes were requested on this pull request"
            have = sum(verdict == "approve" and sha == head for verdict, sha in latest.values())
            if have < rule["approvals"]:
                return (f"{base} needs {rule['approvals']} approval(s) of the current commit from "
                        f"someone other than the author, and has {have}")
        if rule["checks"]:
            states = [check["status"] for check in self._checks(repo, head)]
            if not states:
                return f"{base} needs passing checks, and none have run for this commit"
            if any(state != "success" for state in states):
                return f"{base} needs passing checks, and not all have passed"
        return None
