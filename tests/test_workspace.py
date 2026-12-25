"""The git workspace: status, commit, branches and sync on folders of your own.

Everything happens in temporary folders, over a real server with real git.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock
from urllib.parse import urlencode

from hangar import cli, server, workspace
from test_access import _force
from test_hosting import PASSWORD, Hosted, git


class Folder(Hosted):
    """A folder of one's own with a commit on `main`, added for `tester`."""

    def setUp(self):
        super().setUp()
        self.folder = self.make("mine")
        self.write("notes.txt", "one\n")
        self.save("first")
        self.id = self.server.workspaces.add(self.folder, "tester")["id"]
        self.browser = self.signed_in("tester")

    def make(self, name, branch="main"):
        folder = self.root / name
        folder.mkdir()
        git(folder, "init", "-q", f"--initial-branch={branch}")
        return folder

    def write(self, path, content, folder=None):
        file = (folder or self.folder) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode() if isinstance(content, str) else content)

    def save(self, message, folder=None):
        git(folder or self.folder, "add", "-A")
        git(folder or self.folder, "commit", "-q", "-m", message)

    def read(self, path):
        return (self.folder / path).read_text("utf-8")

    def http(self, path, data=None, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        if data is not None:
            request.data = json.dumps(data).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read()), error.headers

    def signed_in(self, name):
        _, _, headers = self.http("/api/login", {"name": name, "password": PASSWORD})
        return {"Cookie": headers["Set-Cookie"].split(";")[0], "Origin": self.base}

    def ws(self, operation, headers=None, **params):
        headers = self.browser if headers is None else headers
        params = {"id": self.id, **params}
        if server.WORKSPACE[operation][0] == "POST":
            status, body, _ = self.http("/api/" + operation, params, headers)
        else:
            status, body, _ = self.http(f"/api/{operation}?{urlencode(params)}", None, headers)
        return status, body

    def ok(self, operation, **params):
        status, body = self.ws(operation, **params)
        self.assertEqual(status, 200, body)
        return body


class Reach(Folder):
    def test_only_the_account_it_was_added_for_reaches_a_folder_and_only_from_a_browser(self):
        self.auth.add_user("admin2", PASSWORD, admin=True)
        self.auth.add_user("member", PASSWORD)
        others = [self.signed_in("admin2"), self.signed_in("member")]
        token = {"Authorization": "Bearer " + self.token, "Origin": self.base}
        for operation, (_, accepted) in server.WORKSPACE.items():
            if "id" not in accepted:
                continue
            self.assertEqual(self.ws(operation, headers={"Origin": self.base})[0], 401, operation)
            self.assertEqual(self.ws(operation, headers=token)[0], 403, operation)
            for headers in others:
                self.assertEqual(self.ws(operation, headers=headers)[0], 404, operation)
        self.assertEqual(self.http("/api/ws_list", None, others[0])[1], [])
        status, listed, _ = self.http("/api/ws_list", None, self.browser)
        self.assertEqual([w["id"] for w in listed], [self.id])

    def test_writes_need_the_origin_of_this_page(self):
        cookie = {"Cookie": self.browser["Cookie"]}
        for headers in (cookie, {**cookie, "Origin": "http://evil.example"}):
            self.assertEqual(self.ws("ws_fetch", headers=headers)[0], 403)
        self.assertEqual(self.ws("ws_status", headers=cookie)[0], 200)

    def test_nothing_on_the_web_adds_a_folder_or_runs_other_git_commands(self):
        for name in ("ws_add", "ws_clone", "ws_git", "ws_run"):
            self.assertEqual(self.http("/api/" + name, {}, self.browser)[0], 404, name)
        self.assertEqual(self.ws("ws_status", root="/")[0], 400)

    def test_removing_the_account_forgets_its_folders(self):
        self.auth.remove_user("tester")
        self.assertEqual(self.server.workspaces.list(), [])

    def test_only_a_working_copy_can_be_added(self):
        for path in (self.forge.path("demo"), self.root, self.root / "missing"):
            self.assertRaises(Exception, self.server.workspaces.add, path, "tester")
        self.write("deeper/file.txt", "x\n")
        added = self.server.workspaces.add(self.folder / "deeper", "tester")
        self.assertEqual(added["id"], self.id)  # the same working copy


class Status(Folder):
    def test_a_repository_with_no_commits_yet(self):
        empty = self.make("empty")
        self.write("a.txt", "x\n", empty)
        self.id = self.server.workspaces.add(empty, "tester")["id"]
        status = self.ok("ws_status")
        self.assertEqual((status["branch"], status["head"], status["untracked"]),
                         ("main", None, ["a.txt"]))
        self.assertEqual(self.ok("ws_log"), [])
        self.ok("ws_stage", paths=["a.txt"])
        self.assertEqual([f["path"] for f in self.ok("ws_status")["staged"]], ["a.txt"])
        self.ok("ws_unstage", paths=["a.txt"])
        self.assertEqual(self.ok("ws_status")["untracked"], ["a.txt"])
        self.assertTrue((empty / "a.txt").exists())

    def test_staged_unstaged_untracked_renamed_and_awkward_names(self):
        self.write("with space.txt", "a\n")
        self.write("\u00fc.txt", "b\n")
        self.write("-dash.txt", "c\n")
        self.save("names")
        git(self.folder, "mv", "with space.txt", "renamed.txt")
        self.write("\u00fc.txt", "staged\n")
        git(self.folder, "add", "\u00fc.txt")
        self.write("\u00fc.txt", "and changed again\n")
        self.write("new/-also new.txt", "d\n")
        self.write("-dash.txt", "changed\n")
        status = self.ok("ws_status")
        staged = {f["path"]: (f["status"], f.get("from")) for f in status["staged"]}
        self.assertEqual(staged, {"renamed.txt": ("R", "with space.txt"), "\u00fc.txt": ("M", None)})
        self.assertEqual([f["path"] for f in status["unstaged"]], ["-dash.txt", "\u00fc.txt"])
        self.assertEqual(status["untracked"], ["new/-also new.txt"])
        self.ok("ws_stage", paths=["new/-also new.txt", "-dash.txt"])
        self.ok("ws_unstage", paths=["renamed.txt", "with space.txt"])
        self.assertEqual(sorted(f["path"] for f in self.ok("ws_status")["staged"]),
                         ["-dash.txt", "new/-also new.txt", "\u00fc.txt"])

    def test_a_repository_inside_the_folder_is_not_staged_as_an_empty_link(self):
        inner = self.make("mine/vendor")
        self.write("lib.txt", "x\n", inner)
        self.save("inner", inner)
        status, body = self.ws("ws_stage", paths=["vendor/"])
        self.assertEqual(status, 400, body)
        self.assertIn("separate git repository", body["error"])
        self.assertEqual(self.ok("ws_status")["staged"], [])

    def test_names_are_taken_literally(self):
        self.write("kept.txt", "x\n")
        status, _ = self.ws("ws_stage", paths=[":(top)"])  # would mean everything, to git
        self.assertEqual(status, 400)
        self.assertEqual(self.ok("ws_status")["staged"], [])
        for bad in ([], "notes.txt", [1], [""]):
            self.assertEqual(self.ws("ws_stage", paths=bad)[0], 400, repr(bad))

    def test_a_detached_head_and_an_unfinished_merge(self):
        git(self.folder, "switch", "-q", "--detach")
        self.assertIsNone(self.ok("ws_status")["branch"])
        self.assertEqual(self.ws("ws_push")[0], 400)
        git(self.folder, "switch", "-q", "-c", "side", "main")
        self.write("notes.txt", "side\n")
        self.save("side")
        git(self.folder, "switch", "-q", "main")
        self.write("notes.txt", "main\n")
        self.save("main")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.folder, "merge", "-q", "side")
        status = self.ok("ws_status")
        self.assertEqual((status["operation"], status["conflicts"]), ("merge", ["notes.txt"]))
        before = self.read("notes.txt")
        for operation, params in (("ws_commit", {"message": "x"}), ("ws_switch", {"name": "side"}),
                                  ("ws_pull", {})):
            code, body = self.ws(operation, **params)
            self.assertEqual(code, 409, operation)
            self.assertIn("merge", body["error"])
        self.assertEqual(self.read("notes.txt"), before)


class Commit(Folder):
    def test_a_commit_is_signed_with_your_git_identity_not_the_hangar_account(self):
        config = self.root / "gitconfig"
        config.write_bytes(b"[user]\n\tname = Real Person\n\temail = real@example.invalid\n")
        for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                     "GIT_COMMITTER_EMAIL"):
            os.environ.pop(name)  # restored by the test's clean-up
        os.environ["GIT_CONFIG_GLOBAL"] = str(config)
        self.write("notes.txt", "two\n")
        self.ok("ws_stage", paths=["notes.txt"])
        done = self.ok("ws_commit", message="second\n\n# not a comment\n")
        [newest, _] = self.ok("ws_log")
        self.assertEqual((newest["sha"], newest["author"], newest["subject"]),
                         (done["sha"], "Real Person", "second"))
        self.assertIn("# not a comment", git(self.folder, "log", "-1", "--format=%B"))
        self.assertEqual(self.ws("ws_commit", message="nothing staged")[0], 400)
        self.assertEqual(self.ws("ws_commit", message="  ")[0], 400)

    def test_diffs_of_staged_unstaged_and_new_files(self):
        git(self.folder, "config", "diff.noprefix", "true")  # the page relies on a/ and b/
        self.write("notes.txt", "staged\n")
        self.ok("ws_stage", paths=["notes.txt"])
        self.write("notes.txt", "unstaged\n")
        self.write("new.txt", "fresh\nlines\n")
        self.write("blob.bin", b"\0\1\2")
        staged = self.ok("ws_diff", path="notes.txt", staged="1")["diff"]
        self.assertIn("diff --git a/notes.txt b/notes.txt", staged)
        self.assertIn("+staged", staged)
        self.assertIn("+unstaged", self.ok("ws_diff", path="notes.txt")["diff"])
        self.assertIn("+fresh\n+lines", self.ok("ws_diff", path="new.txt")["diff"])
        self.assertIn("binary", self.ok("ws_diff", path="blob.bin")["note"].lower())

    def test_a_diff_cannot_read_outside_the_folder(self):
        outside = self.root / "secret.txt"
        outside.write_text("topsecret")
        for path in ("../secret.txt", str(outside)):
            _, body = self.ws("ws_diff", path=path)
            self.assertNotIn("topsecret", json.dumps(body), path)


class Branches(Folder):
    def test_create_switch_and_delete(self):
        self.ok("ws_create_branch", name="idea")
        self.assertEqual(self.ok("ws_status")["branch"], "idea")
        self.write("notes.txt", "idea\n")
        self.save("idea")
        self.ok("ws_switch", name="main")
        branches = {b["name"]: b["current"] for b in self.ok("ws_branches")}
        self.assertEqual(branches, {"idea": False, "main": True})
        status, body = self.ws("ws_delete_branch", name="idea")  # its commit is nowhere else
        self.assertEqual(status, 400, body)
        git(self.folder, "merge", "-q", "idea")
        self.ok("ws_delete_branch", name="idea")
        for name in ("-f", "a..b", "bad name", ""):
            self.assertEqual(self.ws("ws_create_branch", name=name)[0], 400, repr(name))
            self.assertEqual(self.ws("ws_switch", name=name)[0], 400, repr(name))

    def test_switching_never_throws_work_away(self):
        git(self.folder, "switch", "-q", "-c", "other")
        self.write("notes.txt", "other\n")
        self.save("other")
        git(self.folder, "switch", "-q", "main")
        self.write("notes.txt", "not committed\n")
        status, _ = self.ws("ws_switch", name="other")
        self.assertEqual(status, 400)
        self.assertEqual((self.read("notes.txt"), self.ok("ws_status")["branch"]),
                         ("not committed\n", "main"))


class Sync(Folder):
    def add_remote(self):
        bare = self.root / "remote.git"
        git(self.root, "init", "-q", "--bare", "--initial-branch=main", str(bare))
        git(self.folder, "remote", "add", "origin", str(bare))
        return bare

    def someone_else_pushes(self, bare, content):
        other = self.root / "other"
        if not other.exists():
            git(self.root, "clone", "-q", str(bare), "other")
        git(other, "pull", "-q")
        self.write("theirs.txt", content, other)
        self.save("theirs", other)
        git(other, "push", "-q")

    def tip(self, repository, ref="main"):
        return git(repository, "rev-parse", ref).strip()

    def remote_url(self, name="mine"):
        return self.base.replace("//", f"//tester:{self.token}@") + f"/{name}.git"

    def test_push_then_pull_only_moving_forward_and_never_forcing(self):
        bare = self.add_remote()
        self.assertEqual(self.ok("ws_status")["remote"]["name"], "origin")
        self.ok("ws_push")
        self.assertEqual(self.ok("ws_status")["upstream"], "origin/main")
        self.someone_else_pushes(bare, "one\n")
        self.ok("ws_fetch")
        self.assertEqual(self.ok("ws_status")["behind"], 1)
        self.ok("ws_pull")
        self.assertEqual(self.read("theirs.txt"), "one\n")
        self.someone_else_pushes(bare, "two\n")
        self.write("notes.txt", "mine\n")
        self.save("mine")
        mine, theirs = self.tip(self.folder), self.tip(bare)
        status, body = self.ws("ws_pull")
        self.assertEqual(status, 409, body)
        self.assertIn("diverged", body["error"])
        status, body = self.ws("ws_push")
        self.assertEqual(status, 400, body)
        self.assertEqual((self.tip(self.folder), self.tip(bare)), (mine, theirs))

    def test_a_push_to_this_very_server_works_and_keeps_the_token_to_itself(self):
        git(self.folder, "remote", "add", "origin", self.remote_url())
        self.assertNotIn(self.token, json.dumps(self.ok("ws_status")))
        self.forge.create_repo("mine")
        self.assertNotIn(self.token, json.dumps(self.ok("ws_push")))
        self.assertEqual(self.forge.log("mine")[0]["subject"], "first")
        git(self.folder, "remote", "set-url", "origin", self.remote_url("missing"))
        status, body = self.ws("ws_fetch")
        self.assertEqual(status, 400, body)
        self.assertNotIn(self.token, json.dumps(body))

    def test_passwords_are_hidden_even_when_they_contain_an_at_sign(self):
        self.assertEqual(workspace.hide_credentials("push to https://ann:p@ss@host.invalid/x.git"),
                         "push to https://host.invalid/x.git")

    def test_a_remote_folder_inside_hangar_is_pointed_out(self):
        git(self.folder, "remote", "add", "origin", str(self.forge.path("demo")))
        self.assertIn("permissions", self.ok("ws_status")["warning"])


class Care(Folder):
    def hook(self, name, text):
        hook = self.folder / ".git/hooks" / name
        hook.write_bytes(text.encode())
        hook.chmod(0o755)

    def test_a_hook_that_hangs_is_stopped_and_the_folder_still_works(self):
        self.hook("pre-commit", "#!/bin/sh\nsleep 20\n")
        self.write("notes.txt", "two\n")
        self.ok("ws_stage", paths=["notes.txt"])
        started = time.monotonic()
        with mock.patch.object(workspace, "WRITE_TIMEOUT", 3):
            status, body = self.ws("ws_commit", message="never")
        self.assertEqual(status, 504, body)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.ok("ws_status")["branch"], "main")

    def test_looking_at_a_folder_does_not_run_its_file_watcher(self):
        marker = self.root / "watcher-ran"
        watcher = self.root / "watcher.sh"
        watcher.write_bytes(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n".encode())
        watcher.chmod(0o755)
        git(self.folder, "config", "core.fsmonitor", watcher.as_posix())
        self.ok("ws_status")
        self.assertFalse(marker.exists())

    def test_a_folder_that_lost_its_repository_is_not_taken_for_the_one_around_it(self):
        outer = self.make("outer")
        inner = self.make("outer/inner")
        self.write("a.txt", "x\n", inner)
        self.save("inner", inner)
        self.id = self.server.workspaces.add(inner, "tester")["id"]
        shutil.rmtree(inner / ".git", onerror=_force)
        status, body = self.ws("ws_status")
        self.assertEqual(status, 409, body)
        self.assertEqual(self.ws("ws_stage", paths=["a.txt"])[0], 409)
        self.assertEqual(git(outer, "status", "--porcelain").strip(), "?? inner/")


class Conflicting(Folder):
    """`main` and `side` both change the first line of notes.txt."""

    def setUp(self):
        super().setUp()
        git(self.folder, "switch", "-q", "-c", "side")
        self.write("notes.txt", "theirs\n")
        self.save("their change")
        git(self.folder, "switch", "-q", "main")
        self.write("notes.txt", "ours\n")
        self.save("our change")

    def head(self):
        return git(self.folder, "rev-parse", "HEAD").strip()


class Conflicts(Conflicting):
    def test_a_merge_stops_at_a_conflict_and_is_finished_by_resolving_it(self):
        status = self.ok("ws_merge", name="side")
        self.assertEqual((status["operation"], status["conflicts"]), ("merge", ["notes.txt"]))
        shown = self.ok("ws_conflict", path="notes.txt")
        self.assertEqual((shown["ours"], shown["theirs"], shown["base"]), ("ours\n", "theirs\n", "one\n"))
        self.assertEqual((shown["ours_label"], shown["theirs_label"]), ("main", "side"))
        self.assertIn("<<<<<<<", shown["text"])
        self.assertEqual(self.ws("ws_finish")[0], 409)
        status, body = self.ws("ws_resolve", path="notes.txt", text=shown["text"], seen=shown["seen"])
        self.assertEqual(status, 400, body)
        self.assertIn("marker", body["error"])
        self.ok("ws_resolve", path="notes.txt", text="both\n", seen=shown["seen"])
        status = self.ok("ws_finish")
        self.assertEqual((status["operation"], status["conflicts"]), (None, []))
        self.assertEqual(self.read("notes.txt"), "both\n")
        parents = git(self.folder, "rev-list", "--parents", "-n1", "HEAD").split()
        self.assertEqual(len(parents), 3)

    def test_a_resolution_is_refused_if_the_file_changed_and_keeps_its_line_endings(self):
        self.ok("ws_merge", name="side")
        shown = self.ok("ws_conflict", path="notes.txt")
        self.write("notes.txt", "<<<<<<< x\r\nedited in an editor\r\n")
        status, body = self.ws("ws_resolve", path="notes.txt", text="mine\n", seen=shown["seen"])
        self.assertEqual(status, 409, body)
        shown = self.ok("ws_conflict", path="notes.txt")
        self.ok("ws_resolve", path="notes.txt", text="a\nb\n", seen=shown["seen"])
        self.assertEqual((self.folder / "notes.txt").read_bytes(), b"a\r\nb\r\n")

    def test_only_conflicted_files_can_be_written(self):
        self.write("other.txt", "keep\n")
        self.ok("ws_merge", name="side")
        for path in ("other.txt", "../escape.txt", ".git/config"):
            status, _ = self.ws("ws_resolve", path=path, text="x\n", seen="")
            self.assertEqual(status, 400, path)
        self.assertEqual(self.read("other.txt"), "keep\n")
        self.assertFalse((self.root / "escape.txt").exists())

    def test_one_whole_side_can_be_taken(self):
        self.ok("ws_merge", name="side")
        self.ok("ws_resolve_with", path="notes.txt", side="theirs")
        self.assertEqual(self.read("notes.txt"), "theirs\n")
        self.assertEqual(self.ok("ws_status")["conflicts"], [])

    def test_a_side_that_deleted_the_file_can_be_taken(self):
        git(self.folder, "switch", "-q", "-c", "gone", "main~1")
        git(self.folder, "rm", "-q", "notes.txt")
        git(self.folder, "commit", "-q", "-m", "delete it")
        git(self.folder, "switch", "-q", "main")
        self.ok("ws_merge", name="gone")
        self.ok("ws_resolve_with", path="notes.txt", side="theirs")
        self.assertFalse((self.folder / "notes.txt").exists())
        self.assertEqual(self.ok("ws_status")["conflicts"], [])

    def test_abort_needs_the_commit_the_page_showed(self):
        head = self.head()
        self.ok("ws_merge", name="side")
        self.assertEqual(self.ws("ws_abort", head="0" * 40)[0], 409)
        self.assertEqual(self.ok("ws_abort", head=head)["operation"], None)
        self.assertEqual(self.read("notes.txt"), "ours\n")

    def test_a_rebase_keeps_a_way_back_and_names_the_sides_as_they_are(self):
        git(self.folder, "switch", "-q", "side")
        before = self.head()
        status = self.ok("ws_rebase", name="main")
        self.assertEqual(status["operation"], "rebase")
        shown = self.ok("ws_conflict", path="notes.txt")
        self.assertIn("main", shown["ours_label"])
        self.assertIn("their change", shown["theirs_label"])
        self.ok("ws_resolve", path="notes.txt", text="both\n", seen=shown["seen"])
        self.assertEqual(self.ok("ws_finish")["operation"], None)
        self.assertEqual(git(self.folder, "branch", "--show-current").strip(), "side")
        [backup] = self.ok("ws_backups")
        self.assertEqual(backup["sha"], before)
        branch = self.ok("ws_restore_backup", backup=backup["name"])["restored"]
        self.assertEqual(git(self.folder, "rev-parse", branch).strip(), before)

    def test_cherry_pick_and_revert(self):
        theirs = git(self.folder, "rev-parse", "side").strip()
        self.assertEqual([c["subject"] for c in self.ok("ws_log", ref="side")][0], "their change")
        self.assertEqual(self.ok("ws_cherry_pick", commit=theirs)["operation"], "cherry-pick")
        self.ok("ws_resolve_with", path="notes.txt", side="theirs")
        self.assertEqual(self.ok("ws_finish")["operation"], None)
        status = self.ok("ws_revert", commit=self.head())
        self.assertEqual(status["operation"], None)
        self.assertEqual(self.read("notes.txt"), "ours\n")
        for bad in ("--abort", "side", ""):
            self.assertEqual(self.ws("ws_cherry_pick", commit=bad)[0], 400, bad)

    def test_nothing_else_starts_while_something_is_unfinished(self):
        self.ok("ws_merge", name="side")
        for operation, params in (("ws_merge", {"name": "side"}), ("ws_rebase", {"name": "side"}),
                                  ("ws_stash", {}), ("ws_switch", {"name": "side"}),
                                  ("ws_commit", {"message": "x"}), ("ws_pull", {}),
                                  ("ws_reset", {"commit": self.head(), "mode": "hard",
                                                "head": self.head()})):
            status, body = self.ws(operation, **params)
            self.assertEqual(status, 409, (operation, body))


class SettingAside(Folder):
    def test_stash_and_take_it_back(self):
        self.write("notes.txt", "changed\n")
        self.write("new.txt", "new\n")
        self.ok("ws_stash", message="half done", untracked=True)
        self.assertEqual(self.read("notes.txt"), "one\n")
        self.assertFalse((self.folder / "new.txt").exists())
        [stash] = self.ok("ws_stashes")
        self.assertIn("half done", stash["message"])
        self.ok("ws_stash_apply", stash=stash["id"], pop=True)
        self.assertEqual((self.read("notes.txt"), self.read("new.txt")), ("changed\n", "new\n"))
        self.assertEqual(self.ok("ws_stashes"), [])
        self.assertEqual(self.ws("ws_stash")[0], 200)

    def test_a_stash_is_not_brought_back_over_staged_work(self):
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")
        self.save("two files")
        self.write("a.txt", "stashed\n")
        self.ok("ws_stash")
        self.write("a.txt", "committed since\n")
        self.save("change a")
        self.write("b.txt", "staged and not committed\n")
        git(self.folder, "add", "b.txt")
        [stash] = self.ok("ws_stashes")
        status, body = self.ws("ws_stash_apply", stash=stash["id"])
        self.assertEqual(status, 409, body)
        self.assertIn("staged", body["error"])
        git(self.folder, "stash", "drop", "-q")
        self.assertEqual(self.read("b.txt"), "staged and not committed\n")

    def test_a_backup_from_an_older_commit_never_leaves_you_half_moved(self):
        self.write("notes.txt", "kept\n")
        self.ok("ws_stash")
        [stash] = self.ok("ws_stashes")
        self.ok("ws_stash_drop", stash=stash["id"])
        self.write("other.txt", "x\n")
        self.save("second")
        self.write("other.txt", "changed\n")
        [backup] = self.ok("ws_backups")
        status, body = self.ws("ws_restore_backup", backup=backup["name"])
        self.assertEqual(status, 409, body)
        self.assertEqual(git(self.folder, "branch", "--show-current").strip(), "main")
        self.assertEqual(self.read("other.txt"), "changed\n")
        git(self.folder, "checkout", "-q", "--", "other.txt")
        self.ok("ws_restore_backup", backup=backup["name"])
        self.assertEqual(self.read("notes.txt"), "kept\n")

    def test_nothing_to_stash_is_said(self):
        status, body = self.ws("ws_stash")
        self.assertEqual(status, 400, body)

    def test_a_dropped_stash_can_still_be_brought_back(self):
        self.write("notes.txt", "changed\n")
        self.ok("ws_stash")
        [stash] = self.ok("ws_stashes")
        self.assertEqual(self.ws("ws_stash_drop", stash="0" * 40)[0], 404)
        self.ok("ws_stash_drop", stash=stash["id"])
        self.assertEqual(self.ok("ws_stashes"), [])
        [backup] = self.ok("ws_backups")
        self.ok("ws_restore_backup", backup=backup["name"])
        self.assertEqual(self.read("notes.txt"), "changed\n")

    def test_discarding_sets_the_change_aside_instead_of_deleting_it(self):
        self.write("notes.txt", "changed\n")
        self.write("new.txt", "new\n")
        self.write("stays.txt", "stays\n")
        self.ok("ws_discard", paths=["notes.txt", "new.txt"])
        self.assertEqual(self.read("notes.txt"), "one\n")
        self.assertFalse((self.folder / "new.txt").exists())
        self.assertEqual(self.read("stays.txt"), "stays\n")
        [stash] = self.ok("ws_stashes")
        self.ok("ws_stash_apply", stash=stash["id"])
        self.assertEqual((self.read("notes.txt"), self.read("new.txt")), ("changed\n", "new\n"))

    def test_reset_needs_the_commit_the_page_showed_and_keeps_what_it_moves(self):
        first = git(self.folder, "rev-parse", "HEAD").strip()
        self.write("notes.txt", "two\n")
        self.save("second")
        second = git(self.folder, "rev-parse", "HEAD").strip()
        self.write("notes.txt", "not committed\n")
        self.assertEqual(self.ws("ws_reset", commit=first, mode="hard", head=first)[0], 409)
        self.assertEqual(self.ws("ws_reset", commit=first, mode="keep", head=second)[0], 400)
        self.ok("ws_reset", commit=first, mode="hard", head=second)
        self.assertEqual(self.read("notes.txt"), "one\n")
        kinds = {b["kind"]: b for b in self.ok("ws_backups")}
        self.assertEqual(kinds["commit"]["sha"], second)
        self.ok("ws_restore_backup", backup=kinds["changes"]["name"])
        self.assertEqual(self.read("notes.txt"), "not committed\n")
        self.assertEqual(self.ws("ws_restore_backup", backup="refs/heads/main")[0], 404)

    def test_an_unmerged_branch_is_deleted_only_when_forced_and_is_kept(self):
        git(self.folder, "switch", "-q", "-c", "idea")
        self.write("idea.txt", "x\n")
        self.save("an idea")
        tip = git(self.folder, "rev-parse", "HEAD").strip()
        git(self.folder, "switch", "-q", "main")
        self.assertEqual(self.ws("ws_delete_branch", name="idea")[0], 400)
        self.ok("ws_delete_branch", name="idea", force=True)
        [backup] = self.ok("ws_backups")
        self.assertEqual(backup["sha"], tip)

    def test_force_push_only_over_the_commit_that_was_seen(self):
        bare = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(bare)], check=True)
        git(self.folder, "remote", "add", "origin", str(bare))
        self.ok("ws_push")
        other = self.root / "other"
        git(self.root, "clone", "-q", str(bare), str(other))
        self.write("theirs.txt", "x\n", other)
        self.save("someone else's", other)
        git(other, "push", "-q")
        git(self.folder, "commit", "-q", "--amend", "-m", "rewritten")
        seen = self.ok("ws_status")["upstream_head"]
        self.assertEqual(self.ws("ws_push", lease=seen)[0], 400)  # the remote has moved since
        self.ok("ws_fetch")
        theirs = self.ok("ws_status")["upstream_head"]
        self.assertEqual(self.ws("ws_push", lease=seen)[0], 409)
        self.ok("ws_push", lease=theirs)
        self.assertEqual(git(bare, "log", "-1", "--format=%s", "main").strip(), "rewritten")
        [backup] = self.ok("ws_backups")
        self.assertEqual(backup["sha"], theirs)


KEY = "sk-ant-" + "a1B2c3D4e5" * 3  # made up, shaped like a key


class Assist(Folder):
    """Claude is faked: `ai.ask` is replaced, so nothing leaves the machine."""

    def setUp(self):
        super().setUp()
        self.ask = mock.patch("hangar.ai.ask", return_value="A suggestion").start()
        self.addCleanup(mock.patch.stopall)

    def stage_some(self):
        self.write("notes.txt", f"one\ntwo {KEY}\n")
        self.write(".env", "PASSWORD=hunter2\n")
        self.write("untracked.txt", "never sent\n")
        git(self.folder, "add", "notes.txt", ".env")

    def test_what_is_sent_can_be_read_first_and_leaves_secrets_out(self):
        self.stage_some()
        shown = self.ok("ws_ai_preview", task="commit")
        self.assertIn("+two [secret removed]", shown["content"])
        for secret in (KEY, "hunter2", "never sent"):
            self.assertNotIn(secret, shown["content"])
        self.assertEqual((shown["files"], shown["skipped"]), (["notes.txt"], [".env"]))
        self.ask.assert_not_called()
        result = self.ok("ws_ai", task="commit", seen=shown["seen"])
        self.assertEqual(result["text"], "A suggestion")
        self.assertIn(shown["content"], self.ask.call_args.args[2])

    def test_only_what_was_shown_is_sent(self):
        self.stage_some()
        shown = self.ok("ws_ai_preview", task="commit")
        self.write("later.txt", "added since\n")
        git(self.folder, "add", "later.txt")
        self.assertEqual(self.ws("ws_ai", task="commit", seen=shown["seen"])[0], 409)
        self.assertEqual(self.ws("ws_ai", task="commit")[0], 409)
        self.ask.assert_not_called()

    def test_only_an_administrator_can_ask(self):
        self.auth.add_user("member", PASSWORD)
        folder = self.make("theirs")
        self.id = self.server.workspaces.add(folder, "member")["id"]
        self.browser = self.signed_in("member")
        for operation in ("ws_ai_preview", "ws_ai"):
            self.assertEqual(self.ws(operation, task="explain")[0], 403, operation)
        self.ask.assert_not_called()

    def test_each_task_gathers_its_own_material(self):
        self.write("secrets.yaml", "token: abc123\n")
        self.write("setup.py", "name = 'demo'\n")
        self.save("add files")
        self.write("untracked.txt", "never sent\n")
        readme = self.ok("ws_ai_preview", task="readme")
        self.assertIn("name = 'demo'", readme["content"])
        self.assertIn("secrets.yaml", readme["skipped"])
        self.assertNotIn("abc123", readme["content"])
        self.assertNotIn("never sent", readme["content"])
        explain = self.ok("ws_ai_preview", task="explain", question="why can't I push?")
        self.assertIn("why can't I push?", explain["content"])
        self.assertIn("add files", explain["content"])
        git(self.folder, "switch", "-q", "-c", "topic")
        self.write("feature.txt", "new feature\n")
        self.save("add the feature")
        described = self.ok("ws_ai_preview", task="pr")
        self.assertIn("add the feature", described["content"])
        self.assertIn("+new feature", described["content"])
        self.assertEqual(self.ws("ws_ai_preview", task="other")[0], 400)

    def test_a_conflict_is_sent_with_both_sides_unless_it_holds_a_key(self):
        git(self.folder, "switch", "-q", "-c", "side")
        self.write("notes.txt", "theirs\n")
        self.save("their change")
        git(self.folder, "switch", "-q", "main")
        self.write("notes.txt", "ours\n")
        self.save("our change")
        self.ok("ws_merge", name="side")
        shown = self.ok("ws_ai_preview", task="conflict", path="notes.txt")
        for text in ("ours", "theirs", "<<<<<<<"):
            self.assertIn(text, shown["content"])
        self.ask.return_value = "```\nboth\n```"
        answer = self.ok("ws_ai", task="conflict", path="notes.txt", seen=shown["seen"])
        self.assertEqual(answer["text"], "both\n")
        self.write("notes.txt", f"<<<<<<< a\n{KEY}\n")
        status, body = self.ws("ws_ai_preview", task="conflict", path="notes.txt")
        self.assertEqual(status, 400, body)

    def test_the_command_line_shows_and_asks_before_sending(self):
        self.stage_some()
        argv = ["workspace", "ai", "commit", "--path", str(self.folder)]
        for answer, calls in (("n", 0), ("y", 1)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("builtins.input", return_value=answer):
                self.assertEqual(cli.main(argv), 0, out.getvalue())
            self.assertIn("notes.txt", out.getvalue())
            self.assertEqual(self.ask.call_count, calls)
        self.assertIn("A suggestion", out.getvalue())


class History(Folder):
    def head(self, ref="HEAD"):
        return git(self.folder, "rev-parse", ref).strip()

    def test_blame_and_reflog(self):
        first = self.head()
        self.write("notes.txt", "one\ntwo\n")
        self.save("second")
        lines = self.ok("ws_blame", path="notes.txt")["lines"]
        self.assertEqual([(line["text"], line["number"]) for line in lines], [("one", 1), ("two", 2)])
        self.assertEqual((lines[0]["sha"], lines[1]["subject"]), (first, "second"))
        self.assertEqual(lines[0]["author"], lines[1]["author"])
        git(self.folder, "reset", "-q", "--hard", first)
        self.assertIn("second", " ".join(e["what"] for e in self.ok("ws_reflog")))
        self.assertEqual(self.ws("ws_blame", path="../x")[0], 400)

    def test_tags(self):
        bare = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git(self.folder, "remote", "add", "origin", str(bare))
        head = self.head()
        self.ok("ws_create_tag", name="v1", message="First release")
        self.ok("ws_create_tag", name="light", commit=head)
        tags = {t["name"]: t for t in self.ok("ws_tags")}
        self.assertEqual((tags["v1"]["sha"], tags["v1"]["subject"]), (head, "First release"))
        self.assertEqual(tags["light"]["sha"], head)
        self.assertEqual(self.ws("ws_create_tag", name="v1")[0], 400)  # never moved
        self.ok("ws_push_tag", name="v1")
        self.assertEqual(git(bare, "rev-parse", "v1^{commit}").strip(), head)
        self.ok("ws_delete_tag", name="v1")
        self.assertEqual([t["name"] for t in self.ok("ws_tags")], ["light"])
        self.assertEqual(self.ok("ws_backups")[0]["sha"], head)

    def test_bisect_finds_the_commit_that_broke_it(self):
        first, broke = self.head(), None
        for number in range(2, 8):
            self.write("notes.txt", f"{number}\n" + ("bug\n" if number >= 5 else ""))
            self.save(f"commit {number}")
            broke = self.head() if number == 5 else broke
        state = self.ok("ws_bisect_start", bad=self.head(), good=first)
        self.assertTrue(state["on"])
        self.assertEqual(self.ws("ws_commit", message="x")[0], 409)
        for _ in range(5):
            if state["found"]:
                break
            state = self.ok("ws_bisect_mark", mark="bad" if "bug" in self.read("notes.txt") else "good")
        self.assertEqual(state["found"], broke)
        self.ok("ws_bisect_reset")
        self.assertEqual(git(self.folder, "branch", "--show-current").strip(), "main")
        self.assertFalse(self.ok("ws_bisect")["on"])
        self.assertEqual(self.ws("ws_bisect_mark", mark="good")[0], 409)
        self.assertEqual(self.ws("ws_bisect_start", bad=self.head(), good="--help")[0], 400)

    def test_worktrees_and_submodules_are_only_listed(self):
        [tree] = self.ok("ws_worktrees")
        self.assertEqual((tree["branch"], tree["head"]), ("main", self.head()))
        self.assertEqual(self.ok("ws_submodules"), [])
        for name in ("ws_worktree_add", "ws_worktree_remove", "ws_submodule_update"):
            self.assertEqual(self.http("/api/" + name, {"id": self.id}, self.browser)[0], 404, name)


class Console(Folder):
    def run_console(self, command):
        return self.ws("ws_console", command=command)

    def test_it_runs_the_reading_commands(self):
        self.write("notes.txt", "one\nchanged\n")
        for command, expected in (
                ("git status --short", "M notes.txt"), ("log --oneline -n1", "first"),
                ("diff", "+changed"), ("show HEAD:notes.txt", "one"),
                ("grep -n changed", "notes.txt:2:changed"), ("shortlog -sn", "1"),
                ("branch -a", "main"), ("stash list", ""), ("blame notes.txt", "changed"),
                ("reflog", "commit"), ("grep -F /not/a/path", "")):
            status, body = self.run_console(command)
            self.assertEqual(status, 200, (command, body))
            self.assertIn(expected, body["output"], command)

    def test_everything_else_is_refused_and_nothing_changes(self):
        outside = self.root / "private.txt"
        outside.write_text("do not show me", "utf-8")

        def state():
            return (git(self.folder, "for-each-ref"), git(self.folder, "status", "--porcelain"),
                    git(self.folder, "config", "--list", "--local"),
                    sorted(p.name for p in self.folder.iterdir()), self.read("notes.txt"))
        self.write("notes.txt", "uncommitted\n")
        before = state()
        for command in (
                "push", "commit -am x", "reset --hard", "checkout -- .", "clean -fdx", "gc", "",
                "config user.name x", "-c core.pager=sh log", "--exec-path=/tmp log", "branch new",
                "branch -D main", "tag v9", "tag -d v1", "remote add x y", "reflog expire --all",
                "reflog delete HEAD@{0}", "stash", "stash drop", "stash push", "worktree add x",
                "submodule update", "diff --output=stolen.txt", "diff --no-index a b",
                "log --ext-diff", "show --textconv", "grep -Ocalc one", "grep --open-files-in-pager one",
                "blame --contents=../private.txt notes.txt", "diff ../private.txt notes.txt",
                f"diff {outside.as_posix()} notes.txt", f'diff "{outside}" notes.txt',
                "diff .git/config notes.txt", "status; rm -rf .", 'log "unclosed',
                "log --format=%GG"):
            status, body = self.run_console(command)
            self.assertEqual(status, 400, (command, body))
            self.assertNotIn("do not show me", str(body))
        self.assertEqual(state(), before)

    def test_passwords_in_remote_addresses_are_not_shown(self):
        git(self.folder, "remote", "add", "origin", "https://ann:s3cret@host.invalid/x.git")
        output = self.run_console("remote -v")[1]["output"]
        self.assertIn("host.invalid", output)
        self.assertNotIn("s3cret", output)


class CommandLine(Folder):
    def run_cli(self, *argv, fails=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        self.assertEqual(code != 0, fails, out.getvalue())
        return out.getvalue()

    def test_workspace_commands(self):
        other = self.make("cli")
        at = ["--path", str(other)]
        self.run_cli("workspace", "add", str(other), "--user", "tester")
        self.assertIn(str(other.resolve()), self.run_cli("workspace", "list"))
        self.write("a.txt", "x\n", other)
        self.assertIn("a.txt", self.run_cli("workspace", "status", *at))
        self.run_cli("workspace", "stage", str(other / "a.txt"), *at)
        self.run_cli("workspace", "commit", "-m", "from the terminal", *at)
        self.assertIn("from the terminal", self.run_cli("workspace", "log", *at))
        self.run_cli("workspace", "branch", "idea", *at)
        self.assertIn("idea", self.run_cli("workspace", "branches", *at))
        self.run_cli("workspace", "switch", "main", *at)
        self.run_cli("workspace", "delete-branch", "idea", *at)
        self.run_cli("workspace", "clone", str(other), str(self.root / "copy"))
        self.assertTrue((self.root / "copy/a.txt").exists())
        self.run_cli("workspace", "clone", "ext::sh -c ls", str(self.root / "bad"), fails=True)
        [added] = [w for w in self.server.workspaces.list() if w["path"] == str(other.resolve())]
        self.run_cli("workspace", "remove", str(added["id"]))
        self.assertNotIn(str(other.resolve()), self.run_cli("workspace", "list"))

    def test_stash_merge_and_history_commands(self):
        at = ["--path", str(self.folder)]
        git(self.folder, "switch", "-q", "-c", "side")
        self.write("notes.txt", "theirs\n")
        self.save("their change")
        git(self.folder, "switch", "-q", "main")
        self.write("notes.txt", "ours\n")
        self.save("our change")
        head = git(self.folder, "rev-parse", "HEAD").strip()
        self.assertIn("notes.txt", self.run_cli("workspace", "merge", "side", *at))
        self.run_cli("workspace", "resolve", str(self.folder / "notes.txt"), "--theirs", *at)
        self.run_cli("workspace", "continue", *at)
        self.run_cli("workspace", "reset", head, "--hard", *at)
        self.assertEqual(self.read("notes.txt"), "ours\n")
        self.assertIn("commit", self.run_cli("workspace", "backups", *at))
        self.write("notes.txt", "wip\n")
        self.run_cli("workspace", "stash", "-m", "from the terminal", *at)
        listed = self.run_cli("workspace", "stashes", *at)
        self.assertIn("from the terminal", listed)
        self.run_cli("workspace", "unstash", listed.split()[0], *at)
        self.assertEqual(self.read("notes.txt"), "wip\n")
        self.run_cli("workspace", "discard", str(self.folder / "notes.txt"), *at)
        self.assertEqual(self.read("notes.txt"), "ours\n")

    def test_history_tools(self):
        at = ["--path", str(self.folder)]
        self.run_cli("workspace", "tag", "v1", "-m", "release one", *at)
        self.assertIn("release one", self.run_cli("workspace", "tags", *at))
        self.assertIn("one", self.run_cli("workspace", "blame", str(self.folder / "notes.txt"), *at))
        self.assertIn("first", self.run_cli("workspace", "reflog", *at))
        self.run_cli("workspace", "delete-tag", "v1", *at)
        head = git(self.folder, "rev-parse", "HEAD").strip()
        self.write("notes.txt", "two\n")
        self.save("second")
        self.run_cli("workspace", "bisect", "start", git(self.folder, "rev-parse", "HEAD").strip(),
                     head, *at)
        self.assertIn("first bad commit", self.run_cli("workspace", "bisect", "status", *at))
        self.run_cli("workspace", "bisect", "reset", *at)
        side = self.root / "side-tree"
        self.run_cli("workspace", "worktree-add", str(side), "elsewhere", *at)
        self.assertIn("elsewhere", self.run_cli("workspace", "worktrees", *at))
        self.run_cli("workspace", "worktree-remove", str(side), *at)
        self.assertFalse(side.exists())
        self.run_cli("workspace", "submodule-update", *at)
        self.run_cli("workspace", "submodules", *at)

    def test_cloning_a_hosted_repository_points_origin_at_the_server(self):
        self.run_cli("repo", "clone", "demo", str(self.root / "cloned"))
        self.assertEqual(git(self.root / "cloned", "remote", "get-url", "origin").strip(),
                         "http://127.0.0.1:8470/demo.git")


if __name__ == "__main__":
    unittest.main()
