"""Run .github/workflows/*.yml for hosted repositories, each job in its own Docker container.

A container has no network, none of this machine's files or environment, and limits on memory,
processor and processes; it is removed when the job ends. Nothing ever runs on the host: if
Docker is not there, the run fails. Actions are off until the owner enables them per repository
from the CLI.
"""

import contextlib
import fnmatch
import io
import os
import posixpath
import re
import secrets
import subprocess
import tarfile
import tempfile
import threading
import time
import traceback
from pathlib import Path

from . import gitio
from .gitio import HangarError

MARKER = "hangar-actions-enabled"
JOB_TIMEOUT = 30 * 60  # seconds, and the most a workflow may ask for
LOG_LIMIT = 200_000
OUTPUT_LIMIT = 5_000_000
IMAGE = "python:3.12-slim"  # the server owner may choose another with HANGAR_ACTIONS_IMAGE
WORKSPACE_LIMIT = 1024 ** 3  # bytes: the size of /workspace and of /tmp
DOCKER_TIMEOUT = 120  # seconds for any docker command other than a step
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class Unsupported(Exception):
    """Why a run cannot go ahead; the text goes into its log."""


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
    class Loader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            # Refused before anything is built: merge keys copy what an alias points at, so a
            # few nested lines can take all the memory.
            if self.check_event(yaml.AliasEvent):
                raise Unsupported("YAML aliases are not supported")
            return super().compose_node(parent, index)

    try:
        data = yaml.load(text, Loader=Loader)  # a SafeLoader
    except Unsupported:
        raise
    except Exception as error:  # odd tags and numbers make PyYAML raise more than YAMLError
        raise Unsupported(f"invalid YAML: {str(error)[:500] or type(error).__name__}") from None
    if not isinstance(data, dict):
        raise Unsupported("the workflow is not a mapping")
    return data


def _plain(value, what):
    """A single value as text.

    Lists and mappings are refused: through YAML aliases a few lines can stand for gigabytes.
    """
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        raise Unsupported(f"`{what}` must be a single value")
    try:
        return str(value).lower() if isinstance(value, bool) else str(value)
    except ValueError:  # a number too long to write out
        raise Unsupported(f"`{what}` is too large a number") from None


def _triggers(data):
    on = data.get("on", data.get(True))  # YAML 1.1 reads a bare `on` as true
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {_plain(name, "on"): None for name in on}
    if isinstance(on, dict):
        return on
    raise Unsupported("`on` is missing")


def _matches(filters, event, branch, tag):
    if not filters:
        return True
    if not isinstance(filters, dict):
        raise Unsupported("the filters of a trigger must be a mapping")
    allowed = {"branches", "branches-ignore"} | ({"tags"} if event == "push" else set())
    unknown = set(filters) - allowed
    if unknown:
        raise Unsupported("unsupported filter: " + ", ".join(sorted(map(str, unknown))))

    def any_match(name, patterns):
        if not isinstance(patterns or [], list):
            raise Unsupported("branch and tag filters must be lists")
        return any(fnmatch.fnmatchcase(name, _plain(p, "filter")) for p in patterns or [])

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
    result = {}
    for key, value in values.items():
        text = _plain(value, what)
        if not _ENV_NAME.fullmatch(str(key)) or "${{" in text:
            raise Unsupported(f"unsupported value in `{what}`: {key} (expressions are not supported)")
        result[str(key)] = text
    return result


def _only(mapping, allowed, what):
    unknown = [str(k) for k in mapping if k not in allowed]
    if unknown:
        raise Unsupported(f"unsupported {what} key: {', '.join(unknown)}")


def _timeout(minutes):
    if minutes is None:
        return JOB_TIMEOUT
    # The comparison is written this way round so that .nan is refused too.
    if (isinstance(minutes, bool) or not isinstance(minutes, (int, float))
            or not 0 < minutes <= JOB_TIMEOUT / 60):
        raise Unsupported(f"timeout-minutes must be above 0 and at most {JOB_TIMEOUT // 60}")
    return minutes * 60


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
        steps = []  # (title, script or None, env, working directory or the action used)
        for step in job_steps:
            if not isinstance(step, dict):
                raise Unsupported(f"a step in {name} is not a mapping")
            _only(step, {"name", "id", "run", "uses", "with", "env", "shell",
                         "working-directory"}, "step")
            title = _plain(step.get("name"), "name")
            if "run" in step:
                if step.get("shell", "bash") not in ("bash", "sh"):
                    raise Unsupported("unsupported shell: only bash and sh")
                script = _plain(step["run"], "run")
                directory = _plain(step.get("working-directory", "."), "working-directory")
                if "${{" in script or "${{" in directory:
                    raise Unsupported("${{ }} expressions are not supported")
                steps.append((title or script.strip().split("\n")[0][:60], script,
                              _env(step.get("env"), "env"), directory))
            else:
                uses = _plain(step.get("uses"), "uses")
                action = uses.split("@")[0]
                if action != "actions/checkout" and not action.startswith("actions/setup-"):
                    raise Unsupported(f"unsupported step, uses: {uses or '(nothing)'}")
                if action == "actions/checkout" and step.get("with"):
                    raise Unsupported("actions/checkout options are not supported")
                steps.append((title or uses, None, {}, action))
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else needs
        if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
            raise Unsupported("`needs` must name jobs")
        planned[name] = {"needs": needs, "env": {**shared, **_env(job.get("env"), "env")},
                         "steps": steps, "timeout": _timeout(job.get("timeout-minutes"))}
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
        status, log = "queued", ""
        try:
            triggers = _triggers(_load(text))
            if event not in triggers or not _matches(triggers[event], event, branch, tag):
                continue
        except Unsupported as error:
            status, log = "failure", str(error)
        except Exception as error:  # whatever the file holds, a push or merge must still finish
            status, log = "failure", f"could not read this workflow: {type(error).__name__}"
        ids.append(_insert(forge, repo, name, event, ref, sha, status, log))
    return ids


def _dispatchable(text):
    try:
        return "workflow_dispatch" in _triggers(_load(text))
    except Exception:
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


# Docker

def image():
    return os.environ.get("HANGAR_ACTIONS_IMAGE") or IMAGE


def _program():
    # Not shutil.which: before Python 3.12, on Windows, it looks in the current folder first,
    # which may be someone's checkout. Only folders named in full are searched.
    name = "docker.exe" if os.name == "nt" else "docker"
    for folder in os.get_exec_path():
        program = os.path.join(folder, name)
        if os.path.isabs(folder) and os.path.isfile(program) and os.access(program, os.X_OK):
            return program
    raise Unsupported("Actions need Docker, which was not found. Install Docker Desktop and "
                      "start it.")


def _docker(*args, input=None):
    """Run one docker command, raising Unsupported with docker's own words if it fails."""
    try:
        proc = subprocess.run([_program(), *args], input=input, capture_output=True,
                              timeout=DOCKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Unsupported("Docker did not answer. Restart it, then run this again.") from None
    if proc.returncode:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise Unsupported(lines[-1] if lines else "docker failed")
    return proc.stdout


def sandbox_problem():
    """Why jobs cannot run on this machine, or None."""
    try:
        _docker("image", "inspect", "--format", "{{.Id}}", image())
    except Unsupported as error:
        if "no such image" in str(error).lower():
            return f"Actions need the job image. Download it once with: docker pull {image()}"
        return f"Actions need Docker to be running. {error}"
    return None


def _start_container(name, home, seconds):
    """A container that waits for work, and ends by itself after `seconds` if Hangar dies."""
    processors = "2" if (os.cpu_count() or 1) > 1 else "1"
    _docker("run", "-d", "--rm", "--init", "--pull=never", "--name", name,
            "--label", f"hangar.home={home}",
            "--network", "none", "--user", "1000:1000", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only",
            "--memory", "2g", "--memory-swap", "2g", "--cpus", processors, "--pids-limit", "512",
            "--tmpfs", f"/workspace:exec,mode=1777,size={WORKSPACE_LIMIT}",
            "--tmpfs", f"/tmp:exec,mode=1777,size={WORKSPACE_LIMIT}",
            "--log-driver", "none", "--entrypoint", "sleep", image(), str(int(seconds)))


def _send_files(name, git_dir, sha):
    """Unpack the commit's files into the container, straight from the repository.

    Nothing is checked out on this machine, so no setting here (line endings, filters,
    export-ignore) changes what the job sees: it gets the committed bytes. The .git folder and
    submodules are not included.
    """
    entries = []
    listing = gitio.run(git_dir, "ls-tree", "-r", "-l", "-z", "--full-tree", sha)[1]
    for record in listing.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, kind, blob, size = meta.split()
            if kind == b"blob":
                entries.append((mode, blob, int(size), path.decode("utf-8", "surrogateescape")))
    if sum(entry[2] for entry in entries) > WORKSPACE_LIMIT:
        raise Unsupported("the repository is larger than the job's workspace")
    command = [_program(), "exec", "-i", name, "tar", "-xf", "-", "-C", "/workspace"]
    with tempfile.TemporaryFile() as errors:
        reader = subprocess.Popen(["git", "--git-dir", str(git_dir), "cat-file", "--batch"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        unpack = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=errors, stderr=errors)
        stuck = threading.Timer(DOCKER_TIMEOUT, unpack.kill)  # or writing could block for ever
        stuck.start()
        try:
            with tarfile.open(fileobj=unpack.stdin, mode="w|") as archive:
                for mode, blob, size, path in entries:
                    reader.stdin.write(blob + b"\n")
                    reader.stdin.flush()
                    reader.stdout.readline()  # "<id> blob <size>"
                    data = reader.stdout.read(size + 1)[:-1]  # the content and a newline
                    info = tarfile.TarInfo(path)
                    info.mtime = int(time.time())
                    if mode == b"120000":
                        info.type = tarfile.SYMTYPE
                        info.linkname = data.decode("utf-8", "surrogateescape")
                        archive.addfile(info)
                    else:
                        info.size = size
                        info.mode = 0o755 if mode == b"100755" else 0o644
                        archive.addfile(info, io.BytesIO(data))
            unpack.stdin.close()
            failed = unpack.wait() != 0
        except OSError:  # the other end went away
            failed = True
        finally:
            stuck.cancel()
            for proc in (reader, unpack):
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                for pipe in (proc.stdin, proc.stdout):
                    if pipe:
                        with contextlib.suppress(OSError):
                            pipe.close()
        if failed:
            errors.seek(0)
            said = errors.read().decode("utf-8", "replace").strip()[-500:]
            raise Unsupported(f"could not copy the files into the container. {said}")


# Running

def _run_step(name, script, directory, env, deadline, scratch):
    """Returns (ok, output)."""
    _docker("exec", "-i", name, "sh", "-c", "cat > /tmp/hangar-step.sh",
            input=script.replace("\r\n", "\n").encode())
    command = [_program(), "exec", "-w", directory]
    for key, value in env.items():
        command += ["-e", f"{key}={value}"]  # always with =, or docker copies it from this machine
    command += [name, "bash", "--noprofile", "--norc", "-eo", "pipefail", "/tmp/hangar-step.sh"]
    output = scratch / "step.log"
    problem = None
    with open(output, "wb") as sink:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=sink,
                                stderr=subprocess.STDOUT)
        try:
            while proc.poll() is None and not problem:
                if time.monotonic() > deadline:
                    problem = "timed out"
                elif output.stat().st_size > OUTPUT_LIMIT:
                    problem = "produced too much output"
                else:
                    time.sleep(0.05)
        finally:
            if proc.poll() is None:
                proc.kill()  # first, so that a flood stops filling this disk at once
                with contextlib.suppress(Unsupported):  # the step itself runs on until this
                    _docker("kill", name)
            proc.wait()
    with open(output, "rb") as source_log:
        source_log.seek(max(0, output.stat().st_size - LOG_LIMIT))
        text = source_log.read().decode("utf-8", "replace").replace("\r\n", "\n")
    if problem:
        return False, f"{text}\nThe step {problem} and was stopped.\n"
    if proc.returncode:
        return False, f"{text}\nThe step failed with exit code {proc.returncode}.\n"
    return True, text


def _run_job(home, git_dir, run, name, job, timeout, log):
    container = f"hangar-job-{run['id']}-{secrets.token_hex(4)}"
    log.append(f"== job {name} (in a {image()} container, without network)\n")
    try:  # starting is inside: docker can time out after the container is already there
        _start_container(container, home, job["timeout"] + 2 * DOCKER_TIMEOUT)
        _send_files(container, git_dir, run["sha"])
        env = {
            "HOME": "/tmp", "CI": "true", "HANGAR": "true", "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": run["event"], "GITHUB_SHA": run["sha"], "GITHUB_REF": run["ref"],
            "GITHUB_REF_NAME": run["ref"].split("/", 2)[-1], "GITHUB_REPOSITORY": run["repo"],
            "GITHUB_WORKSPACE": "/workspace"}
        deadline = time.monotonic() + min(timeout or job["timeout"], job["timeout"])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            for title, script, step_env, directory in job["steps"]:
                log.append(f"-- {title}\n")
                if script is None:
                    log.append("the files are already there\n" if directory == "actions/checkout"
                               else "using what the image has\n")
                    continue
                workdir = posixpath.normpath(posixpath.join("/workspace", directory))
                try:
                    if not f"{workdir}/".startswith("/workspace/"):
                        raise Unsupported("outside the workspace")
                    _docker("exec", container, "test", "-d", workdir)
                except Unsupported:
                    log.append(f"invalid working-directory: {directory}\n")
                    return False
                log.append("".join(f"$ {line}\n" for line in script.strip().split("\n")))
                ok, output = _run_step(container, script, workdir,
                                       {**env, **job["env"], **step_env}, deadline, Path(temp))
                log.append(output)
                if not ok:
                    return False
        return True
    finally:
        with contextlib.suppress(Unsupported):  # already gone after a time-out
            _docker("kill", container)  # --rm then removes it, with anything left running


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
        problem = sandbox_problem()
        if problem:
            raise Unsupported(problem)
        failed = set()
        for name, job in jobs:
            if failed & set(job["needs"]):
                log.append(f"== job {name} skipped: a job it needs failed\n")
                failed.add(name)
            elif not _run_job(forge.home, directory, run, name, job, timeout, log):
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


def recover(forge):
    """Mark what was running when the server last stopped. Once, before any worker starts."""
    with forge._db(write=True) as db:
        db.execute("UPDATE runs SET status='interrupted' WHERE status='running'")


def worker(forge, stop):
    """Run queued work until `stop` is set. `hangar serve` starts one or more."""
    while not stop.is_set():
        try:
            run_queued(forge)
        except Exception:
            traceback.print_exc()
        stop.wait(1)
