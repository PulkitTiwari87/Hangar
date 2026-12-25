"""The GitHub backend: the same operations as LocalForge, over the REST API."""

import base64
import functools
import json
import os
import re
import ssl
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from . import gitio, stack
from .gitio import HangarError

API = "https://api.github.com"
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_DIFF = "application/vnd.github.diff"
_VERDICT_EVENTS = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES"}
_REVIEW_STATES = {"APPROVED": "approve", "CHANGES_REQUESTED": "request_changes"}


def _summary(data):
    return {"name": data["full_name"], "description": data.get("description") or "",
            "default_branch": data["default_branch"], "updated": data.get("pushed_at")}


def _item(data, kind):
    merged = bool(data.get("merged_at"))
    return {
        "number": data["number"], "kind": kind, "title": data["title"],
        "body": data.get("body") or "", "state": "merged" if merged else data["state"],
        "head": data["head"]["ref"] if kind == "pr" else None,
        "base": data["base"]["ref"] if kind == "pr" else None,
        "labels": [label["name"] for label in data.get("labels", [])],
        "author": (data.get("user") or {}).get("login", "unknown"),
        "created": data["created_at"],
        "merge_sha": data.get("merge_commit_sha") if merged else None,
    }


def _comment(data, verdict=None):
    return {"author": (data.get("user") or {}).get("login", "unknown"),
            "body": data.get("body") or "", "verdict": verdict,
            "created": data.get("created_at") or data.get("submitted_at") or ""}


def tls_context():
    """Full verification, plus Python 3.13's default of letting a certificate that is
    already in the system trust store end the chain. Older Pythons otherwise reject
    GitHub on Windows stores that hold a cross-signed copy of a root."""
    context = ssl.create_default_context()
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def _run(data):
    return {"id": data["id"], "workflow": data.get("name") or "workflow", "event": data["event"],
            "branch": data.get("head_branch") or "", "sha": data["head_sha"],
            "status": data.get("conclusion") or data.get("status"), "created": data["created_at"]}


class GitHubForge:
    def __init__(self, token=None, opener=None):
        self.token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self.opener = opener or functools.partial(urllib.request.urlopen, context=tls_context())

    def _call(self, path, method="GET", data=None, query=None,
              accept="application/vnd.github+json", raw=False):
        if method != "GET" and not self.token:
            raise HangarError("set GITHUB_TOKEN to change things on GitHub", 401)
        url = API + path
        if query:
            url += "?" + urlencode({k: v for k, v in query.items() if v is not None})
        request = urllib.request.Request(
            url, method=method, data=None if data is None else json.dumps(data).encode(),
            headers={"Accept": accept, "User-Agent": "hangar",
                     "X-GitHub-Api-Version": "2022-11-28"})
        if self.token:
            # Unredirected: the token is never forwarded if GitHub redirects elsewhere.
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            try:
                message = json.load(error).get("message") or error.reason
            except (ValueError, AttributeError):
                message = error.reason
            status = error.code if error.code in (401, 403, 404, 405, 409, 422, 429) else 502
            raise HangarError(f"GitHub: {message}", status) from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise HangarError(f"cannot reach GitHub: {getattr(error, 'reason', error)}", 502) from None
        if accept == _DIFF:
            return gitio.clip(body.decode("utf-8", "replace"))
        if raw:
            return body.decode("utf-8", "replace")
        return json.loads(body) if body else None  # dispatch and re-run reply with nothing

    def _repo(self, repo):
        if (not isinstance(repo, str) or not _REPO.fullmatch(repo)
                or {".", ".."} & set(repo.split("/"))):
            raise HangarError(f"invalid GitHub repository: {repo!r}")
        return "/repos/" + repo

    # Repositories

    def list_repos(self):
        data = self._call("/user/repos", query={"sort": "pushed", "per_page": 100})
        return [_summary(r) for r in data]

    def create_repo(self, name, description=""):
        raise HangarError("creating GitHub repositories is not supported; use github.com")

    def get_repo(self, repo):
        path = self._repo(repo)
        data = self._call(path)
        names = [b["name"] for b in self._call(path + "/branches", query={"per_page": 100})]
        return {**_summary(data), "branches": names, "clone_url": data["clone_url"]}

    # Code

    def _contents(self, repo, path, ref):
        path = gitio.check_path(path)
        query = {"ref": gitio.check_ref(ref)} if ref else None
        return self._call(f"{self._repo(repo)}/contents/{quote(path)}", query=query)

    def tree(self, repo, ref=None, path=""):
        data = self._contents(repo, path, ref)
        if not isinstance(data, list):
            raise HangarError(f"no such directory: {path}", 404)
        entries = [{"name": e["name"], "type": "dir" if e["type"] == "dir" else "file",
                    "size": None if e["type"] == "dir" else e["size"]} for e in data]
        return sorted(entries, key=lambda e: (e["type"] != "dir", e["name"].lower()))

    def blob(self, repo, path, ref=None):
        data = self._contents(repo, path, ref)
        if isinstance(data, list) or data.get("type") != "file":
            raise HangarError(f"no such file: {path}", 404)
        raw = base64.b64decode(data["content"]) if data.get("encoding") == "base64" else None
        binary = raw is not None and b"\0" in raw[:8000]
        return {"path": data["path"], "size": data["size"], "binary": binary,
                "too_large": raw is None,
                "text": None if raw is None or binary else raw.decode("utf-8", "replace")}

    def _commit_meta(self, data):
        commit = data["commit"]
        return {"sha": data["sha"], "author": commit["author"]["name"],
                "date": commit["author"]["date"],
                "subject": (commit["message"].splitlines() or [""])[0]}

    def log(self, repo, ref=None, limit=30):
        query = {"per_page": max(1, min(int(limit), 100)),
                 "sha": gitio.check_ref(ref) if ref else None}
        return [self._commit_meta(c) for c in self._call(self._repo(repo) + "/commits", query=query)]

    def commit(self, repo, sha):
        path = f"{self._repo(repo)}/commits/{quote(gitio.check_ref(sha), safe='')}"
        meta = self._commit_meta(self._call(path))
        meta["diff"] = self._call(path, accept=_DIFF)
        return meta

    # Pull requests and issues (one page of 100)

    def list_items(self, repo, kind, state="open"):
        if kind == "pr":
            query = {"state": "closed" if state == "merged" else state, "per_page": 100}
            items = [_item(d, "pr") for d in self._call(self._repo(repo) + "/pulls", query=query)]
        else:
            query = {"state": state, "per_page": 100}
            data = self._call(self._repo(repo) + "/issues", query=query)
            items = [_item(d, "issue") for d in data if "pull_request" not in d]
        return [i for i in items if state in ("all", i["state"])]

    def get_item(self, repo, kind, number):
        path, number = self._repo(repo), int(number)
        data = self._call(f"{path}/{'pulls' if kind == 'pr' else 'issues'}/{number}")
        if kind == "issue" and "pull_request" in data:
            raise HangarError(f"#{number} is a pull request", 404)
        item = _item(data, kind)
        if kind == "pr":
            item["head_sha"] = data["head"].get("sha")
        page = {"per_page": 100}
        comments = [_comment(c) for c in
                    self._call(f"{path}/issues/{number}/comments", query=page)]
        if kind == "pr":
            for review in self._call(f"{path}/pulls/{number}/reviews", query=page):
                verdict = _REVIEW_STATES.get(review.get("state"))
                if verdict or review.get("body"):
                    comments.append(_comment(review, verdict))
            item["diff"] = self._call(f"{path}/pulls/{number}", accept=_DIFF)
            latest = {}
            for run in self.list_runs(repo, sha=data["head"]["sha"]) if "sha" in data["head"] else []:
                latest.setdefault((run["workflow"], run["event"]), run)
            item["checks"] = list(latest.values())
        item["comments"] = sorted(comments, key=lambda c: c["created"])
        return item

    def create_pr(self, repo, title, head, base=None, body=""):
        path = self._repo(repo)
        base = base or self._call(path)["default_branch"]
        data = self._call(path + "/pulls", "POST", {
            "title": title, "body": body or "",
            "head": gitio.check_ref(head), "base": gitio.check_ref(base)})
        return self.get_item(repo, "pr", data["number"])

    def create_issue(self, repo, title, body="", labels=()):
        data = self._call(self._repo(repo) + "/issues", "POST",
                          {"title": title, "body": body or "", "labels": list(labels)})
        return self.get_item(repo, "issue", data["number"])

    def comment(self, repo, kind, number, body="", verdict=None, sha=None):
        path, number = self._repo(repo), int(number)
        if verdict:
            if kind != "pr" or verdict not in _VERDICT_EVENTS:
                raise HangarError(f"invalid verdict: {verdict}")
            self._call(f"{path}/pulls/{number}/reviews", "POST",
                       {"event": _VERDICT_EVENTS[verdict], "body": body or "",
                        **({"commit_id": sha} if sha else {})})
        else:
            if not (body or "").strip():
                raise HangarError("body is required")
            self._call(f"{path}/issues/{number}/comments", "POST", {"body": body})
        return self.get_item(repo, kind, number)

    def set_state(self, repo, kind, number, state):
        if state not in ("open", "closed"):
            raise HangarError(f"invalid state: {state}")
        self._call(f"{self._repo(repo)}/issues/{int(number)}", "PATCH", {"state": state})
        return self.get_item(repo, kind, number)

    def merge_pr(self, repo, number, sha=None, method="merge"):
        if method not in ("merge", "squash"):
            raise HangarError("the merge method is merge or squash")
        body = {**({"sha": sha} if sha else {}), **({"merge_method": method} if method == "squash" else {})}
        self._call(f"{self._repo(repo)}/pulls/{int(number)}/merge", "PUT", body)
        return self.get_item(repo, "pr", number)

    # GitHub Actions

    def list_runs(self, repo, sha=None):
        data = self._call(self._repo(repo) + "/actions/runs",
                          query={"per_page": 50, "head_sha": sha})
        return [_run(r) for r in data["workflow_runs"]]

    def get_run(self, repo, id):
        path = f"{self._repo(repo)}/actions/runs/{int(id)}"
        run = _run(self._call(path))
        lines = []
        for job in self._call(path + "/jobs", query={"per_page": 50})["jobs"]:
            lines.append(f"== job {job['name']}: {job.get('conclusion') or job['status']}")
            lines += [f"-- {step['name']}: {step.get('conclusion') or step['status']}"
                      for step in job.get("steps", [])]
            if not self.token:
                continue
            try:  # redirects to a signed URL; the token is not sent there
                text = self._call(f"{self._repo(repo)}/actions/jobs/{int(job['id'])}/logs", raw=True)
                lines.append(text[-200_000:])
            except HangarError as error:
                lines.append(f"(log not available: {error})")
        if not self.token:
            lines.append("\nSet GITHUB_TOKEN to see the full job logs.")
        run["log"] = "\n".join(lines)
        return run

    def run_workflow(self, repo, ref=None, workflow=None):
        if not workflow:
            raise HangarError("name the workflow file, for example ci.yml")
        path = self._repo(repo)
        ref = gitio.check_ref(ref) if ref else self._call(path)["default_branch"]
        self._call(f"{path}/actions/workflows/{quote(workflow, safe='')}/dispatches", "POST",
                   {"ref": ref})
        return {"queued": []}

    def rerun(self, repo, id):
        self._call(f"{self._repo(repo)}/actions/runs/{int(id)}/rerun", "POST", {})
        return {"queued": [int(id)]}

    # Tech stack, releases, search, compare

    def stack(self, repo, ref=None):
        root = {e["name"]: e for e in self._contents(repo, "", ref)}

        def read(path):
            return self.blob(repo, path, ref)["text"]

        found = stack.detect([(name, 0) for name, e in root.items() if e["type"] == "file"], read)
        if ".github" in root:
            found["tools"].append("GitHub Actions")
        found["languages"] = stack.percentages(self._call(self._repo(repo) + "/languages"))
        return found

    def search(self, repo, query, ref=None):
        self._repo(repo)
        if not (query or "").strip():
            raise HangarError("enter something to search for")
        if not self.token:
            raise HangarError("GitHub code search needs GITHUB_TOKEN", 401)
        data = self._call("/search/code", query={"q": f"{query} repo:{repo}", "per_page": 50},
                          accept="application/vnd.github.text-match+json")
        return [{"path": item["path"], "line": None,
                 "text": (item.get("text_matches") or [{}])[0].get("fragment", "")[:300]}
                for item in data["items"]]

    def compare(self, repo, base, head):
        path = (f"{self._repo(repo)}/compare/{quote(gitio.check_ref(base), safe='')}"
                f"...{quote(gitio.check_ref(head), safe='')}")
        data = self._call(path)
        return {"commits": [self._commit_meta(c) for c in reversed(data["commits"])],
                "diff": self._call(path, accept=_DIFF)}

    def list_releases(self, repo):
        data = self._call(self._repo(repo) + "/releases", query={"per_page": 50})
        return [{"tag": r["tag_name"], "sha": r.get("target_commitish", ""),
                 "date": r.get("published_at") or r["created_at"],
                 "title": r.get("name") or r["tag_name"], "notes": r.get("body") or "",
                 "released": True} for r in data]

    def create_release(self, repo, tag, title="", notes="", ref=None):
        data = {"tag_name": gitio.check_ref(tag), "name": title or tag, "body": notes or ""}
        if ref:
            data["target_commitish"] = gitio.check_ref(ref)
        self._call(self._repo(repo) + "/releases", "POST", data)
        return self.list_releases(repo)
