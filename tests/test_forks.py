"""Forks, pull requests from forks, and wikis: a real server and real git."""

import contextlib
import io
import json
import shutil
import subprocess
import unittest
from unittest import mock
from urllib.parse import urlencode

from hangar import actions, cli, gitio
from hangar.local import LocalForge
from test_access import _force
from test_actions import WORKFLOW, steps
from test_hosting import PASSWORD, Hosted, git


class Team(Hosted):
    """`lead` owns `demo`; `dev` may only read it."""

    def setUp(self):
        super().setUp()
        self.access = self.server.access
        self.tokens = {"tester": self.token}
        for name in ("lead", "dev"):
            self.auth.add_user(name, PASSWORD)
            self.tokens[name] = self.auth.create_token(name, "tests")
        self.access.set_owner("demo", "lead")
        self.access.grant("demo", "dev", "read")

    def call(self, who, name, params=None, post=False):
        headers = {"Authorization": "Bearer " + self.tokens[who]}
        if post:
            status, body = self.request("/api/" + name, params or {}, headers)
        else:
            status, body = self.request("/api/" + name + "?" + urlencode(params or {}), None, headers)
        return status, json.loads(body)

    def post(self, who, method, /, **params):
        return self.call(who, method, params, post=True)

    def fork(self, who="dev"):
        status, repo = self.post(who, "fork", repo="demo")
        self.assertEqual(status, 200, repo)
        return repo

    def clone(self, who, repo):
        folder = self.root / f"{who}-{repo}"
        url = self.base.replace("//", f"//{who}:{self.tokens[who]}@") + f"/{repo}.git"
        git(self.root, "clone", "-q", url, folder.name)
        return folder

    def push(self, folder, branch, path, content):
        git(folder, "switch", "-q", "-C", branch)
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(content.encode())
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", f"change {path}")
        git(folder, "push", "-q", "origin", branch)

    def item(self, who, number):
        return self.call(who, "item", {"repo": "demo", "kind": "pr", "number": number})[1]


class Forks(Team):
    def test_a_fork_is_a_private_copy_that_goes_its_own_way(self):
        repo = self.fork()
        self.assertEqual((repo["name"], repo["owner"], repo["visibility"], repo["parent"]),
                         ("demo-dev", "dev", "private", "demo"))
        self.assertEqual((repo["branches"], repo["description"]), (["feature", "main"], "A demo"))
        self.assertNotIn("path", repo)
        self.assertTrue(repo["clone_url"].endswith("/demo-dev.git"))
        before = self.forge.log("demo")[0]["sha"]
        self.push(self.clone("dev", "demo-dev"), "main", "mine.txt", "x\n")
        self.assertEqual(self.forge.log("demo")[0]["sha"], before)

    def test_only_what_is_on_a_branch_or_tag_is_copied(self):
        source = self.forge.path("demo")
        tree = gitio.text(source, "rev-parse", "main^{tree}").strip()
        hidden = gitio.text(source, "commit-tree", tree, "-m", "dropped",
                            env={"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b.invalid"}).strip()
        gitio.run(source, "update-ref", "refs/pull/9/head", "main")
        self.forge.save_page("demo", "Home", "secret notes")
        actions.set_enabled(source, True)
        self.fork()
        copy = self.forge.path("demo-dev")
        self.assertFalse((copy / "objects/info/alternates").exists())
        self.assertFalse(actions.enabled(copy))
        refs = gitio.text(copy, "for-each-ref", "--format=%(refname)").split()
        self.assertEqual(sorted(refs), ["refs/heads/feature", "refs/heads/main"])
        self.assertNotEqual(gitio.run(copy, "cat-file", "-e", hidden, ok=(0, 1, 128))[0], 0)
        self.assertEqual(self.forge.list_pages("demo-dev"), [])

    def test_forking_needs_read_and_a_place_you_may_create_in(self):
        self.access.revoke("demo", "dev")
        self.assertEqual(self.post("dev", "fork", repo="demo")[0], 404)
        self.access.grant("demo", "dev", "read")
        self.assertEqual(self.post("dev", "fork", repo="demo", owner="lead")[0], 403)
        self.assertEqual(self.post("dev", "fork", repo="demo", name="demo")[0], 409)
        self.assertEqual(self.post("dev", "fork", repo="demo", name="../x")[0], 400)
        status, repo = self.post("dev", "fork", repo="demo", name="my-copy")
        self.assertEqual((status, repo["name"]), (200, "my-copy"))

    def test_the_parent_and_forks_are_named_only_to_those_who_may_read_them(self):
        self.fork()
        self.assertEqual(self.call("lead", "forks", {"repo": "demo"})[1], [])  # dev's is private
        [seen] = self.call("tester", "forks", {"repo": "demo"})[1]
        self.assertEqual((seen["name"], seen["owner"]), ("demo-dev", "dev"))
        self.access.revoke("demo", "dev")
        repo = self.call("dev", "repo", {"repo": "demo-dev"})[1]
        self.assertIsNone(repo["parent"])  # the copy stays; the parent's name does not show

    def test_a_reused_name_does_not_carry_the_old_links(self):
        self.fork()
        folder = self.clone("dev", "demo-dev")
        self.push(folder, "fix", "fix.txt", "fixed\n")
        number = self.post("dev", "create_fork_pr", repo="demo", head_repo="demo-dev",
                           head="fix", title="Fix")[1]["number"]
        seen = self.item("lead", number)
        shutil.rmtree(self.forge.path("demo-dev"), onerror=_force)
        self.forge.create_repo("demo-dev")
        self.access.set_owner("demo-dev", "tester")
        other = self.clone("tester", "demo-dev")
        self.push(other, "fix", "private.txt", "not for demo\n")
        after = self.item("lead", number)
        self.assertEqual((after["head_repo"], after["head_sha"]), (None, seen["head_sha"]))
        self.assertNotIn("not for demo", after["diff"])
        # And a new repository with the parent's name is nobody's parent.
        shutil.rmtree(self.forge.path("demo"), onerror=_force)
        self.forge.create_repo("demo")
        self.assertEqual(self.forge.forks("demo"), [])

    def test_an_empty_repository_can_be_forked(self):
        self.forge.create_repo("blank")
        self.assertEqual(self.forge.fork_repo("blank", "blank-copy")["branches"], [])

    def test_leftovers_of_a_name_are_cleared_before_the_copy_has_any_content(self):
        with self.forge._db(write=True) as db:
            db.execute("INSERT INTO collaborators VALUES ('stale', 99, 'read')")
        seen, real = [], subprocess.run

        def run(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                with self.forge._db() as db:
                    seen.append(db.execute(
                        "SELECT COUNT(*) FROM collaborators WHERE repo='stale'").fetchone()[0])
            return real(args, **kwargs)

        with mock.patch("hangar.local.subprocess.run", run):
            self.forge.fork_repo("demo", "stale")
        self.assertEqual(seen, [0])

    def test_a_data_folder_from_the_previous_stage_still_opens(self):
        self.forge.create_pr("demo", "Greet", "feature")
        with self.forge._db(write=True) as db:
            db.execute("DROP TABLE forks")
            db.execute("DROP TABLE pr_forks")
        upgraded = LocalForge()
        self.assertEqual(upgraded.get_item("demo", "pr", 1)["head"], "feature")
        self.assertIsNone(upgraded.get_repo("demo")["parent"])


class ForkPullRequests(Team):
    def open_pr(self, branch="fix"):
        self.fork()
        self.folder = self.clone("dev", "demo-dev")
        self.push(self.folder, branch, "fix.txt", "fixed\n")
        status, pr = self.post("dev", "create_fork_pr", repo="demo", head_repo="demo-dev",
                               head=branch, title="Fix it")
        self.assertEqual(status, 200, pr)
        return pr

    def test_a_reader_proposes_and_a_writer_merges_what_was_reviewed(self):
        pr = self.open_pr()
        self.assertEqual((pr["head_repo"], pr["head"], pr["base"]), ("demo-dev", "fix", "main"))
        reviewed = self.item("lead", pr["number"])
        self.assertIn("+fixed", reviewed["diff"])
        self.assertEqual(self.post("dev", "merge_pr", repo="demo", number=pr["number"])[0], 403)
        self.push(self.folder, "fix", "extra.txt", "slipped in\n")
        status, body = self.post("lead", "merge_pr", repo="demo", number=pr["number"],
                                 sha=reviewed["head_sha"])
        self.assertEqual(status, 409, body)
        self.assertEqual(self.forge.get_item("demo", "pr", pr["number"])["state"], "open")
        fresh = self.item("lead", pr["number"])
        self.assertIn("slipped in", fresh["diff"])
        status, merged = self.post("lead", "merge_pr", repo="demo", number=pr["number"],
                                   sha=fresh["head_sha"])
        self.assertEqual((status, merged["state"]), (200, "merged"), merged)
        self.assertEqual(self.forge.blob("demo", "extra.txt")["text"], "slipped in\n")
        self.assertIn("demo-dev:fix", self.forge.log("demo")[0]["subject"])

    def test_only_a_fork_you_can_write_to_may_be_proposed(self):
        self.fork("lead")
        offer = {"repo": "demo", "head_repo": "demo-lead", "head": "feature", "title": "Not mine"}
        self.assertEqual(self.post("dev", "create_fork_pr", **offer)[0], 404)
        self.access.grant("demo-lead", "dev", "read")
        self.assertEqual(self.post("dev", "create_fork_pr", **offer)[0], 403)
        self.forge.create_repo("unrelated")
        self.access.set_owner("unrelated", "dev")
        status, body = self.post("dev", "create_fork_pr", **{**offer, "head_repo": "unrelated"})
        self.assertEqual(status, 400)
        self.assertIn("not a fork", body["error"])
        self.assertEqual(self.forge.list_items("demo", "pr", "all"), [])

    def test_a_fork_pull_request_never_runs_actions(self):
        workflow = WORKFLOW.format(triggers="[push, pull_request]", steps=steps("echo ran"))
        git(self.work, "switch", "-q", "feature")
        self.commit(".github/workflows/ci.yml", workflow, "workflow")
        git(self.work, "push", "-q", "origin", "feature")
        actions.set_enabled(self.forge.path("demo"), True)
        pr = self.open_pr_from_feature()
        self.item("lead", pr["number"])
        self.assertEqual(self.forge.list_runs("demo"), [])
        # A push to the parent's own branch of the same name is not this pull request.
        self.commit("more.txt", "x\n", "more")
        git(self.work, "push", "-q", "origin", "feature")
        self.assertEqual([r["event"] for r in self.forge.list_runs("demo")], ["push"])
        self.forge.merge_pr("demo", pr["number"])
        self.assertEqual(self.forge.list_runs("demo")[0]["branch"], "main")

    def open_pr_from_feature(self):
        self.fork()
        folder = self.clone("dev", "demo-dev")
        git(folder, "switch", "-q", "feature")
        self.push(folder, "feature", "fix.txt", "fixed\n")
        status, pr = self.post("dev", "create_fork_pr", repo="demo", head_repo="demo-dev",
                               head="feature", title="Fix it")
        self.assertEqual(status, 200, pr)
        return pr

    def test_a_closed_pull_request_stops_following_the_fork(self):
        number = self.open_pr()["number"]
        seen = self.item("lead", number)["head_sha"]
        change = {"repo": "demo", "kind": "pr", "number": number}
        self.post("lead", "set_state", state="closed", **change)
        self.push(self.folder, "fix", "later.txt", "later\n")
        self.assertEqual(self.item("lead", number)["head_sha"], seen)
        self.post("lead", "set_state", state="open", **change)
        self.assertNotEqual(self.item("lead", number)["head_sha"], seen)

    def test_the_server_gives_out_pull_request_refs_but_not_the_wiki(self):
        number = self.open_pr()["number"]
        self.forge.save_page("demo", "Home", "notes")
        url = self.base.replace("//", f"//tester:{self.token}@") + "/demo.git"
        git(self.root, "clone", "-q", "--mirror", url, "mirror")
        refs = git(self.root / "mirror", "for-each-ref", "--format=%(refname)")
        self.assertNotIn("refs/wiki", refs)
        self.assertIn(f"refs/pull/{number}/head", refs)  # so it can be tried before merging

    def test_nobody_can_push_to_pull_request_or_wiki_refs(self):
        self.forge.save_page("demo", "Home", "hello")
        before = gitio.text(self.forge.path("demo"), "for-each-ref")
        for ref in ("refs/pull/1/head", "refs/wiki/main"):
            with self.assertRaises(subprocess.CalledProcessError, msg=ref):
                git(self.work, "push", "-q", "-f", "origin", f"HEAD:{ref}")
        self.assertEqual(gitio.text(self.forge.path("demo"), "for-each-ref"), before)


class Wiki(Team):
    def save(self, who, body, page="Home", **extra):
        return self.post(who, "save_page", repo="demo", page=page, body=body, **extra)

    def page(self, who="dev", **extra):
        return self.call(who, "page", {"repo": "demo", "page": "Home", **extra})

    def test_pages_are_written_read_and_keep_their_history(self):
        status, first = self.save("lead", "# Hello\n", base="")
        self.assertEqual((status, first["page"], first["body"]), (200, "Home", "# Hello\n"), first)
        self.assertEqual(self.save("dev", "nope")[0], 403)
        self.save("lead", "# Changed\n", base=first["blob"])
        self.save("lead", "setup", page="Getting started")
        self.assertEqual([p["page"] for p in self.call("dev", "pages", {"repo": "demo"})[1]],
                         ["Getting started", "Home"])
        shown = self.page()[1]
        self.assertEqual((shown["body"], len(shown["history"])), ("# Changed\n", 2))
        self.assertEqual(shown["history"][0]["author"], "lead")
        old = self.page(revision=shown["history"][1]["sha"])[1]
        self.assertEqual(old["body"], "# Hello\n")
        status, pages = self.post("lead", "delete_page", repo="demo", page="home")  # any case
        self.assertEqual((status, [p["page"] for p in pages]), (200, ["Getting started"]))
        self.assertEqual(self.page()[0], 404)

    def test_only_wiki_revisions_can_be_asked_for(self):
        self.save("lead", "hello")
        self.assertEqual(self.page(revision="main")[0], 404)

    def test_an_edit_based_on_an_older_page_is_refused(self):
        blob = self.save("lead", "one")[1]["blob"]
        self.save("lead", "two", base=blob)
        self.assertEqual(self.save("lead", "lost update", base=blob)[0], 409)
        self.assertEqual(self.save("lead", "second new page", base="")[0], 409)
        self.assertEqual(self.page()[1]["body"], "two")

    def test_page_names_and_sizes_are_limited(self):
        for name in ("", "a/b", "../x", ".hidden", "x" * 81, "a\tb"):
            self.assertEqual(self.save("lead", "x", page=name)[0], 400, repr(name))
        self.assertEqual(self.save("lead", "x" * 200_001)[0], 400)
        self.assertEqual(self.save("lead", "Ünïcode works", page="Über uns")[0], 200)

    def test_the_wiki_goes_with_the_repository(self):
        self.save("lead", "hello")
        self.assertEqual(self.forge.list_repos()[0]["default_branch"], "main")
        shutil.rmtree(self.forge.path("demo"), onerror=_force)
        self.forge.create_repo("demo")
        self.assertEqual(self.forge.list_pages("demo"), [])

    def test_github_repositories_say_so(self):
        status, body = self.call("tester", "pages", {"repo": "owner/name"})
        self.assertEqual(status, 400)
        self.assertIn("hosted", body["error"])


class CommandLine(Hosted):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def test_fork_and_wiki_commands(self):
        self.run_cli("repo", "fork", "demo", "copy", "--owner", "tester")
        self.assertIn("demo", self.run_cli("repo", "view", "copy"))
        self.assertIn("Opened #1", self.run_cli("pr", "create", "demo", "-t", "From a fork",
                                                "--head", "copy:feature"))
        self.assertIn("copy:feature -> main", self.run_cli("pr", "view", "demo", "1"))
        self.run_cli("wiki", "save", "demo", "Home", "--body", "first words")
        self.assertIn("Home", self.run_cli("wiki", "list", "demo"))
        self.assertIn("first words", self.run_cli("wiki", "show", "demo", "Home"))
        source = self.root / "page.md"
        source.write_bytes(b"from a file\n")
        self.run_cli("wiki", "save", "demo", "Home", "--file", str(source))
        self.assertIn("Update Home", self.run_cli("wiki", "history", "demo", "Home"))
        self.run_cli("wiki", "delete", "demo", "Home")
        self.assertNotIn("Home", self.run_cli("wiki", "list", "demo"))


if __name__ == "__main__":
    unittest.main()
