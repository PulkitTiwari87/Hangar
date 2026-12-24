"""GitHub and Claude are faked: no network is used."""

import io
import json
import ssl
import unittest
import urllib.error
from types import SimpleNamespace

from hangar import ai, forge_for
from hangar.gitio import HangarError
from hangar.github import GitHubForge, tls_context


def pull(number=7, merged=False, **extra):
    return {"number": number, "title": "T", "body": None, "state": "closed" if merged else "open",
            "merged_at": "2026-01-02T00:00:00Z" if merged else None, "merge_commit_sha": "abc",
            "head": {"ref": "topic"}, "base": {"ref": "main"}, "user": {"login": "someone"},
            "created_at": "2026-01-01T00:00:00Z", **extra}


class FakeGitHub:
    def __init__(self, responses):
        self.responses, self.requests = responses, []

    def __call__(self, request, timeout):
        self.requests.append(request)
        path = request.full_url.removeprefix("https://api.github.com").split("?")[0]
        key = f"{request.get_method()} {path}"
        if key not in self.responses:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {},
                                         io.BytesIO(b'{"message": "Not Found"}'))
        body = self.responses[key]
        if body is None:  # GitHub answers dispatch and re-run with nothing
            return io.BytesIO(b"")
        if request.get_header("Accept") == "application/vnd.github.diff":
            return io.BytesIO(b"+new line\n")
        return io.BytesIO(json.dumps(body).encode())


class GitHub(unittest.TestCase):
    def test_slash_means_github(self):
        self.assertIsInstance(forge_for("owner/name"), GitHubForge)

    def test_token_is_never_forwarded_on_redirect(self):
        fake = FakeGitHub({"GET /user/repos": []})
        GitHubForge(token="t0ken", opener=fake).list_repos()
        request = fake.requests[0]
        self.assertEqual(request.unredirected_hdrs["Authorization"], "Bearer t0ken")
        self.assertNotIn("Authorization", request.headers)

    def test_certificates_are_still_verified(self):
        context = tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_writes_need_a_token(self):
        forge = GitHubForge(opener=FakeGitHub({}))
        forge.token = None
        self.assertRaisesRegex(HangarError, "GITHUB_TOKEN", forge.merge_pr, "o/r", 1)

    def test_states_and_issue_filtering(self):
        forge = GitHubForge(token="x", opener=FakeGitHub({
            "GET /repos/o/r/pulls": [pull(1), pull(2, merged=True)],
            "GET /repos/o/r/issues": [pull(3), pull(4, pull_request={})],
        }))
        self.assertEqual([i["number"] for i in forge.list_items("o/r", "pr", "merged")], [2])
        self.assertEqual([i["number"] for i in forge.list_items("o/r", "issue")], [3])

    def test_pull_request_with_reviews_and_diff(self):
        forge = GitHubForge(token="x", opener=FakeGitHub({
            "GET /repos/o/r/pulls/7": pull(),
            "GET /repos/o/r/issues/7/comments": [],
            "GET /repos/o/r/pulls/7/reviews": [
                {"state": "APPROVED", "user": {"login": "a"}, "submitted_at": "2026-01-03"},
                {"state": "COMMENTED", "body": "", "submitted_at": "2026-01-04"}],
        }))
        item = forge.get_item("o/r", "pr", 7)
        self.assertEqual([c["verdict"] for c in item["comments"]], ["approve"])
        self.assertEqual(item["diff"], "+new line\n")

    def test_actions_runs_dispatch_and_rerun(self):
        run = {"id": 9, "name": "ci", "event": "push", "head_branch": "main", "head_sha": "abc",
               "status": "completed", "conclusion": "failure", "created_at": "2026-01-01T00:00:00Z"}
        fake = FakeGitHub({
            "GET /repos/o/r/actions/runs": {"workflow_runs": [run]},
            "GET /repos/o/r/actions/runs/9": run,
            "GET /repos/o/r/actions/runs/9/jobs": {"jobs": [{
                "id": 5, "name": "test", "status": "completed", "conclusion": "failure",
                "steps": [{"name": "unit", "status": "completed", "conclusion": "failure"}]}]},
            "GET /repos/o/r/actions/jobs/5/logs": "the job log",
            "POST /repos/o/r/actions/runs/9/rerun": None,
            "POST /repos/o/r/actions/workflows/ci.yml/dispatches": None,
        })
        forge = GitHubForge(token="x", opener=fake)
        self.assertEqual([r["status"] for r in forge.list_runs("o/r")], ["failure"])
        log = forge.get_run("o/r", 9)["log"]
        self.assertIn("-- unit: failure", log)
        self.assertIn("the job log", log)
        self.assertEqual(forge.rerun("o/r", 9), {"queued": [9]})
        forge.run_workflow("o/r", ref="main", workflow="ci.yml")
        self.assertEqual(json.loads(fake.requests[-1].data), {"ref": "main"})
        forge.token = None
        self.assertIn("Set GITHUB_TOKEN", forge.get_run("o/r", 9)["log"])

    def test_errors_and_bad_input(self):
        forge = GitHubForge(token="x", opener=FakeGitHub({}))
        with self.assertRaises(HangarError) as caught:
            forge.get_repo("o/r")
        self.assertEqual(caught.exception.status, 404)
        for repo in ("o/../r", "../r", "o/r?x=1", "o"):
            self.assertRaises(HangarError, forge.log, repo)
        self.assertRaises(HangarError, forge.blob, "o/r", "a/../b")


class FakeForge:
    def __init__(self, diff="+x\n"):
        self.diff, self.comments = diff, []

    def get_item(self, repo, kind, number):
        return {"title": "T", "body": "", "diff": self.diff}

    def comment(self, repo, kind, number, body):
        self.comments.append(body)


class FakeClaude:
    def __init__(self, text="Looks fine.", stop_reason="end_turn"):
        self.message = SimpleNamespace(
            stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=text)])
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def stream(self, **kwargs):
        self.sent = kwargs

        class Stream:
            def __enter__(stream):
                return SimpleNamespace(get_final_message=lambda: self.message)

            def __exit__(stream, *exc):
                return False

        return Stream()


class Claude(unittest.TestCase):
    def test_review_sends_the_diff_and_can_post(self):
        forge, claude = FakeForge(), FakeClaude()
        result = ai.run(forge, "demo", 1, "review", post=True, client=claude)
        self.assertEqual(result, {"text": "Looks fine.", "posted": True})
        self.assertEqual(forge.comments, ["Looks fine."])
        self.assertIn("<diff>\n+x", claude.sent["messages"][0]["content"])

    def test_nothing_is_posted_by_default(self):
        forge = FakeForge()
        ai.run(forge, "demo", 1, "summarize", client=FakeClaude())
        self.assertEqual(forge.comments, [])

    def test_truncation_is_reported(self):
        forge = FakeForge("+x\n[diff truncated]\n")
        text = ai.run(forge, "demo", 1, "review", client=FakeClaude())["text"]
        self.assertIn("only the first part", text)

    def test_refusal_and_empty_diff(self):
        self.assertRaisesRegex(HangarError, "declined", ai.run, FakeForge(), "demo", 1, "review",
                               client=FakeClaude(stop_reason="refusal"))
        self.assertRaisesRegex(HangarError, "no changes", ai.run, FakeForge(""), "demo", 1,
                               "review", client=FakeClaude())


if __name__ == "__main__":
    unittest.main()
