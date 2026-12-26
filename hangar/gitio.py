"""Thin, validated access to the system git binary."""

import os
import re
import subprocess
from pathlib import Path

MAX_BLOB = 1_000_000
MAX_DIFF = 600_000
TIMEOUT = 600  # seconds; no request should hold a thread for longer

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.IGNORECASE)
_BAD_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{")


class HangarError(Exception):
    """An expected failure. The CLI prints it; the API returns it with `status`."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class CannotMerge(HangarError):
    """These two will not merge however often it is tried."""


def check_name(name):
    if (not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name
            or name.endswith((".", ".git")) or _RESERVED.fullmatch(name)):
        raise HangarError(f"invalid repository name: {name!r}")
    return name


def check_ref(ref):
    if not isinstance(ref, str) or not ref or ref.startswith("-") or _BAD_REF.search(ref):
        raise HangarError(f"invalid ref: {ref!r}")
    return ref


def check_path(path):
    path = (path or "").strip("/")
    if any(c in path for c in "\0\n\r") or ".." in path.split("/"):
        raise HangarError(f"invalid path: {path!r}")
    return path


def run(git_dir, *args, env=None, ok=(0,), input=None):
    """Run git and return (returncode, stdout bytes)."""
    try:
        proc = subprocess.run(
            ["git", "--git-dir", str(git_dir), "-c", "core.quotepath=false", *args],
            capture_output=True,
            input=input,
            env={**os.environ, **env} if env else None,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise HangarError("git took too long and was stopped", 504) from None
    if proc.returncode not in ok:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise HangarError(lines[-1] if lines else "git failed")
    return proc.returncode, proc.stdout


def text(git_dir, *args, **kwargs):
    return run(git_dir, *args, **kwargs)[1].decode("utf-8", "replace")


def resolve(git_dir, ref):
    """Return the commit sha for a ref, or raise 404."""
    check_ref(ref)
    code, out = run(git_dir, "rev-parse", "--verify", "--quiet", "--end-of-options",
                    ref + "^{commit}", ok=(0, 1, 128))
    if code:
        raise HangarError(f"unknown ref: {ref}", 404)
    return out.decode().strip()


def heads(git_dir):
    """(branch names, date of the newest branch commit or None), in one git call."""
    out = text(git_dir, "for-each-ref", "--sort=-committerdate",
               "--format=%(committerdate:iso-strict)%09%(refname:lstrip=2)", "refs/heads")
    rows = [line.split("\t", 1) for line in out.splitlines()]
    return sorted(name for _, name in rows), rows[0][0] if rows else None


def branches(git_dir):
    return heads(git_dir)[0]


def default_branch(git_dir, names=None):
    # Read HEAD directly: it saves a git process per repository.
    head = (Path(git_dir) / "HEAD").read_text("utf-8").strip().removeprefix("ref: refs/heads/")
    names = branches(git_dir) if names is None else names
    return head if head in names or not names else names[0]


def tree(git_dir, ref, path):
    sha = resolve(git_dir, ref)
    path = check_path(path)
    code, out = run(git_dir, "ls-tree", "-z", "-l", f"{sha}:{path}", ok=(0, 128))
    if code:
        raise HangarError(f"no such directory: {path}", 404)
    entries = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        _, kind, _, size = meta.split()
        entries.append({
            "name": name.decode("utf-8", "replace"),
            "type": "dir" if kind == b"tree" else "file",
            "size": None if size == b"-" else int(size),
        })
    return sorted(entries, key=lambda e: (e["type"] != "dir", e["name"].lower()))


def blob(git_dir, ref, path):
    sha = resolve(git_dir, ref)
    path = check_path(path)
    spec = f"{sha}:{path}"
    code, out = run(git_dir, "cat-file", "-t", spec, ok=(0, 128))
    if code or out.strip() != b"blob":
        raise HangarError(f"no such file: {path}", 404)
    size = int(run(git_dir, "cat-file", "-s", spec)[1])
    data = run(git_dir, "cat-file", "blob", spec)[1] if size <= MAX_BLOB else None
    binary = data is not None and b"\0" in data[:8000]
    return {
        "path": path,
        "size": size,
        "binary": binary,
        "too_large": data is None,
        "text": None if data is None or binary else data.decode("utf-8", "replace"),
    }


def log(git_dir, ref, limit=30, since=None, path=None):
    """Commits reachable from `ref`; with `since`, only those not reachable from it.
    With `path`, only the commits that changed that file."""
    sha = resolve(git_dir, ref)
    limit = max(1, min(int(limit), 500))
    span = f"{resolve(git_dir, since)}..{sha}" if since else sha
    out = text(git_dir, "log", "-z", f"-n{limit}", "--format=%H%x1f%an%x1f%aI%x1f%s", span, "--",
               *([check_path(path)] if path else []))
    return [dict(zip(("sha", "author", "date", "subject"), r.split("\x1f", 3)))
            for r in out.split("\0") if r]


def files(git_dir, ref):
    """[(path, size)] for every file at `ref`."""
    out = run(git_dir, "ls-tree", "-r", "-z", "-l", resolve(git_dir, ref))[1]
    result = []
    for record in out.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            size = meta.split()[3]
            result.append((path.decode("utf-8", "replace"), 0 if size == b"-" else int(size)))
    return result


def grep(git_dir, ref, query, limit=200):
    """Literal, case-insensitive search of file contents."""
    if not query or "\n" in query:
        raise HangarError("enter a single line to search for")
    sha = resolve(git_dir, ref)
    out = run(git_dir, "grep", "-n", "-I", "-F", "-i", "-z", "-e", query, sha, "--", ok=(0, 1))[1]
    matches = []
    for record in out.decode("utf-8", "replace").split("\n"):
        if len(matches) >= limit or record.count("\0") < 2:
            continue
        where, line, content = record.split("\0", 2)
        matches.append({"path": where.partition(":")[2], "line": int(line), "text": content[:300]})
    return matches


def tags(git_dir):
    """[{name, sha, date}], newest first."""
    out = text(git_dir, "for-each-ref", "--sort=-creatordate",
               "--format=%(refname:lstrip=2)%09%(objectname)%09%(creatordate:iso-strict)", "refs/tags")
    return [dict(zip(("name", "sha", "date"), line.split("\t"))) for line in out.splitlines()]


def refs(git_dir):
    """{refs/heads/x or refs/tags/x: sha}, to see what a push changed."""
    out = text(git_dir, "for-each-ref", "--format=%(refname)%09%(objectname)", "refs/heads",
               "refs/tags")
    return dict(line.split("\t") for line in out.splitlines())


_DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv")


def clip(diff):
    if len(diff) <= MAX_DIFF:
        return diff
    return diff[:MAX_DIFF] + "\n[diff truncated]\n"


def commit(git_dir, sha):
    sha = resolve(git_dir, sha)
    meta = log(git_dir, sha, 1)[0]
    meta["diff"] = clip(text(git_dir, "show", *_DIFF_FLAGS, "--first-parent", "--format=", sha, "--"))
    return meta


def diff(git_dir, old, new):
    return clip(text(git_dir, "diff", *_DIFF_FLAGS, old, new, "--"))


def fetch(git_dir, source, branch, ref):
    """Copy one branch of the repository at `source` into `ref` here."""
    run(git_dir, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
        str(source), f"+refs/heads/{check_ref(branch)}:{ref}")


def merge(git_dir, base, head_sha, message, identity, squash=False):
    """Merge a commit into branch `base` without a working tree. Returns the merge sha."""
    base_sha = resolve(git_dir, "refs/heads/" + check_ref(base))
    head_sha = resolve(git_dir, head_sha)
    if run(git_dir, "merge-base", "--is-ancestor", head_sha, base_sha, ok=(0, 1))[0] == 0:
        raise CannotMerge(f"nothing to merge: {base} already contains these commits")
    code, out = run(git_dir, "merge-tree", "--write-tree", base_sha, head_sha, ok=(0, 1))
    if code:
        if not out:  # a conflict still names the tree it made; a killed git says nothing
            raise HangarError("git stopped before it could merge")
        raise CannotMerge(f"merge conflict with {base}; resolve it on the branch and push again", 409)
    tree_sha = out.decode().split("\n", 1)[0]
    if squash and tree_sha == text(git_dir, "rev-parse", base_sha + "^{tree}").strip():
        raise CannotMerge(f"nothing to merge: {base} already has these changes")
    name, email = identity
    env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    parents = ["-p", base_sha] if squash else ["-p", base_sha, "-p", head_sha]
    merge_sha = text(git_dir, "commit-tree", tree_sha, *parents, "-m", message, env=env).strip()
    # Compare-and-swap: fails if base moved since we read it.
    run(git_dir, "update-ref", f"refs/heads/{base}", merge_sha, base_sha)
    return merge_sha
