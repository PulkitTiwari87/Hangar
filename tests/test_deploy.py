"""Behind a public address, the limits on requests, and backup and restore."""

import base64
import contextlib
import gzip
import http.client
import io
import json
import os
import random
import socket
import subprocess
import threading
import unittest
from unittest import mock

from hangar import cli, gitio, server
from hangar.gitio import HangarError
from hangar.local import LocalForge
from test_hosting import PASSWORD, Hosted, git

APP, PAGES = "https://git.example.test", "https://pages.example.net"


class Talking(Hosted):
    def serve(self, forge, **options):
        running = server.make_server(0, forge, quiet=True, **options)
        threading.Thread(target=running.serve_forever, daemon=True).start()
        self.addCleanup(running.server_close)
        self.addCleanup(running.shutdown)
        return running

    def send(self, running, method, path, host, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", running.server_address[1], timeout=30)
        try:
            connection.request(method, path, body=body, headers={"Host": host, **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()


class Public(Talking):
    def setUp(self):
        super().setUp()
        self.public = self.serve(self.forge, url=APP, pages_url=PAGES)

    def call(self, method, path, body=None, headers=None, host="git.example.test", running=None):
        return self.send(running or self.public, method, path, host, body, headers)

    def login(self, name="tester", password=PASSWORD, origin=APP, forwarded=None):
        headers = {"Content-Type": "application/json", "Origin": origin}
        if forwarded:
            headers["X-Forwarded-For"] = forwarded
        return self.call("POST", "/api/login", json.dumps({"name": name, "password": password}),
                         headers)

    def test_only_the_public_name_is_answered(self):
        port = self.public.server_address[1]
        for host in (f"127.0.0.1:{port}", "git.example.test.evil.invalid", "example.test"):
            self.assertEqual(self.call("GET", "/", host=host)[0], 403, host)
        self.assertEqual(self.call("GET", "/")[0], 200)

    def test_sign_in_needs_the_public_origin_and_the_cookie_is_secure(self):
        self.assertEqual(self.login(origin="http://git.example.test")[0], 403)
        status, headers, body = self.login()
        self.assertEqual(status, 200, body)
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertFalse(json.loads(body)["workspace"])

    def test_the_workspace_is_off(self):
        cookie = self.login()[1]["Set-Cookie"].split(";")[0]
        status, _, body = self.call("GET", "/api/ws_list", headers={"Cookie": cookie})
        self.assertEqual(status, 403)
        self.assertIn("public", json.loads(body)["error"])

    def test_addresses_shown_use_the_public_name_and_git_works_behind_it(self):
        token = {"Authorization": f"Bearer {self.token}"}
        body = self.call("GET", "/api/repo?repo=demo", headers=token)[2]
        self.assertEqual(json.loads(body)["clone_url"], f"{APP}/demo.git")
        url = f"http://tester:{self.token}@127.0.0.1:{self.public.server_address[1]}/demo.git"
        listed = git(self.work, "-c", "http.extraHeader=Host: git.example.test", "ls-remote", url)
        self.assertIn("refs/heads/main", listed)

    def test_failed_sign_ins_are_counted_by_the_address_the_proxy_reports(self):
        for attempt in range(30):
            self.login(name=f"nobody{attempt}", password="wrong-password",
                       forwarded="198.51.100.7, 203.0.113.5")
        self.assertEqual(self.login(forwarded="203.0.113.5")[0], 429)
        self.assertEqual(self.login(forwarded="203.0.113.9")[0], 200)

    def test_pages_are_served_on_their_own_domain(self):
        token = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        body = self.call("POST", "/api/set_pages", json.dumps(
            {"repo": "demo", "enabled": True, "folder": "src"}), token)[2]
        self.assertEqual(json.loads(body)["url"], "https://demo.pages.example.net/")
        status, _, body = self.call("GET", "/app.py", host="demo.pages.example.net")
        self.assertEqual((status, body), (200, b"print('one')\n"))
        self.assertEqual(self.call("GET", "/", host="demo.git.example.test")[0], 403)
        without = self.serve(self.forge, url=APP)
        self.assertEqual(self.call("GET", "/app.py", host="demo.pages.example.net",
                                   running=without)[0], 403)

    def test_unsafe_addresses_are_refused(self):
        for url, pages in (("http://git.example.test", None), (f"{APP}/path", None),
                           ("git.example.test", None), (APP, APP),
                           (APP, "https://pages.git.example.test"),
                           (APP, "https://example.test"), (None, PAGES)):
            with self.assertRaises(HangarError, msg=(url, pages)):
                server.make_server(0, self.forge, url=url, pages_url=pages).server_close()
        server.make_server(0, self.forge, url="http://localhost:9000").server_close()


class Limits(Talking):
    def post_git(self, body, headers):
        basic = base64.b64encode(f"tester:{self.token}".encode()).decode()
        return self.send(self.server, "POST", "/demo.git/git-upload-pack",
                         f"127.0.0.1:{self.server.server_address[1]}", body,
                         {"Authorization": "Basic " + basic,
                          "Content-Type": "application/x-git-upload-pack-request", **headers})

    def test_a_push_larger_than_the_limit_is_refused(self):
        self.server.max_push = 3000
        (self.work / "big.bin").write_bytes(random.randbytes(100_000))
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "big")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.work, "push", "-q", "origin", "feature")
        self.assertNotIn("big", git(self.forge.path("demo"), "log", "--format=%s", "feature"))

    def test_a_small_request_cannot_unpack_into_a_huge_one(self):
        self.server.max_push = 10_000
        status = self.post_git(gzip.compress(b"0" * 5_000_000), {"Content-Encoding": "gzip"})[0]
        self.assertEqual(status, 413)

    def test_git_that_runs_too_long_is_stopped(self):
        with mock.patch("hangar.gitio.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaises(HangarError) as caught:
                gitio.run(self.forge.path("demo"), "rev-parse", "HEAD")
        self.assertEqual(caught.exception.status, 504)

    def test_idle_connections_are_dropped(self):
        self.assertTrue(0 < server.Handler.timeout <= 600)


class Framing(Talking):
    """A proxy reuses connections, so bytes left unread would be taken for the next person's
    request. Anything whose end is in doubt must be refused and the connection closed."""

    def exchange(self, head, body=b""):
        port = self.server.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
            sock.sendall(head.format(port=port).encode() + body)
            received = b""
            while chunk := sock.recv(65536):  # ends only if the server closes
                received += chunk
        return received

    def test_a_request_smuggled_in_a_body_is_never_read(self):
        second = (f"GET /app.js HTTP/1.1\r\nHost: 127.0.0.1:{self.server.server_address[1]}"
                  "\r\n\r\n").encode()
        for head, body in (
                ("GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                 f"Content-Length: {len(second)}\r\n\r\n", second),
                ("GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nTransfer-Encoding: chunked"
                 "\r\n\r\n", b"0\r\n\r\n" + second),
                ("GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 0\r\n"
                 f"Content-Length: {len(second)}\r\n\r\n", second),
                ("POST /api/login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                 "Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n",
                 b"0\r\n\r\n" + second),
                ("POST /demo.git/git-upload-pack HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                 "Transfer-Encoding: gzip, chunked\r\n\r\n", second),
                ("GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length : "
                 f"{len(second)}\r\n\r\n", second)):
            received = self.exchange(head, body)
            self.assertEqual(received.count(b"HTTP/1.1 "), 1, (head, received[:200]))
            self.assertIn(b"HTTP/1.1 400 ", received, head)

    def test_an_ordinary_request_keeps_its_connection(self):
        line = f"GET /app.js HTTP/1.1\r\nHost: 127.0.0.1:{self.server.server_address[1]}\r\n"
        received = self.exchange(line + "\r\n" + line + "Connection: close\r\n\r\n")
        self.assertEqual(received.count(b"HTTP/1.1 200 "), 2)


class Backups(Talking):
    def setUp(self):
        super().setUp()
        self.forge.create_issue("demo", "remember me")
        self.forge.publish_package("demo", "tool", "1", "tool.bin", io.BytesIO(b"payload"), 7,
                                   "tester")
        self.copy = self.root / "backup"

    def run_cli(self, *argv, home=None, fails=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.dict(os.environ, {"HANGAR_HOME": str(home or self.forge.home)}):
            code = cli.main(list(argv))
        self.assertEqual(code != 0, fails, out.getvalue())
        return out.getvalue()

    def test_a_backup_restores_into_a_working_server(self):
        self.run_cli("backup", str(self.copy))
        restored = self.root / "restored"
        self.run_cli("restore", str(self.copy), home=restored)
        forge = LocalForge(restored)
        running = self.serve(forge)
        port = running.server_address[1]
        url = f"http://tester:{self.token}@127.0.0.1:{port}/demo.git"
        git(self.root, "clone", "-q", "--branch", "feature", url, str(self.root / "clone"))
        self.assertEqual((self.root / "clone/src/app.py").read_text(), "print('two')\n")
        token = {"Authorization": f"Bearer {self.token}"}
        status, _, body = self.send(running, "GET", "/packages/demo/tool/1/tool.bin",
                                    f"127.0.0.1:{port}", headers=token)
        self.assertEqual((status, body), (200, b"payload"))
        self.assertEqual([i["title"] for i in forge.list_items("demo", "issue")], ["remember me"])

    def test_nothing_is_overwritten(self):
        self.run_cli("backup", str(self.copy))
        self.run_cli("backup", str(self.copy), fails=True)
        self.run_cli("restore", str(self.copy), fails=True)  # into the home that is in use
        self.run_cli("restore", str(self.work), home=self.root / "new", fails=True)
        self.run_cli("backup", str(self.forge.home / "inside"), fails=True)

    def test_a_damaged_backup_is_not_restored(self):
        self.run_cli("backup", str(self.copy))
        next((self.copy / "packages").iterdir()).write_bytes(b"changed")
        output = self.run_cli("restore", str(self.copy), home=self.root / "new", fails=True)
        self.assertIn("tool.bin", output)
        self.assertFalse((self.root / "new" / "hangar.db").exists())


if __name__ == "__main__":
    unittest.main()
