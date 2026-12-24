"""Run .github/workflows/*.yml for hosted repositories.

This runs commands from the repository on this machine. It is not a sandbox, so it is
off until the owner enables it per repository from the CLI.
"""

import contextlib
import fnmatch
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import traceback
from pathlib import Path

from . import gitio
from .gitio import HangarError

MARKER = "hangar-actions-enabled"
JOB_TIMEOUT = 30 * 60
LOG_LIMIT = 200_000
OUTPUT_LIMIT = 5_000_000
_ENV_KEPT = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "LANG", "LC_ALL",
             "PROGRAMFILES", "PROGRAMDATA")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class Unsupported(Exception):
    pass


def enabled(git_dir):
    return (Path(git_dir) / MARKER).exists()


def set_enabled(git_dir, on):
    marker = Path(git_dir) / MARKER
    if on:
        marker.write_text("Actions are enabled for this repository.\n", "utf-8")
    else:
        marker.unlink(missing_ok=True)


def require_enabled(git_dir, repo):
    if not enabled(git_dir):
        raise HangarError(f"Actions are off. Enable them with: hangar actions enable {repo}", 409)


# Workflow files

def _load(text):
    try:
        import yaml
    except ImportError:
        raise Unsupported("Actions need PyYAML: pip install pyyaml") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise Unsupported(f"invalid YAML: {error}") from None
    if not isinstance(data, dict):
        raise Unsupported("the workflow is not a mapping")
    return data


def _triggers(data):
    on = data.get("on", data.get(True))  # YAML 1.1 reads a bare `on` as true
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {name: None for name in on}
    if isinstance(on, dict):
        return on
    raise Unsupported("`on` is missing")


def _matches(filters, event, branch, tag):
    if not filters:
        return True
    allowed = {"branches", "branches-ignore"} | ({"tags"} if event == "push" else set())
    unknown = set(filters) - allowed
    if unknown:
        raise Unsupported("unsupported filter: " + ", ".join(sorted(map(str, unknown))))

    def any_match(name, patterns):
        return any(fnmatch.fnmatchcase(name, str(p)) for p in patterns or [])

    if tag:
        return any_match(tag, filters.get("tags"))
    if "branches" in filters:
        return any_match(branch, filters["branches"])
    if "branches-ignore" in filters:
        return not any_match(branch, filters["branches-ignore"])
    return "tags" not in filters


def workflow_files(git_dir, sha):
    """[(file name, text)] at a commit."""
    try:
        entries = gitio.tree(git_dir, sha, ".github/workflows")
    except HangarError:
        return []
    return [(e["name"], gitio.blob(git_dir, sha, ".github/workflows/" + e["name"])["text"] or "")
            for e in entries if e["type"] == "file" and e["name"].endswith((".yml", ".yaml"))]


def _env(values, what):
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise Unsupported(f"`{what}` must be a mapping")
    for key, value in values.items():
        if not _ENV_NAME.fullmatch(str(key)) or "${{" in str(value):
            raise Unsupported(f"unsupported value in `{what}`: {key} (expressions are not supported)")
    return {str(k): str(v).lower() if isinstance(v, bool) else str(v) for k, v in values.items()}


def _only(mapping, allowed, what):
    unknown = [str(k) for k in mapping if k not in allowed]
    if unknown:
        raise Unsupported(f"unsupported {what} key: {', '.join(unknown)}")


def plan(data):
    """Validate the whole workflow before running any of it. Returns jobs in `needs` order."""
    _only(data, {"name", "on", True, "env", "jobs", "permissions", "run-name", "concurrency"},
          "workflow")
    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise Unsupported("the workflow has no jobs")
    shared = _env(data.get("env"), "env")
    planned = {}
    for name, job in jobs.items():
        if not isinstance(job, dict):
            raise Unsupported(f"job {name} is not a mapping")
        _only(job, {"name", "runs-on", "needs", "env", "steps", "timeout-minutes", "permissions"},
              "job")
        job_steps = job.get("steps")
        if not isinstance(job_steps, list) or not job_steps:
            raise Unsupported(f"job {name} has no steps")
        steps = []
        for step in job_steps:
            if not isinstance(step, dict):
                raise Unsupported(f"a step in {name} is not a mapping")
            _only(step, {"name", "id", "run", "uses", "with", "env", "shell",
                         "working-directory"}, "step")
            if "run" in step:
                if step.get("shell", "bash") not in ("bash", "sh"):
                    raise Unsupported(f"unsupported shell: {step['shell']}")
                script = str(step["run"])
                if "${{" in script or "${{" in str(step.get("working-directory", "")):
                    raise Unsupported("${{ }} expressions are not supported")
                steps.append((step.get("name") or script.strip().split("\n")[0][:60], script,
                              _env(step.get("env"), "env"), str(step.get("working-directory", "."))))
            else:
                uses = str(step.get("uses", ""))
                action = uses.split("@")[0]
                if action != "actions/checkout" and not action.startswith("actions/setup-"):
                    raise Unsupported(f"unsupported step, uses: {uses or '(nothing)'}")
                if action == "actions/checkout" and step.get("with"):
                    raise Unsupported("actions/checkout options are not supported")
                steps.append((step.get("name") or uses, None, {}, "."))
        needs = job.get("needs") or []
        minutes = job.get("timeout-minutes")
        planned[name] = {"needs": [needs] if isinstance(needs, str) else list(needs),
                         "env": {**shared, **_env(job.get("env"), "env")}, "steps": steps,
                         "timeout": float(minutes) * 60 if minutes else JOB_TIMEOUT}
    ordered, seen = [], set()
    while len(ordered) < len(planned):
        ready = [n for n, j in planned.items() if n not in seen and set(j["needs"]) <= seen]
        if not ready:
            raise Unsupported("`needs` refers to a missing job or goes in a circle")
        ordered += [(n, planned[n]) for n in ready]
        seen.update(ready)
    return ordered


# Queue

def _now():
    from .local import now
    return now()


def _insert(forge, repo, workflow, event, ref, sha, status="queued", log=""):
    with forge._db(write=True) as db:
        return db.execute(
            "INSERT INTO runs (repo, workflow, event, ref, sha, status, log, created) "
            "VALUES (?,?,?,?,?,?,?,?)", (repo, workflow, event, ref, sha, status, log, _now())
        ).lastrowid


def enqueue(forge, repo, ref, sha, event, base=None):
    """Queue every workflow that listens for this event. `ref` is refs/heads/x or refs/tags/x.

    For pull requests, branch filters apply to `base`, the branch being merged into.
    """
    directory = forge.path(repo)
    if not enabled(directory):
        return []
    branch = base or (ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None)
    tag = ref.removeprefix("refs/tags/") if ref.startswith("refs/tags/") else None
    ids = []
    for name, text in workflow_files(directory, sha):
        try:
            data = _load(text)
            triggers = _triggers(data)
            if event in triggers and _matches(triggers[event], event, branch, tag):
                ids.append(_insert(forge, repo, name, event, ref, sha))
        except Unsupported as error:
            ids.append(_insert(forge, repo, name, event, ref, sha, "failure", str(error)))
    return ids


def _dispatchable(text):
    try:
        return "workflow_dispatch" in _triggers(_load(text))
    except Unsupported:
        return True  # run it, so that the problem shows up


def queue_manual(forge, repo, ref, sha, workflow=None):
    directory = forge.path(repo)
    require_enabled(directory, repo)
    files = workflow_files(directory, sha)
    if workflow:
        names = [name for name, _ in files if name == workflow]
    else:
        names = [name for name, text in files if _dispatchable(text)]
    if not names:
        raise HangarError("no matching workflow: add `workflow_dispatch` to one, "
                          "or name it with --workflow", 404)
    return [_insert(forge, repo, n, "workflow_dispatch", ref, sha) for n in names]


# Running

def bash_path():
    """Git's own bash on Windows: `bash` on PATH there may be WSL."""
    if os.name == "nt":
        out = subprocess.run(["git", "--exec-path"], capture_output=True, text=True).stdout.strip()
        candidate = Path(out).parents[2] / "bin" / "bash.exe"
        if candidate.exists():
            return str(candidate)
    found = shutil.which("bash")
    if not found:
        raise Unsupported("bash was not found")
    return found


_SUSPENDED = 0x00000004  # CREATE_SUSPENDED


def _contain(proc):
    """Return a function that kills the step and everything it started.

    On Windows the process was started suspended: it joins a job object before it can
    create a child. (`taskkill /T` misses the children of Git's bash.)
    """
    if os.name != "nt":
        def kill_group():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        return kill_group

    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    handle = int(proc._handle)
    job = kernel32.CreateJobObjectW(None, None)
    if not job or not kernel32.AssignProcessToJobObject(job, handle):
        proc.kill()
        raise Unsupported("Windows would not let Hangar contain the step")
    ntdll.NtResumeProcess(handle)

    def kill_job():
        kernel32.TerminateJobObject(job, 1)
        kernel32.CloseHandle(job)
    return kill_job


def _run_step(script, cwd, env, deadline, scratch):
    """Returns (ok, output)."""
    source = scratch / "step.sh"
    source.write_bytes(script.replace("\r\n", "\n").encode())
    output = scratch / "step.log"
    problem = None
    with open(output, "wb") as sink:
        proc = subprocess.Popen(
            [bash_path(), "--noprofile", "--norc", "-eo", "pipefail", source.as_posix()],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=_SUSPENDED if os.name == "nt" else 0)
        kill = _contain(proc)
        try:
            while proc.poll() is None and not problem:
                if time.monotonic() > deadline:
                    problem = "timed out"
                elif output.stat().st_size > OUTPUT_LIMIT:
                    problem = "produced too much output"
                else:
                    time.sleep(0.05)
        finally:
            kill()  # also ends anything a finished step left in the background
            proc.wait()
    with open(output, "rb") as source_log:
        source_log.seek(max(0, output.stat().st_size - LOG_LIMIT))
        text = source_log.read().decode("utf-8", "replace").replace("\r\n", "\n")
    if problem:
        return False, f"{text}\nThe step {problem} and was stopped.\n"
    if proc.returncode:
        return False, f"{text}\nThe step failed with exit code {proc.returncode}.\n"
    return True, text


def _run_job(git_dir, run, name, job, timeout, log):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        scratch = Path(temp)
        work, home = scratch / "work", scratch / "home"
        home.mkdir()
        subprocess.run(["git", "clone", "--quiet", "--no-checkout", str(git_dir), str(work)],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "checkout", "--quiet", run["sha"]],
                       check=True, capture_output=True)
        env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEPT}
        env.update({
            "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home),
            "LOCALAPPDATA": str(home), "TEMP": temp, "TMP": temp, "TMPDIR": temp,
            "CI": "true", "HANGAR": "true", "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": run["event"], "GITHUB_SHA": run["sha"], "GITHUB_REF": run["ref"],
            "GITHUB_REF_NAME": run["ref"].split("/", 2)[-1], "GITHUB_REPOSITORY": run["repo"],
            "GITHUB_WORKSPACE": str(work)})
        deadline = time.monotonic() + min(timeout or job["timeout"], job["timeout"])
        log.append(f"== job {name} (runs on this machine)\n")
        for title, script, step_env, directory in job["steps"]:
            log.append(f"-- {title}\n")
            if script is None:
                log.append("already checked out\n" if "checkout" in title
                           else "using the installed version\n")
                continue
            cwd = (work / directory).resolve()
            if not cwd.is_relative_to(work.resolve()) or not cwd.is_dir():
                log.append(f"invalid working-directory: {directory}\n")
                return False
            log.append("".join(f"$ {line}\n" for line in script.strip().split("\n")))
            ok, output = _run_step(script, cwd, {**env, **job["env"], **step_env},
                                   deadline, scratch)
            log.append(output)
            if not ok:
                return False
    return True


def execute(forge, run_id, timeout=None):
    """Claim one queued run and execute it. Does nothing if someone else took it."""
    with forge._db(write=True) as db:
        claimed = db.execute("UPDATE runs SET status='running' WHERE id=? AND status='queued'",
                             (run_id,)).rowcount
        run = dict(db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone() or {})
    if not claimed:
        return
    log, status = [], "failure"
    try:
        directory = forge.path(run["repo"])
        require_enabled(directory, run["repo"])
        texts = dict(workflow_files(directory, run["sha"]))
        jobs = plan(_load(texts[run["workflow"]]))
        failed = set()
        for name, job in jobs:
            if failed & set(job["needs"]):
                log.append(f"== job {name} skipped: a job it needs failed\n")
                failed.add(name)
            elif not _run_job(directory, run, name, job, timeout, log):
                failed.add(name)
        status = "failure" if failed else "success"
    except (Unsupported, HangarError) as error:
        log.append(str(error) + "\n")
    except Exception as error:  # a broken run must not stop the queue
        traceback.print_exc()
        log.append(f"Hangar could not run this: {error}\n")
    text = "".join(log)[-LOG_LIMIT:]
    with forge._db(write=True) as db:
        db.execute("UPDATE runs SET status=?, log=?, finished=? WHERE id=?",
                   (status, text, _now(), run_id))
    return status


def finish(forge, repo, run_id):
    """Run it here, or wait if the server's worker took it first. Returns the finished run."""
    execute(forge, run_id)
    while (run := forge.get_run(repo, run_id))["status"] in ("queued", "running"):
        time.sleep(0.5)
    return run


def run_queued(forge, timeout=None):
    with forge._db() as db:
        ids = [r[0] for r in db.execute("SELECT id FROM runs WHERE status='queued' ORDER BY id")]
    for run_id in ids:
        execute(forge, run_id, timeout)


def worker(forge, stop):
    """Run queued work until `stop` is set. Started by `hangar serve`."""
    with forge._db(write=True) as db:
        db.execute("UPDATE runs SET status='interrupted' WHERE status='running'")
    while not stop.is_set():
        try:
            run_queued(forge)
        except Exception:
            traceback.print_exc()
        stop.wait(1)
