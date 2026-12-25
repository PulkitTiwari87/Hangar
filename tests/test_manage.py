"""Deleting and renaming repositories, squash merges, comments on lines, branch protection and
the merge queue."""

import contextlib
import json
import sqlite3
import subprocess
import threading
import unittest
from urllib.parse import urlencode

from hangar import actions, flow
from hangar.local import LocalForge
from hangar.server import may_land
from test_hosting import git
from test_packages_pages import Served

READS = ("repo", "item", "protections", "flow")
NEW_TABLES = ("protections", "comment_anchors", "merge_log", "merge_queue")
WORKFLOW = """on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""


class Manage(Served):
    def call(self, operation, user="tester", /, **params):
        if operation in READS:
            status, _, body = self.send("GET", f"/api/{operation}?{urlencode(params)}", user)
        else:
            status, _, body = self.send("POST", f"/api/{operation}", user, json.dumps(params),
                                        {"Content-Type": "application/json"})
        return status, json.loads(body)

    def ok(self, operation, user="tester", /, **params):
        status, body = self.call(operation, user, **params)
        self.assertEqual(status, 200, body)
        return body

    def open_pr(self):
        return self.ok("create_pr", "writer", repo="demo", title="Change greeting", head="feature")

    def tip(self, branch):
        return git(self.forge.path("demo"), "rev-parse", f"refs/heads/{branch}").strip()

    def mentions(self, name):
        """Every table and column that still names a repository."""
        with contextlib.closing(sqlite3.connect(self.forge.home / "hangar.db")) as db:
            found = []
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                columns = [c[1] for c in db.execute(f"PRAGMA table_info({table})")]
                for column in ("repo", "parent", "head_repo", *(["name"] if table == "repos" else [])):
                    if column in columns and db.execute(
                            f"SELECT 1 FROM {table} WHERE {column}=?", (name,)).fetchone():
                        found.append(f"{table}.{column}")
        return found

    def fill(self):
        """Something of every kind that is kept by repository name."""
        self.open_pr()
        self.ok("create_issue", repo="demo", title="A bug")
        self.ok("comment", repo="demo", kind="pr", number=1, body="ok", verdict="approve")
        self.ok("line_comment", repo="demo", number=1, path="src/app.py", side="new", line=1,
                body="why?", sha=self.tip("feature"))
        self.ok("create_release", repo="demo", tag="v1")
        self.ok("create_project", repo="demo", title="Board")
        self.ok("star", repo="demo")
        self.ok("protect", repo="demo", branch="main")
        self.ok("set_pages", repo="demo", enabled=True)
        self.send("PUT", "/packages/demo/tool/1/tool.txt", "writer", b"x")
        self.ok("fork", repo="demo", name="copy")
        self.ok("queue_pr", repo="demo", number=1)


class Delete(Manage):
    def test_only_an_owner_and_only_with_the_name_typed(self):
        self.server.access.grant("demo", "reader", "admin")
        for user in ("writer", "reader"):
            self.assertEqual(self.call("delete_repo", user, repo="demo", confirm="demo")[0], 403, user)
        self.assertEqual(self.call("delete_repo", "stranger", repo="demo", confirm="demo")[0], 404)
        for confirm in ({}, {"confirm": "Demo"}, {"confirm": "yes"}):
            self.assertEqual(self.call("delete_repo", repo="demo", **confirm)[0], 400, confirm)
        self.assertEqual(self.call("repo", repo="demo")[0], 200)

    def test_it_is_gone_and_the_git_folder_is_kept_aside(self):
        self.fill()
        self.ok("delete_repo", repo="demo", confirm="demo")
        self.assertEqual(self.call("repo", repo="demo")[0], 404)
        self.assertEqual(self.mentions("demo"), [])
        [kept] = list((self.forge.home / "trash").iterdir())
        self.assertIn("change greeting", git(kept, "log", "--format=%s", "feature"))
        self.assertEqual(list((self.forge.home / "packages").iterdir()), [])
        self.forge.create_repo("demo")
        self.assertEqual((self.forge.list_items("demo", "pr", "all"), self.forge.protections("demo")),
                         ([], []))

    def test_not_while_a_job_is_running(self):
        with self.forge._db(write=True) as db:
            db.execute("INSERT INTO runs (repo, workflow, event, ref, sha, status, log, created) "
                       "VALUES ('demo','ci.yml','push','refs/heads/main','x','running','','now')")
        for operation, params in (("delete_repo", {"confirm": "demo"}),
                                  ("rename_repo", {"new_name": "other"})):
            status, body = self.call(operation, repo="demo", **params)
            self.assertEqual(status, 409, body)

    def test_command_line(self):
        self.run_cli("repo", "delete", "demo", fails=True)
        self.run_cli("repo", "delete", "demo", "--yes")
        self.run_cli("repo", "view", "demo", fails=True)


class Rename(Manage):
    def test_everything_moves_to_the_new_name(self):
        self.fill()
        self.ok("rename_repo", repo="demo", new_name="app")
        self.assertEqual(self.mentions("demo"), [])
        self.assertEqual(self.call("repo", repo="demo")[0], 404)
        self.assertEqual(self.ok("repo", "writer", repo="app")["name"], "app")
        item = self.ok("item", repo="app", kind="pr", number=1)
        self.assertEqual(len(item["line_comments"]), 1)
        self.assertEqual(self.forge.parent("copy"), "app")
        self.assertEqual(self.forge.pages_settings("app")["site"], "app")
        self.assertEqual(self.send("GET", "/packages/app/tool/1/tool.txt", "reader")[2], b"x")
        self.assertIn("refs/heads/feature", git(self.work, "ls-remote",
                                                self.remote.replace("demo.git", "app.git")))

    def test_names_that_are_refused(self):
        self.forge.create_repo("other")
        for name, expected in (("other", 409), ("OTHER", 409), ("../x", 400), ("a b", 400), ("", 400)):
            self.assertEqual(self.call("rename_repo", repo="demo", new_name=name)[0], expected, name)
        self.assertEqual(self.call("rename_repo", "writer", repo="demo", new_name="x")[0], 403)
        self.ok("rename_repo", repo="demo", new_name="Demo")  # only the case
        self.assertEqual(self.ok("repo", "writer", repo="Demo")["name"], "Demo")

    def test_command_line(self):
        self.run_cli("repo", "rename", "demo", "app")
        self.assertIn("app", self.run_cli("repo", "view", "app"))


class Squash(Manage):
    def test_one_new_commit_with_everything_in_it(self):
        self.open_pr()
        head, base = self.tip("feature"), self.tip("main")
        self.ok("merge_pr", "writer", repo="demo", number=1, method="squash", sha=head)
        bare = self.forge.path("demo")
        parents = git(bare, "rev-list", "--parents", "-n1", "main").split()[1:]
        self.assertEqual(parents, [base])
        self.assertEqual(git(bare, "rev-parse", "main^{tree}"), git(bare, "rev-parse", head + "^{tree}"))
        message = git(bare, "log", "-1", "--format=%B", "main")
        self.assertIn("Change greeting (#1)", message)
        self.assertIn("change greeting", message)
        self.assertNotIn("co-authored", message.lower())
        git(bare, "branch", "-D", "feature")
        item = self.ok("item", repo="demo", kind="pr", number=1)
        self.assertEqual((item["state"], item["head_sha"]), ("merged", head))
        self.assertIn("+print('two')", item["diff"])
        self.assertEqual(git(bare, "rev-parse", "refs/pull/1/head").strip(), head)

    def test_an_unknown_method_and_an_empty_squash_are_refused(self):
        self.open_pr()
        self.assertEqual(self.call("merge_pr", repo="demo", number=1, method="rebase")[0], 400)
        git(self.work, "switch", "-q", "main")
        self.commit("src/app.py", "print('two')\n", "the same change")
        git(self.work, "push", "-q", "origin", "main")
        status, body = self.call("merge_pr", repo="demo", number=1, method="squash")
        self.assertEqual(status, 400, body)

    def test_command_line(self):
        self.open_pr()
        self.run_cli("pr", "merge", "demo", "1", "--squash")
        parents = git(self.forge.path("demo"), "rev-list", "--parents", "-n1", "main").split()
        self.assertEqual(len(parents), 2)


class LineComments(Manage):
    def setUp(self):
        super().setUp()
        self.open_pr()

    def comment(self, user="reader", **changes):
        return self.call("line_comment", user, **{
            "repo": "demo", "number": 1, "path": "src/app.py", "side": "new", "line": 1,
            "body": "why two?", "sha": self.tip("feature"), **changes})

    def test_a_comment_stays_on_its_line_until_the_line_changes(self):
        self.assertEqual(self.comment()[0], 200)
        self.assertEqual(self.comment(side="old")[0], 200)
        first, second = self.ok("item", repo="demo", kind="pr", number=1)["line_comments"]
        self.assertEqual((first["path"], first["side"], first["line"], first["text"], first["author"],
                          first["outdated"]), ("src/app.py", "new", 1, "print('two')", "reader", False))
        self.assertEqual(second["text"], "print('one')")
        git(self.work, "switch", "-q", "feature")
        self.commit("src/app.py", "print('three')\n", "again")
        git(self.work, "push", "-q", "origin", "feature")
        first, second = self.ok("item", repo="demo", kind="pr", number=1)["line_comments"]
        self.assertEqual((first["outdated"], second["outdated"]), (True, False))

    def test_only_lines_of_this_pull_request_as_it_was_shown(self):
        self.assertEqual(self.comment(line=99)[0], 400)
        self.assertEqual(self.comment(path="README.md")[0], 400)
        self.assertEqual(self.comment(side="left")[0], 400)
        self.assertEqual(self.comment(body="  ")[0], 400)
        self.assertEqual(self.comment(sha="0" * 40)[0], 409)
        self.assertEqual(self.comment("stranger")[0], 404)

    def test_command_line(self):
        self.run_cli("pr", "comment", "demo", "1", "-b", "from here", "--file", "src/app.py",
                     "--line", "1")
        self.assertIn("src/app.py:1", self.run_cli("pr", "view", "demo", "1"))


class Protection(Manage):
    def protect(self, **rules):
        self.ok("protect", repo="demo", branch="main", **rules)

    def refused(self, *push):
        with self.assertRaises(subprocess.CalledProcessError, msg=push):
            git(self.work, "push", "-q", "origin", *push)

    def test_who_may_set_it_and_for_what(self):
        self.assertEqual(self.call("protect", "writer", repo="demo", branch="main")[0], 403)
        self.assertEqual(self.call("protect", repo="demo", branch="missing")[0], 404)
        self.assertEqual(self.call("protect", repo="demo", branch="main", approvals=-1)[0], 400)
        self.protect(approvals=2, checks=True)
        self.assertEqual(self.ok("protections", "reader", repo="demo"),
                         [{"branch": "main", "approvals": 2, "checks": True}])
        self.ok("unprotect", repo="demo", branch="main")
        self.assertEqual(self.ok("protections", repo="demo"), [])

    def test_a_protected_branch_cannot_be_pushed_to(self):
        self.protect()
        before = self.tip("main")
        git(self.work, "switch", "-q", "main")
        self.commit("more.txt", "x\n", "more")
        self.refused("main")
        self.refused("--force", "feature:main")
        self.refused(":main")
        self.refused("main:Main")  # on Windows that can be the same file
        self.assertEqual(self.tip("main"), before)
        self.assertEqual(git(self.forge.path("demo"), "for-each-ref", "--format=%(refname)",
                             "refs/heads").split(), ["refs/heads/feature", "refs/heads/main"])
        git(self.work, "push", "-q", "origin", "main:spare")  # other branches are free
        self.ok("unprotect", repo="demo", branch="main")
        git(self.work, "push", "-q", "origin", "main")

    def test_merging_needs_current_approvals_from_others(self):
        self.protect(approvals=1)
        self.open_pr()

        def review(user, verdict):
            self.ok("comment", user, repo="demo", kind="pr", number=1, body="r", verdict=verdict)

        def merge():
            return self.call("merge_pr", "writer", repo="demo", number=1)

        review("writer", "approve")  # the author's own does not count
        status, body = merge()
        self.assertEqual(status, 409)
        self.assertIn("approval", body["error"])
        self.assertIn("approval", self.ok("item", repo="demo", kind="pr", number=1)["merge_blocked"])
        review("tester", "approve")
        git(self.work, "switch", "-q", "feature")
        self.commit("late.txt", "x\n", "slipped in after the review")
        git(self.work, "push", "-q", "origin", "feature")
        self.assertEqual(merge()[0], 409)
        review("tester", "approve")
        review("tester", "request_changes")
        self.assertIn("changes", merge()[1]["error"])
        review("tester", "approve")
        self.assertEqual(merge()[0], 200)

    def test_merging_can_wait_for_checks(self):
        self.protect(checks=True)
        self.open_pr()
        status, body = self.call("merge_pr", repo="demo", number=1)
        self.assertEqual(status, 409)
        self.assertIn("check", body["error"])
        for state, expected in (("failure", 409), ("success", 200)):
            with self.forge._db(write=True) as db:
                db.execute("INSERT INTO runs (repo, workflow, event, ref, sha, status, log, created) "
                           "VALUES ('demo','ci.yml','push','refs/heads/feature',?,?,'','now')",
                           (self.tip("feature"), state))
            self.assertEqual(self.call("merge_pr", repo="demo", number=1)[0], expected, state)

    def test_command_line_and_an_older_database(self):
        with contextlib.closing(sqlite3.connect(self.forge.home / "hangar.db")) as db:
            for table in NEW_TABLES:
                db.execute(f"DROP TABLE {table}")  # as an earlier version left it
        LocalForge(self.forge.home)  # opening it brings the new tables
        self.open_pr()
        self.run_cli("branch", "protect", "demo", "main", "--approvals", "1")
        self.assertIn("main", self.run_cli("branch", "rules", "demo"))
        self.assertIn("approval", self.run_cli("pr", "merge", "demo", "1", fails=True))
        self.run_cli("branch", "unprotect", "demo", "main")
        self.run_cli("pr", "merge", "demo", "1")


class Queue(Manage):
    def propose(self, branch, path, text):
        """A pull request by `writer` that changes one file on a branch off main."""
        git(self.work, "switch", "-q", "-C", branch, "origin/main")
        self.commit(path, text, f"change {path}")
        git(self.work, "push", "-q", "origin", branch)
        return self.ok("create_pr", "writer", repo="demo", title=branch, head=branch)["number"]

    def land(self):
        flow.land(self.forge, may_land(self.server))

    def state(self, number):
        return self.ok("item", repo="demo", kind="pr", number=number)

    def files(self):
        return git(self.forge.path("demo"), "ls-tree", "-r", "--name-only", "main").split()

    def test_ready_ones_land_in_order_with_one_run_for_the_new_tip(self):
        git(self.work, "switch", "-q", "main")
        self.commit(".github/workflows/ci.yml", WORKFLOW, "add checks")
        git(self.work, "push", "-q", "origin", "main")
        actions.set_enabled(self.forge.path("demo"), True)
        numbers = [self.propose(f"f{i}", f"f{i}.txt", "x\n") for i in range(3)]
        for number in numbers:
            self.ok("queue_pr", "writer", repo="demo", number=number)
        self.assertEqual([e["number"] for e in self.ok("flow", "reader", repo="demo")["queue"]],
                         numbers)
        self.land()
        self.assertEqual({self.state(n)["state"] for n in numbers}, {"merged"})
        self.assertLessEqual({"f0.txt", "f1.txt", "f2.txt"}, set(self.files()))

        def tip_runs():
            return [(r["status"], r["sha"]) for r in self.forge.list_runs("demo")
                    if r["ref"] == "refs/heads/main" and r["status"] == "queued"]

        self.assertEqual(tip_runs(), [("queued", self.tip("main"))])  # one, not one per merge
        self.ok("queue_pr", "writer", repo="demo", number=self.propose("g", "g.txt", "x\n"))
        self.land()
        self.assertEqual(tip_runs(), [("queued", self.tip("main"))])  # it replaces the older one
        page = self.ok("flow", repo="demo")
        self.assertEqual((page["queue"], page["days"][-1]["merged"], len(page["days"])), ([], 4, 14))

    def test_one_that_conflicts_or_changed_is_dropped_and_the_rest_land(self):
        first = self.propose("one", "shared.txt", "one\n")
        clash = self.propose("two", "shared.txt", "two\n")
        moved = self.propose("three", "three.txt", "x\n")
        fine = self.propose("four", "four.txt", "x\n")
        for number in (first, clash, moved, fine):
            self.ok("queue_pr", "writer", repo="demo", number=number)
        git(self.work, "switch", "-q", "three")
        self.commit("late.txt", "x\n", "pushed after it was queued")
        git(self.work, "push", "-q", "origin", "three")
        self.land()
        self.assertEqual([self.state(n)["state"] for n in (first, clash, moved, fine)],
                         ["merged", "open", "open", "merged"])
        dropped = {e["number"]: e["reason"] for e in self.ok("flow", repo="demo")["dropped"]}
        self.assertIn("conflict", dropped[clash])
        self.assertIn("changed", dropped[moved])
        self.assertNotIn("late.txt", self.files())

    def test_it_waits_for_approval_and_for_checks_but_not_for_failed_ones(self):
        self.ok("protect", repo="demo", branch="main", approvals=1, checks=True)
        actions.set_enabled(self.forge.path("demo"), True)
        number = self.propose("one", "one.txt", "x\n")
        self.ok("queue_pr", "writer", repo="demo", number=number)

        def reason():
            self.land()
            [entry] = self.ok("flow", repo="demo")["queue"]
            return entry["reason"]

        self.assertIn("approval", reason())
        self.ok("comment", repo="demo", kind="pr", number=number, verdict="approve")
        self.assertIn("check", reason())
        head = self.tip("one")
        with self.forge._db(write=True) as db:
            run = db.execute("INSERT INTO runs (repo, workflow, event, ref, sha, status, log, created)"
                             " VALUES ('demo','ci.yml','push','refs/heads/one',?,'running','','now')",
                             (head,)).lastrowid
        self.assertIn("check", reason())
        with self.forge._db(write=True) as db:
            db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
        self.land()
        self.assertEqual(self.state(number)["state"], "merged")

        other = self.propose("two", "two.txt", "x\n")
        self.ok("comment", repo="demo", kind="pr", number=other, verdict="approve")
        with self.forge._db(write=True) as db:
            db.execute("INSERT INTO runs (repo, workflow, event, ref, sha, status, log, created) "
                       "VALUES ('demo','x.yml','push','refs/heads/two',?,'failure','','now')",
                       (self.tip("two"),))
        self.ok("queue_pr", "writer", repo="demo", number=other)
        self.land()
        [entry] = self.ok("flow", repo="demo")["dropped"]
        self.assertEqual(entry["number"], other)

    def test_checks_that_can_never_run_are_not_waited_for(self):
        self.ok("protect", repo="demo", branch="main", checks=True)
        number = self.propose("one", "one.txt", "x\n")  # Actions are off
        self.ok("queue_pr", "writer", repo="demo", number=number)
        self.land()
        self.assertIn("check", self.ok("flow", repo="demo")["dropped"][0]["reason"])

    def test_who_may_queue_and_what_happens_when_they_lose_access(self):
        number = self.propose("one", "one.txt", "x\n")
        self.assertEqual(self.call("queue_pr", "reader", repo="demo", number=number)[0], 403)
        self.assertEqual(self.call("queue_pr", "stranger", repo="demo", number=number)[0], 404)
        self.assertEqual(self.call("flow", "stranger", repo="demo")[0], 404)
        self.assertEqual(self.call("queue_pr", "writer", repo="demo", number=number,
                                   sha="0" * 40)[0], 409)
        self.ok("queue_pr", "writer", repo="demo", number=number)
        self.server.access.revoke("demo", "writer")
        self.land()
        self.assertEqual(self.state(number)["state"], "open")
        self.assertIn("access", self.ok("flow", repo="demo")["dropped"][0]["reason"])
        self.ok("dequeue_pr", repo="demo", number=number)
        self.assertEqual(self.ok("flow", repo="demo")["dropped"], [])

    def test_two_passes_at_once_merge_each_only_once(self):
        numbers = [self.propose(f"f{i}", f"f{i}.txt", "x\n") for i in range(4)]
        for number in numbers:
            self.ok("queue_pr", "writer", repo="demo", number=number)
        passes = [threading.Thread(target=self.land) for _ in range(2)]
        for each in passes:
            each.start()
        for each in passes:
            each.join()
        merges = git(self.forge.path("demo"), "rev-list", "--merges", "--count", "main").strip()
        self.assertEqual((merges, self.ok("flow", repo="demo")["dropped"]), ("4", []))

    def test_command_line(self):
        self.propose("one", "one.txt", "x\n")
        self.run_cli("queue", "add", "demo", "1")
        self.assertIn("one", self.run_cli("queue", "list", "demo"))
        self.run_cli("queue", "remove", "demo", "1")
        self.run_cli("queue", "add", "demo", "1", "--squash")
        flow.land(self.forge, may_land(self.server))
        self.assertEqual(self.state(1)["state"], "merged")


if __name__ == "__main__":
    unittest.main()
