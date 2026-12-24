"""JSON API, git smart HTTP and the static web GUI.

Every API call and git request needs an account: a session cookie or a token. The server binds
to 127.0.0.1 only. The Host check blocks DNS rebinding; the JSON content type and Origin checks
block cross-site writes.
"""

import base64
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
from .access import VISIBILITIES, Access
from .auth import SESSION_DAYS, Auth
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

# name: (HTTP method, forge method or None, accepted parameters, role needed on the repository)
# "any" means any account; those methods check what they need themselves.
API = {
    "repos": ("GET", "list_repos", (), "any"),
    "repo": ("GET", "get_repo", ("repo",), "read"),
    "tree": ("GET", "tree", ("repo", "ref", "path"), "read"),
    "blob": ("GET", "blob", ("repo", "path", "ref"), "read"),
    "log": ("GET", "log", ("repo", "ref", "limit"), "read"),
    "commit": ("GET", "commit", ("repo", "sha"), "read"),
    "items": ("GET", "list_items", ("repo", "kind", "state"), "read"),
    "item": ("GET", "get_item", ("repo", "kind", "number"), "read"),
    "create_repo": ("POST", "create_repo", ("name", "description", "owner", "visibility"), "any"),
    "create_pr": ("POST", "create_pr", ("repo", "title", "head", "base", "body"), "write"),
    "create_issue": ("POST", "create_issue", ("repo", "title", "body", "labels"), "read"),
    "comment": ("POST", "comment", ("repo", "kind", "number", "body", "verdict"), "read"),
    "set_state": ("POST", "set_state", ("repo", "kind", "number", "state"), "write"),
    "merge_pr": ("POST", "merge_pr", ("repo", "number", "sha"), "write"),
    # Also needs write on the fork: see _api.
    "create_fork_pr": ("POST", "create_fork_pr",
                       ("repo", "title", "head_repo", "head", "base", "body"), "read"),
    "fork": ("POST", "fork_repo", ("repo", "name", "owner"), "read"),
    "forks": ("GET", "forks", ("repo",), "read"),
    "pages": ("GET", "list_pages", ("repo",), "read"),
    "page": ("GET", "get_page", ("repo", "page", "revision"), "read"),
    "save_page": ("POST", "save_page", ("repo", "page", "body", "base"), "write"),
    "delete_page": ("POST", "delete_page", ("repo", "page"), "write"),
    "ai": ("POST", None, ("repo", "number", "task", "post"), "read"),
    "runs": ("GET", "list_runs", ("repo",), "read"),
    "run": ("GET", "get_run", ("repo", "id"), "read"),
    "run_workflow": ("POST", "run_workflow", ("repo", "ref", "workflow"), "write"),
    "rerun": ("POST", "rerun", ("repo", "id"), "write"),
    "stack": ("GET", "stack", ("repo", "ref"), "read"),
    "search": ("GET", "search", ("repo", "query", "ref"), "read"),
    "compare": ("GET", "compare", ("repo", "base", "head"), "read"),
    "releases": ("GET", "list_releases", ("repo",), "read"),
    "create_release": ("POST", "create_release", ("repo", "tag", "title", "notes", "ref"), "write"),
    "star": ("POST", None, ("repo",), "read"),
    "unstar": ("POST", None, ("repo",), "read"),
    "access": ("GET", None, ("repo",), "admin"),
    "set_visibility": ("POST", None, ("repo", "visibility"), "admin"),
    "set_owner": ("POST", None, ("repo", "owner"), "admin"),
    "grant": ("POST", None, ("repo", "user", "role"), "admin"),
    "revoke": ("POST", None, ("repo", "user"), "admin"),
    "projects": ("GET", "list_projects", ("repo",), "read"),
    "project": ("GET", "get_project", ("repo", "id"), "read"),
    "create_project": ("POST", "create_project", ("repo", "title"), "write"),
    "delete_project": ("POST", "delete_project", ("repo", "id"), "write"),
    "add_card": ("POST", "add_card", ("repo", "id", "number", "note", "column"), "write"),
    "move_card": ("POST", "move_card", ("repo", "id", "card", "column"), "write"),
    "remove_card": ("POST", "remove_card", ("repo", "id", "card"), "write"),
}

# The caller's own account: name: (HTTP method, accepted parameters)
ACCOUNT = {
    "login": ("POST", ("name", "password")),
    "logout": ("POST", ()),
    "me": ("GET", ()),
    "tokens": ("GET", ()),
    "create_token": ("POST", ("name",)),
    "revoke_token": ("POST", ("id",)),
    "orgs": ("GET", ()),
    "org": ("GET", ("name",)),
    "create_org": ("POST", ("name",)),
    "set_member": ("POST", ("org", "user", "role")),
    "remove_member": ("POST", ("org", "user")),
}
COOKIE = "hangar_session"
# Hangar writes these itself. The wiki is neither offered nor accepted over git; pull request
# refs can be fetched (to try a change before merging it) but not pushed.
HIDDEN_REFS = ("-c", "transfer.hideRefs=refs/wiki", "-c", "receive.hideRefs=refs/pull")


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
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=200, extra=()):
        self._send(status, json.dumps(data).encode(), "application/json", extra)

    def _fail(self, status, message, extra=()):
        self.close_connection = True  # the request body may be unread
        self._json({"error": message}, status, extra)

    # Who is asking

    def _session_cookie(self):
        # Read by hand: cookies are shared by every program on localhost, and one that
        # SimpleCookie dislikes would make it drop ours too.
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == COOKIE:
                return value
        return ""

    def _api_user(self):
        header = self.headers.get("Authorization")
        if header:
            scheme, _, token = header.partition(" ")
            return self.server.auth.user_for_token(token.strip()) if scheme.lower() == "bearer" else None
        return self.server.auth.user_for_session(self._session_cookie())

    def _git_user(self):
        """git sends Basic auth. The password must be an access token, never the login password."""
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            password = base64.b64decode(value, validate=True).decode().partition(":")[2]
        except ValueError:
            return None
        return self.server.auth.user_for_token(password)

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
        if name in ACCOUNT:
            expected, accepted = ACCOUNT[name]
        elif name in API:
            expected, attribute, accepted, level = API[name]
        else:
            expected = None
        if expected != method:
            return self._fail(404, "no such API method")
        if method == "POST":
            origin = self.headers.get("Origin")
            if self.headers.get_content_type() != "application/json":
                return self._fail(415, "send application/json")
            if origin and origin != f"http://{host}":
                return self._fail(403, "cross-origin request refused")
        # Authenticate before reading the body: strangers get nothing from us.
        user = None if name == "login" else self._api_user()
        if name != "login" and not user:
            return self._fail(401, "log in first")
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_API_BODY:
                return self._fail(413, "body is empty or too large")
            params = json.loads(self.rfile.read(length))
        if not isinstance(params, dict) or set(params) - set(accepted):
            raise HangarError("unknown parameter")
        if name in ACCOUNT:
            return self._account(name, user, params)
        if "kind" in params and params["kind"] not in ("pr", "issue"):
            raise HangarError("kind must be pr or issue")
        forge = forge_for(params.get("repo"), self.server.local.as_user(user["name"]))
        # GitHub and Claude are reached with the server owner's own credentials.
        if not user["admin"] and (name == "ai" or not isinstance(forge, LocalForge)):
            return self._fail(403, "only an administrator can use GitHub and AI features")
        hosted = isinstance(forge, LocalForge)
        if not hosted and name != "ai" and not (attribute and hasattr(forge, attribute)):
            raise HangarError("this works for hosted repositories only")
        access = self.server.access
        if hosted and level != "any":
            access.require(user, params.get("repo"), level)
            if name == "comment" and params.get("verdict"):
                access.require(user, params.get("repo"), "write")
            if name == "create_fork_pr":  # the branch offered must be the caller's to offer
                access.require(user, params.get("head_repo"), "write")
        if name == "ai":
            from . import ai
            return self._json(ai.run(forge, **params))
        if attribute is None:
            return self._json(self._manage(name, user, params))
        if name == "repos":
            return self._json(access.annotate(user, forge.list_repos(access.readable(user))))
        if name == "forks":
            names, readable = set(forge.forks(**params)), access.readable(user)
            if readable is not None:
                names &= readable
            return self._json(access.annotate(user, forge.list_repos(names)))
        if name == "create_repo":
            result = self._create_repo(forge, user, params)
        elif name == "fork":
            result = self._fork(forge, user, params)
        else:
            result = getattr(forge, attribute)(**params)
        if name in ("repo", "create_repo", "fork"):
            result.pop("path", None)  # a folder on the server
            if hosted:
                access.annotate(user, [result])
            if "clone_url" not in result:
                result["clone_url"] = f"http://{host}/{result['name']}.git"
        self._json(result)

    def _create_repo(self, forge, user, params):
        access = self.server.access
        owner = params.pop("owner", None) or user["name"]
        visibility = params.pop("visibility", None) or "private"
        if not isinstance(owner, str) or not access.can_create_under(user, owner):
            raise HangarError("you can create repositories for yourself and organisations you own", 403)
        if visibility not in VISIBILITIES:
            raise HangarError("visibility is private or internal")
        access.check_owner(owner)
        result = forge.create_repo(**params)
        access.set_owner(result["name"], owner)
        access.set_visibility(result["name"], visibility)
        return result

    def _fork(self, forge, user, params):
        """A copy owned by the caller, or by an organisation they own. It starts private."""
        access = self.server.access
        owner = params.get("owner") or user["name"]
        if not isinstance(owner, str) or not access.can_create_under(user, owner):
            raise HangarError("you can fork to yourself or an organisation you own", 403)
        access.check_owner(owner)
        name = params.get("name") or f"{params.get('repo')}-{owner}"
        result = forge.fork_repo(params.get("repo"), name)
        access.set_owner(result["name"], owner)
        return result

    def _manage(self, name, user, params):
        """Stars, and a repository's owner, visibility and collaborators."""
        access = self.server.access
        repo = params.pop("repo")
        if name in ("star", "unstar"):
            access.star(user, repo, name == "star")
            return {}
        if name == "access":
            return access.describe(repo)
        if name == "set_owner":
            # A collaborator with the admin role manages a repository but cannot take it.
            if not user["admin"] and not access.owns(user, repo):
                raise HangarError("only an owner can move a repository", 403)
            owner = params.get("owner")
            if not isinstance(owner, str):
                raise HangarError("owner is required")
            if not access.can_create_under(user, owner):
                raise HangarError("you can move it to yourself or an organisation you own", 403)
            return access.set_owner(repo, owner)
        return getattr(access, name)(repo, **params)

    def _account(self, name, user, params):
        auth = self.server.auth
        cookie = f"{COOKIE}=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d"
        if name == "login":
            account, session = auth.login(params.get("name"), params.get("password"),
                                          self.client_address[0])
            return self._json(account, extra=[("Set-Cookie", cookie % (session, SESSION_DAYS * 86400))])
        if name == "logout":
            auth.logout(self._session_cookie())
            return self._json({}, extra=[("Set-Cookie", cookie % ("", 0))])
        if name == "me":
            return self._json(user)
        if name == "tokens":
            return self._json(auth.list_tokens(user["name"]))
        if name == "create_token":
            if self.headers.get("Authorization"):  # revoking a leaked token must end its access
                return self._fail(403, "sign in with your password to create a token")
            return self._json({"token": auth.create_token(user["name"], params.get("name"))})
        if name == "revoke_token":
            auth.revoke_token(user["name"], params.get("id"))
            return self._json(auth.list_tokens(user["name"]))
        self._json(self._organisation(name, user, params))

    def _organisation(self, name, user, params):
        auth = self.server.auth
        if name == "orgs":
            return auth.list_orgs(user)
        if name == "create_org":
            auth.create_org(params.get("name"), user["name"])
            return auth.org(params.get("name"))
        org = params.get("name" if name == "org" else "org")
        role = auth.org_role(org, user["id"])
        if not role and not user["admin"]:  # outsiders cannot tell it exists
            raise HangarError(f"no such organisation: {org}", 404)
        if name == "org":
            return auth.org(org)
        leaving = name == "remove_member" and str(params.get("user")).lower() == user["name"].lower()
        if role != "owner" and not user["admin"] and not leaving:
            raise HangarError("only an owner manages members", 403)
        if name == "set_member":
            auth.set_member(org, params.get("user"), params.get("role"))
        else:
            auth.remove_member(org, params.get("user"))
        return {} if leaving else auth.org(org)

    # git smart HTTP

    def _git(self, method, repo, action, query):
        # Before the repository is looked up, so strangers cannot learn which names exist.
        user = self._git_user()
        if not user:
            return self._fail(401, "use an access token as the password",
                              [("WWW-Authenticate", 'Basic realm="Hangar"')])
        # Checked on the advertisement and again on the transfer itself.
        pushing = "git-receive-pack" in (action, query.get("service"))
        self.server.access.require(user, repo, "write" if pushing else "read")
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
                ["git", *HIDDEN_REFS, service[4:], "--stateless-rpc", "--advertise-refs",
                 str(directory)], capture_output=True, env=env, check=True)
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
                ["git", "-c", "receive.fsckObjects=true", *HIDDEN_REFS, action[4:], "--stateless-rpc",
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
    server.auth = Auth(server.local)
    server.access = Access(server.auth)
    server.quiet = quiet
    return server


def serve(port=8470):
    with make_server(port) as server:
        stop = threading.Event()
        threading.Thread(target=actions.worker, args=(server.local, stop), daemon=True).start()
        print(f"Hangar is at http://127.0.0.1:{server.server_address[1]}  (Ctrl+C to stop)")
        if not server.auth.has_users():
            print("No accounts yet, so nobody can log in. Create one: "
                  "python -m hangar user add NAME --admin")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
