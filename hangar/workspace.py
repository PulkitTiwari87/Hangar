"""The git workspace: everyday and history-changing git on folders of your own.

Only folders added from the command line are reachable from the web, each by the one account it
was added for. Git runs the hooks and filters a folder is configured with, as you, so add only
folders you trust.

Whatever could lose work (reset, rebase, dropping a stash, deleting an unmerged branch, a forced
push) first keeps a copy under refs/hangar/backups/, and discarding a change stashes it.
"""

import contextlib
import hashlib
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import gitio
from .gitio import HangarError
from .history import History

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, path TEXT NOT NULL,
    UNIQUE (user_id, path));
"""

READ_TIMEOUT = 60
WRITE_TIMEOUT = 600  # commit hooks and slow networks take their time
MAX_PATHS = 10_000
MAX_MESSAGE = 100_000
# Any of these would point git away from the folder it was asked about.
_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
              "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE")
# Greedy, so that a password containing @ is taken as a whole.
_CREDENTIALS = re.compile(r"(?<=://)[^/\s'\"]*@")
_SUSPENDED = 0x00000004  # CREATE_SUSPENDED
_COMMIT = re.compile(r"[0-9a-f]{4,64}")
BACKUPS = "refs/hangar/backups/"


def hide_credentials(text):
    """Remote addresses may carry a password or token; it must not reach a page or a log."""
    return _CREDENTIALS.sub("", text)


def _contain(proc):
    """(kill, release) for a process and whatever it starts, such as a hook.

    On Windows the process was started suspended, so it joins a job object before it can have a
    child. (`taskkill /T` misses the children of Git's shell.)
    """
    if os.name != "nt":
        def kill_group():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        return kill_group, lambda: None

    import ctypes
    from ctypes import wintypes
    kernel32, ntdll = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    handle = int(proc._handle)
    job = kernel32.CreateJobObjectW(None, None)
    contained = bool(job) and kernel32.AssignProcessToJobObject(job, handle)
    ntdll.NtResumeProcess(handle)
    if not contained:
        return proc.kill, lambda: None
    return (lambda: kernel32.TerminateJobObject(job, 1)), (lambda: kernel32.CloseHandle(job))


def run_git(folder, *args, input=None, ok=(0,), timeout=None, interactive=False, limit=-1):
    """Run git in a folder of the user's and return (exit code, output).

    `interactive` is for the terminal: git may ask for a password and shows its own progress.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() not in _REDIRECTS}
    env.update(GIT_EDITOR="true", GIT_SEQUENCE_EDITOR="true", GIT_PAGER="cat",
               GIT_OPTIONAL_LOCKS="0")
    # fsmonitor names a program that git would run just to look at a folder.
    command = ["git", "-C", str(folder), "-c", "core.fsmonitor=false", "-c", "core.quotepath=false",
               "-c", "protocol.ext.allow=never", *args]
    if interactive:
        code = subprocess.run(command, env=env, input=input).returncode
        if code not in ok:
            raise HangarError("git could not do that; its message is above")
        return code, b""
    env["GIT_TERMINAL_PROMPT"] = "0"
    timeout = timeout or READ_TIMEOUT
    # Files, not pipes: a stray child of a hook would hold a pipe open and hang the request.
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as out, \
            tempfile.TemporaryFile() as err:
        stdin.write(input or b"")
        stdin.seek(0)
        proc = subprocess.Popen(command, env=env, stdin=stdin, stdout=out, stderr=err,
                                start_new_session=os.name != "nt",
                                creationflags=_SUSPENDED if os.name == "nt" else 0)
        kill, release = _contain(proc)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            kill()
            proc.wait()
            raise HangarError(
                f"git took longer than {timeout} seconds and was stopped. If it now says a lock "
                "file exists, delete .git/index.lock once no other git is running.", 504) from None
        finally:
            release()
        out.seek(0)
        err.seek(0)
        output, said = out.read(limit), err.read()
    if proc.returncode not in ok:
        message = (said.strip() or output.strip()).decode("utf-8", "replace")
        raise HangarError(hide_credentials(message)[-1500:] or "git failed")
    return proc.returncode, output


def find_root(path):
    """The top of the working copy that holds `path`."""
    path = Path(path)
    if not path.is_dir():
        raise HangarError(f"no such folder: {path}", 404)
    code, out = run_git(path, "rev-parse", "--is-inside-work-tree", "--show-toplevel", ok=(0, 128))
    lines = out.decode("utf-8", "surrogateescape").splitlines()
    if code or len(lines) < 2 or lines[0] != "true":
        raise HangarError(f"not a git working copy: {path}")
    return Path(lines[1]).resolve()


def clone(url, target, interactive=False):
    if not url or url.startswith("-") or url.lower().startswith("ext::"):
        raise HangarError(f"refusing to clone {url!r}")
    run_git(Path.cwd(), "clone", "--", url, str(target), timeout=WRITE_TIMEOUT,
            interactive=interactive)


def _paths(paths):
    """The file names for git's standard input, so that none can be read as an option."""
    if (not isinstance(paths, list) or not 0 < len(paths) <= MAX_PATHS
            or not all(isinstance(p, str) and p and "\0" not in p for p in paths)):
        raise HangarError("name the files")
    return b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)


class Workspaces:
    """The folders each account may work on."""

    def __init__(self, auth):
        self.auth = auth
        self.forge = auth.forge

    def add(self, path, user):
        root = str(find_root(path))
        with self.forge._db(write=True) as db:
            owner = self.auth._user(db, user)["id"]
            db.execute("INSERT OR IGNORE INTO workspaces (user_id, path) VALUES (?,?)", (owner, root))
            number = db.execute("SELECT id FROM workspaces WHERE user_id=? AND path=?",
                                (owner, root)).fetchone()[0]
        return {"id": number, "path": root}

    def list(self, user_id=None):
        with self.forge._db() as db:
            rows = db.execute(
                "SELECT w.id, w.path, u.name AS user FROM workspaces w JOIN users u "
                "ON u.id=w.user_id WHERE ? IS NULL OR w.user_id=? ORDER BY w.id", (user_id, user_id))
            return [dict(r) for r in rows]

    def remove(self, number):
        with self.forge._db(write=True) as db:
            if not db.execute("DELETE FROM workspaces WHERE id=?", (int(number),)).rowcount:
                raise HangarError(f"no such folder: {number}", 404)

    def folder(self, number, user_id):
        with self.forge._db() as db:
            row = db.execute("SELECT path FROM workspaces WHERE id=? AND user_id=?",
                             (int(number), user_id)).fetchone()
        if not row:
            raise HangarError(f"no such folder: {number}", 404)
        return Folder(row["path"], hosted=self.forge.repos)


class Folder(History):
    """Git operations on one working copy."""

    _locks = {}  # one operation at a time in each folder
    _guard = threading.Lock()

    def __init__(self, root, hosted=None, interactive=False):
        self.root = Path(root)
        self.hosted = hosted  # where Hangar keeps its own repositories
        self.interactive = interactive

    @contextlib.contextmanager
    def _held(self):
        with self._guard:
            lock = self._locks.setdefault(os.path.normcase(str(self.root)), threading.RLock())
        with lock:
            try:
                same = os.path.samefile(find_root(self.root), self.root)
            except (HangarError, OSError):
                same = False
            if not same:  # or git would quietly act on a repository further up
                raise HangarError(f"{self.root} is no longer a git working copy", 409)
            yield

    def _git(self, *args, **options):
        return run_git(self.root, *args, **options)

    def _text(self, *args, **options):
        return self._git(*args, **options)[1].decode("utf-8", "replace").strip()

    def _do(self, *args, **options):
        """A command whose output is for the person: it changes things or talks to a remote."""
        return self._git(*args, timeout=WRITE_TIMEOUT, interactive=self.interactive, **options)

    def _head(self):
        code, out = self._git("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1, 128))
        return None if code else out.decode().strip()

    def _operation(self):
        git_dir = Path(self._text("rev-parse", "--absolute-git-dir"))
        for marker, name in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"),
                             ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"),
                             ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect")):
            if (git_dir / marker).exists():
                return name
        todo = git_dir / "sequencer" / "todo"  # several cherry-picks, between two stops
        if todo.exists():
            return "revert" if todo.read_bytes().startswith(b"revert") else "cherry-pick"
        return None

    def _require_idle(self):
        operation = self._operation()
        if operation:
            raise HangarError(f"a {operation} is not finished: finish or abort it first", 409)
        if self._unmerged():
            raise HangarError("some files have conflicts: resolve them first", 409)

    def _unmerged(self):
        return self._git("ls-files", "-u", "-z")[1]

    def _require_head(self, head):
        """The page said which commit it was looking at; acting on another would be a surprise."""
        if not head or head != self._head():
            raise HangarError("the folder has changed since this was shown: look again", 409)

    def _require_nothing_staged(self):
        """Giving up on a conflicting stash (`reset --merge`) would take staged work with it."""
        if self._status()["staged"]:
            raise HangarError("commit or unstage what is staged first: giving up on a conflict "
                              "would lose it", 409)

    def _commit_id(self, commit):
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise HangarError("name a commit by its id")
        code, out = self._git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}",
                              ok=(0, 1, 128))
        if code:
            raise HangarError(f"no such commit: {commit}", 404)
        return out.decode().strip()

    def _attempt(self, *args):
        """Run something that may stop at conflicts, which is not an error: the status says so."""
        try:
            self._do(*args)
        except HangarError:
            status = self._status()
            if not status["conflicts"]:
                raise
            return status
        return self._status()

    def _backup(self, kind, reason, sha):
        """`kind` is "commit", or "changes" for what was not committed yet."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self._git("update-ref", f"{BACKUPS}{stamp}_{kind}_{reason}_{sha[:12]}", sha)

    def _remote(self, branch):
        names = self._text("remote").splitlines()
        if branch:
            configured = self._text("config", f"branch.{branch}.remote", ok=(0, 1))
            if configured in names:
                return configured
        if "origin" in names:
            return "origin"
        return names[0] if len(names) == 1 else None

    def _need_remote(self, branch):
        remote = self._remote(branch)
        if not remote:
            raise HangarError("this folder has no remote to sync with")
        return remote

    def _warning(self, address):
        if not self.hosted or not address:
            return ""
        folder = address.removeprefix("file://")
        if "://" in folder:
            return ""
        try:
            inside = (self.root / folder).resolve().is_relative_to(self.hosted.resolve())
        except (OSError, ValueError):
            return ""
        return ("This remote is a folder inside Hangar's data: pushing to it skips permissions and "
                "does not start Actions. Use the http:// address instead.") if inside else ""

    # Looking

    def status(self):
        with self._held():
            return self._status()

    def _status(self):
        out = self._git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all")[1]
        status = {"path": str(self.root), "branch": None, "head": None, "upstream": None,
                  "ahead": 0, "behind": 0, "staged": [], "unstaged": [], "untracked": [],
                  "conflicts": []}
        records = iter(out.decode("utf-8", "surrogateescape").split("\0"))
        for record in records:
            if record.startswith("# branch.oid "):
                head = record.removeprefix("# branch.oid ")
                status["head"] = None if head == "(initial)" else head
            elif record.startswith("# branch.head "):
                branch = record.removeprefix("# branch.head ")
                status["branch"] = None if branch == "(detached)" else branch
            elif record.startswith("# branch.upstream "):
                status["upstream"] = record.removeprefix("# branch.upstream ")
            elif record.startswith("# branch.ab "):
                ahead, behind = record.removeprefix("# branch.ab ").split()
                status["ahead"], status["behind"] = abs(int(ahead)), abs(int(behind))
            elif record.startswith(("1 ", "2 ")):
                renamed = record.startswith("2 ")
                fields = record.split(" ", 9 if renamed else 8)
                xy, path = fields[1], fields[-1]
                before = next(records) if renamed else None
                if xy[0] != ".":
                    entry = {"path": path, "status": xy[0]}
                    if before:
                        entry["from"] = before
                    status["staged"].append(entry)
                if xy[1] != ".":
                    status["unstaged"].append({"path": path, "status": xy[1]})
            elif record.startswith("u "):
                status["conflicts"].append(record.split(" ", 10)[10])
            elif record.startswith("? "):
                status["untracked"].append(record[2:])
        status["upstream_head"] = None
        if status["upstream"]:
            code, out = self._git("rev-parse", "--verify", "--quiet", "@{upstream}", ok=(0, 1, 128))
            status["upstream_head"] = None if code else out.decode().strip()
        remote = self._remote(status["branch"])
        address = self._text("remote", "get-url", "--push", remote) if remote else ""
        status["remote"] = {"name": remote, "url": hide_credentials(address)} if remote else None
        status["operation"] = self._operation()
        status["warning"] = self._warning(address)
        return status

    def diff(self, path, staged=False):
        _paths([path])
        with self._held():
            if not staged and path in self._status()["untracked"]:
                return self._new_file(path)
            out = self._git("--literal-pathspecs", "diff", *gitio._DIFF_FLAGS, "--src-prefix=a/",
                            "--dst-prefix=b/", *(["--cached"] if staged else []), "--", path,
                            limit=gitio.MAX_DIFF + 1)[1]
            return {"diff": gitio.clip(out.decode("utf-8", "replace")), "note": ""}

    def _new_file(self, path):
        """git has no diff for a file it does not track yet, so write one."""
        file = self.root / path
        if (file.is_symlink() or not file.is_file()
                or not file.resolve().is_relative_to(self.root.resolve())):
            return {"diff": "", "note": "Not a regular file: nothing to show."}
        if file.stat().st_size > gitio.MAX_BLOB:
            return {"diff": "", "note": "This file is too large to show."}
        data = file.read_bytes()
        if b"\0" in data[:8000]:
            return {"diff": "", "note": "A binary file."}
        lines = data.decode("utf-8", "replace").splitlines()
        body = "".join(f"+{line}\n" for line in lines)
        return {"diff": f"diff --git a/{path} b/{path}\nnew file\n--- /dev/null\n+++ b/{path}\n"
                        f"@@ -0,0 +1,{len(lines)} @@\n{body}", "note": ""}

    def log(self, limit=30, ref=None):
        ref = gitio.check_ref(ref) if ref else "HEAD"
        with self._held():
            if not self._head():
                return []
            out = self._git("log", "-z", f"-n{int(limit)}", "--format=%H%x1f%an%x1f%aI%x1f%s",
                            ref, "--")[1]
            return [dict(zip(("sha", "author", "date", "subject"), r.split("\x1f", 3)))
                    for r in out.decode("utf-8", "replace").split("\0") if r]

    def branches(self):
        with self._held():
            return self._branches()

    def _branches(self):
        out = self._git("for-each-ref", "--format=%(HEAD)%09%(refname:lstrip=2)%09"
                        "%(upstream:short)%09%(upstream:track,nobracket)", "refs/heads")[1]
        rows = [line.split("\t") for line in out.decode("utf-8", "replace").splitlines()]
        return [{"name": name, "current": head == "*", "upstream": upstream, "track": track}
                for head, name, upstream, track in rows]

    # Changing

    def stage(self, paths):
        names = _paths(paths)
        with self._held():
            # git would record a repository inside this one as a link with none of its files.
            for nested in (p for p in self._status()["untracked"] if p.endswith("/")):
                if any(p == "." or f"{nested}".startswith(p.rstrip("/") + "/") for p in paths):
                    raise HangarError(f"{nested} is a separate git repository: add it as a "
                                      "submodule, or add it to .gitignore")
            self._git("--literal-pathspecs", "add", "-A", "--pathspec-from-file=-",
                      "--pathspec-file-nul", input=names, timeout=WRITE_TIMEOUT)
            return self._status()

    def unstage(self, paths):
        """Take files out of the next commit. What is on disk is not touched."""
        names = _paths(paths)
        with self._held():
            command = (["restore", "--staged"] if self._head()
                       else ["rm", "--cached", "-r", "-f", "--quiet"])
            self._git("--literal-pathspecs", *command, "--pathspec-from-file=-",
                      "--pathspec-file-nul", input=names, timeout=WRITE_TIMEOUT)
            return self._status()

    def commit(self, message):
        """With your own git name and address, and your hooks."""
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE:
            raise HangarError("write a commit message")
        with self._held():
            self._require_idle()
            self._do("commit", "--cleanup=whitespace", "-F", "-", input=message.encode())
            return {"sha": self._head()}

    def create_branch(self, name):
        gitio.check_ref(name)
        with self._held():
            self._require_idle()
            self._do("switch", "-c", name)
            return self._status()

    def switch(self, name):
        gitio.check_ref(name)
        with self._held():
            self._require_idle()
            self._do("switch", name)  # git refuses if that would overwrite changes
            return self._status()

    def delete_branch(self, name, force=False):
        """Unforced, git refuses to delete commits that are nowhere else."""
        gitio.check_ref(name)
        with self._held():
            if force is True:
                tip = self._text("rev-parse", "--verify", f"refs/heads/{name}^{{commit}}")
                self._backup("commit", "deleted-branch", tip)
            self._do("branch", "-D" if force is True else "-d", name)
            return self._branches()

    # Sync

    def fetch(self):
        with self._held():
            self._do("fetch", self._need_remote(self._status()["branch"]))
            return self._status()

    def pull(self):
        """Fetch and move forward. Where both sides have new commits, nothing is changed."""
        with self._held():
            self._require_idle()
            status = self._status()
            if not status["branch"] or not status["upstream"]:
                raise HangarError("this branch follows no remote branch yet: push it first")
            self._do("fetch", self._need_remote(status["branch"]))
            status = self._status()
            if status["ahead"] and status["behind"]:
                raise HangarError("your branch and the remote have diverged: merge or rebase onto "
                                  f"{status['upstream']}", 409)
            if status["behind"]:
                self._do("merge", "--ff-only", "@{upstream}")
                status = self._status()
            return status

    def push(self, lease=None):
        """To a branch of the same name.

        Forced only with `lease`, the remote commit that was shown: if the remote holds anything
        else by now, git refuses.
        """
        with self._held():
            status = self._status()
            branch = status["branch"]
            if not branch:
                raise HangarError("you are not on a branch, so there is nothing to push")
            if not status["head"]:
                raise HangarError("there is no commit to push yet")
            remote = self._need_remote(branch)
            options = [] if status["upstream"] else ["--set-upstream"]
            if lease is not None:
                if status["upstream"] != f"{remote}/{branch}" or lease != status["upstream_head"]:
                    raise HangarError("the remote branch is not what was shown: fetch and look "
                                      "again", 409)
                options.append(f"--force-with-lease=refs/heads/{branch}:{lease}")
            self._do("push", *options, remote, f"refs/heads/{branch}:refs/heads/{branch}")
            if lease is not None:
                self._backup("commit", "force-push", lease)  # what the push replaced
            return self._status()

    # Setting work aside

    def stashes(self):
        with self._held():
            return self._stashes()

    def _stashes(self):
        out = self._git("stash", "list", "-z", "--format=%H%x1f%aI%x1f%gs")[1]
        return [dict(zip(("id", "date", "message"), r.split("\x1f", 2)))
                for r in out.decode("utf-8", "replace").split("\0") if r]

    def _stash(self, stash):
        """(position, id). Asked for by commit id, since `stash@{n}` shifts as others come."""
        for number, entry in enumerate(self._stashes()):
            if isinstance(stash, str) and len(stash) >= 4 and entry["id"].startswith(stash):
                return number, entry["id"]
        raise HangarError(f"no such stash: {stash}", 404)

    def stash(self, message="", untracked=False):
        if not isinstance(message, str) or len(message) > MAX_MESSAGE:
            raise HangarError("that message is too long")
        with self._held():
            self._require_idle()
            status = self._status()
            if not (status["staged"] or status["unstaged"] or untracked and status["untracked"]):
                raise HangarError("there is nothing to stash")
            self._do("stash", "push", *(["--include-untracked"] if untracked else []),
                     *(["-m", message] if message else []))
            return self._status()

    def stash_apply(self, stash, pop=False):
        """Bring a stash back; `pop` also removes it, unless it left conflicts."""
        with self._held():
            self._require_idle()
            self._require_nothing_staged()
            sha = self._stash(stash)[1]
            status = self._attempt("stash", "apply", sha)
            if pop is True and not status["conflicts"]:
                self._do("stash", "drop", f"stash@{{{self._stash(sha)[0]}}}")
            return status

    def stash_drop(self, stash):
        with self._held():
            number, sha = self._stash(stash)
            self._backup("changes", "dropped-stash", sha)
            self._do("stash", "drop", f"stash@{{{number}}}")
            return self._stashes()

    def discard(self, paths):
        """Put files back as they were committed. What is taken away is kept as a stash."""
        names = _paths(paths)
        with self._held():
            self._require_idle()
            if not self._head():
                raise HangarError("there is no commit to go back to")
            label = paths[0] if len(paths) == 1 else f"{len(paths)} files"
            self._git("--literal-pathspecs", "stash", "push", "--include-untracked", "-m",
                      f"discarded: {label}", "--pathspec-from-file=-", "--pathspec-file-nul",
                      input=names, timeout=WRITE_TIMEOUT)
            return self._status()

    # Joining and rewriting history

    def merge(self, name):
        gitio.check_ref(name)
        with self._held():
            self._require_idle()
            return self._attempt("merge", "--no-edit", name)

    def rebase(self, name):
        gitio.check_ref(name)
        with self._held():
            self._require_idle()
            head = self._head()
            if head:
                self._backup("commit", "rebase", head)
            return self._attempt("rebase", name)

    def cherry_pick(self, commit):
        with self._held():
            self._require_idle()
            return self._attempt("cherry-pick", self._commit_id(commit))

    def revert(self, commit):
        with self._held():
            self._require_idle()
            return self._attempt("revert", "--no-edit", self._commit_id(commit))

    def reset(self, commit, mode, head):
        if mode not in ("soft", "mixed", "hard"):
            raise HangarError("choose soft, mixed or hard")
        with self._held():
            self._require_idle()
            self._require_head(head)
            target = self._commit_id(commit)
            if mode == "hard":
                self._require_nothing_in_the_way(target)
                changes = self._text("stash", "create")  # empty when nothing is uncommitted
                if changes:
                    self._backup("changes", "reset", changes)
            self._backup("commit", "reset", head)
            self._do("reset", f"--{mode}", target, "--")
            return self._status()

    def _require_nothing_in_the_way(self, target):
        """A hard reset silently overwrites files git does not track, which no backup holds."""
        def names(*args):
            out = self._git(*args)[1].decode("utf-8", "surrogateescape")
            return {name for name in out.split("\0") if name}
        tracked = names("ls-files", "-z")
        for path in names("ls-tree", "-r", "-z", "--name-only", target) - tracked:
            parts = path.split("/")
            above = ("/".join(parts[:i]) for i in range(1, len(parts)))
            if (self.root / path).exists() or any(
                    (self.root / p).is_file() and p not in tracked for p in above):
                raise HangarError(f"{path} is not tracked here and would be overwritten: move it "
                                  "first", 409)

    def finish(self):
        """Carry on with a merge, rebase, cherry-pick or revert once nothing conflicts."""
        with self._held():
            operation = self._operation()
            if not operation or operation == "bisect":
                raise HangarError("nothing is waiting to be finished", 409)
            if self._unmerged():
                raise HangarError("resolve every conflict first", 409)
            return self._attempt(*(("commit", "--no-edit") if operation == "merge"
                                   else (operation, "--continue")))

    def abort(self, head):
        """Give up on it, which also gives up conflicts already resolved."""
        with self._held():
            self._require_head(head)
            operation = self._operation()
            if operation:
                self._do(operation, "reset" if operation == "bisect" else "--abort")
            elif self._unmerged():  # from bringing back a stash, which is still there
                self._do("reset", "--merge")
            else:
                raise HangarError("there is nothing to abort", 409)
            return self._status()

    # Conflicts

    def _conflicted(self, path):
        """{stage: blob id} of a file in conflict: 1 the common start, 2 "ours", 3 "theirs"."""
        _paths([path])
        if path not in self._status()["conflicts"]:
            raise HangarError(f"{path} has no conflict to resolve")
        out = self._git("--literal-pathspecs", "ls-files", "-u", "-z", "--", path)[1]
        entries = (record.partition(b"\t")[0].split() for record in out.split(b"\0") if record)
        return {int(stage): blob.decode() for _, blob, stage in entries}

    def _file(self, path):
        file = self.root / path
        if (file.is_symlink() or file.exists() and not file.is_file()
                or not file.resolve().is_relative_to(self.root.resolve())):
            raise HangarError("not a regular file: resolve this one in your terminal")
        return file

    def _version(self, blob):
        if not blob or int(self._text("cat-file", "-s", blob)) > gitio.MAX_BLOB:
            return None
        return self._git("cat-file", "blob", blob)[1].decode("utf-8", "replace")

    def _sides(self):
        """What "ours" and "theirs" mean right now; in a rebase they are the other way about."""
        def named(commit):
            name = self._text("name-rev", "--name-only", "--refs=refs/heads/*",
                              "--refs=refs/remotes/*", commit)
            return commit[:8] if name == "undefined" else name.removeprefix("remotes/")

        def described(ref):
            return self._text("log", "-1", "--format=%h %s", ref, "--")

        operation, branch = self._operation(), self._status()["branch"] or "where you are"
        if operation == "merge":
            return branch, named(self._text("rev-parse", "MERGE_HEAD"))
        if operation == "rebase":
            git_dir = Path(self._text("rev-parse", "--absolute-git-dir"))
            onto = next((f.read_text().strip() for f in
                         (git_dir / "rebase-merge/onto", git_dir / "rebase-apply/onto")
                         if f.exists()), self._head())
            return (f"{named(onto)}, which you are rebasing onto",
                    f"your commit {described('REBASE_HEAD')}")
        if operation == "cherry-pick":
            return branch, f"the picked commit {described('CHERRY_PICK_HEAD')}"
        if operation == "revert":
            return branch, f"undoing {described('REVERT_HEAD')}"
        return "what is committed now", "the stash"

    def conflict(self, path):
        with self._held():
            stages = self._conflicted(path)
            file = self._file(path)
            data = file.read_bytes() if file.is_file() else b""
            try:
                binary = b"\0" in data[:8000] or len(data) > gitio.MAX_BLOB
                text = "" if binary else data.decode("utf-8")
            except UnicodeDecodeError:  # saving it from a page would damage it
                binary, text = True, ""
            ours, theirs = self._sides()
            return {"path": path, "text": text, "binary": binary,
                    "seen": hashlib.sha256(data).hexdigest(),
                    "base": self._version(stages.get(1)), "ours": self._version(stages.get(2)),
                    "theirs": self._version(stages.get(3)),
                    "ours_deleted": 2 not in stages, "theirs_deleted": 3 not in stages,
                    "ours_label": ours, "theirs_label": theirs}

    def resolve(self, path, text, seen):
        """Save the resolved text, if the file is still the one that was shown."""
        if not isinstance(text, str) or len(text) > gitio.MAX_BLOB:
            raise HangarError("that is too much text")
        with self._held():
            self._conflicted(path)
            file = self._file(path)
            data = file.read_bytes() if file.is_file() else b""
            if seen != hashlib.sha256(data).hexdigest():
                raise HangarError("the file changed since you opened it: look again", 409)
            lines = text.replace("\r\n", "\n")
            if any(line.split(" ", 1)[0] in ("<<<<<<<", ">>>>>>>") for line in lines.split("\n")):
                raise HangarError("there is still a conflict marker in the text")
            if b"\r\n" in data:
                lines = lines.replace("\n", "\r\n")
            file.write_bytes(lines.encode("utf-8"))
            self._git("--literal-pathspecs", "add", "--", path)
            return self._status()

    def resolve_with(self, path, side):
        """Take one side's whole file, or its deleting of it."""
        if side not in ("ours", "theirs"):
            raise HangarError("choose ours or theirs")
        with self._held():
            stages = self._conflicted(path)
            if (2 if side == "ours" else 3) in stages:
                self._git("--literal-pathspecs", "checkout", f"--{side}", "--", path)
                self._git("--literal-pathspecs", "add", "--", path)
            else:
                self._git("--literal-pathspecs", "rm", "-f", "--quiet", "--", path)
            return self._status()

    # The copies kept before anything that could lose work

    def backups(self):
        with self._held():
            return self._backups()

    def _backups(self):
        out = self._git("for-each-ref", "--sort=-refname",
                        "--format=%(refname)%09%(objectname)%09%(contents:subject)", BACKUPS)[1]
        backups = []
        for line in out.decode("utf-8", "replace").splitlines():
            ref, sha, subject = line.split("\t", 2)
            name = ref.removeprefix(BACKUPS)
            parts = name.split("_")
            if len(parts) == 4:
                backups.append({"name": name, "kind": parts[1], "reason": parts[2], "sha": sha,
                                "subject": subject})
        return backups

    def _require_room_for(self, stash):
        """`git stash branch` switches first and applies afterwards, so anything in the way
        would leave you on the new branch with nothing restored. Look before it starts."""
        new = []
        if not self._git("rev-parse", "--verify", "--quiet", f"{stash}^3", ok=(0, 1, 128))[0]:
            out = self._git("ls-tree", "-r", "-z", "--name-only", f"{stash}^3")[1]
            new = [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]
        if self._status()["unstaged"] or any((self.root / p).exists() for p in new):
            raise HangarError("commit or stash your other changes first: this backup was made on "
                              "an older commit, so it comes back on a branch of its own", 409)

    def restore_backup(self, backup):
        """A commit comes back as a new branch; uncommitted changes are applied again, on a new
        branch from where they were made if you have moved on."""
        with self._held():
            self._require_idle()
            entry = next((b for b in self._backups() if b["name"] == backup), None)
            if not entry:
                raise HangarError(f"no such backup: {backup}", 404)
            if entry["kind"] == "changes":
                self._require_nothing_staged()
            sha, restored = entry["sha"], f"restored-{entry['sha'][:8]}"
            if entry["kind"] == "commit":
                code, out = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{restored}",
                                      ok=(0, 1, 128))
                if code or out.decode().strip() != sha:
                    self._do("branch", restored, sha)
            elif self._commit_id(sha) and self._text("rev-parse", f"{sha}^") == self._head():
                restored = ""
                self._attempt("stash", "apply", sha)
            else:
                self._require_room_for(sha)
                self._do("stash", "branch", restored, sha)
            return {"restored": restored, "status": self._status()}
