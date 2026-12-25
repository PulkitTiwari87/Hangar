"""Packages and Pages, over a real server."""

import contextlib
import hashlib
import http.client
import io
import json
import socket
import unittest

from hangar import cli
from test_hosting import PASSWORD, Hosted, git


class Served(Hosted):
    def setUp(self):
        super().setUp()
        self.port = self.server.server_address[1]
        for name in ("reader", "writer", "stranger"):
            self.auth.add_user(name, PASSWORD)
        self.server.access.grant("demo", "reader", "read")
        self.server.access.grant("demo", "writer", "write")
        self.tokens = {name: self.auth.create_token(name, "t")
                       for name in ("reader", "writer", "stranger")}
        self.tokens["tester"] = self.token

    def send(self, method, path, user=None, body=None, headers=None, host=None):
        """(status, headers, body) with exactly the headers given."""
        headers = dict(headers or {})
        if user:
            headers["Authorization"] = f"Bearer {self.tokens[user]}"
        headers["Host"] = host or f"127.0.0.1:{self.port}"
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def api(self, name, user="tester", /, **params):
        if name in ("delete_package", "set_pages"):
            status, _, body = self.send("POST", f"/api/{name}", user, json.dumps(params),
                                        {"Content-Type": "application/json"})
        else:
            query = "&".join(f"{k}={v}" for k, v in params.items())
            status, _, body = self.send("GET", f"/api/{name}?{query}", user)
        return status, json.loads(body)

    def run_cli(self, *argv, fails=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        self.assertEqual(code != 0, fails, out.getvalue())
        return out.getvalue()


class Packages(Served):
    URL = "/packages/demo/tool/1.0.0/tool-1.0.0.tar.gz"

    def files(self):
        folder = self.forge.home / "packages"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def publish(self, user="writer", url=None, body=b"built once"):
        return self.send("PUT", url or self.URL, user, body)

    def test_publish_list_and_download(self):
        status, _, body = self.publish()
        self.assertEqual(status, 201, body)
        [package] = self.api("packages", repo="demo")[1]
        self.assertEqual((package["name"], package["version"], package["filename"], package["size"],
                          package["author"]), ("tool", "1.0.0", "tool-1.0.0.tar.gz", 10, "writer"))
        self.assertEqual(package["sha256"], hashlib.sha256(b"built once").hexdigest())
        status, headers, body = self.send("GET", self.URL, "reader")
        self.assertEqual((status, body), (200, b"built once"))
        self.assertIn('attachment; filename="tool-1.0.0.tar.gz"', headers["Content-Disposition"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        _, cookie, _ = self.send("POST", "/api/login", body=json.dumps(
            {"name": "reader", "password": PASSWORD}), headers={"Content-Type": "application/json"})
        session = cookie["Set-Cookie"].split(";")[0]
        status, _, body = self.send("GET", self.URL, headers={"Cookie": session})
        self.assertEqual((status, body), (200, b"built once"))

    def test_a_published_version_never_changes(self):
        self.publish()
        self.assertEqual(self.publish(body=b"something else")[0], 409)
        self.assertEqual(self.send("GET", self.URL, "reader")[2], b"built once")
        self.assertEqual(len(self.files()), 1)

    def test_who_may_do_what(self):
        self.assertEqual(self.publish(user=None)[0], 401)
        self.assertEqual(self.publish(user="reader")[0], 403)
        self.assertEqual(self.publish(user="stranger")[0], 404)
        self.publish()
        self.assertEqual(self.send("GET", self.URL)[0], 401)
        self.assertEqual(self.send("GET", self.URL, "stranger")[0], 404)
        self.assertEqual(self.api("packages", "stranger", repo="demo")[0], 404)
        for user, expected in (("reader", 403), ("writer", 403), ("tester", 200)):
            status, _ = self.api("delete_package", user, repo="demo", name="tool", version="1.0.0")
            self.assertEqual(status, expected, user)
        self.assertEqual((self.files(), self.send("GET", self.URL, "reader")[0]), ([], 404))

    def test_bad_names_and_oversized_files_are_refused_and_leave_nothing(self):
        for url in ("/packages/demo/tool/1.0.0/..", "/packages/demo/../1.0.0/a",
                    "/packages/demo/tool/1.0.0/a%2Fb", "/packages/demo/tool/1.0.0/.hidden",
                    "/packages/demo/tool/1.0.0/x%22y", "/packages/demo/tool/1.0.0"):
            self.assertIn(self.publish(url=url)[0], (400, 404), url)
        self.forge.max_package = 5
        self.assertEqual(self.publish()[0], 413)
        self.assertEqual(self.files(), [])

    def test_an_upload_that_stops_early_is_thrown_away(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as sock:
            sock.sendall(f"PUT {self.URL} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                         f"Authorization: Bearer {self.tokens['writer']}\r\n"
                         "Content-Length: 1000\r\n\r\nonly this".encode())
            sock.shutdown(socket.SHUT_WR)
            self.assertIn(b" 400 ", sock.recv(200))
        self.assertEqual((self.files(), self.api("packages", repo="demo")[1]), ([], []))

    def test_a_new_repository_of_the_same_name_does_not_inherit_packages(self):
        self.publish()
        self.forge._forget("demo")
        self.assertEqual((self.api("packages", repo="demo")[1], self.files()), ([], []))

    def test_command_line(self):
        source = self.root / "lib-2.0.zip"
        source.write_bytes(b"zip bytes")
        self.run_cli("package", "publish", "demo", "lib", "2.0", str(source))
        self.assertIn("lib-2.0.zip", self.run_cli("package", "list", "demo"))
        out = self.root / "copy.zip"
        download = ["package", "download", "demo", "lib", "2.0", "lib-2.0.zip", "-o", str(out)]
        self.run_cli(*download)
        self.assertEqual(out.read_bytes(), b"zip bytes")
        self.run_cli(*download, fails=True)  # never overwrites
        self.run_cli("package", "delete", "demo", "lib", "2.0")
        self.assertEqual(self.files(), [])


class Pages(Served):
    def setUp(self):
        super().setUp()
        git(self.work, "switch", "-q", "main")
        self.commit("index.html", "<h1>home</h1>", "page")
        self.commit("style.css", "h1 {}", "style")
        self.commit("guide/index.html", "guide", "guide")
        self.commit("docs/index.html", "from docs", "docs")
        git(self.work, "push", "-q", "origin", "main")

    def visit(self, path, site="demo", method="GET"):
        return self.send(method, path, host=f"{site}.localhost:{self.port}")

    def enable(self, user="tester", **params):
        return self.api("set_pages", user, repo="demo", enabled=True, **params)

    def test_off_until_a_repository_admin_turns_it_on(self):
        self.assertEqual(self.visit("/")[0], 404)
        self.assertEqual(self.enable("writer")[0], 403)
        status, settings = self.enable()
        self.assertEqual(status, 200, settings)
        self.assertEqual(settings["url"], f"http://demo.localhost:{self.port}/")
        status, headers, body = self.visit("/")
        self.assertEqual((status, body), (200, b"<h1>home</h1>"))
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(self.visit("/style.css")[1]["Content-Type"], "text/css; charset=utf-8")
        status, headers, _ = self.visit("/guide")
        self.assertEqual((status, headers["Location"]), (301, "/guide/"))
        self.assertEqual(self.visit("/guide/")[2], b"guide")
        self.assertEqual(self.visit("/missing")[0], 404)
        self.api("set_pages", repo="demo", enabled=False)
        self.assertEqual(self.visit("/")[0], 404)

    def test_a_site_host_reaches_nothing_but_the_site(self):
        self.enable()
        for path in ("/api/me", "/api/repos", "/demo.git/info/refs?service=git-upload-pack",
                     "/app.js", "/packages/demo/a/1/a", "/.git/config", "/../README.md",
                     "/%2e%2e/%2e%2e/hangar.db", "/guide/..%2findex.html", "/C:%5cwindows"):
            self.assertEqual(self.visit(path)[0], 404, path)
        for method in ("POST", "PUT"):
            self.assertEqual(self.visit("/api/login", method=method)[0], 405, method)
        for host in ("demo.localhost.example:%d", "demo.127.0.0.1:%d", "a.demo.localhost:%d"):
            self.assertEqual(self.send("GET", "/", host=host % self.port)[0], 403, host)

    def test_a_link_in_the_repository_is_not_followed(self):
        blob = git(self.work, "hash-object", "-w", "index.html").strip()
        git(self.work, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.html")
        git(self.work, "commit", "-q", "-m", "a link")
        git(self.work, "push", "-q", "origin", "main")
        self.enable()
        self.assertEqual(self.visit("/link.html")[0], 404)

    def test_a_folder_and_a_custom_missing_page(self):
        self.commit("docs/404.html", "not here", "404")
        git(self.work, "push", "-q", "origin", "main")
        self.enable(folder="docs")
        self.assertEqual(self.visit("/")[2], b"from docs")
        status, _, body = self.visit("/style.css")
        self.assertEqual((status, body), (404, b"not here"))

    def test_the_site_name_is_a_host_name_and_not_shared(self):
        for name in ("my_repo", "My-Repo"):
            self.forge.create_repo(name)
        status, first = self.api("set_pages", repo="my_repo", enabled=True)
        self.assertEqual((status, first["site"]), (200, "my-repo"))
        status, body = self.api("set_pages", repo="My-Repo", enabled=True)
        self.assertEqual(status, 409, body)

    def test_command_line(self):
        self.assertIn("without signing in", self.run_cli("pages", "enable", "demo"))
        self.assertIn("demo.localhost", self.run_cli("pages", "status", "demo"))
        self.assertEqual(self.visit("/")[0], 200)
        self.run_cli("pages", "disable", "demo")
        self.assertEqual(self.visit("/")[0], 404)


if __name__ == "__main__":
    unittest.main()
