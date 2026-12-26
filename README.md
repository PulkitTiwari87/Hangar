# Hangar

Code hosting you run yourself: git repositories, pull requests, issues and CI, from the command line or a web page. It can also browse GitHub repositories, and work on the git folders you already have.

A repository called `name` is hosted by you; `owner/name` is on GitHub (browsing, pull requests and issues; not creating repositories).

![A pull request in Hangar, with the changed lines, a review comment, the merge button and check results](site/assets/gui-pull-request.png)

## What you get

- **Hosting:** push, clone and fetch with ordinary `git`; files, commits and diffs; code search; branches and compare; tags and releases; forks; a wiki; each repository's languages and tools.
- **Working together:** pull requests with comments on lines, reviews, merge or squash, issues with labels, project boards, stars, accounts, organisations and a role on each repository.
- **Many pull requests:** protected branches, and a merge queue that lands what is ready without anyone clicking Merge.
- **Actions:** your `.github/workflows`, run in Docker containers on your own machine.
- **Your own folders:** commit, branch, sync, stash, merge, rebase, resolve conflicts, blame and bisect, with a copy kept before anything risky.
- **Publishing:** packages (versioned files that never change) and Pages (a branch served as a web site).
- **Running it:** backup and restore, and a public HTTPS address through your own proxy.
- **Claude, if you want it:** pull request summaries and reviews, commit messages and conflict suggestions.

No framework and no database server.

Hangar is a working name, and this is version 0.2. **On its own it listens on your machine only.** It is not all of GitHub: there are no notifications, webhooks or SSH. **Not tried yet:** a real reverse proxy and domain, the live Claude API from the workspace, and writing to real GitHub repositories; those are tested with stand-ins only.

**Contents:** [Quick start](#quick-start) · [Sample data](#try-it-with-sample-data) · [Accounts](#accounts) · [Permissions](#permissions) · [Forks and wiki](#forks-and-wiki) · [Review and protected branches](#review-and-protected-branches) · [Many pull requests](#many-pull-requests) · [Workspace](#workspace) · [Packages](#packages) · [Pages](#pages) · [Command line](#command-line) · [Actions](#actions) · [GitHub](#github) · [Claude](#claude) · [Backups](#where-data-lives) · [For other people](#running-it-for-other-people) · [Security](#security) · [Development](#development)

## Quick start

You need Python 3.10 or newer and git 2.38 or newer.

```
git clone https://github.com/PulkitTiwari87/Hangar.git
cd Hangar
pip install -e .
hangar user add alice --admin
hangar repo create my-project --owner alice
hangar serve
```

If `hangar` is not found, type `python -m hangar` instead; that also works without installing. Open <http://127.0.0.1:8470> and sign in.

To push a project you already have, create an access token (in the GUI under **Tokens**, or with `hangar token create alice`), then in that project:

```
git remote add origin http://127.0.0.1:8470/my-project.git
git push -u origin main
```

Git asks for a user name and password: give your account name and the **token**.

Actions also need PyYAML (`pip install -e ".[actions]"`) and Docker, with the job image downloaded once: `docker pull python:3.12-slim`.

## Try it with sample data

```
python demo/demo.py          # then open http://127.0.0.1:8471
```

It fills a throwaway folder, `.demo-home/`, with made-up repositories, pull requests, issues, Actions runs, a wiki, a board, a merge queue, a package, a published site and a working copy. Your own data is not touched. The sign-in is written to `.demo-home/login.txt`. The Actions runs need Docker.

The web app has the landing page's look, with three themes (Aurora, Candy, Daylight) picked in the bottom corner.

## Accounts

```
hangar user add NAME [--admin]
hangar user list | passwd NAME | remove NAME
hangar token create NAME [--name laptop]
hangar token list NAME
hangar token revoke NAME ID
```

- Accounts are created from the command line only; there is no sign-up page.
- A password has at least 10 characters. Signing in is locked for five minutes after five wrong tries.
- Only administrators can reach GitHub repositories and Claude review through the server, because both use your own `GITHUB_TOKEN` and Anthropic account.
- The `hangar` command works on the data folder directly, so it needs no sign-in: whoever can read that folder is in charge.

## Permissions

Each hosted repository has an **owner**, a user or an organisation, and is **private** (the default) or **internal**, which every account can read. Nothing is visible without signing in.

| Role | May |
|---|---|
| read | browse, clone, open issues, comment, star |
| write | also push, open, queue and merge pull requests, review, release, run Actions, edit boards |
| admin | also set visibility, collaborators and protected branches |

Closing or reopening an issue needs write access, even for the person who opened it.

- A repository's owner is its admin and is the only one who can move, rename or delete it. Owners of an organisation are admins of its repositories; its members can read them. Anyone else gets a role only as a **collaborator**.
- **Server administrators (`user add --admin`) can read and change everything**, private repositories included.
- Removing an organisation's last owner with `hangar user remove` leaves it without one; a server administrator can add another.
- A repository with no owner is for server administrators only. That is every repository made before this version, and any made with `hangar repo create` without `--owner`. **After upgrading, give them owners**, or other accounts lose sight of them:

```
hangar access owner my-project alice
hangar access grant my-project bob write
hangar org create acme --owner alice
hangar org add acme bob
hangar access owner my-project acme
```

Creating a repository tells you whether a name is already taken, even by one you cannot see. In the GUI, see **Organisations**, and each repository's **Settings** and **Projects** tabs.

```
hangar org create NAME --owner USER | list | add ORG USER [--role owner] | remove ORG USER
hangar access show REPO | owner REPO NAME | visibility REPO private|internal | grant REPO USER ROLE | revoke REPO USER
hangar star add USER REPO | remove USER REPO | list USER
hangar project create REPO "Title" | list REPO | show REPO ID | add REPO ID --item 3 (or --note "text")
hangar project move REPO ID CARD todo|doing|done | remove REPO ID CARD | delete REPO ID
```

## Forks and wiki

**A fork** is a full copy of a hosted repository under a new name, which you or an organisation you own then owns. Anyone who can read a repository can fork it. The fork starts private, with Actions off, and carries branches and tags but not issues or the wiki.

```
hangar repo fork my-project my-copy --owner bob
git push origin my-fix                                   # in a clone of my-copy
hangar pr create my-project -t "Fix it" --head my-copy:my-fix
```

In the GUI, use **Fork** on the code page, then **Open a pull request to it** from your fork.

- You need write access to the fork and read access to the parent to open a pull request from it.
- What you push to that branch later appears in the open pull request. A merge in the GUI is refused if the branch moved since the page was loaded; `hangar pr merge` takes whatever is newest.
- An approval still shows after more is pushed, but a protected branch counts only approvals of the current commit.
- Removing someone's access to the parent does not stop their pushes reaching a pull request they already opened. Close it.
- To try a pull request before merging it: `git fetch origin refs/pull/3/head`.
- A pull request from a fork never starts Actions. **Merging it does**, if they are on: read the diff first, `.github/workflows` included.
- Only someone with write access to the parent can close it.
- A fork is yours to keep: losing access to the parent does not remove it.

**The wiki** is Markdown pages with history, kept in the repository (`refs/wiki/main`). Readers see it; writers edit it. Link pages with `[[Page name]]`.

```
hangar wiki save my-project Home --file home.md
hangar wiki list my-project | show my-project Home | history my-project Home | delete my-project Home
```

Pages are edited in the GUI or with these commands; git cannot fetch or push them through the server.

## Review and protected branches

On a pull request's page, the **+** beside a line of the diff comments on that line. If the line later changes, the comment moves to a list of its own instead of pointing at the wrong code.

A **protected branch** changes only by merging a pull request: pushes to it are refused for everyone, administrators included. It can also ask for approvals from people other than the author, and for passing checks.

```
hangar pr comment my-project 3 -b "Why twice?" --file src/app.py --line 12
hangar pr merge my-project 3 --squash                # one new commit instead of a merge commit
hangar branch protect my-project main --approvals 1 --checks
hangar branch rules my-project | unprotect my-project main
```

- Pull requests from forks never run Actions, so a branch that requires checks cannot take them.
- Protection covers pushes over HTTP and merges in Hangar. Writing to the repository's folder on disk goes round it.

**Rename and delete** are under **Settings**, or `hangar repo rename OLD NEW` and `hangar repo delete NAME --yes`. Clones keep the old address until you run `git remote set-url`. Deleting removes the repository's issues, pull requests, packages and site, and moves the git folder to `trash/` in the data folder.

## Many pull requests

Queue a pull request instead of merging it, and `hangar serve` lands it as soon as it is allowed to: the **Flow** tab, **Merge when ready** on the pull request, or:

```
hangar queue add my-project 12 13 14 [--squash]
hangar queue list my-project | remove my-project 13
hangar serve --jobs 4                                # four Actions runs at once
```

- One that is waiting for an approval or a check stays in the queue. One that conflicts, fails its checks, or is pushed to after it was queued is dropped, with the reason.
- After a batch lands, the workflows run **once** for the new branch, not once per merge. Older runs of that branch still waiting are skipped.
- The queue does not test several pull requests together **before** landing them: a bad pair shows up in that run afterwards.
- Stopping the server in the middle of a batch can skip that batch's run; the next one covers it.

`python demo/bench.py` measures landing on your machine. On a Windows 11 PC with 20 threads it landed 300 pull requests in 74 seconds, in a tiny repository with no conflicts and no checks. Hangar is git on one machine; [at far larger scales](https://www.anthropic.com/engineering/redesigning-source-control) teams have replaced git itself.

## Workspace

The workspace runs git on folders on your computer, from the terminal or the web GUI.

![The workspace page, with staged and unstaged files, a diff, branches and a stash](site/assets/gui-workspace.png)

```
hangar workspace add path/to/my-project --user alice   # let alice use it in the GUI
hangar workspace list | remove ID                      # folders added so far
hangar workspace clone https://example.com/x.git       # any git address
```

In the folder itself (or with `--path`):

```
hangar workspace status | diff FILE [--staged] | stage FILES | unstage FILES | commit -m "Message"
hangar workspace branches | branch NAME | switch NAME | delete-branch NAME | log
hangar workspace fetch | pull | push [--force-with-lease]
hangar workspace stash [-m NOTE] [-u] | stashes | unstash ID | drop-stash ID | discard FILES
hangar workspace merge NAME | rebase NAME | cherry-pick SHA | revert SHA | reset SHA [--soft|--hard]
hangar workspace resolve FILE --ours|--theirs | continue | abort
hangar workspace blame FILE | reflog | tags | tag NAME [-m NOTE] | delete-tag NAME | push-tag NAME
hangar workspace bisect start BAD GOOD | good | bad | skip | status | reset
hangar workspace worktrees | worktree-add DIR BRANCH | worktree-remove DIR | submodules | submodule-update
hangar workspace backups | restore NAME
hangar workspace ai commit|explain|pr|readme [--question TEXT] [--show] [--yes]
hangar workspace ai conflict FILE
```

- Only folders added from a terminal appear in the GUI, only for the account named, and never to access tokens. Nothing on the web can add a folder or run other git commands.
- **Git runs the hooks and filters a folder is configured with, as you. Add only folders you trust.**
- Work is kept, not thrown away. Before a reset, a rebase, dropping a stash, deleting an unmerged branch or a forced push, a copy is saved under `refs/hangar/backups/` (`hangar workspace backups`). "Discard" makes a stash. A hard reset is refused if it would overwrite a file git does not track.
- A forced push only replaces the remote branch you were shown. `pull` only moves forward; where both sides have new commits, merge or rebase.
- What is not kept: aborting a merge, rebase or conflicting stash loses whatever you resolved or staged since it started. Bringing a stash back needs nothing staged, so that staged work cannot be caught up in that.
- The web page has a console for commands that only read (`status`, `log`, `diff`, `blame`, `grep` and similar). Every command and option must be on its list, and no path may leave the folder.
- Commits use your own git name and email.

### AI help

Claude can suggest a commit message, explain the state you are in, propose a conflict resolution, and draft a README or pull request description. It needs `pip install anthropic` and your own credentials (`ant auth login` or `ANTHROPIC_API_KEY`), and costs money per request.

- Nothing is sent until you press a button (or answer `y`), and you can read exactly what will be sent first.
- Only staged changes and tracked files are sent. Files that usually hold secrets (`.env`, keys, credentials) are left out and key-shaped strings are masked. **This is a safety net, not a guarantee: read what is sent.**
- Claude only suggests text. It runs nothing and changes nothing.
- In the web GUI, only administrators see it.

## Packages

Publish files under a repository as a name and a version. A published file never changes.

```
hangar package publish demo mytool 1.0.0 dist/mytool-1.0.0.tar.gz
curl -u NAME:TOKEN -T mytool-1.0.0.tar.gz http://127.0.0.1:8470/packages/demo/mytool/1.0.0/mytool-1.0.0.tar.gz
hangar package list demo | download demo mytool 1.0.0 FILE | delete demo mytool 1.0.0
```

Downloading needs read access, publishing write access, deleting admin. Files are limited to 200 MB (`HANGAR_MAX_PACKAGE_MB`).

## Pages

Serve a branch (or a folder in it) as a web site:

```
hangar pages enable demo --folder docs    # then open http://demo.localhost:8470/
hangar pages status demo | disable demo
```

**Published files can be read by anyone who can reach the server, without signing in**, even if the repository is private. It is off until a repository admin turns it on. Each site has its own host name, which serves nothing but that site. Browsers resolve `*.localhost` themselves; other tools may not.

## Command line

The CLI works directly on your data; `hangar serve` does not need to be running, and no sign-in is needed.

```
hangar repo create|list|view|clone|fork|rename|delete
hangar browse REPO [PATH] [--ref BRANCH]
hangar log REPO [--ref BRANCH] [-n 20]
hangar show REPO SHA

hangar pr create REPO -t "Title" --head my-branch [--base main] [-b "Description"]
hangar pr list|view|diff|comment|approve|request-changes|merge|close|reopen REPO [NUMBER]
hangar branch protect|unprotect|rules REPO [BRANCH]
hangar queue add|list|remove REPO [NUMBER ...]
hangar pr summarize|review REPO NUMBER [--post]

hangar issue create REPO -t "Title" [-l bug]
hangar issue list|view|comment|close|reopen REPO [NUMBER]
```

```
hangar actions enable|disable|list|run REPO
hangar actions view|rerun REPO ID
hangar stack REPO
hangar search REPO "text"
hangar compare REPO main my-branch
hangar release list REPO
hangar release create REPO v1.0.0 [-t "Title"] [-n "Notes"]
```

Add `--json` before the command for machine-readable output.

## Actions

Workflows are **off** until you turn them on for a repository:

```
docker pull python:3.12-slim          # once
hangar actions enable my-project
```

Each job runs in its own Docker container, removed when the job ends. Docker (Docker Desktop on Windows and macOS) must be running. Without it a run fails: **nothing is ever run directly on your computer.**

A job's container:

- has **no network**, so `pip install` and other downloads fail
- gets the files of the commit in `/workspace`, without a `.git` folder or submodules
- sees none of your files or environment variables, and runs as an unprivileged user on a read-only system: only `/workspace` and `/tmp` can be written
- is limited to 2 GB of memory, 2 processors, 512 processes and 30 minutes

The image is `python:3.12-slim`, which has Python and bash but no `git`. To use another, set `HANGAR_ACTIONS_IMAGE` where Hangar runs and `docker pull` it first; it needs `bash` and `tar`. Workflows cannot choose it, `runs-on` is ignored, and Hangar never downloads an image itself. Jobs run one at a time unless you start the server with `--jobs`.

Repositories that already had Actions on before this version now need Docker running and the image downloaded, and workflows that used your own tools, `git` or the network will fail. On Linux, the account that runs Hangar needs access to Docker, which amounts to root on that machine.

> A container is not a perfect wall: a flaw in Docker or the system kernel could let a job out. Read [SECURITY.md](SECURITY.md).

They run when you push over HTTP, open or update a pull request, or merge one, while `hangar serve` is running. `hangar actions run my-project` runs the workflows that declare `workflow_dispatch`, in your terminal; add `--workflow ci.yml` to run any one of them. A push to the repository's folder path (instead of the `http://` address) does not trigger them.

Supported: `on` with `push`, `pull_request`, `workflow_dispatch` and branch filters; `jobs` with `needs` and `env`; `run` steps in bash; `actions/checkout` and `actions/setup-*` (accepted, but they do nothing: the job uses what the image has). Not supported, and reported as a failed run: `matrix`, `if`, `${{ }}` expressions, services, job containers, other actions, YAML aliases.

For GitHub repositories, `hangar actions list|view|rerun|run owner/name` talk to GitHub Actions; full logs, re-run and dispatch need `GITHUB_TOKEN`.

## GitHub

Set `GITHUB_TOKEN` (or `GH_TOKEN`), then use `owner/name`:

```
hangar repo list --github
hangar pr list owner/name
```

Public repositories can be read without a token, but GitHub allows only about 60 such requests an hour. One pull request page or code page in the GUI takes around five to seven of them. Lists show one page of up to 100 results. In the GUI, type `owner/name` in the box at the top.

## Claude

```
pip install anthropic
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
hangar pr review my-project 1
```

- These commands **send the pull request's title, description and diff to Anthropic** and are billed to your account. Nothing is sent unless you ask.
- The model is `claude-opus-5-6`, which requires 30-day data retention. Set `HANGAR_MODEL` to use another.
- This feature is tested with a fake server only; it has not been run against the live API.

## Where data lives

`~/.hangar/`: `repos/*.git`, `packages/` and `hangar.db`. Set `HANGAR_HOME` to move it.

```
hangar backup DIR        # copy everything into an empty folder and check it, also while running
hangar restore DIR       # into an empty HANGAR_HOME
```

## Running it for other people

Behind a proxy with TLS, `hangar serve --url https://git.example.com`. The workspace is off then. See [docs/deploy.md](docs/deploy.md).

## Security

The server listens on `127.0.0.1` only and has no TLS of its own. Do not expose the port through a tunnel or container mapping; to let others in, follow [docs/deploy.md](docs/deploy.md). See [SECURITY.md](SECURITY.md).

## Landing page

`site/index.html` is a standalone page with screenshots in `site/assets/`, and `site/scale.html` explains the merge queue. Every push to `main` publishes it to GitHub Pages (`.github/workflows/pages.yml`), once Pages is turned on under the repository's Settings > Pages > Source: **GitHub Actions**. Both also work opened straight from disk. They load two fonts from Google Fonts and have a picker for three colour themes (Aurora, Candy, Daylight).

## Development

| Part | Technology |
|---|---|
| Server, CLI, API | Python standard library (`http.server`, `argparse`, `urllib`) |
| Git hosting | the system `git` (smart HTTP, `merge-tree`) |
| Storage | SQLite |
| Web GUI | plain HTML, CSS and JavaScript, no build step |
| Actions | PyYAML and Docker |
| AI | Anthropic Python SDK (optional) |
| Tests | `unittest` |
| Design | Google Stitch for the first screens; three themes shared by the app and the landing page |
| Fonts | Bricolage Grotesque and Instrument Sans, SIL Open Font License |

```
python -m unittest discover -s tests
```

The Actions tests that need containers are skipped without Docker and the job image.

The plan and the list of what comes next are in [docs/plans/2026-12-24-hangar.md](docs/plans/2026-12-24-hangar.md).
