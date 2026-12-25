"""A filled-in Hangar to look around in, made of made-up people and projects.

    python demo/demo.py            # then open http://127.0.0.1:8471

Everything lives in `.demo-home/` beside the project (delete that folder to start again). Your
own Hangar data is never touched. The sign-in is written to `.demo-home/login.txt`.
Set `HANGAR_DEMO_HOME` to keep the demo somewhere else.
"""

import argparse
import io
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = Path(os.environ.get("HANGAR_DEMO_HOME") or ROOT / ".demo-home").resolve()
os.environ["HANGAR_HOME"] = str(DEMO / "home")
sys.path.insert(0, str(ROOT))

from hangar import actions  # noqa: E402
from hangar.access import Access  # noqa: E402
from hangar.auth import Auth  # noqa: E402
from hangar.local import LocalForge  # noqa: E402
from hangar.server import serve  # noqa: E402
from hangar.workspace import Workspaces  # noqa: E402

WORKFLOW = """name: ci
on:
  push:
  pull_request:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: python -m unittest discover -s tests -t . -v
      - run: echo "checked $GITHUB_REF_NAME"
"""
CLIENT = """from urllib.request import urlopen


def fetch(url, get=urlopen):
    return get(url)
"""
RETRY = """from urllib.request import urlopen


def fetch(url, get=urlopen, tries=3):
    for attempt in range(tries):
        try:
            return get(url)
        except TimeoutError:
            if attempt == tries - 1:
                raise
"""
TEST = """import unittest

from src.client import fetch


class Fetch(unittest.TestCase):
    def test_returns_what_get_returns(self):
        self.assertEqual(fetch("u", get=lambda url: "ok"), "ok")
"""
README = """# demo-service

A small client used to show Hangar.

Requests are tried once.
"""


def git(cwd, *args, who="demo"):
    env = {**os.environ, "GIT_AUTHOR_NAME": who, "GIT_AUTHOR_EMAIL": f"{who}@example.invalid",
           "GIT_COMMITTER_NAME": who, "GIT_COMMITTER_EMAIL": f"{who}@example.invalid"}
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


def write(folder, path, text):
    file = folder / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(text.encode())


def commit(folder, message, files, who="demo"):
    for path, text in files.items():
        write(folder, path, text)
    git(folder, "add", "-A", who=who)
    git(folder, "commit", "-q", "-m", message, who=who)


def seed(port):
    while True:  # until the server is listening, so that pushes can start Actions
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.2)
    forge = LocalForge()
    auth = Auth(forge)
    access = Access(auth)
    passwords = {name: secrets.token_urlsafe(12) for name in ("demo", "priya", "sam")}
    for name, password in passwords.items():
        auth.add_user(name, password, admin=name == "demo")
    auth.create_org("acme", "demo")
    auth.set_member("acme", "priya", "member")
    token = auth.create_token("demo", "demo pushes")
    address = f"http://demo:{token}@127.0.0.1:{port}"

    def repo(name, description, owner="demo", visibility="private"):
        forge.create_repo(name, description)
        access.set_owner(name, owner)
        access.set_visibility(name, visibility)
        folder = DEMO / "seed" / name
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(folder)], check=True)
        git(folder, "remote", "add", "origin", f"{address}/{name}.git")
        return folder

    work = repo("demo-service", "A small HTTP client, with tests and Actions", visibility="internal")
    for name, role in (("priya", "write"), ("sam", "write")):
        access.grant("demo-service", name, role)
    commit(work, "Start the service", {
        "README.md": README, "src/__init__.py": "", "src/client.py": CLIENT,
        "tests/__init__.py": "", "tests/test_client.py": TEST, ".github/workflows/ci.yml": WORKFLOW})
    git(work, "push", "-q", "origin", "main")
    actions.set_enabled(forge.path("demo-service"), True)
    commit(work, "Add a health check",
           {"src/health.py": "def health():\n    return 'ok'\n"}, who="priya")
    git(work, "push", "-q", "origin", "main", who="priya")

    git(work, "switch", "-q", "-c", "fix/log-format")
    commit(work, "Log one line per request",
           {"src/log.py": "import logging\n\nlog = logging.getLogger('service')\n"}, who="sam")
    git(work, "push", "-q", "origin", "fix/log-format")
    done = forge.as_user("sam").create_pr("demo-service", "Log one line per request",
                                          "fix/log-format", "main", "Makes the log readable.")
    forge.as_user("priya").comment("demo-service", "pr", done["number"], "Much easier to read.",
                                   "approve")
    forge.as_user("demo").merge_pr("demo-service", done["number"])

    git(work, "switch", "-q", "main")
    git(work, "pull", "-q", "--ff-only", "origin", "main")
    git(work, "switch", "-q", "-c", "feature/retry")
    commit(work, "Retry requests that time out", {
        "src/client.py": RETRY,
        "tests/test_client.py": TEST + """
    def test_tries_again_after_a_timeout(self):
        answers = [TimeoutError(), "ok"]

        def get(url):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.assertEqual(fetch("u", get=get), "ok")
"""}, who="priya")
    git(work, "push", "-q", "origin", "feature/retry", who="priya")
    pr = forge.as_user("priya").create_pr(
        "demo-service", "Retry requests that time out", "feature/retry", "main",
        "A slow server made the whole job fail. This tries three times before giving up.")
    forge.as_user("sam").comment("demo-service", "pr", pr["number"],
                                 "Should the number of tries be a setting?")
    forge.as_user("priya").comment("demo-service", "pr", pr["number"],
                                   "It is the `tries` argument, three by default.")
    forge.as_user("sam").comment("demo-service", "pr", pr["number"], "Good. Approving.", "approve")

    forge.as_user("sam").create_issue("demo-service", "Requests hang when the server is slow",
                                      "Seen twice on Monday.", ["bug"])
    forge.as_user("priya").create_issue("demo-service", "Document the environment variables",
                                        "The README does not list them.", ["docs"])
    closed = forge.as_user("demo").create_issue("demo-service", "Add a health check", "", [])
    forge.set_state("demo-service", "issue", closed["number"], "closed")
    board = forge.create_project("demo-service", "Release 1.0")
    board_id = board["id"] if isinstance(board, dict) else board[-1]["id"]
    forge.add_card("demo-service", board_id, note="Write the changelog")
    forge.add_card("demo-service", board_id, number=pr["number"], column="doing")
    forge.add_card("demo-service", board_id, number=done["number"], column="done")
    forge.as_user("demo").save_page("demo-service", "Home",
                                    "# demo-service\n\nStart with [[Running it]].\n")
    forge.as_user("priya").save_page("demo-service", "Running it",
                                     "# Running it\n\n```\npython -m unittest\n```\n")
    forge.create_release("demo-service", "v1.0.0", title="First release",
                         notes="Health check and readable logs.", ref="main")
    package = b"demo-service 1.0.0\n"
    forge.publish_package("demo-service", "demo-service", "1.0.0", "demo-service-1.0.0.txt",
                          io.BytesIO(package), len(package), "demo")

    site = repo("website", "The project's web site, published with Pages", "acme", "internal")
    commit(site, "First page", {
        "index.html": "<!doctype html><meta charset=utf-8><title>demo-service</title>"
                      "<style>body{font:20px system-ui;background:#05110f;color:#effdf8;"
                      "display:grid;place-content:center;min-height:100vh;margin:0;"
                      "text-align:center}b{color:#2ef2b4}</style>"
                      "<h1>demo-service</h1><p>This page is served by <b>Hangar Pages</b> "
                      "from a branch.</p>"}, who="priya")
    git(site, "push", "-q", "origin", "main")
    forge.set_pages("website", True)

    tools = repo("toolkit", "Scripts the team shares")
    commit(tools, "Add the dashboard", {
        "dashboard.js": "export const rows = (items) => items.map(String);\n" * 20,
        "dashboard.css": ".row { display: flex; }\n" * 12,
        "release.sh": "#!/bin/sh\necho release\n" * 6}, who="sam")
    git(tools, "push", "-q", "origin", "main")
    # A protected branch with a merge queue, for the Flow tab. The server lands what is approved.
    for name in ("priya", "sam"):
        access.grant("toolkit", name, "write")
    forge.protect("toolkit", "main", approvals=1)
    for index, (branch, title, path, text) in enumerate((
            ("lint", "Add a lint script", "lint.sh", "#!/bin/sh\necho lint\n"),
            ("format", "Add a format script", "format.sh", "#!/bin/sh\necho format\n"),
            ("links", "Check the links", "links.sh", "#!/bin/sh\necho links\n"),
            ("quiet", "Quieter release script", "release.sh", "#!/bin/sh\ntrue\n"),
            ("loud", "Louder release script", "release.sh", "#!/bin/sh\necho RELEASE\n"),
            ("notes", "Explain the scripts", "NOTES.md", "Run them from the root.\n"))):
        git(tools, "switch", "-q", "-C", branch, "main")
        commit(tools, title, {path: text}, who="sam")
        git(tools, "push", "-q", "origin", branch, who="sam")
        author = forge.as_user("sam" if index % 2 else "priya")
        number = author.create_pr("toolkit", title, branch, "main")["number"]
        if branch != "notes":  # one is left waiting for an approval
            forge.as_user("demo").comment("toolkit", "pr", number, "Looks right.", "approve")
        forge.as_user("demo").queue_pr("toolkit", number)

    me = auth.user_for_token(token)
    for name in ("demo-service", "website"):
        access.star(me, name)

    # A working copy of one's own for the Workspace tab: something to commit, stash and merge.
    folder = DEMO / "folders" / "demo-service"
    subprocess.run(["git", "clone", "-q", f"{address}/demo-service.git", str(folder)], check=True,
                   capture_output=True)
    git(folder, "config", "user.name", "demo")
    git(folder, "config", "user.email", "demo@example.invalid")
    git(folder, "switch", "-q", "-c", "experiment")
    commit(folder, "Try five times", {
        "README.md": README.replace("tried once", "retried five times")})
    git(folder, "switch", "-q", "main")
    commit(folder, "Say how often requests are retried", {
        "README.md": README.replace("tried once", "retried three times")})
    write(folder, "src/health.py", "def health():\n    return 'ready'\n")
    git(folder, "stash", "push", "-q", "-m", "half-done health check")
    # Harmless on purpose: committing and pushing it keeps the demo's own tests green.
    write(folder, "src/log.py",
          "import logging\n\nlog = logging.getLogger('demo-service')\n")
    git(folder, "add", "src/log.py")
    write(folder, "tests/__init__.py", "# Tests for demo-service.\n")
    write(folder, "notes.md", "- try a shorter timeout\n")
    Workspaces(auth).add(folder, "demo")

    (DEMO / "login.txt").write_text(
        f"Demo sign-in, at http://127.0.0.1:{port}\n\nuser: demo\npassword: {passwords['demo']}\n"
        f"\nAlso: priya / {passwords['priya']} and sam / {passwords['sam']}\n", "utf-8")
    print(f"The demo is ready. Sign in with the details in {DEMO / 'login.txt'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8471)
    port = parser.parse_args().port
    if not (DEMO / "login.txt").exists():
        if (DEMO / "home" / "hangar.db").exists():
            sys.exit(f"{DEMO} is half made. Delete that folder and run this again.")
        DEMO.mkdir(exist_ok=True)
        threading.Thread(target=seed, args=(port,), daemon=True).start()
    serve(port)


if __name__ == "__main__":
    main()
