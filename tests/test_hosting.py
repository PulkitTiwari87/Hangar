"""End to end: a real server, real git pushes, a temporary HANGAR_HOME."""

import base64
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hangar import cli, gitio
from hangar import server
from hangar.auth import Auth
from hangar.gitio import HangarError
from hangar.local import LocalForge
from hangar.server import make_server

ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
    "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid",
}
PASSWORD = "test-password-123"  # made up for these throwaway accounts


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Hosted(unittest.TestCase):
    """A repo `demo` with `main` and `feature`, pushed over HTTP."""

    def setUp(self):
        previous = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(previous)))
        os.environ.update(ENV)
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        os.environ["HANGAR_HOME"] = str(self.root / "home")
        self.forge = LocalForge()
        self.auth = Auth(self.forge)
        self.auth.add_user("tester", PASSWORD, admin=True)
        self.token = self.auth.create_token("tester", "tests")
        self.server = make_server(0, self.forge, quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.remote = self.base.replace("//", f"//tester:{self.token}@") + "/demo.git"
        self.forge.create_repo("demo", "A demo")
        self.work = self.root / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "--initial-branch=main")
        git(self.work, "remote", "add", "origin", self.remote)
        self.commit("src/app.py", "print('one')\n", "first")
        git(self.work, "push", "-q", "origin", "main")
        git(self.work, "switch", "-q", "-c", "feature")
        self.commit("src/app.py", "print('two')\n", "change greeting")
        git(self.work, "push", "-q", "origin", "feature")

    def commit(self, path, content, message):
        file = self.work / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode())
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", message)

    def request(self, path, data=None, headers=None):
        headers = {"Authorization": f"Bearer {self.token}", **(headers or {})}
        request = urllib.request.Request(self.base + path, headers=headers)
        if data is not None:
            request.data = json.dumps(data).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()


class Hosting(Hosted):
    def test_clone_returns_what_was_pushed(self):
        git(self.root, "clone", "-q", self.remote, "copy")
        self.assertEqual((self.root / "copy/src/app.py").read_text(), "print('one')\n")

    def test_large_push_uses_chunked_upload(self):
        git(self.work, "config", "http.postBuffer", "65536")
        (self.work / "blob.bin").write_bytes(os.urandom(400_000))
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "big")
        git(self.work, "push", "-q", "origin", "feature")
        blob = self.forge.blob("demo", "blob.bin", ref="feature")
        self.assertEqual((blob["size"], blob["binary"]), (400_000, True))

    def test_browse(self):
        self.assertEqual([e["name"] for e in self.forge.tree("demo")], ["src"])
        self.assertEqual(self.forge.blob("demo", "src/app.py")["text"], "print('one')\n")
        commits = self.forge.log("demo", ref="feature")
        self.assertEqual([c["subject"] for c in commits], ["change greeting", "first"])
        self.assertIn("+print('two')", self.forge.commit("demo", commits[0]["sha"])["diff"])
        self.assertEqual(self.forge.list_repos()[0]["description"], "A demo")

    def test_empty_repo(self):
        self.forge.create_repo("empty")
        self.assertEqual((self.forge.tree("empty"), self.forge.log("empty")), ([], []))

    def test_repo_names_must_match_exactly(self):
        # Windows would open demo.git for "DEMO" while SQLite keys on the typed name.
        self.assertRaisesRegex(HangarError, "no such repository", self.forge.get_repo, "DEMO")

    def test_non_ascii_author_name(self):
        config = self.root / "gitconfig"
        config.write_bytes("[user]\n\tname = Zoë Ünsal 山\n".encode())
        os.environ["GIT_CONFIG_GLOBAL"] = str(config)
        self.assertEqual(self.forge.identity()[0], "Zoë Ünsal 山")

    def test_bad_input_is_rejected(self):
        for name in ("../x", "a/b", "-x", "x.git", "nul", ""):
            with self.assertRaises(HangarError, msg=name):
                self.forge.create_repo(name)
        for ref in ("--all", "a..b", "a b", "main:src"):
            with self.assertRaises(HangarError, msg=ref):
                gitio.check_ref(ref)
        with self.assertRaises(HangarError):
            self.forge.blob("demo", "src/../../x")

    def test_api(self):
        status, body = self.request("/api/repo?repo=demo")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["clone_url"], f"{self.base}/demo.git")
        self.assertEqual(self.request("/api/repo?repo=missing")[0], 404)
        self.assertEqual(self.request("/api/repos?extra=1")[0], 400)
        self.assertEqual(self.request("/api/create_repo")[0], 404)  # GET on a write

    def test_server_refuses_foreign_requests(self):
        self.assertEqual(self.request("/api/repos", headers={"Host": "evil.example"})[0], 403)
        status, _ = self.request("/api/create_repo", {"name": "x"}, {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        basic = "Basic " + base64.b64encode(f"tester:{self.token}".encode()).decode()
        status, _ = self.request("/demo.git/git-receive-pack", {"a": 1}, {"Authorization": basic})
        self.assertEqual(status, 415)


class PullRequestsAndIssues(Hosted):
    def test_review_and_merge(self):
        pr = self.forge.create_pr("demo", "Greet", "feature")
        self.assertEqual((pr["number"], pr["base"], pr["state"]), (1, "main", "open"))
        self.assertIn("+print('two')", pr["diff"])
        self.forge.comment("demo", "pr", 1, "needs a test", "request_changes")
        pr = self.forge.comment("demo", "pr", 1, verdict="approve")
        self.assertEqual([c["verdict"] for c in pr["comments"]], ["request_changes", "approve"])
        merged = self.forge.merge_pr("demo", 1)
        self.assertEqual(merged["state"], "merged")
        self.assertIn("+print('two')", merged["diff"])
        self.assertEqual(self.forge.blob("demo", "src/app.py")["text"], "print('two')\n")
        parents = gitio.text(self.forge.path("demo"), "log", "-1", "--format=%P", "main").split()
        self.assertEqual(len(parents), 2)
        for change in (lambda: self.forge.set_state("demo", "pr", 1, "closed"),
                       lambda: self.forge.merge_pr("demo", 1),
                       lambda: self.forge.comment("demo", "pr", 1, verdict="approve")):
            self.assertRaises(HangarError, change)

    def test_conflict_changes_nothing(self):
        self.forge.create_pr("demo", "Greet", "feature")
        git(self.work, "switch", "-q", "main")
        self.commit("src/app.py", "print('three')\n", "competing change")
        git(self.work, "push", "-q", "origin", "main")
        before = gitio.resolve(self.forge.path("demo"), "main")
        with self.assertRaises(HangarError) as caught:
            self.forge.merge_pr("demo", 1)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(gitio.resolve(self.forge.path("demo"), "main"), before)
        self.assertEqual(self.forge.get_item("demo", "pr", 1)["state"], "open")

    def test_issues_share_numbering(self):
        self.forge.create_pr("demo", "Greet", "feature")
        issue = self.forge.create_issue("demo", "Bug", labels="bug, urgent")
        self.assertEqual((issue["number"], issue["labels"]), (2, ["bug", "urgent"]))
        self.forge.set_state("demo", "issue", 2, "closed")
        self.assertEqual(self.forge.list_items("demo", "issue"), [])
        self.assertEqual(self.forge.set_state("demo", "issue", 2, "open")["state"], "open")
        self.assertRaises(HangarError, self.forge.get_item, "demo", "pr", 2)
        self.assertRaises(HangarError, self.forge.create_pr, "demo", "x", "nope")

    def test_writes_over_the_api(self):
        status, body = self.request("/api/create_issue", {"repo": "demo", "title": "From the web"})
        self.assertEqual((status, json.loads(body)["number"]), (200, 1))


class CommandLine(Hosted):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_commands(self):
        self.assertIn("demo", self.run_cli("repo", "list")[1])
        self.assertIn("src/", self.run_cli("browse", "demo")[1])
        self.assertIn("print('one')", self.run_cli("browse", "demo", "src/app.py")[1])
        self.assertIn("change greeting", self.run_cli("log", "demo", "--ref", "feature")[1])
        self.assertIn("Opened #1", self.run_cli("pr", "create", "demo", "-t", "Greet",
                                                "--head", "feature")[1])
        self.assertIn("+print('two')", self.run_cli("pr", "diff", "demo", "1")[1])
        self.assertEqual(self.run_cli("pr", "merge", "demo", "1")[0], 0)
        code, out = self.run_cli("pr", "merge", "demo", "1")
        self.assertEqual(code, 1)
        self.assertIn("hangar: cannot merge", out)


class WebFiles(Hosted):
    def test_every_file_the_page_asks_for_is_served(self):
        web = Path(server.__file__).parent / "web"
        wanted = set(re.findall(r'(?:src|href)="(/[^"#]+)"', (web / "index.html").read_text("utf-8")))
        wanted |= set(re.findall(r"url\((/[^)]+)\)", (web / "style.css").read_text("utf-8")))
        self.assertTrue({"/app.js", "/style.css"} <= wanted)
        for path in sorted(wanted):
            with urllib.request.urlopen(self.base + path) as response:
                self.assertEqual(response.status, 200, path)


if __name__ == "__main__":
    unittest.main()
