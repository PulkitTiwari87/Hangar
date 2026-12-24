"""Actions on hosted repositories: real pushes, real bash."""

import contextlib
import io
import os
import time
import unittest

from hangar import actions, cli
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


def steps(*commands):
    return "\n".join(f"      - run: |\n          {command}" for command in commands)


class Actions(Hosted):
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

    def test_off_by_default(self):
        self.push_workflow()
        self.assertEqual(self.run_all(), [])
        self.assertRaisesRegex(Exception, "Actions are off", self.forge.run_workflow, "demo")

    def test_push_runs_and_passes(self):
        self.enable()
        self.push_workflow(commands=("cat src/app.py", "echo \"on $GITHUB_REF_NAME\""))
        [run] = self.run_all()
        self.assertEqual((run["status"], run["event"], run["branch"]), ("success", "push", "feature"))
        self.assertIn("print('two')", run["log"])
        self.assertIn("on feature", run["log"])

    def test_failing_step_stops_the_job(self):
        self.enable()
        self.push_workflow(commands=("exit 3", "echo not-reached"))
        [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertNotIn("not-reached\n", run["log"].split("exit 3")[-1].replace("$ echo", ""))

    def test_secrets_are_not_in_the_job(self):
        self.enable()
        os.environ.update(GITHUB_TOKEN="s3cret-one", ANTHROPIC_API_KEY="s3cret-two")
        self.push_workflow(commands=("env",))
        [run] = self.run_all()
        self.assertEqual(run["status"], "success")
        self.assertNotIn("s3cret", run["log"])

    def test_timeout_kills_child_processes(self):
        self.enable()
        marker = self.root / "still-alive"
        self.push_workflow(commands=(f"bash -c 'sleep 6; touch \"{marker.as_posix()}\"'",))
        [run] = self.run_all(timeout=2)
        self.assertEqual(run["status"], "failure")
        self.assertIn("timed out", run["log"])
        time.sleep(6)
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
        self.push_workflow(text="on: [push\n")
        [run] = self.run_all()
        self.assertEqual(run["status"], "failure")

    def test_branch_filter(self):
        self.enable()
        self.push_workflow(triggers="{push: {branches: [main]}}")
        self.assertEqual(self.run_all(), [])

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

    def test_unsupported_pull_request_filter_fails_visibly(self):
        self.enable()
        self.push_workflow(triggers="{pull_request: {paths: [src/**]}}")
        self.forge.create_pr("demo", "Greet", "feature")
        [run] = self.run_all()
        self.assertEqual(run["status"], "failure")
        self.assertIn("paths", run["log"])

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
        self.assertIn("http://", self.cli("actions", "enable", "demo")[1])
        code, out = self.cli("actions", "run", "demo", "--ref", "feature")
        self.assertEqual(code, 0, out)
        self.assertIn("hello-from-actions", out)
        self.assertIn("success", self.cli("actions", "list", "demo")[1])

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_web_api_cannot_enable_actions(self):
        status, _ = self.request("/api/set_actions", {"repo": "demo", "enabled": True})
        self.assertEqual(status, 404)
        self.assertFalse(actions.enabled(self.forge.path("demo")))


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
