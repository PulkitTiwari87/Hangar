"""Who may do what: organisations, repository roles, stars and projects, over a real server."""

import ast
import contextlib
import io
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from urllib.parse import urlencode

from hangar import cli, server
from hangar.gitio import HangarError
from test_hosting import PASSWORD, Hosted, git

LEVELS = {None: 0, "read": 1, "write": 2, "admin": 3}
# What each person may do with `demo`, which the organisation `acme` owns.
PEOPLE = {
    "outsider": None,
    "reader": "read",
    "writer": "write",
    "manager": "admin",  # a collaborator with the admin role, but not an owner
    "member": "read",    # in the organisation
    "boss": "admin",     # owns the organisation
    "tester": "admin",   # administers the server
}


def _force(function, path, _):
    os.chmod(path, 0o700)  # git marks object files read-only, which Windows will not delete
    function(path)


class Shared(Hosted):
    """`demo` belongs to the organisation `acme`; everyone above has an account and a token."""

    def setUp(self):
        super().setUp()
        self.access = self.server.access
        self.tokens = {"tester": self.token}
        for name in PEOPLE:
            if name != "tester":
                self.auth.add_user(name, PASSWORD)
                self.tokens[name] = self.auth.create_token(name, "tests")
        self.auth.create_org("acme", "boss")
        self.auth.set_member("acme", "member", "member")
        self.access.set_owner("demo", "acme")
        for name in ("reader", "writer"):
            self.access.grant("demo", name, PEOPLE[name])
        self.access.grant("demo", "manager", "admin")

    def call(self, who, name, params=None, post=False):
        headers = {"Authorization": "Bearer " + self.tokens[who]}
        if post:
            status, body = self.request("/api/" + name, params or {}, headers)
        else:
            status, body = self.request("/api/" + name + "?" + urlencode(params or {}), None, headers)
        return status, json.loads(body)

    def as_git(self, who):
        return self.base.replace("//", f"//{who}:{self.tokens[who]}@") + "/demo.git"


class Rules(Shared):
    def test_no_two_routes_share_a_name(self):
        """A repeated name in a table silently replaces the earlier route."""
        source = ast.parse(Path(server.__file__).read_text("utf-8"))
        names = [key.value for node in source.body if isinstance(node, ast.Assign)
                 and node.targets[0].id in ("ACCOUNT", "API", "WORKSPACE") for key in node.value.keys]
        self.assertEqual(sorted(n for n in set(names) if names.count(n) > 1), [])

    def test_every_method_declares_who_may_call_it(self):
        for name, (_, _, accepted, level) in server.API.items():
            self.assertIn(level, ("any", "read", "write", "admin"), name)
            if level != "any":
                self.assertIn("repo", accepted, name)

    def test_every_repository_method_for_every_person(self):
        for name, (method, _, _, level) in server.API.items():
            if level == "any" or name == "ai":
                continue
            for who, role in PEOPLE.items():
                status, body = self.call(who, name, {"repo": "demo"}, method == "POST")
                label = f"{who} calling {name}: {status} {body}"
                error = body.get("error") if isinstance(body, dict) else None
                if role is None:
                    self.assertEqual((status, error), (404, "no such repository: demo"), label)
                elif LEVELS[role] < LEVELS[level] or (
                        name in ("set_owner", "delete_repo", "rename_repo") and who == "manager"):
                    self.assertEqual(status, 403, label)
                else:
                    self.assertNotIn(status, (401, 403), label)
                    self.assertNotEqual(error, "no such repository: demo", label)

    def test_a_request_without_a_repository_is_refused(self):
        self.assertEqual(self.call("writer", "merge_pr", {"number": 1}, post=True)[0], 404)
        self.assertEqual(self.call("writer", "log")[0], 404)

    def test_reviewing_with_a_verdict_needs_write(self):
        self.forge.create_pr("demo", "Greet", "feature")
        review = {"repo": "demo", "kind": "pr", "number": 1, "verdict": "approve"}
        self.assertEqual(self.call("reader", "comment", review, post=True)[0], 403)
        self.assertEqual(self.call("writer", "comment", review, post=True)[0], 200)
        plain = {"repo": "demo", "kind": "pr", "number": 1, "body": "nice"}
        self.assertEqual(self.call("reader", "comment", plain, post=True)[0], 200)

    def test_git_needs_read_to_fetch_and_write_to_push(self):
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.root, "clone", "-q", self.as_git("outsider"), "no")
        git(self.root, "clone", "-q", self.as_git("reader"), "yes")
        before = self.forge.log("demo", ref="feature")[0]["sha"]
        self.commit("more.txt", "x\n", "more")
        for who in ("outsider", "reader", "member"):
            with self.assertRaises(subprocess.CalledProcessError, msg=who):
                git(self.work, "push", "-q", self.as_git(who), "feature")
        self.assertEqual(self.forge.log("demo", ref="feature")[0]["sha"], before)
        git(self.work, "push", "-q", self.as_git("writer"), "feature")
        self.assertNotEqual(self.forge.log("demo", ref="feature")[0]["sha"], before)

    def test_internal_repositories_are_readable_by_every_account(self):
        self.access.set_visibility("demo", "internal")
        self.assertEqual(self.call("outsider", "repo", {"repo": "demo"})[1]["role"], "read")
        self.assertEqual(self.call("outsider", "merge_pr", {"repo": "demo", "number": 1}, True)[0], 403)
        self.assertRaises(HangarError, self.access.set_visibility, "demo", "public")

    def test_access_ends_when_it_is_taken_away(self):
        self.access.revoke("demo", "writer")
        self.assertEqual(self.call("writer", "repo", {"repo": "demo"})[0], 404)
        self.auth.remove_member("acme", "member")
        self.assertEqual(self.call("member", "repo", {"repo": "demo"})[0], 404)
        self.auth.remove_user("reader")
        self.assertEqual([c["user"] for c in self.access.describe("demo")["collaborators"]],
                         ["manager"])

    def test_a_repository_without_an_owner_is_for_server_administrators_only(self):
        # What every repository made before this version looks like.
        self.forge.create_repo("old")
        self.assertEqual(self.call("boss", "repo", {"repo": "old"})[0], 404)
        self.assertEqual(self.call("tester", "repo", {"repo": "old"})[0], 200)
        self.assertNotIn("old", [r["name"] for r in self.call("boss", "repos")[1]])

    def test_a_reused_name_inherits_nothing(self):
        self.forge.create_issue("demo", "secret plan")
        self.call("writer", "star", {"repo": "demo"}, post=True)
        shutil.rmtree(self.forge.path("demo"), onerror=_force)
        self.forge.create_repo("demo")
        self.assertEqual(self.forge.list_items("demo", "issue", "all"), [])
        self.assertEqual(self.call("writer", "repo", {"repo": "demo"})[0], 404)
        self.assertEqual(self.call("tester", "repo", {"repo": "demo"})[1]["stars"], 0)


class Organisations(Shared):
    def test_user_and_organisation_names_do_not_collide(self):
        self.assertRaisesRegex(HangarError, "already", self.auth.create_org, "Writer", "boss")
        self.assertRaisesRegex(HangarError, "already", self.auth.add_user, "ACME", PASSWORD)

    def test_the_last_owner_stays(self):
        self.assertRaisesRegex(HangarError, "last owner", self.auth.remove_member, "acme", "boss")
        self.assertRaisesRegex(HangarError, "last owner",
                               self.auth.set_member, "acme", "boss", "member")

    def test_only_owners_manage_members_and_outsiders_cannot_look(self):
        add = {"org": "acme", "user": "outsider", "role": "member"}
        self.assertEqual(self.call("member", "set_member", add, post=True)[0], 403)
        self.assertEqual(self.call("outsider", "org", {"name": "acme"})[0], 404)
        self.assertEqual(self.call("outsider", "set_member", add, post=True)[0], 404)
        self.assertEqual(self.call("boss", "set_member", add, post=True)[0], 200)
        self.assertEqual(self.call("outsider", "repo", {"repo": "demo"})[1]["role"], "read")
        leave = {"org": "acme", "user": "outsider"}
        self.assertEqual(self.call("outsider", "remove_member", leave, post=True)[0], 200)

    def test_anyone_may_start_an_organisation_and_owns_it(self):
        self.assertEqual(self.call("outsider", "create_org", {"name": "newco"}, post=True)[0], 200)
        [org] = self.call("outsider", "orgs")[1]
        self.assertEqual((org["name"], org["role"]), ("newco", "owner"))

    def test_who_may_create_a_repository_where(self):
        def create(who, name, **extra):
            return self.call(who, "create_repo", {"name": name, **extra}, post=True)

        status, repo = create("outsider", "mine")
        self.assertEqual((status, repo["owner"], repo["visibility"], repo["role"]),
                         (200, "outsider", "private", "admin"))
        self.assertNotIn("path", repo)
        self.assertEqual(create("member", "a", owner="acme")[0], 403)
        self.assertEqual(create("outsider", "b", owner="writer")[0], 403)
        self.assertEqual(create("boss", "c", owner="acme")[0], 200)
        self.assertEqual(self.call("member", "repo", {"repo": "c"})[1]["role"], "read")

    def test_only_an_owner_can_move_a_repository(self):
        move = {"repo": "demo", "owner": "manager"}
        self.assertEqual(self.call("manager", "set_owner", move, post=True)[0], 403)
        self.assertEqual(self.call("boss", "set_owner", {"repo": "demo", "owner": "outsider"},
                                   post=True)[0], 403)  # not to someone else
        self.assertEqual(self.call("boss", "set_owner", {"repo": "demo", "owner": "boss"},
                                   post=True)[0], 200)

    def test_removing_an_owner_leaves_the_repository_to_administrators(self):
        self.forge.create_repo("solo")
        self.access.set_owner("solo", "outsider")
        self.auth.remove_user("outsider")
        self.assertIsNone(self.access.describe("solo")["owner"])


class Stars(Shared):
    def test_stars_are_counted_and_follow_access(self):
        self.assertEqual(self.call("writer", "star", {"repo": "demo"}, post=True)[0], 200)
        self.call("writer", "star", {"repo": "demo"}, post=True)  # twice is once
        self.call("reader", "star", {"repo": "demo"}, post=True)
        [repo] = self.call("writer", "repos")[1]
        self.assertEqual((repo["stars"], repo["starred"]), (2, True))
        self.call("reader", "unstar", {"repo": "demo"}, post=True)
        self.assertEqual(self.call("writer", "repo", {"repo": "demo"})[1]["stars"], 1)
        self.assertEqual(self.access.starred("writer"), ["demo"])
        self.access.revoke("demo", "writer")
        self.assertEqual(self.access.starred("writer"), [])


class Projects(Shared):
    def setUp(self):
        super().setUp()
        self.forge.create_issue("demo", "Add retries")
        self.board = self.call("writer", "create_project", {"repo": "demo", "title": "Sprint"},
                               post=True)[1]["id"]

    def post(self, name, **params):
        return self.call("writer", name, {"repo": "demo", "id": self.board, **params}, post=True)

    def test_cards_move_between_columns(self):
        self.post("add_card", number=1)
        status, board = self.post("add_card", note="write the docs")
        self.assertEqual(status, 200)
        issue, note = board["columns"]["todo"]
        self.assertEqual((issue["number"], issue["title"], issue["kind"]), (1, "Add retries", "issue"))
        board = self.post("move_card", card=note["id"], column="doing")[1]
        self.assertEqual([c["note"] for c in board["columns"]["doing"]], ["write the docs"])
        board = self.post("remove_card", card=issue["id"])[1]
        self.assertEqual(board["columns"]["todo"], [])
        self.assertEqual(self.post("delete_project")[0], 200)
        self.assertEqual(self.call("reader", "projects", {"repo": "demo"})[1], [])

    def test_bad_cards_are_refused(self):
        self.assertEqual(self.post("add_card", number=99)[0], 404)
        self.assertEqual(self.post("add_card")[0], 400)
        self.assertEqual(self.post("add_card", note="x", column="later")[0], 400)

    def test_a_board_is_only_reachable_through_its_own_repository(self):
        self.forge.create_repo("other")
        self.access.set_owner("other", "outsider")
        for name, post in (("project", False), ("delete_project", True)):
            status, _ = self.call("outsider", name, {"repo": "other", "id": self.board}, post)
            self.assertEqual(status, 404, name)

    def test_github_repositories_say_so(self):
        status, body = self.call("tester", "projects", {"repo": "owner/name"})
        self.assertEqual(status, 400)
        self.assertIn("hosted", body["error"])


class CommandLine(Hosted):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def ok(self, *argv):
        code, out = self.run_cli(*argv)
        self.assertEqual(code, 0, out)
        return out

    def test_organisation_access_star_and_project_commands(self):
        self.auth.add_user("ann", PASSWORD)
        self.ok("org", "create", "acme", "--owner", "tester")
        self.ok("org", "add", "acme", "ann")
        self.assertIn("acme", self.ok("org", "list"))
        self.assertIn("only server administrators", self.ok("repo", "create", "loose"))
        code, out = self.run_cli("repo", "create", "half", "--internal")
        self.assertEqual((code, "needs --owner" in out), (1, True), out)
        self.assertNotIn("half", self.ok("repo", "list"))
        self.ok("repo", "create", "lib", "--owner", "acme", "--internal")
        self.assertIn("acme", self.ok("access", "show", "lib"))
        self.ok("access", "grant", "lib", "ann", "write")
        self.assertIn("write", self.ok("access", "show", "lib"))
        self.ok("access", "revoke", "lib", "ann")
        self.ok("access", "visibility", "lib", "private")
        self.ok("access", "owner", "lib", "ann")
        self.ok("star", "add", "ann", "lib")
        self.assertIn("lib", self.ok("star", "list", "ann"))
        self.ok("star", "remove", "ann", "lib")
        self.ok("project", "create", "lib", "Sprint")
        self.ok("project", "add", "lib", "1", "--note", "first")
        self.assertIn("first", self.ok("project", "show", "lib", "1"))
        self.ok("project", "move", "lib", "1", "1", "done")
        self.ok("project", "remove", "lib", "1", "1")
        self.ok("org", "remove", "acme", "ann")


if __name__ == "__main__":
    unittest.main()
