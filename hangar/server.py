"""JSON API, git smart HTTP and the static web GUI.

There is no login: the server binds to 127.0.0.1 only. The Host check blocks DNS
rebinding; the JSON content type and Origin checks block cross-site writes.
"""

import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import actions, forge_for, gitio
from .gitio import HangarError
from .local import LocalForge

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
GIT_PATH = re.compile(r"/([A-Za-z0-9._-]+?)(?:\.git)?/(info/refs|git-upload-pack|git-receive-pack)")
SERVICES = ("git-upload-pack", "git-receive-pack")
MAX_API_BODY = 1_000_000

# name: (HTTP method, forge method, accepted parameters)
API = {
    "repos": ("GET", "list_repos", ()),
    "repo": ("GET", "get_repo", ("repo",)),
    "tree": ("GET", "tree", ("repo", "ref", "path")),
    "blob": ("GET", "blob", ("repo", "path", "ref")),
    "log": ("GET", "log", ("repo", "ref", "limit")),
    "commit": ("GET", "commit", ("repo", "sha")),
    "items": ("GET", "list_items", ("repo", "kind", "state")),
    "item": ("GET", "get_item", ("repo", "kind", "number")),
    "create_repo": ("POST", "create_repo", ("name", "description")),
    "create_pr": ("POST", "create_pr", ("repo", "title", "head", "base", "body")),
    "create_issue": ("POST", "create_issue", ("repo", "title", "body", "labels")),
    "comment": ("POST", "comment", ("repo", "kind", "number", "body", "verdict")),
    "set_state": ("POST", "set_state", ("repo", "kind", "number", "state")),
    "merge_pr": ("POST", "merge_pr", ("repo", "number")),
    "ai": ("POST", None, ("repo", "number", "task", "post")),
    "runs": ("GET", "list_runs", ("repo",)),
    "run": ("GET", "get_run", ("repo", "id")),
    "run_workflow": ("POST", "run_workflow", ("repo", "ref", "workflow")),
    "rerun": ("POST", "rerun", ("repo", "id")),
    "stack": ("GET", "stack", ("repo", "ref")),
    "search": ("GET", "search", ("repo", "query", "ref")),
    "compare": ("GET", "compare", ("repo", "base", "head")),
    "releases": ("GET", "list_releases", ("repo",)),
    "create_release": ("POST", "create_release", ("repo", "tag", "title", "notes", "ref")),
}


def pkt_line(text):
    data = text.encode()
    return b"%04x" % (len(data) + 4) + data


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Hangar"

    def log_message(self, format, *args):
        if not self.server.quiet:
            super().log_message(format, *args)

    # Plumbing

    def _send(self, status, body, content_type, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data).encode(), "application/json")

    def _fail(self, status, message):
        self.close_connection = True  # the request body may be unread
        self._json({"error": message}, status)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self._fail(HTTPStatus.FORBIDDEN, "unexpected Host header")
        url = urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        try:
            match = GIT_PATH.fullmatch(url.path)
            if match:
                return self._git(method, match[1], match[2], query)
            if url.path.startswith("/api/"):
                return self._api(method, url.path[5:], query, host)
            if method == "GET" and url.path in STATIC:
                name, content_type = STATIC[url.path]
                return self._send(200, (WEB / name).read_bytes(), content_type)
            self._fail(404, "not found")
        except HangarError as error:
            self._fail(error.status, str(error))
        except (TypeError, ValueError, AttributeError):
            traceback.print_exc()
            self._fail(400, "bad request")
        except ConnectionError:
            self.close_connection = True
        except Exception:
            traceback.print_exc()
            self._fail(500, "internal error; see the server log")

    # JSON API

    def _api(self, method, name, params, host):
        if name not in API or API[name][0] != method:
            return self._fail(404, "no such API method")
        _, attribute, accepted = API[name]
        if method == "POST":
            origin = self.headers.get("Origin")
            if self.headers.get_content_type() != "application/json":
                return self._fail(415, "send application/json")
            if origin and origin != f"http://{host}":
                return self._fail(403, "cross-origin request refused")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_API_BODY:
                return self._fail(413, "body is empty or too large")
            params = json.loads(self.rfile.read(length))
        if not isinstance(params, dict) or set(params) - set(accepted):
            raise HangarError("unknown parameter")
        if "kind" in params and params["kind"] not in ("pr", "issue"):
            raise HangarError("kind must be pr or issue")
        forge = forge_for(params.get("repo"), self.server.local)
        if name == "ai":
            from . import ai
            return self._json(ai.run(forge, **params))
        result = getattr(forge, attribute)(**params)
        if name in ("repo", "create_repo") and "clone_url" not in result:
            result["clone_url"] = f"http://{host}/{result['name']}.git"
        self._json(result)

    # git smart HTTP

    def _git(self, method, repo, action, query):
        directory = self.server.local.path(repo)
        env = dict(os.environ)
        protocol = self.headers.get("Git-Protocol", "")
        if re.fullmatch(r"version=\d", protocol):
            env["GIT_PROTOCOL"] = protocol

        if action == "info/refs":
            service = query.get("service")
            if method != "GET" or service not in SERVICES:
                return self._fail(403, "only the smart HTTP protocol is supported")
            proc = subprocess.run(
                ["git", service[4:], "--stateless-rpc", "--advertise-refs", str(directory)],
                capture_output=True, env=env, check=True)
            head = b"" if protocol == "version=2" else pkt_line(f"# service={service}\n") + b"0000"
            return self._send(200, head + proc.stdout, f"application/x-{service}-advertisement")

        if method != "POST" or self.headers.get_content_type() != f"application/x-{action}-request":
            return self._fail(415, "unexpected git request")
        with tempfile.TemporaryFile() as raw, tempfile.TemporaryFile() as plain:
            self._read_body(raw)
            raw.seek(0)
            request = raw
            if self.headers.get("Content-Encoding") == "gzip":
                with gzip.GzipFile(fileobj=raw) as unzipped:
                    shutil.copyfileobj(unzipped, plain)
                request = plain
            request.seek(0)
            before = gitio.refs(directory) if action == "git-receive-pack" else None
            proc = subprocess.Popen(
                ["git", "-c", "receive.fsckObjects=true", action[4:], "--stateless-rpc",
                 str(directory)],
                stdin=request, stdout=subprocess.PIPE, env=env)
            try:
                self.send_response(200)
                self.send_header("Content-Type", f"application/x-{action}-result")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")  # length unknown: stream, then close
                self.end_headers()
                shutil.copyfileobj(proc.stdout, self.wfile)
            finally:
                proc.stdout.close()
                proc.wait()
                if before is not None:
                    try:  # the reply is already sent, so only log a failure here
                        self.server.local.pushed(repo, before)
                    except Exception:
                        traceback.print_exc()

    def _read_body(self, out):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                if not size:
                    break
                out.write(self.rfile.read(size))
                self.rfile.read(2)
            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                pass
            return
        remaining = int(self.headers.get("Content-Length") or 0)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            out.write(chunk)
            remaining -= len(chunk)


def make_server(port=8470, local=None, quiet=False):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.local = local or LocalForge()
    server.quiet = quiet
    return server


def serve(port=8470):
    with make_server(port) as server:
        stop = threading.Event()
        threading.Thread(target=actions.worker, args=(server.local, stop), daemon=True).start()
        print(f"Hangar is at http://127.0.0.1:{server.server_address[1]}  (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
