"""Actions on hosted repositories: real pushes, and real containers where Docker is available."""

import contextlib
import io
import os
import shutil
import subprocess
import time
import unittest
from unittest import mock

from hangar import actions, cli, gitio
from hangar.local import LocalForge
from test_hosting import Hosted, git

WORKFLOW = """
name: ci
on: {triggers}
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
{steps}
"""

# Container tests are skipped where there is no sandbox, unless CI says they have to run.
PROBLEM = actions.sandbox_problem()
needs_containers = unittest.skipIf(PROBLEM and not os.environ.get("HANGAR_REQUIRE_SANDBOX"),
                                   f"no sandbox here: {PROBLEM}")


def steps(*commands):
    return "\n".join(f"      - run: |\n          {command}" for command in commands)


class Repo(Hosted):
    def push_workflow(self, commands=("echo hello-from-actions",), triggers="push",
                      branch="feature", text=None):
        git(self.work, "switch", "-q", branch)
        self.commit(".github/workflows/ci.yml",
                    text or WORKFLOW.format(triggers=triggers, steps=steps(*commands)), "workflow")
        git(self.work, "push", "-q", "origin", branch)

    def enable(self):
        actions.set_enabled(self.forge.path("demo"), True)

    def run_all(self, **kwargs):
        actions.run_queued(self.forge, **kwargs)
        return [self.forge.get_run("demo", r["id"]) for r in self.forge.list_runs("demo")]

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()


class Rules(Repo):
    """What is decided before any container starts."""

    def test_off_by_default(self):
        self.push_workflow()
        self.assertEqual(self.run_all(), [])
        self.assertRaisesRegex(Exception, "Actions are off", self.forge.run_workflow, "demo")

    def test_without_docker_the_run_fails_and_nothing_runs_on_this_machine(self):
        self.enable()
        marker = self.root / "ran-on-the-host"
        self.push_workflow(commands=(f"touch '{marker.as_posix()}'",))
        missing = actions.Unsupported("Actions need Docker, which was not found.")
        with mock.patch("hangar.actions._program", side_effect=missing):  # not installed
            [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertIn("Docker", run["log"])
        self.forge.rerun("demo", run["id"])
        with mock.patch.dict(os.environ, DOCKER_HOST="tcp://127.0.0.1:1"):  # not running
            run = self.run_all()[0]
        self.assertEqual(run["status"], "failure")
        self.assertIn("Docker", run["log"])
        self.assertFalse(marker.exists())

    def test_unsupported_syntax_fails_visibly(self):
        self.enable()
        head = "on: push\njobs:\n  a:\n    steps:\n"
        for text, reason in (
                (head + "      - run: echo ${{ github.sha }}\n", "expressions"),
                (head + "      - uses: someone/thing@v1\n", "uses: someone/thing"),
                (head + "      - run: echo\n        if: always()\n", "if"),
                ("on: push\njobs:\n  a:\n    strategy: {matrix: {v: [1]}}\n"
                 "    steps: [{run: echo}]\n", "strategy")):
            self.push_workflow(text=text)
            run = self.run_all()[0]
            self.assertEqual(run["status"], "failure", text)
            self.assertIn(reason, run["log"])

    def test_broken_yaml_is_reported(self):
        self.enable()
        for text in ("on: [push\n", "[" * 100_000):
            self.push_workflow(text=text)
            self.assertEqual(self.run_all()[0]["status"], "failure")

    def test_branch_filter(self):
        self.enable()
        self.push_workflow(triggers="{push: {branches: [main]}}")
        self.assertEqual(self.run_all(), [])

    def test_unsupported_pull_request_filter_fails_visibly(self):
        self.enable()
        self.push_workflow(triggers="{pull_request: {paths: [src/**]}}")
        self.forge.create_pr("demo", "Greet", "feature")
        [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertIn("paths", run["log"])

    def test_a_time_limit_is_more_than_nothing_and_at_most_thirty_minutes(self):
        def plan(minutes):
            job = {"steps": [{"run": "echo"}], "timeout-minutes": minutes}
            return actions.plan({"on": "push", "jobs": {"a": job}})

        for minutes in (0, -1, 31, float("nan"), float("inf"), "ten", True):
            with self.assertRaises(actions.Unsupported, msg=repr(minutes)):
                plan(minutes)
        self.assertEqual([plan(m)[0][1]["timeout"] for m in (5, 30, None)], [300, 1800, 1800])

    def test_only_plain_values_are_accepted(self):
        # A nested value can be enormous once written out, thanks to YAML aliases.
        for step in ({"run": ["echo"]}, {"run": "x", "env": {"A": ["b"]}}, {"uses": ["actions/x"]},
                     {"run": "x", "working-directory": {"a": 1}}, {"run": "x", "name": ["n"]}):
            with self.assertRaises(actions.Unsupported, msg=str(step)):
                actions.plan({"on": "push", "jobs": {"a": {"steps": [step]}}})
        with self.assertRaises(actions.Unsupported):
            actions.plan({"on": "push", "jobs": {"a": {"needs": [{}], "steps": [{"run": "x"}]}}})
        with self.assertRaises(actions.Unsupported):
            actions._matches({"branches": [["main"]]}, "push", "main", None)

    def test_yaml_aliases_are_refused_before_anything_is_expanded(self):
        # Merge keys are written out while loading, so a few nested lines can take all memory.
        text = "a: &a {x: 1}\nb: &b {<<: [*a, *a]}\nc: {<<: [*b, *b]}\n"
        self.assertRaisesRegex(actions.Unsupported, "aliases", actions._load, text)
        self.assertEqual(actions._load("a: &a {x: 1}\n"), {"a": {"x": 1}})  # an anchor alone is fine

    def test_a_workflow_that_cannot_be_read_never_breaks_a_merge(self):
        self.enable()
        for text in ('on: push\nx: !!int ""\n', "on: push\nx: !!timestamp x\n",
                     "on:\n  push: {0x" + "f" * 6000 + ": 1}\n"):
            self.push_workflow(text=text)
            self.assertEqual(self.run_all()[0]["status"], "failure", text[:40])
        self.forge.create_pr("demo", "Greet", "feature")
        self.assertEqual(self.forge.merge_pr("demo", 1)["state"], "merged")
        self.assertRaises(actions.Unsupported, actions._plain, int("f" * 6000, 16), "name")

    def test_docker_has_to_be_found_by_a_full_path(self):
        (self.root / ("docker.exe" if os.name == "nt" else "docker")).write_bytes(b"")
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", ""])}):
            self.assertRaisesRegex(actions.Unsupported, "Docker", actions._program)

    @unittest.skipUnless(os.name == "nt", "only Windows looks for programs in the current folder")
    def test_programs_in_the_current_folder_are_not_run(self):
        checkout = self.root / "someone-elses-checkout"
        checkout.mkdir()
        harmless = os.path.join(os.environ["SystemRoot"], "System32", "whoami.exe")
        for name in ("git.exe", "docker.exe"):
            shutil.copy(harmless, checkout / name)
        os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)  # some shells set it; most don't
        previous = os.getcwd()
        os.chdir(checkout)
        self.addCleanup(os.chdir, previous)
        code, out = self.cli("log", "demo")  # would run the stand-in git
        self.assertEqual(code, 0, out)
        self.assertIn("first", out)
        try:
            found = actions._program()
        except actions.Unsupported:
            found = None  # no real Docker on this machine
        self.assertNotEqual(found and os.path.dirname(found), str(checkout))

    def test_web_api_cannot_enable_actions(self):
        status, _ = self.request("/api/set_actions", {"repo": "demo", "enabled": True})
        self.assertEqual(status, 404)
        self.assertFalse(actions.enabled(self.forge.path("demo")))


@needs_containers
class Containers(Repo):
    def containers(self):
        return subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=hangar.home={self.forge.home}"],
            capture_output=True, text=True, check=True).stdout.split()

    def assert_no_container_is_left(self):
        deadline = time.monotonic() + 20
        while self.containers() and time.monotonic() < deadline:
            time.sleep(0.5)
        self.assertEqual(self.containers(), [])

    def test_push_runs_and_passes(self):
        self.enable()
        self.push_workflow(commands=("cat src/app.py", "echo \"on $GITHUB_REF_NAME\""))
        [run] = self.run_all()
        self.assertEqual((run["status"], run["event"], run["branch"]), ("success", "push", "feature"),
                         run["log"])
        self.assertIn("print('two')", run["log"])
        self.assertIn("on feature", run["log"])
        self.assert_no_container_is_left()

    def test_failing_step_stops_the_job(self):
        self.enable()
        self.push_workflow(commands=("exit 3", "echo not-\"\"reached"))
        [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertIn("exit code 3", run["log"])
        self.assertNotIn("not-reached", run["log"])

    def test_a_job_is_shut_in(self):
        self.enable()
        secret = self.root / "host-secret.txt"
        secret.write_text("topsecret-on-the-host")
        os.environ["GITHUB_TOKEN"] = "s3cret-token"  # restored by the test's clean-up
        self.push_workflow(commands=(
            'echo "uid=$(id -u) caps=$(grep CapEff /proc/self/status | cut -f2) '
            'nnp=$(grep NoNewPrivs /proc/self/status | cut -f2)"',
            'echo "links=$(ls /sys/class/net | tr "\\n" ,)"',
            'echo "root=$(touch /usr/x 2>/dev/null && echo writable || echo readonly) '
            'socket=$(test -e /var/run/docker.sock && echo yes || echo no)"',
            'echo "net=$(python -c \'import socket; socket.create_connection(("1.1.1.1", 53), 2)\' '
            '2>/dev/null && echo online || echo offline)"',
            f'echo "host=$(cat "{secret.as_posix()}" 2>/dev/null || echo absent)"',
            'echo "mem=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null || '
            'cat /sys/fs/cgroup/memory.max) pids=$(cat /sys/fs/cgroup/pids/pids.max 2>/dev/null || '
            'cat /sys/fs/cgroup/pids.max)"',
            "env"))
        [run] = self.run_all()
        self.assertEqual(run["status"], "success", run["log"])
        for expected in ("uid=1000 caps=0000000000000000 nnp=1", "links=lo,\n",
                         "root=readonly socket=no", "net=offline", "host=absent",
                         "mem=2147483648 pids=512", "\nGITHUB_WORKSPACE=/workspace\n",
                         "\nHOME=/tmp\n"):
            self.assertIn(expected, run["log"])
        for hidden in ("topsecret-on-the-host", "s3cret-token"):
            self.assertNotIn(hidden, run["log"])

    def test_the_committed_files_arrive_as_they_are(self):
        self.enable()
        repo = self.forge.path("demo")
        gitio.run(repo, "config", "core.autocrlf", "true")  # must make no difference
        git(self.work, "switch", "-q", "feature")
        git(self.work, "config", "core.autocrlf", "false")
        for path, data in (
                ("run.sh", b"#!/bin/sh\necho ran-the-script\n"),
                (".gitattributes", b"ignored.txt export-ignore\n*.txt text eol=crlf\n"),
                ("ignored.txt", b"still here\n"),
                ("dir with space/\u00fc.txt", "\u00fcnicode\n".encode()),
                (".github/workflows/ci.yml", (
                    "on: push\njobs:\n  a:\n    steps:\n      - run: |\n"
                    "          ./run.sh\n"
                    '          echo "cr=$(tr -cd "\\r" < ignored.txt | wc -c) link=$(cat link)"\n'
                    '          echo "gitdir=$(test -e .git && echo yes || echo no)"\n'
                    "          echo changed > src/app.py\n"
                    "      - run: cat \u00fc.txt\n        working-directory: dir with space\n"
                    "      - run: echo unreachable\n        working-directory: ../..\n").encode())):
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_bytes(data)
        git(self.work, "add", "-A")
        git(self.work, "update-index", "--chmod=+x", "run.sh")
        target = subprocess.run(["git", "-C", str(self.work), "hash-object", "-w", "--stdin"],
                                input=b"ignored.txt", capture_output=True, check=True)
        git(self.work, "update-index", "--add", "--cacheinfo",
            f"120000,{target.stdout.decode().strip()},link")
        git(self.work, "commit", "-q", "-m", "files")
        git(self.work, "push", "-q", "origin", "feature")
        [run] = self.run_all()
        for expected in ("ran-the-script", "cr=0 link=still here", "gitdir=no", "\u00fcnicode",
                         "invalid working-directory: ../.."):
            self.assertIn(expected, run["log"])
        self.assertEqual(run["status"], "failure")
        self.assertEqual(self.forge.blob("demo", "src/app.py", ref="feature")["text"],
                         "print('two')\n")

    def test_a_job_over_its_limits_is_stopped_and_leaves_no_container(self):
        self.enable()
        self.push_workflow(commands=("sleep 60",))
        started = time.monotonic()
        [run] = self.run_all(timeout=3)
        self.assertEqual(run["status"], "failure")
        self.assertIn("timed out", run["log"])
        self.assertLess(time.monotonic() - started, 40)
        self.assert_no_container_is_left()
        self.push_workflow(commands=("yes",))
        with mock.patch.object(actions, "OUTPUT_LIMIT", 100_000):
            run = self.run_all()[0]
        self.assertIn("too much output", run["log"])
        self.assertLessEqual(len(run["log"]), actions.LOG_LIMIT)
        self.assert_no_container_is_left()

    def test_a_process_left_behind_does_not_hold_the_job(self):
        self.enable()
        self.push_workflow(commands=("sleep 300 & echo started", "echo next-step"))
        started = time.monotonic()
        [run] = self.run_all()
        self.assertEqual(run["status"], "success", run["log"])
        self.assertIn("\nnext-step\n", run["log"])
        self.assertLess(time.monotonic() - started, 60)
        self.assert_no_container_is_left()

    def test_a_missing_image_says_how_to_get_it_and_downloads_nothing(self):
        self.enable()
        self.push_workflow()
        with mock.patch.dict(os.environ, HANGAR_ACTIONS_IMAGE="hangar-no-such-image:none"):
            [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertIn("docker pull hangar-no-such-image:none", run["log"])

    def test_pull_request_and_merge(self):
        self.enable()
        self.push_workflow(triggers="[push, pull_request]")
        self.run_all()
        self.forge.create_pr("demo", "Greet", "feature")
        pr = self.forge.get_item("demo", "pr", 1)
        self.run_all()
        checks = self.forge.get_item("demo", "pr", 1)["checks"]
        self.assertEqual({c["event"] for c in checks}, {"push", "pull_request"}, pr["checks"])
        self.forge.merge_pr("demo", 1)
        newest = self.run_all()[0]
        self.assertEqual((newest["event"], newest["branch"], newest["status"]),
                         ("push", "main", "success"))

    def test_manual_run_and_rerun(self):
        self.enable()
        self.push_workflow(triggers="workflow_dispatch")
        self.assertEqual(self.run_all(), [])
        self.forge.run_workflow("demo", ref="feature")
        [run] = self.run_all()
        self.assertEqual((run["event"], run["status"]), ("workflow_dispatch", "success"))
        self.forge.rerun("demo", run["id"])
        self.assertEqual([r["status"] for r in self.run_all()], ["success", "success"])

    def test_pull_request_branch_filter_means_the_base_branch(self):
        self.enable()
        self.push_workflow(triggers="{pull_request: {branches: [main]}}")
        self.forge.create_pr("demo", "Greet", "feature")
        [run] = self.run_all()
        self.assertEqual((run["event"], run["status"]), ("pull_request", "success"))
        self.commit("more.txt", "x\n", "more")
        git(self.work, "push", "-q", "origin", "feature")
        self.assertEqual(len(self.run_all()), 2)  # the push to an open pull request

    def test_run_all_skips_workflows_without_dispatch(self):
        self.enable()
        self.push_workflow(triggers="{push: {tags: [v*]}}")
        self.assertRaisesRegex(Exception, "workflow_dispatch", self.forge.run_workflow, "demo",
                               "feature")
        self.forge.run_workflow("demo", ref="feature", workflow="ci.yml")
        self.assertEqual([r["status"] for r in self.run_all()], ["success"])

    def test_command_line(self):
        self.push_workflow(triggers="workflow_dispatch")
        self.assertIn("http://127.0.0.1:8470/new.git", self.cli("repo", "create", "new")[1])
        self.assertEqual(self.cli("actions", "run", "demo", "--ref", "feature")[0], 1)
        enabled = self.cli("actions", "enable", "demo")[1]
        self.assertIn("http://", enabled)
        self.assertIn("container", enabled)
        code, out = self.cli("actions", "run", "demo", "--ref", "feature")
        self.assertEqual(code, 0, out)
        self.assertIn("hello-from-actions", out)
        self.assertIn("success", self.cli("actions", "list", "demo")[1])


class Features(Hosted):
    def test_releases(self):
        [release] = self.forge.create_release("demo", "v1.0.0", "First", "notes", ref="main")
        self.assertEqual((release["tag"], release["title"], release["released"]),
                         ("v1.0.0", "First", True))
        self.assertRaisesRegex(Exception, "already exists", self.forge.create_release,
                               "demo", "v1.0.0")
        for tag in ("-x", "a..b", "bad tag"):
            self.assertRaises(Exception, self.forge.create_release, "demo", tag)

    def test_search_compare_and_stack(self):
        [hit] = self.forge.search("demo", "PRINT(", ref="feature")
        self.assertEqual((hit["path"], hit["line"]), ("src/app.py", 1))
        self.assertEqual(self.forge.search("demo", "absent-text"), [])
        result = self.forge.compare("demo", "main", "feature")
        self.assertEqual([c["subject"] for c in result["commits"]], ["change greeting"])
        self.assertIn("+print('two')", result["diff"])
        self.assertEqual(self.forge.stack("demo")["languages"],
                         [{"name": "Python", "percent": 100.0}])

    def test_database_from_version_0_1_still_opens(self):
        with self.forge._db(write=True) as db:
            db.execute("DROP TABLE runs")
            db.execute("DROP TABLE releases")
        self.forge.create_issue("demo", "kept")
        upgraded = LocalForge()
        self.assertEqual(upgraded.list_runs("demo"), [])
        self.assertEqual(upgraded.list_releases("demo"), [])
        self.assertEqual([i["title"] for i in upgraded.list_items("demo", "issue")], ["kept"])


if __name__ == "__main__":
    unittest.main()
