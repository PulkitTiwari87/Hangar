"""Accounts, sessions, tokens and what each may reach: a real server and real git."""

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

from hangar import auth as accounts
from hangar import cli
from hangar.gitio import HangarError
from test_hosting import PASSWORD, Hosted, git


class Accounts(Hosted):
    def test_passwords_are_hashed_and_checked(self):
        with self.forge._db() as db:
            stored = db.execute("SELECT password FROM users WHERE name='tester'").fetchone()[0]
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertNotIn(PASSWORD, stored)
        self.assertEqual(self.auth.login("TESTER", PASSWORD, "ip")[0]["name"], "tester")
        self.assertRaises(HangarError, self.auth.login, "tester", PASSWORD + "x", "ip")
        self.assertRaises(HangarError, self.auth.login, "nobody", PASSWORD, "ip")

    def test_the_cost_of_a_hash_is_stored_with_it(self):
        with mock.patch.dict(accounts._SCRYPT, n=2 ** 10, p=1):
            self.auth.add_user("older", PASSWORD)
        with self.forge._db() as db:
            stored = db.execute("SELECT password FROM users WHERE name='older'").fetchone()[0]
        self.assertEqual(stored.split("$")[1:4], ["1024", "8", "1"])
        # Raising the cost later must not lock out people whose hash is cheaper.
        self.assertEqual(self.auth.login("older", PASSWORD, "ip")[0]["name"], "older")

    def test_a_removed_users_number_is_never_given_out_again(self):
        self.auth.add_user("first", PASSWORD)
        number = self.auth.login("first", PASSWORD, "ip")[0]["id"]
        self.auth.remove_user("first")
        self.auth.add_user("second", PASSWORD)
        self.assertGreater(self.auth.login("second", PASSWORD, "ip")[0]["id"], number)

    def test_successful_sign_ins_do_not_use_up_the_limit(self):
        with mock.patch.dict(accounts._LIMITS, address=3):
            for _ in range(5):
                self.auth.login("tester", PASSWORD, "one-address")

    def test_bad_accounts_are_refused(self):
        self.assertRaisesRegex(HangarError, "at least 10", self.auth.add_user, "short", "pw")
        self.assertRaisesRegex(HangarError, "already exists", self.auth.add_user, "Tester", PASSWORD)
        for name in ("", "a b", "a/b", "-x", "x" * 40, 5):
            self.assertRaises(HangarError, self.auth.add_user, name, PASSWORD)

    def test_repeated_failures_lock_the_account_out_for_a_while(self):
        for _ in range(5):
            self.assertRaises(HangarError, self.auth.login, "tester", "wrong-password", "ip")
        with self.assertRaises(HangarError) as caught:
            self.auth.login("tester", PASSWORD, "ip")
        self.assertEqual(caught.exception.status, 429)

    def test_password_change_and_removal_end_access(self):
        _, session = self.auth.login("tester", PASSWORD, "ip")
        self.auth.set_password("tester", "another-long-password")
        self.assertIsNone(self.auth.user_for_session(session))
        self.assertIsNotNone(self.auth.user_for_token(self.token))
        self.auth.remove_user("tester")
        self.assertIsNone(self.auth.user_for_token(self.token))

    def test_sessions_expire(self):
        _, session = self.auth.login("tester", PASSWORD, "ip")
        with self.forge._db(write=True) as db:
            db.execute("UPDATE sessions SET expires='2000-01-01T00:00:00Z'")
        self.assertIsNone(self.auth.user_for_session(session))


class Api(Hosted):
    def open(self, path, data=None, headers=None):
        """A request with no credentials of its own."""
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

    def test_nothing_is_readable_or_writable_without_logging_in(self):
        from hangar import server
        for name, (method, _, _) in server.API.items():
            status, _, _ = self.open("/api/" + name, {} if method == "POST" else None)
            self.assertEqual(status, 401, name)
        for name in ("me", "tokens"):
            self.assertEqual(self.open("/api/" + name)[0], 401, name)
        self.assertEqual(self.open("/api/create_token", {"name": "x"})[0], 401)

    def test_login_cookie_and_logout(self):
        status, body, headers = self.open("/api/login", {"name": "tester", "password": PASSWORD})
        self.assertEqual((status, body["name"]), (200, "tester"))
        cookie = headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        jar = {"Cookie": "other=a b; " + cookie.split(";")[0]}
        self.assertEqual(self.open("/api/me", headers=jar)[1]["name"], "tester")
        self.assertEqual(self.open("/api/logout", {}, jar)[0], 200)
        self.assertEqual(self.open("/api/me", headers=jar)[0], 401)

    def test_login_refuses_other_sites_and_odd_input(self):
        good = {"name": "tester", "password": PASSWORD}
        self.assertEqual(self.open("/api/login", good, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.open("/api/login", {"name": ["x"], "password": 1})[0], 401)
        self.assertEqual(self.open("/api/login", [1])[0], 400)

    def signed_in(self):
        """Headers of a browser that has signed in."""
        _, _, headers = self.open("/api/login", {"name": "tester", "password": PASSWORD})
        return {"Cookie": headers["Set-Cookie"].split(";")[0]}

    def test_a_token_cannot_make_more_tokens(self):
        # Otherwise revoking a leaked token would not end the access it gave.
        self.assertEqual(self.request("/api/create_token", {"name": "second"})[0], 403)
        self.assertEqual(len(self.auth.list_tokens("tester")), 1)

    def test_tokens_over_the_api(self):
        status, body, _ = self.open("/api/create_token", {"name": "laptop"}, self.signed_in())
        self.assertEqual(status, 200)
        token = body["token"]
        bearer = {"Authorization": "Bearer " + token}
        self.assertEqual(self.open("/api/me", headers=bearer)[0], 200)
        listed = json.loads(self.request("/api/tokens")[1])
        self.assertNotIn(token, json.dumps(listed))
        [mine] = [t for t in listed if t["name"] == "laptop"]
        self.assertEqual(self.request("/api/revoke_token", {"id": mine["id"]})[0], 200)
        self.assertEqual(self.open("/api/me", headers=bearer)[0], 401)

    def test_one_user_cannot_revoke_another_users_token(self):
        self.auth.add_user("other", PASSWORD)
        theirs = self.auth.create_token("other", "theirs")
        number = self.auth.list_tokens("other")[0]["id"]
        self.assertEqual(self.request("/api/revoke_token", {"id": number})[0], 404)
        self.assertIsNotNone(self.auth.user_for_token(theirs))

    def test_members_cannot_use_the_servers_github_or_ai_credentials(self):
        self.auth.add_user("member", PASSWORD)
        member = {"Authorization": "Bearer " + self.auth.create_token("member", "t")}
        self.assertEqual(self.open("/api/repo?repo=owner/name", headers=member)[0], 403)
        self.assertEqual(self.open("/api/ai", {"repo": "demo", "number": 1, "task": "review"},
                                   member)[0], 403)

    def test_server_folders_are_not_exposed(self):
        body = json.loads(self.request("/api/repo?repo=demo")[1])
        self.assertNotIn("path", body)
        self.assertNotIn(str(self.root), json.dumps(body))

    def test_writes_are_signed_by_the_account(self):
        issue = json.loads(self.request("/api/create_issue", {"repo": "demo", "title": "Hi"})[1])
        self.assertEqual(issue["author"], "tester")
        self.request("/api/create_pr", {"repo": "demo", "title": "Greet", "head": "feature"})
        self.request("/api/merge_pr", {"repo": "demo", "number": 2})
        self.assertEqual(self.forge.log("demo", ref="main")[0]["author"], "tester")


class Git(Hosted):
    def url(self, secret):
        return self.base.replace("//", f"//tester:{secret}@") + "/demo.git"

    def refused(self, *args):
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.root, *args)

    def test_clone_needs_a_token(self):
        self.refused("clone", "-q", f"{self.base}/demo.git", "anonymous")
        self.refused("clone", "-q", self.url("hgr_wrong"), "wrong")
        self.refused("clone", "-q", self.url(PASSWORD), "password")  # tokens only
        git(self.root, "clone", "-q", self.url(self.token), "ok")

    def test_git_is_asked_for_credentials_and_repo_names_stay_hidden(self):
        for repo in ("demo", "missing"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(f"{self.base}/{repo}.git/info/refs?service=git-upload-pack")
            with caught.exception as error:
                self.assertEqual(error.code, 401)
                self.assertIn("Basic", error.headers["WWW-Authenticate"])

    def test_push_without_a_token_changes_nothing(self):
        before = self.forge.log("demo", ref="feature")[0]["sha"]
        self.commit("more.txt", "x\n", "more")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.work, "push", "-q", f"{self.base}/demo.git", "feature")
        self.assertEqual(self.forge.log("demo", ref="feature")[0]["sha"], before)
        basic = base64.b64encode(b"tester:hgr_wrong").decode()
        request = urllib.request.Request(
            f"{self.base}/demo.git/git-receive-pack", data=b"0000",
            headers={"Content-Type": "application/x-git-receive-pack-request",
                     "Authorization": "Basic " + basic})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        with caught.exception as error:
            self.assertEqual(error.code, 401)

    def test_clone_and_push_by_answering_gits_questions(self):
        """What the README tells people to do: a plain address, then name and token."""
        askpass = self.root / "askpass.sh"
        askpass.write_bytes(
            f'#!/bin/sh\ncase "$1" in *sername*) echo tester;; *) echo {self.token};; esac\n'.encode())
        askpass.chmod(0o755)
        with mock.patch.dict(os.environ, GIT_ASKPASS=askpass.as_posix()):
            git(self.root, "-c", "credential.helper=", "clone", "-q", f"{self.base}/demo.git", "asked")
            self.commit("asked.txt", "x\n", "asked")
            git(self.work, "-c", "credential.helper=", "push", "-q", f"{self.base}/demo.git", "feature")
        self.assertEqual(self.forge.log("demo", ref="feature")[0]["subject"], "asked")

    def test_revoked_token_stops_working(self):
        self.auth.revoke_token("tester", self.auth.list_tokens("tester")[0]["id"])
        self.refused("clone", "-q", self.url(self.token), "revoked")


class CommandLine(Hosted):
    def run_cli(self, *argv, stdin=""):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_user_and_token_commands(self):
        code, out = self.run_cli("user", "add", "ann", "--admin", "--password-stdin",
                                 stdin="correct horse battery\n")
        self.assertEqual(code, 0, out)
        self.assertIn("ann", self.run_cli("user", "list")[1])
        code, out = self.run_cli("token", "create", "ann", "--name", "laptop")
        token = next(word for word in out.split() if word.startswith("hgr_"))
        self.assertEqual(self.auth.user_for_token(token)["name"], "ann")
        self.assertIn("laptop", self.run_cli("token", "list", "ann")[1])
        number = str(self.auth.list_tokens("ann")[0]["id"])
        self.assertEqual(self.run_cli("token", "revoke", "ann", number)[0], 0)
        self.assertIsNone(self.auth.user_for_token(token))
        self.assertEqual(self.run_cli("user", "remove", "ann")[0], 0)
        self.assertNotIn("ann", self.run_cli("user", "list")[1])


if __name__ == "__main__":
    unittest.main()
