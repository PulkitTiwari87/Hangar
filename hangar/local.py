"""The self-hosted backend: bare git repos plus SQLite for pull requests and issues."""

import contextlib
import copy
import os
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import access, actions, flow, gitio, packages, pages, projects, review, stack, workspace
from .flow import Flow
from .gitio import HangarError
from .packages import Packages
from .pages import Pages, site_name
from .projects import Projects
from .review import Review
from .wiki import Wiki

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    repo TEXT NOT NULL, number INTEGER NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL,
    head TEXT, base TEXT, labels TEXT NOT NULL, merge_sha TEXT,
    author TEXT NOT NULL, created TEXT NOT NULL,
    PRIMARY KEY (repo, number));
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY, repo TEXT NOT NULL, number INTEGER NOT NULL,
    author TEXT NOT NULL, body TEXT NOT NULL, verdict TEXT, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, repo TEXT NOT NULL, workflow TEXT NOT NULL, event TEXT NOT NULL,
    ref TEXT NOT NULL, sha TEXT NOT NULL, status TEXT NOT NULL, log TEXT NOT NULL,
    created TEXT NOT NULL, finished TEXT);
CREATE TABLE IF NOT EXISTS releases (
    repo TEXT NOT NULL, tag TEXT NOT NULL, title TEXT NOT NULL, notes TEXT NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY (repo, tag));
CREATE TABLE IF NOT EXISTS forks (repo TEXT PRIMARY KEY, parent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pr_forks (
    repo TEXT NOT NULL, number INTEGER NOT NULL, head_repo TEXT, PRIMARY KEY (repo, number));
"""

VERDICTS = (None, "approve", "request_changes")
# Every place a repository's name is kept.
BY_NAME = [(table, "repo") for table in (
    "items", "comments", "comment_anchors", "runs", "releases", "projects", "collaborators",
    "stars", "packages", "pages", "protections", "merge_log",
    "merge_queue", "forks", "pr_forks")]
BY_NAME += [("repos", "name"), ("forks", "parent"), ("pr_forks", "head_repo")]


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_config(key, fallback):
    proc = subprocess.run(["git", "config", "--global", key], capture_output=True)
    return proc.stdout.decode("utf-8", "replace").strip() or fallback


def required(value, what):
    if not isinstance(value, str) or not value.strip():
        raise HangarError(f"{what} is required")
    return value.strip()


class LocalForge(Projects, Wiki, Packages, Pages, Review, Flow):
    actor = None  # the logged-in user on the server; the CLI signs with your git identity

    def as_user(self, name):
        """This forge, writing in the name of `name`."""
        forge = copy.copy(self)
        forge.actor = name
        return forge

    def __init__(self, home=None):
        self.home = Path(home or os.environ.get("HANGAR_HOME") or Path.home() / ".hangar")
        self.repos = self.home / "repos"
        self.repos.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA + access.SCHEMA + projects.SCHEMA + workspace.SCHEMA
                             + packages.SCHEMA + pages.SCHEMA + review.SCHEMA
                             + flow.SCHEMA)
        megabytes = int(os.environ.get("HANGAR_MAX_PACKAGE_MB") or packages.MAX_PACKAGE_MB)
        self.max_package = megabytes * 1024 * 1024

    @contextlib.contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.home / "hangar.db", timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if db.in_transaction:
                db.execute("COMMIT")
        finally:
            db.close()  # rolls back anything not committed

    def identity(self):
        if self.actor:
            return self.actor, f"{self.actor}@users.hangar.invalid"
        return git_config("user.name", "Hangar"), git_config("user.email", "hangar@localhost")

    def path(self, repo):
        directory = self.repos / f"{gitio.check_name(repo)}.git"
        # Exact-case match: the file system may ignore case, but SQLite keys do not.
        if directory.name not in os.listdir(self.repos):
            raise HangarError(f"no such repository: {repo}", 404)
        return directory

    # Repositories

    def list_repos(self, names=None):
        """Every repository, or only those in `names`."""
        directories = [d for d in self.repos.glob("*.git")
                       if d.is_dir() and (names is None or d.name[:-4] in names)]
        with ThreadPoolExecutor(8) as pool:  # one git process per repo, run side by side
            repos = list(pool.map(self._summary, directories))
        return sorted(repos, key=lambda r: (r["updated"] or "", r["name"]), reverse=True)

    def _summary(self, directory):
        description = directory / "description"
        names, updated = gitio.heads(directory)
        return {
            "name": directory.name[:-4],
            "description": description.read_text("utf-8").strip() if description.exists() else "",
            "default_branch": gitio.default_branch(directory, names),
            "updated": updated,
        }

    def create_repo(self, name, description=""):
        directory = self.repos / f"{gitio.check_name(name)}.git"
        if directory.exists():
            raise HangarError(f"repository already exists: {name}", 409)
        subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main", str(directory)],
                       check=True, capture_output=True)
        (directory / "description").write_text((description or "").strip(), "utf-8")
        self._forget(name)
        return self.get_repo(name)

    def _forget(self, name):
        """Drop what an earlier repository of this name left behind (its folder deleted by hand)."""
        with self._db(write=True) as db:
            db.execute("DELETE FROM cards WHERE project_id IN (SELECT id FROM projects WHERE repo=?)",
                       (name,))
            for table in ("projects", "items", "comments", "comment_anchors", "runs", "releases",
                          "collaborators", "stars", "pages", "protections", "merge_log",
                          "merge_queue"):
                db.execute(f"DELETE FROM {table} WHERE repo=?", (name,))
            db.execute("DELETE FROM repos WHERE name=?", (name,))
            db.execute("DELETE FROM forks WHERE repo=? OR parent=?", (name, name))
            db.execute("DELETE FROM pr_forks WHERE repo=?", (name,))
            # The row stays: without it such a pull request would look like a local branch.
            db.execute("UPDATE pr_forks SET head_repo=NULL WHERE head_repo=?", (name,))
        self._remove_packages("repo=?", (name,))

    def get_repo(self, repo):
        directory = self.path(repo)
        return {**self._summary(directory), "branches": gitio.branches(directory),
                "path": str(directory), "actions": actions.enabled(directory),
                "parent": self.parent(repo)}

    # Forks

    def parent(self, repo):
        with self._db() as db:
            row = db.execute("SELECT parent FROM forks WHERE repo=?", (repo,)).fetchone()
        return row["parent"] if row else None

    def forks(self, repo):
        self.path(repo)
        with self._db() as db:
            return [r["repo"] for r in db.execute(
                "SELECT repo FROM forks WHERE parent=? ORDER BY repo", (repo,))]

    def _refuse_while_running(self, db, repo):
        if db.execute("SELECT 1 FROM runs WHERE repo=? AND status='running'", (repo,)).fetchone():
            raise HangarError("a job is running for this repository: wait for it to finish", 409)

    def _move(self, directory, target):
        try:
            os.rename(directory, target)
        except OSError:  # on Windows, something still has a file in it open
            raise HangarError("the repository is in use (a push or fetch?): try again", 409) from None

    def delete_repo(self, repo, confirm=None):
        """Everything about it goes; the git folder is moved to `trash/`, not erased."""
        directory = self.path(repo)
        if confirm != repo:
            raise HangarError("type the repository's name to delete it")
        with self._db() as db:
            self._refuse_while_running(db, repo)
        trash = self.home / "trash"
        trash.mkdir(exist_ok=True)
        kept = trash / f"{repo}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.git"
        self._move(directory, kept)
        self._forget(repo)
        return {"kept": str(kept)}

    def rename_repo(self, repo, new_name):
        directory = self.path(repo)
        if new_name == repo:
            return self.get_repo(repo)
        target = self.repos / f"{gitio.check_name(new_name)}.git"
        # Where names ignore case one of these cannot exist beside it; elsewhere it can.
        if any(n.casefold() == target.name.casefold()
               for n in os.listdir(self.repos) if n != directory.name):
            raise HangarError(f"repository already exists: {new_name}", 409)
        self._forget(new_name)  # what a folder deleted by hand left behind must not be inherited
        moved = False
        try:
            with self._db(write=True) as db:
                self._refuse_while_running(db, repo)
                if db.execute("SELECT 1 FROM pages WHERE repo=?", (repo,)).fetchone():
                    site = site_name(new_name)
                    if not site or db.execute("SELECT 1 FROM pages WHERE site=? AND repo<>?",
                                              (site, repo)).fetchone():
                        raise HangarError(f"its web site cannot be named after {new_name}: turn "
                                          "Pages off first", 409)
                    db.execute("UPDATE pages SET site=? WHERE repo=?", (site, repo))
                for table, column in BY_NAME:
                    db.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (new_name, repo))
                self._move(directory, target)  # last, so that a failure undoes the rows
                moved = True
        except BaseException:
            if moved:
                os.rename(target, directory)
            raise
        return self.get_repo(new_name)

    def fork_repo(self, repo, name):
        """A full copy under a new name: branches and tags only, sharing no files."""
        source = self.path(repo)
        directory = self.repos / f"{gitio.check_name(name)}.git"
        if directory.exists():
            raise HangarError(f"repository already exists: {name}", 409)
        self._forget(name)  # before there is content that old access rows could reach
        # --no-local goes through git's transport: only reachable objects, no hard links.
        subprocess.run(["git", "clone", "--quiet", "--bare", "--no-local", "--",
                        str(source), str(directory)], check=True, capture_output=True)
        gitio.run(directory, "remote", "remove", "origin")  # it names a folder on the server
        shutil.copyfile(source / "HEAD", directory / "HEAD")
        description = source / "description"
        (directory / "description").write_text(
            description.read_text("utf-8") if description.exists() else "", "utf-8")
        with self._db(write=True) as db:
            db.execute("INSERT INTO forks (repo, parent) VALUES (?,?)", (name, repo))
        return self.get_repo(name)

    # Code

    def _ref(self, directory, ref):
        return ref or gitio.default_branch(directory)

    def tree(self, repo, ref=None, path=""):
        directory = self.path(repo)
        if not ref and not gitio.branches(directory):
            return []
        return gitio.tree(directory, self._ref(directory, ref), path)

    def blob(self, repo, path, ref=None):
        directory = self.path(repo)
        return gitio.blob(directory, self._ref(directory, ref), path)

    def log(self, repo, ref=None, limit=30):
        directory = self.path(repo)
        if not ref and not gitio.branches(directory):
            return []
        return gitio.log(directory, self._ref(directory, ref), limit)

    def commit(self, repo, sha):
        return gitio.commit(self.path(repo), sha)

    # Pull requests and issues

    def _row(self, db, repo, kind, number):
        row = db.execute("SELECT * FROM items WHERE repo=? AND number=? AND kind=?",
                         (repo, int(number), kind)).fetchone()
        if not row:
            raise HangarError(f"no such {kind}: #{number}", 404)
        return row

    def _item(self, row):
        item = dict(row)
        item["labels"] = [label for label in item["labels"].split(",") if label]
        return item

    def _from_fork(self, db, item):
        """Mark a pull request whose branch lives in a fork (`head_repo` is None once it is gone)."""
        row = db.execute("SELECT head_repo FROM pr_forks WHERE repo=? AND number=?",
                         (item["repo"], item["number"])).fetchone()
        item["from_fork"] = row is not None
        item["head_repo"] = row["head_repo"] if row else None
        return item

    def list_items(self, repo, kind, state="open"):
        self.path(repo)
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM items WHERE repo=? AND kind=? AND (?='all' OR state=?) "
                "ORDER BY number DESC", (repo, kind, state, state)).fetchall()
            return [self._from_fork(db, self._item(r)) for r in rows]

    def get_item(self, repo, kind, number):
        directory = self.path(repo)
        with self._db() as db:
            item = self._from_fork(db, self._item(self._row(db, repo, kind, number)))
            item["comments"] = [dict(c) for c in db.execute(
                "SELECT c.author, c.body, c.verdict, c.created FROM comments c "
                "LEFT JOIN comment_anchors a ON a.comment_id=c.id "
                "WHERE c.repo=? AND c.number=? AND a.path IS NULL ORDER BY c.id",
                (repo, int(number)))]
        if kind == "pr":
            item["head_sha"] = head = self._head_sha(directory, item)
            item["diff"] = self._pr_diff(directory, item, head)
            item["checks"] = self._checks(repo, head)
            with self._db() as db:
                item["line_comments"] = self._line_comments(db, repo, number, item["diff"])
                item["merge_blocked"] = (self.merge_block(db, item, head)
                                         if item["state"] == "open" and head else None)
            item["queued"] = self.queued(repo, number) if item["state"] == "open" else None
            if item["from_fork"]:
                item["merge_runs_actions"] = actions.enabled(directory)
        return item

    _fetching = threading.Lock()  # two requests must not update the same ref at once

    def _fetch_fork(self, directory, item):
        """Bring a fork's branch up to date. If it is gone, the last copy stays."""
        if item["head_repo"] and item["state"] == "open":
            try:
                gitio.fetch(directory, self.path(item["head_repo"]), item["head"],
                            f"refs/pull/{item['number']}/head")
            except HangarError:
                pass

    def _head_sha(self, directory, item):
        """The commit a pull request proposes now, or None."""
        try:
            if item["merge_sha"]:
                with self._db() as db:  # a squash commit does not have the branch as a parent
                    merged = db.execute("SELECT head FROM merge_log WHERE repo=? AND number=?",
                                        (item["repo"], item["number"])).fetchone()
                return gitio.resolve(directory,
                                     merged["head"] if merged else item["merge_sha"] + "^2")
            if not item["from_fork"]:
                return gitio.resolve(directory, "refs/heads/" + item["head"])
            with self._fetching:
                self._fetch_fork(directory, item)
            return gitio.resolve(directory, f"refs/pull/{item['number']}/head")
        except HangarError:
            return None  # a branch was deleted

    def _checks(self, repo, head):
        """The latest run of each workflow and event for the pull request's head commit."""
        if not head:
            return []
        latest = {}
        for run in self.list_runs(repo, sha=head):
            latest.setdefault((run["workflow"], run["event"]), run)
        return list(latest.values())

    def _pr_diff(self, directory, item, head):
        if item["merge_sha"]:
            return gitio.diff(directory, item["merge_sha"] + "^1", item["merge_sha"])
        try:
            base = gitio.resolve(directory, "refs/heads/" + item["base"])
        except HangarError:
            return ""  # the branch was deleted
        if not head:
            return ""
        code, out = gitio.run(directory, "merge-base", base, head, ok=(0, 1))
        return "" if code else gitio.diff(directory, out.decode().strip(), head)

    def _insert(self, repo, kind, title, body, head=None, base=None, labels=(), head_repo=None):
        author = self.identity()[0]
        with self._db(write=True) as db:
            number = db.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM items WHERE repo=?",
                                (repo,)).fetchone()[0]
            db.execute("INSERT INTO items VALUES (?,?,?,?,?,'open',?,?,?,NULL,?,?)",
                       (repo, number, kind, title, body or "", head, base,
                        ",".join(labels), author, now()))
            if head_repo:
                db.execute("INSERT INTO pr_forks VALUES (?,?,?)", (repo, number, head_repo))
        return self.get_item(repo, kind, number)

    def create_fork_pr(self, repo, title, head_repo, head, base=None, body=""):
        """A pull request from a fork's branch. It never starts Actions."""
        directory = self.path(repo)
        title = required(title, "title")
        base = gitio.check_ref(base or gitio.default_branch(directory))
        head = gitio.check_ref(required(head, "head branch"))
        fork = self.path(required(head_repo, "fork"))
        if self.parent(head_repo) != repo:
            raise HangarError(f"{head_repo} is not a fork of {repo}")
        gitio.resolve(directory, "refs/heads/" + base)
        gitio.resolve(fork, "refs/heads/" + head)
        return self._insert(repo, "pr", title, body, head, base, head_repo=head_repo)

    def create_pr(self, repo, title, head, base=None, body=""):
        directory = self.path(repo)
        title = required(title, "title")
        base = gitio.check_ref(base or gitio.default_branch(directory))
        head = gitio.check_ref(required(head, "head branch"))
        if head == base:
            raise HangarError("head and base must be different branches")
        for branch in (base, head):
            gitio.resolve(directory, "refs/heads/" + branch)
        item = self._insert(repo, "pr", title, body, head, base)
        sha = gitio.resolve(directory, "refs/heads/" + head)
        actions.enqueue(self, repo, "refs/heads/" + head, sha, "pull_request", base=base)
        return item

    def create_issue(self, repo, title, body="", labels=()):
        self.path(repo)
        if isinstance(labels, str):
            labels = labels.split(",")
        labels = [label.strip() for label in labels if label.strip()]
        return self._insert(repo, "issue", required(title, "title"), body, labels=labels)

    def comment(self, repo, kind, number, body="", verdict=None, sha=None):
        self.path(repo)
        if verdict not in VERDICTS or (verdict and kind != "pr"):
            raise HangarError(f"invalid verdict: {verdict}")
        body = (body or "").strip()
        if not body and verdict != "approve":
            raise HangarError("body is required")
        author = self.identity()[0]
        head = None
        if verdict:  # an approval is of the commit that is there now
            head = self.get_item(repo, kind, number)["head_sha"]
            if sha and sha != head:
                raise HangarError("the branch changed since you looked; reload the pull request", 409)
        with self._db(write=True) as db:
            row = self._row(db, repo, kind, number)
            if verdict and row["state"] != "open":
                raise HangarError("only an open pull request can be reviewed", 409)
            added = db.execute("INSERT INTO comments (repo, number, author, body, verdict, created) "
                               "VALUES (?,?,?,?,?,?)",
                               (repo, int(number), author, body, verdict, now()))
            if head:
                db.execute("INSERT INTO comment_anchors (comment_id, repo, sha) VALUES (?,?,?)",
                           (added.lastrowid, repo, head))
        return self.get_item(repo, kind, number)

    def set_state(self, repo, kind, number, state):
        """Allowed: open <-> closed. `merged` is final and only merge_pr reaches it."""
        self.path(repo)
        if state not in ("open", "closed"):
            raise HangarError(f"invalid state: {state}")
        with self._db(write=True) as db:
            row = self._row(db, repo, kind, number)
            if row["state"] == "merged" or row["state"] == state:
                raise HangarError(f"cannot change a {row['state']} {kind} to {state}", 409)
            db.execute("UPDATE items SET state=? WHERE repo=? AND number=?",
                       (state, repo, int(number)))
        return self.get_item(repo, kind, number)

    def merge_pr(self, repo, number, sha=None, method="merge"):
        """With `sha`, merge only if the branch still is what the caller looked at.

        `squash` puts all the changes on the base branch as one new commit."""
        base, merged = self._merge(repo, number, sha, method)
        # A merge moves the branch without a push, so queue the push workflows here.
        actions.enqueue(self, repo, "refs/heads/" + base, merged, "push")
        return self.get_item(repo, "pr", number)

    def _merge(self, repo, number, sha=None, method="merge", entry=None):
        """Merge, leaving the workflows to the caller: (base branch, new commit).

        `entry` is the place in the queue this is being done for, if it is."""
        if method not in ("merge", "squash"):
            raise HangarError("the merge method is merge or squash")
        directory = self.path(repo)
        identity = self.identity()
        with self._db(write=True) as db:  # the write lock also serialises merges
            # Read under the lock: it may have been taken out, or queued anew, since it was read.
            if entry and not db.execute(
                    "SELECT 1 FROM merge_queue WHERE rowid=? AND sha=? AND added=? AND method=?",
                    (entry["id"], entry["sha"], entry["added"], entry["method"])).fetchone():
                raise HangarError("it is no longer in the queue", 409)
            row = self._row(db, repo, "pr", number)
            if row["state"] != "open":
                raise HangarError(f"cannot merge a {row['state']} pull request", 409)
            item = self._from_fork(db, dict(row))
            if item["from_fork"]:
                with self._fetching:
                    self._fetch_fork(directory, item)
                head = gitio.resolve(directory, f"refs/pull/{row['number']}/head")
                source = f"{item['head_repo'] or 'a removed fork'}:{row['head']}"
            else:
                head = gitio.resolve(directory, "refs/heads/" + row["head"])
                source = row["head"]
            if sha and sha != head:
                raise HangarError("the branch changed since you looked; reload the pull request", 409)
            reason = self.merge_block(db, dict(row), head)
            if reason:
                raise HangarError(reason, 409)
            squash = method == "squash"
            message = f"Merge pull request #{row['number']} from {source}\n\n{row['title']}"
            if squash:
                base = gitio.resolve(directory, "refs/heads/" + row["base"])
                subjects = gitio.text(directory, "log", "--reverse", "--format=* %s", f"{base}..{head}")
                message = f"{row['title']} (#{row['number']})\n\n{subjects}"
            merged = gitio.merge(directory, row["base"], head, message, identity, squash=squash)
            if squash:  # once their branch is gone, nothing else would keep these commits
                gitio.run(directory, "update-ref", f"refs/pull/{row['number']}/head", head)
            db.execute("INSERT OR REPLACE INTO merge_log (repo, number, method, head, merged) "
                       f"VALUES (?,?,?,?,{flow.NOW})", (repo, int(number), method, head))
            db.execute("UPDATE items SET state='merged', merge_sha=? WHERE repo=? AND number=?",
                       (merged, repo, int(number)))
            db.execute("DELETE FROM merge_queue WHERE repo=? AND number=?", (repo, int(number)))
        return row["base"], merged

    def pushed(self, repo, before):
        """Queue workflows for every branch or tag that a push created or moved."""
        directory = self.path(repo)
        with self._db() as db:
            open_prs = db.execute(
                "SELECT head, base FROM items WHERE repo=? AND kind='pr' AND state='open' "
                "AND number NOT IN (SELECT number FROM pr_forks WHERE repo=?)",
                (repo, repo)).fetchall()
        for ref, sha in gitio.refs(directory).items():
            if before.get(ref) != sha:
                actions.enqueue(self, repo, ref, sha, "push")
                for pr in open_prs:
                    if ref == "refs/heads/" + pr["head"]:
                        actions.enqueue(self, repo, ref, sha, "pull_request", base=pr["base"])

    # Actions

    def list_runs(self, repo, sha=None):
        self.path(repo)
        with self._db() as db:
            rows = db.execute(
                "SELECT id, workflow, event, ref, sha, status, created, finished FROM runs "
                "WHERE repo=? AND (? IS NULL OR sha=?) ORDER BY id DESC LIMIT 100",
                (repo, sha, sha)).fetchall()
        return [{**dict(r), "branch": r["ref"].split("/", 2)[-1]} for r in rows]

    def get_run(self, repo, id):
        self.path(repo)
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE repo=? AND id=?", (repo, int(id))).fetchone()
        if not row:
            raise HangarError(f"no such run: {id}", 404)
        return {**dict(row), "branch": row["ref"].split("/", 2)[-1]}

    def run_workflow(self, repo, ref=None, workflow=None):
        directory = self.path(repo)
        actions.require_enabled(directory, repo)
        branch = ref or gitio.default_branch(directory)
        sha = gitio.resolve(directory, "refs/heads/" + gitio.check_ref(branch))
        ids = actions.queue_manual(self, repo, "refs/heads/" + branch, sha, workflow)
        return {"queued": ids}

    def rerun(self, repo, id):
        run = self.get_run(repo, id)
        actions.require_enabled(self.path(repo), repo)
        return {"queued": [actions._insert(self, repo, run["workflow"], run["event"], run["ref"],
                                           run["sha"])]}

    # Tech stack, releases, search, compare

    def stack(self, repo, ref=None):
        directory = self.path(repo)
        if not ref and not gitio.branches(directory):
            return {"languages": [], "tools": []}
        ref = self._ref(directory, ref)

        def read(path):
            return gitio.blob(directory, ref, path)["text"]

        return stack.detect(gitio.files(directory, ref), read)

    def search(self, repo, query, ref=None):
        directory = self.path(repo)
        if not ref and not gitio.branches(directory):
            return []
        return gitio.grep(directory, self._ref(directory, ref), query)

    def compare(self, repo, base, head):
        directory = self.path(repo)
        base_sha = gitio.resolve(directory, base)
        head_sha = gitio.resolve(directory, head)
        code, out = gitio.run(directory, "merge-base", base_sha, head_sha, ok=(0, 1))
        return {"commits": gitio.log(directory, head_sha, 100, since=base_sha),
                "diff": "" if code else gitio.diff(directory, out.decode().strip(), head_sha)}

    def list_releases(self, repo):
        directory = self.path(repo)
        with self._db() as db:
            notes = {r["tag"]: dict(r) for r in db.execute(
                "SELECT tag, title, notes FROM releases WHERE repo=?", (repo,))}
        return [{"tag": t["name"], "sha": t["sha"], "date": t["date"],
                 "title": notes.get(t["name"], {}).get("title", t["name"]),
                 "notes": notes.get(t["name"], {}).get("notes", ""),
                 "released": t["name"] in notes} for t in gitio.tags(directory)]

    def create_release(self, repo, tag, title="", notes="", ref=None):
        directory = self.path(repo)
        tag = gitio.check_ref(required(tag, "tag"))
        gitio.run(directory, "check-ref-format", "refs/tags/" + tag)
        if tag not in [t["name"] for t in gitio.tags(directory)]:
            sha = gitio.resolve(directory, self._ref(directory, ref))
            gitio.run(directory, "tag", tag, sha)
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM releases WHERE repo=? AND tag=?", (repo, tag)).fetchone():
                raise HangarError(f"release already exists: {tag}", 409)
            db.execute("INSERT INTO releases (repo, tag, title, notes, created) VALUES (?,?,?,?,?)",
                       (repo, tag, (title or "").strip() or tag, notes or "", now()))
        return self.list_releases(repo)
