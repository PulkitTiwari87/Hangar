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
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from . import actions, flow, forge_for, gitio
from .access import VISIBILITIES, Access
from .auth import SESSION_DAYS, Auth
from .gitio import HangarError
from .local import LocalForge
from .pages import SITE
from .review import protection_options, pushed_refs
from .workspace import Workspaces

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
    "/fx.js": ("fx.js", "text/javascript; charset=utf-8"),
    "/bricolage.woff2": ("bricolage.woff2", "font/woff2"),
    "/instrument.woff2": ("instrument.woff2", "font/woff2"),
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
    "comment": ("POST", "comment", ("repo", "kind", "number", "body", "verdict", "sha"), "read"),
    "line_comment": ("POST", "line_comment",
                     ("repo", "number", "path", "side", "line", "body", "sha"), "read"),
    "protections": ("GET", "protections", ("repo",), "read"),
    "flow": ("GET", "flow", ("repo",), "read"),
    "queue_pr": ("POST", "queue_pr", ("repo", "number", "method", "sha"), "write"),
    "dequeue_pr": ("POST", "dequeue_pr", ("repo", "number"), "write"),
    "protect": ("POST", "protect", ("repo", "branch", "approvals", "checks"), "admin"),
    "unprotect": ("POST", "unprotect", ("repo", "branch"), "admin"),
    "delete_repo": ("POST", None, ("repo", "confirm"), "admin"),
    "rename_repo": ("POST", None, ("repo", "new_name"), "admin"),
    "set_state": ("POST", "set_state", ("repo", "kind", "number", "state"), "write"),
    "merge_pr": ("POST", "merge_pr", ("repo", "number", "sha", "method"), "write"),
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
    "packages": ("GET", "list_packages", ("repo",), "read"),
    "delete_package": ("POST", "delete_package", ("repo", "name", "version"), "admin"),
    "pages_settings": ("GET", "pages_settings", ("repo",), "read"),
    "set_pages": ("POST", "set_pages", ("repo", "enabled", "branch", "folder"), "admin"),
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
# The git workspace: folders on this machine, added from the command line. There is no method
# that adds a folder or takes git arguments. name: (HTTP method, accepted parameters)
WORKSPACE = {
    "ws_list": ("GET", ()),
    "ws_status": ("GET", ("id",)),
    "ws_diff": ("GET", ("id", "path", "staged")),
    "ws_log": ("GET", ("id", "ref")),
    "ws_branches": ("GET", ("id",)),
    "ws_stage": ("POST", ("id", "paths")),
    "ws_unstage": ("POST", ("id", "paths")),
    "ws_commit": ("POST", ("id", "message")),
    "ws_create_branch": ("POST", ("id", "name")),
    "ws_switch": ("POST", ("id", "name")),
    "ws_delete_branch": ("POST", ("id", "name", "force")),
    "ws_fetch": ("POST", ("id",)),
    "ws_pull": ("POST", ("id",)),
    "ws_push": ("POST", ("id", "lease")),
    "ws_stashes": ("GET", ("id",)),
    "ws_stash": ("POST", ("id", "message", "untracked")),
    "ws_stash_apply": ("POST", ("id", "stash", "pop")),
    "ws_stash_drop": ("POST", ("id", "stash")),
    "ws_discard": ("POST", ("id", "paths")),
    "ws_merge": ("POST", ("id", "name")),
    "ws_rebase": ("POST", ("id", "name")),
    "ws_cherry_pick": ("POST", ("id", "commit")),
    "ws_revert": ("POST", ("id", "commit")),
    "ws_reset": ("POST", ("id", "commit", "mode", "head")),
    "ws_finish": ("POST", ("id",)),
    "ws_abort": ("POST", ("id", "head")),
    "ws_conflict": ("GET", ("id", "path")),
    "ws_resolve": ("POST", ("id", "path", "text", "seen")),
    "ws_resolve_with": ("POST", ("id", "path", "side")),
    "ws_backups": ("GET", ("id",)),
    "ws_restore_backup": ("POST", ("id", "backup")),
    "ws_blame": ("GET", ("id", "path", "ref")),
    "ws_reflog": ("GET", ("id",)),
    "ws_tags": ("GET", ("id",)),
    "ws_create_tag": ("POST", ("id", "name", "message", "commit")),
    "ws_delete_tag": ("POST", ("id", "name")),
    "ws_push_tag": ("POST", ("id", "name")),
    "ws_bisect": ("GET", ("id",)),
    "ws_bisect_start": ("POST", ("id", "bad", "good")),
    "ws_bisect_mark": ("POST", ("id", "mark")),
    "ws_bisect_reset": ("POST", ("id",)),
    "ws_worktrees": ("GET", ("id",)),
    "ws_submodules": ("GET", ("id",)),
    "ws_console": ("POST", ("id", "command")),  # read-only commands from a fixed table
    "ws_ai_preview": ("POST", ("id", "task", "path", "question")),
    "ws_ai": ("POST", ("id", "task", "path", "question", "seen")),
}
COOKIE = "hangar_session"
MAX_PUSH_MB = 500  # HANGAR_MAX_PUSH_MB
PACKAGE_PATH = re.compile(r"/packages/([^/]+)/([^/]+)/([^/]+)/([^/]+)")
# Hangar writes these itself. The wiki is neither offered nor accepted over git; pull request
# refs can be fetched (to try a change before merging it) but not pushed.
HIDDEN_REFS = ("-c", "transfer.hideRefs=refs/wiki", "-c", "receive.hideRefs=refs/pull")


def pkt_line(text):
    data = text.encode()
    return b"%04x" % (len(data) + 4) + data


class Upload:
    """A request body of a known length."""

    def __init__(self, stream, length):
        self.stream, self.left = stream, length

    def read(self, size):
        chunk = self.stream.read(min(size, self.left))
        self.left -= len(chunk)
        return chunk

    def drain(self, limit=1024 * 1024):
        """Take in what was sent before refusing it, or the client may see only a reset."""
        while limit > 0:
            chunk = self.read(65536)
            if not chunk:
                break
            limit -= len(chunk)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Hangar"
    timeout = 120  # seconds a connection may sit idle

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

    def do_PUT(self):
        self._handle("PUT")

    def _framed(self, method, path):
        """Whether a request's end is unmistakable. A proxy reuses connections, so bytes left
        unread here would be taken for the next person's request."""
        lengths = self.headers.get_all("Content-Length", [])
        codings = self.headers.get_all("Transfer-Encoding", [])
        if self.headers.defects or len(lengths) > 1 or len(codings) > 1 or lengths and codings:
            return False
        if lengths and not re.fullmatch(r"[0-9]{1,15}", lengths[0].strip()):
            return False
        if method == "GET":  # no body is ever read
            return not codings and not (lengths and int(lengths[0]))
        return not codings or (method == "POST" and codings[0].strip().lower() == "chunked"
                               and bool(GIT_PATH.fullmatch(path)))

    def _handle(self, method):
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        url = urlsplit(self.path)
        if not self._framed(method, url.path):
            return self._fail(400, "it is not clear where this request ends")
        query = dict(parse_qsl(url.query))
        # A published site has a host name of its own, and that name serves nothing else.
        suffix = f".{self.server.pages_host}" if self.server.pages_host else None
        named = host.lower()
        site = named.removesuffix(suffix) if suffix and named.endswith(suffix) else ""
        own = ((self.server.netloc,) if self.server.public
               else (f"127.0.0.1:{port}", f"localhost:{port}"))
        if not SITE.fullmatch(site) and named not in own:
            return self._fail(HTTPStatus.FORBIDDEN, "unexpected Host header")
        try:
            if SITE.fullmatch(site):
                return self._page(method, site, unquote(url.path))
            match = PACKAGE_PATH.fullmatch(url.path)
            if match and method in ("GET", "PUT"):
                return self._package(method, *match.groups())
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
        except (ConnectionError, TimeoutError):  # perhaps half way through a reply
            self.close_connection = True
        except Exception:
            traceback.print_exc()
            self._fail(500, "internal error; see the server log")

    # Pages and packages

    def _page(self, method, site, path):
        if method != "GET":
            return self._fail(405, "a published site is read only")
        found = self.server.local.page(site, path)
        headers, body, status = [], b"not found", 404
        content_type = "text/plain; charset=utf-8"
        if found and found[0] == "redirect":
            status, body, headers = 301, b"", [("Location", quote(found[1]))]
        elif found:
            status, content_type, body = found
        self.send_response(status)
        for key, value in [("Content-Type", content_type), ("Content-Length", str(len(body))),
                           ("Cache-Control", "no-cache"), ("X-Content-Type-Options", "nosniff"),
                           ("Referrer-Policy", "no-referrer"), *headers]:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _package(self, method, repo, name, version, filename):
        upload = None
        if method == "PUT":
            length = self.headers.get("Content-Length", "")
            if not length.isdigit():
                return self._fail(411, "send a Content-Length")
            upload = Upload(self.rfile, int(length))
        header = self.headers.get("Authorization", "")
        if header.lower().startswith("basic "):
            user = self._git_user()  # `curl -u name:token`
        elif header or method == "GET":  # a browser may download with its session, not upload
            user = self._api_user()
        else:
            user = None
        try:
            if not user:
                if upload:
                    upload.drain()
                return self._fail(401, "use an access token",
                                  [("WWW-Authenticate", 'Basic realm="Hangar"')])
            self.server.access.require(user, repo, "write" if upload else "read")
            if upload:
                return self._json(self.server.local.publish_package(
                    repo, name, version, filename, upload, upload.left, user["name"]), 201)
        except HangarError:
            if upload:
                upload.drain()
            raise
        file, size, sha256 = self.server.local.package_file(repo, name, version, filename)
        with file.open("rb") as source:
            self.send_response(200)
            for key, value in [("Content-Type", "application/octet-stream"),
                               ("Content-Length", str(size)), ("X-Checksum-SHA256", sha256),
                               ("Content-Disposition", f'attachment; filename="{filename}"'),
                               ("X-Content-Type-Options", "nosniff"), ("Cache-Control", "no-store")]:
                self.send_header(key, value)
            self.end_headers()
            shutil.copyfileobj(source, self.wfile)

    def _site_url(self, site):
        if not self.server.pages_host:  # a public address without a domain for Pages
            return None
        return f"{self.server.pages_scheme}://{site}.{self.server.pages_host}/"

    def _origin(self, host):
        """The address people reach this server by."""
        return self.server.public or f"http://{host}"

    def _client(self):
        """Who is connecting. Behind a public address the proxy on this machine says who: the
        last entry it added, since anything before that came from the client."""
        if self.server.public and self.client_address[0] in ("127.0.0.1", "::1"):
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            if forwarded:
                return forwarded
        return self.client_address[0]

    # JSON API

    def _api(self, method, name, params, host):
        if name in ACCOUNT:
            expected, accepted = ACCOUNT[name]
        elif name in API:
            expected, attribute, accepted, level = API[name]
        elif name in WORKSPACE:
            expected, accepted = WORKSPACE[name]
        else:
            expected = None
        if expected != method:
            return self._fail(404, "no such API method")
        if method == "POST":
            origin = self.headers.get("Origin")
            if self.headers.get_content_type() != "application/json":
                return self._fail(415, "send application/json")
            if origin and origin != self._origin(host):
                return self._fail(403, "cross-origin request refused")
        # Authenticate before reading the body: strangers get nothing from us.
        user = None if name == "login" else self._api_user()
        if name != "login" and not user:
            return self._fail(401, "log in first")
        if name in WORKSPACE:  # your own files: only for you, only from the signed-in page
            if self.server.public:  # behind a proxy every visitor looks local
                return self._fail(403, "the workspace is off while Hangar has a public address")
            if self.headers.get("Authorization"):
                return self._fail(403, "the workspace is used from the signed-in page, not with a token")
            if method == "POST" and self.headers.get("Origin") != self._origin(host):
                return self._fail(403, "cross-origin request refused")
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_API_BODY:
                return self._fail(413, "body is empty or too large")
            params = json.loads(self.rfile.read(length))
        if not isinstance(params, dict) or set(params) - set(accepted):
            raise HangarError("unknown parameter")
        if name in ACCOUNT:
            return self._account(name, user, params)
        if name in WORKSPACE:
            return self._json(self._workspace(name, user, params))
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
        if name in ("pages_settings", "set_pages"):
            result["url"] = self._site_url(result["site"])
        if name in ("repo", "create_repo", "fork"):
            result.pop("path", None)  # a folder on the server
            if hosted:
                access.annotate(user, [result])
            if "clone_url" not in result:
                result["clone_url"] = f"{self._origin(host)}/{result['name']}.git"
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
        if name in ("delete_repo", "rename_repo"):
            # As with moving it: an admin collaborator manages a repository but cannot take it.
            if not user["admin"] and not access.owns(user, repo):
                raise HangarError("only an owner can delete or rename a repository", 403)
            forge = self.server.local
            if name == "delete_repo":
                forge.delete_repo(repo, params.get("confirm"))  # where it went stays on the server
                return {}
            return {"name": forge.rename_repo(repo, params.get("new_name"))["name"]}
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

    def _workspace(self, name, user, params):
        workspaces = self.server.workspaces
        if name == "ws_list":
            summaries = []
            for entry in workspaces.list(user["id"]):
                try:
                    status = workspaces.folder(entry["id"], user["id"]).status()
                    entry["branch"] = status["branch"]
                    entry["changes"] = sum(len(status[k]) for k in
                                           ("staged", "unstaged", "untracked", "conflicts"))
                except HangarError as error:
                    entry["error"] = str(error)
                summaries.append(entry)
            return summaries
        folder = workspaces.folder(params.pop("id", None), user["id"])
        if name.startswith("ws_ai"):  # it spends money and sends code away
            if not user["admin"]:
                raise HangarError("only an administrator can use the AI help", 403)
            from . import assist
            return (assist.gather if name == "ws_ai_preview" else assist.suggest)(folder, **params)
        if name == "ws_console":
            from . import console
            return console.run(folder, params.get("command"))
        if "staged" in params:
            params["staged"] = params["staged"] == "1"
        return getattr(folder, name.removeprefix("ws_"))(**params)

    def _account(self, name, user, params):
        auth = self.server.auth
        cookie = f"{COOKIE}=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d"
        if str(self.server.public).startswith("https:"):
            cookie += "; Secure"
        offers = {"workspace": not self.server.public}
        if name == "login":
            account, session = auth.login(params.get("name"), params.get("password"),
                                          self._client())
            return self._json({**account, **offers},
                              extra=[("Set-Cookie", cookie % (session, SESSION_DAYS * 86400))])
        if name == "logout":
            auth.logout(self._session_cookie())
            return self._json({}, extra=[("Set-Cookie", cookie % ("", 0))])
        if name == "me":
            return self._json({**user, **offers})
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
        limit = self.server.max_push
        too_large = HangarError(f"the request is larger than {limit // 1048576} MB", 413)
        with tempfile.TemporaryFile() as raw, tempfile.TemporaryFile() as plain:
            self._read_body(raw, limit, too_large)
            raw.seek(0)
            request = raw
            if self.headers.get("Content-Encoding") == "gzip":
                size = 0
                with gzip.GzipFile(fileobj=raw) as unzipped:
                    for chunk in iter(lambda: unzipped.read(65536), b""):
                        size += len(chunk)
                        if size > limit:  # a few bytes can unpack into very many
                            raise too_large
                        plain.write(chunk)
                request = plain
            request.seek(0)
            protect = []
            before = None
            if action == "git-receive-pack":
                before = gitio.refs(directory)
                rules = self.server.local.protections(repo)
                if rules:  # added here only: hiding the branch earlier would resend its history
                    protect = protection_options(rules, pushed_refs(request))
                    request.seek(0)
                    # Python may have only moved within its own buffer; git reads the file itself.
                    os.lseek(request.fileno(), 0, os.SEEK_SET)
            proc = subprocess.Popen(
                ["git", "-c", "receive.fsckObjects=true", "-c", f"receive.maxInputSize={limit}",
                 *HIDDEN_REFS, *protect, action[4:], "--stateless-rpc", str(directory)],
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

    def _read_body(self, out, limit, too_large):
        total = 0

        def take(size):
            nonlocal total
            total += size
            if size < 0 or total > limit:
                raise too_large
            while size > 0:
                chunk = self.rfile.read(min(size, 65536))
                if not chunk:
                    break
                out.write(chunk)
                size -= len(chunk)

        if self.headers.get("Transfer-Encoding", "").strip().lower() != "chunked":
            return take(int(self.headers.get("Content-Length") or 0))
        while True:
            size = int(self.rfile.readline(100).split(b";")[0], 16)
            if not size:
                break
            take(size)
            self.rfile.read(2)
        while self.rfile.readline(1000) not in (b"\r\n", b"\n", b""):
            pass


def public_address(url, what):
    """(scheme, host[:port], host) of an address people will reach Hangar or its Pages by."""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.path.strip("/")
            or parts.query or parts.fragment or "@" in parts.netloc):
        raise HangarError(f"{what} must look like https://host or https://host:port")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1"):
        raise HangarError(f"{what} must use https: passwords and tokens would travel in the clear")
    return parts.scheme, parts.netloc.lower(), parts.hostname


def make_server(port=8470, local=None, quiet=False, url=None, pages_url=None):
    """Always listens on this machine only; `url` is the address a proxy in front answers to."""
    app = public_address(url, "the address") if url else None
    pages = public_address(pages_url, "the Pages address") if pages_url else None
    if pages:
        if not app:
            raise HangarError("a Pages address needs a public address for Hangar as well")
        ours, theirs = app[2], pages[2]
        # A shared domain would let a published page reach Hangar's cookies.
        if ours == theirs or ours.endswith("." + theirs) or theirs.endswith("." + ours):
            raise HangarError("Pages needs a domain of its own, apart from Hangar's")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.local = local or LocalForge()
    server.auth = Auth(server.local)
    server.access = Access(server.auth)
    server.workspaces = Workspaces(server.auth)
    server.public = f"{app[0]}://{app[1]}" if app else None
    server.netloc = app[1] if app else None
    if app:
        server.pages_scheme, server.pages_host = (pages[0], pages[1]) if pages else (None, None)
    else:
        server.pages_scheme, server.pages_host = "http", f"localhost:{server.server_address[1]}"
    server.max_push = int(os.environ.get("HANGAR_MAX_PUSH_MB") or MAX_PUSH_MB) * 1048576
    server.quiet = quiet
    return server


def may_land(server):
    """Whether whoever queued a pull request may still merge it."""
    def allowed(name, repo):
        try:
            with server.local._db() as db:
                user = server.auth._user(db, name)
            server.access.require(user, repo, "write")
        except HangarError:
            return False
        return True
    return allowed


def serve(port=8470, url=None, pages_url=None, jobs=1):
    """`jobs` is how many Actions runs may go on at once."""
    with make_server(port, url=url, pages_url=pages_url) as server:
        stop = threading.Event()
        actions.recover(server.local)
        for _ in range(jobs):
            threading.Thread(target=actions.worker, args=(server.local, stop), daemon=True).start()
        threading.Thread(target=flow.lander, args=(server.local, stop, may_land(server)),
                         daemon=True).start()
        local = f"http://127.0.0.1:{server.server_address[1]}"
        print(f"Hangar is at {server.public or local}  (Ctrl+C to stop)")
        if server.public:
            print(f"Listening on {local}: put a proxy with TLS in front that keeps the Host header "
                  "and adds X-Forwarded-For. The workspace is off.")
        if not server.auth.has_users():
            print("No accounts yet, so nobody can log in. Create one: "
                  "python -m hangar user add NAME --admin")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
