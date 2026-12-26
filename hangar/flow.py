"""Landing many pull requests: a merge queue, and the numbers behind it.

A pull request is queued instead of merged by hand. `hangar serve` lands queued ones one after
another as soon as they are allowed to land (see `Review.merge_block`), then runs the workflows
once for the new tip of each branch instead of once for every merge. One that conflicts, has
changed since it was queued, or can never pass is dropped with the reason; the rest carry on.
A fault that says nothing about the pull request, such as git being too slow, leaves it queued.

What it does not do: the merged result is tested after it lands, not before.
"""

import traceback
from datetime import datetime, timedelta, timezone

from . import actions, gitio
from .gitio import CannotMerge, HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_queue (
    repo TEXT NOT NULL, number INTEGER NOT NULL, method TEXT NOT NULL, sha TEXT NOT NULL,
    who TEXT, state TEXT NOT NULL, reason TEXT, added TEXT NOT NULL,
    PRIMARY KEY (repo, number));
CREATE TABLE IF NOT EXISTS merge_log (
    repo TEXT NOT NULL, number INTEGER NOT NULL, method TEXT NOT NULL, head TEXT NOT NULL,
    merged TEXT NOT NULL, PRIMARY KEY (repo, number));
CREATE INDEX IF NOT EXISTS merge_log_by_day ON merge_log (repo, merged);
"""
NOW = "strftime('%Y-%m-%dT%H:%M:%SZ')"
DAYS = 14
SHOWN = 200  # the most queued or open pull requests listed at once


class Flow:
    """Mixed into LocalForge."""

    def queue_pr(self, repo, number, method="merge", sha=None):
        """Land this when it is ready. `sha` is the commit that was looked at."""
        if method not in ("merge", "squash"):
            raise HangarError("the merge method is merge or squash")
        directory = self.path(repo)
        with self._db() as db:
            item = self._from_fork(db, self._item(self._row(db, repo, "pr", number)))
        if item["state"] != "open":
            raise HangarError(f"cannot queue a {item['state']} pull request", 409)
        head = self._head_sha(directory, item)
        if not head:
            raise HangarError("the pull request's branch is gone", 409)
        if sha and sha != head:
            raise HangarError("the branch changed since you looked; reload the pull request", 409)
        with self._db(write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO merge_queue (repo, number, method, sha, who, state, added) "
                f"VALUES (?,?,?,?,?,'waiting',{NOW})", (repo, int(number), method, head, self.actor))
        return self.queued(repo, number)

    def dequeue_pr(self, repo, number):
        self.path(repo)
        with self._db(write=True) as db:
            if not db.execute("DELETE FROM merge_queue WHERE repo=? AND number=?",
                              (repo, int(number))).rowcount:
                raise HangarError(f"#{number} is not in the queue", 404)
        return {}

    def queued(self, repo, number):
        """This pull request's place in the queue, or None."""
        with self._db() as db:
            row = db.execute("SELECT method, state, reason FROM merge_queue WHERE repo=? AND number=?",
                             (repo, int(number))).fetchone()
        return dict(row) if row else None

    def merge_queue(self, repo, state="waiting"):
        """Those `waiting` in the order they will land, or those `dropped`."""
        self.path(repo)
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT q.number, i.title, q.method, q.who, q.reason, q.added FROM merge_queue q "
                "JOIN items i ON i.repo=q.repo AND i.number=q.number AND i.kind='pr' "
                "WHERE q.repo=? AND q.state=? ORDER BY q.rowid LIMIT ?", (repo, state, SHOWN))]

    def flow(self, repo):
        """What the flow page shows."""
        directory = self.path(repo)
        branches = gitio.refs(directory)
        today = datetime.now(timezone.utc).date()
        days = [str(today - timedelta(days=back)) for back in range(DAYS - 1, -1, -1)]
        with self._db() as db:
            counts = dict(db.execute(
                "SELECT substr(merged, 1, 10), COUNT(*) FROM merge_log "
                "WHERE repo=? AND merged>=? GROUP BY 1", (repo, days[0])).fetchall())
            # Counted apart from the lists, which stop at SHOWN.
            open_count, unqueued_total = db.execute(
                "SELECT COUNT(*), COUNT(*) - COUNT(q.number) FROM items i "
                "LEFT JOIN merge_queue q ON q.repo=i.repo AND q.number=i.number "
                "WHERE i.repo=? AND i.kind='pr' AND i.state='open'", (repo,)).fetchone()
            waiting = db.execute("SELECT COUNT(*) FROM merge_queue WHERE repo=? AND state='waiting'",
                                 (repo,)).fetchone()[0]
            unqueued = db.execute(
                "SELECT i.number, i.title, i.author, i.head, i.base, f.number IS NOT NULL AS from_fork "
                "FROM items i LEFT JOIN pr_forks f ON f.repo=i.repo AND f.number=i.number "
                "LEFT JOIN merge_queue q ON q.repo=i.repo AND q.number=i.number "
                "WHERE i.repo=? AND i.kind='pr' AND i.state='open' AND q.number IS NULL "
                "ORDER BY i.number LIMIT ?", (repo, SHOWN)).fetchall()
            # The newest run on a branch that pull requests land on.
            tip = db.execute(
                "SELECT id, workflow, status, ref FROM runs WHERE repo=? AND event='push' AND ref IN "
                "(SELECT 'refs/heads/' || base FROM items WHERE repo=? AND kind='pr') "
                "ORDER BY id DESC LIMIT 1", (repo, repo)).fetchone()
        return {
            "days": [{"day": day, "merged": counts.get(day, 0)} for day in days],
            "open": open_count,
            "waiting": waiting,
            "unqueued_total": unqueued_total,
            "queue": self.merge_queue(repo),
            "dropped": self.merge_queue(repo, "dropped"),
            # A fork's code is queued from its own page, after reading it: it has no sha here.
            "unqueued": [{**dict(r), "sha": None if r["from_fork"]
                          else branches.get("refs/heads/" + r["head"])} for r in unqueued],
            "rules": self.protections(repo),
            "actions": actions.enabled(directory),
            "tip": dict(tip) if tip else None,
        }


def land(forge, allowed=lambda who, repo: True):
    """One pass over the queue; returns how many landed. `allowed` says whether the person who
    queued something may still merge it."""
    with forge._db() as db:
        entries = [dict(r) for r in db.execute(
            "SELECT rowid AS id, * FROM merge_queue WHERE state='waiting' ORDER BY rowid")]
    refs, tips, landed = {}, {}, 0
    for entry in entries:
        try:
            done = _land(forge, entry, allowed, refs)
        except HangarError as error:
            if error.status == 404:  # the repository or the pull request is gone
                _drop(forge, entry, str(error))
            else:  # git failed or was too slow: that says nothing about the pull request
                _wait(forge, entry, f"trying again: {error}")
            continue
        except Exception:  # one broken entry must not stop the queue
            traceback.print_exc()
            continue
        if done:
            landed += 1
            tips[entry["repo"], done] = entry["who"]
    for (repo, base), who in tips.items():
        try:
            _check_tip(forge.as_user(who), repo, base)
        except Exception:
            traceback.print_exc()
    return landed


def lander(forge, stop, allowed):
    """Land queued pull requests until `stop` is set. Started by `hangar serve`."""
    while not stop.is_set():
        try:
            land(forge, allowed)
        except Exception:
            traceback.print_exc()
        stop.wait(1)


def _land(forge, entry, allowed, refs):
    """Land one entry if it is ready: the branch it landed on, else None."""
    repo, number, who = entry["repo"], entry["number"], entry["who"]
    directory = forge.path(repo)
    with forge._db() as db:
        item = forge._from_fork(db, forge._item(forge._row(db, repo, "pr", number)))
    if item["state"] == "merged":
        return _remove(forge, entry)
    if item["state"] != "open":
        return _drop(forge, entry, "it was closed")
    if who is not None and not allowed(who, repo):
        return _drop(forge, entry, f"{who} no longer has write access")
    head = _head(forge, directory, item, refs)
    if head != entry["sha"]:
        return _drop(forge, entry, "the branch changed after it was queued: queue it again" if head
                     else "its branch is gone")
    if item["base"] not in (name.removeprefix("refs/heads/") for name in _branches(forge, repo, refs)):
        return _drop(forge, entry, f"the branch {item['base']} is gone")
    with forge._db() as db:
        reason = forge.merge_block(db, item, head)
    if reason:
        never = _never(forge, directory, item, head)
        return _drop(forge, entry, never) if never else _wait(forge, entry, reason)
    # Anything else that stops it is looked at again, from the start, on the next pass.
    try:
        forge.as_user(who)._merge(repo, number, head, entry["method"], entry)
    except CannotMerge as error:
        return _drop(forge, entry, str(error))
    except HangarError as error:  # the branches were there a moment ago: do not believe a 404 yet
        return _wait(forge, entry, f"trying again: {error}")
    return item["base"]  # merging took it out of the queue


def _branches(forge, repo, refs):
    """The repository's branches and tags, read once a pass."""
    if repo not in refs:
        refs[repo] = gitio.refs(forge.path(repo))
    return refs[repo]


def _head(forge, directory, item, refs):
    """The pull request's commit now. `refs` keeps each repository's branches for this pass."""
    source = item["head_repo"] if item["from_fork"] else item["repo"]
    if source:
        try:  # None only when the branches were read and it is not among them
            return _branches(forge, source, refs).get("refs/heads/" + item["head"])
        except HangarError as error:
            if error.status != 404:
                raise
    # The fork is gone: the last copy of its branch is what there is. Listed, not resolved,
    # so that a failing git cannot read as "no such branch".
    return gitio.text(directory, "for-each-ref", "--format=%(objectname)",
                      f"refs/pull/{item['number']}/head").strip() or None


def _never(forge, directory, item, head):
    """Why waiting will not help, or None."""
    with forge._db() as db:
        rule = db.execute("SELECT checks FROM protections WHERE repo=? AND branch=?",
                          (item["repo"], item["base"])).fetchone()
    if not rule or not rule["checks"]:
        return None
    states = [check["status"] for check in forge._checks(item["repo"], head)]
    if not states:
        if item["from_fork"] or not actions.enabled(directory):
            return f"{item['base']} needs passing checks, and none will run for this pull request"
        return None
    if not {"queued", "running"} & set(states) and set(states) != {"success"}:
        return "its checks did not pass"
    return None


# Each of these touches only the entry that was read: it may have been queued again since.
_SAME = "WHERE rowid=? AND sha=? AND added=?"


def _key(entry):
    return entry["id"], entry["sha"], entry["added"]


def _remove(forge, entry):
    with forge._db(write=True) as db:
        db.execute(f"DELETE FROM merge_queue {_SAME}", _key(entry))


def _drop(forge, entry, reason):
    with forge._db(write=True) as db:
        db.execute(f"UPDATE merge_queue SET state='dropped', reason=? {_SAME}",
                   (reason, *_key(entry)))


def _wait(forge, entry, reason):
    if reason != entry["reason"]:  # a pass every second must not write every second
        with forge._db(write=True) as db:
            db.execute(f"UPDATE merge_queue SET reason=? {_SAME}", (reason, *_key(entry)))


def _check_tip(forge, repo, base):
    """Run the workflows once for what has landed, and drop queued runs of older tips."""
    ref = "refs/heads/" + base
    # The tip as it is now: someone may have merged or pushed since the queue last did.
    sha = gitio.resolve(forge.path(repo), ref)
    ids = actions.enqueue(forge, repo, ref, sha, "push")
    if ids:
        marks = ",".join("?" * len(ids))
        with forge._db(write=True) as db:
            db.execute(
                f"UPDATE runs SET status='superseded', finished={NOW}, "
                "log='Not run: a newer commit on this branch is tested instead.' "
                "WHERE repo=? AND ref=? AND event='push' AND status='queued' AND id<? "
                f"AND workflow IN (SELECT workflow FROM runs WHERE id IN ({marks}))",
                (repo, ref, min(ids), *ids))
