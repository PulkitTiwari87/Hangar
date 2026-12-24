# Hangar

Code hosting you run yourself, with a command line and a web GUI. Browsing, pull requests and issues also work on GitHub repositories (creating repositories does not).

A repository called `name` is hosted by you; `owner/name` is on GitHub.

- Push, clone and fetch with ordinary `git`
- Browse files, commits and diffs
- Pull requests with comments, reviews and merge (no working copy needed)
- Issues with labels
- Actions: run your `.github/workflows` in Docker containers on your own machine
- Code search, branches and compare, tags and releases, rendered README
- Accounts with sign-in and access tokens
- Organisations, per-repository permissions, stars and project boards
- Forks, pull requests from forks, and a wiki in each repository
- Tech stack of each repository: languages and tools
- Claude summaries and reviews of pull requests (optional)
- No framework and no database server

Hangar is a working name, and this is version 0.2: **it listens on your own machine only.** It covers the everyday parts of GitHub, not all of it: there are no packages or Pages yet.

## Requirements

Python 3.10 or newer, and git 2.38 or newer. Actions also need PyYAML (`pip install -e ".[actions]"`) and Docker, with the job image downloaded once: `docker pull python:3.12-slim`.

## Built with

| Part | Technology |
|---|---|
| Server, CLI, API | Python standard library (`http.server`, `argparse`, `urllib`) |
| Git hosting | the system `git` (smart HTTP, `merge-tree`) |
| Storage | SQLite |
| Web GUI | plain HTML, CSS and JavaScript, no build step |
| Actions | PyYAML and Docker |
| AI review | Anthropic Python SDK (optional) |
| Tests | `unittest` |
| Design | Google Stitch |

## Start

```
pip install -e .
hangar user add alice --admin
hangar repo create my-project --owner alice
hangar serve
```

Open <http://127.0.0.1:8470> and sign in. To use git, create an access token (in the GUI under **Tokens**, or with `hangar token create alice`), then push an existing project:

```
git remote add origin http://127.0.0.1:8470/my-project.git
git push -u origin main
```

Git asks for a user name and password: give your account name and the **token**. `python -m hangar` works without installing.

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
| write | also push, open and merge pull requests, review, release, run Actions, edit boards |
| admin | also set visibility and collaborators |

Closing or reopening an issue needs write access, even for the person who opened it.

- A repository's owner is its admin and is the only one who can move it. Owners of an organisation are admins of its repositories; its members can read them. Anyone else gets a role only as a **collaborator**.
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
- An approval is not tied to a commit, so it still shows after more is pushed.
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

## Command line

The CLI works directly on your data; `hangar serve` does not need to be running, and no sign-in is needed.

```
hangar repo create|list|view|clone
hangar browse REPO [PATH] [--ref BRANCH]
hangar log REPO [--ref BRANCH] [-n 20]
hangar show REPO SHA

hangar pr create REPO -t "Title" --head my-branch [--base main] [-b "Description"]
hangar pr list|view|diff|comment|approve|request-changes|merge|close|reopen REPO [NUMBER]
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

The image is `python:3.12-slim`, which has Python and bash but no `git`. To use another, set `HANGAR_ACTIONS_IMAGE` where Hangar runs and `docker pull` it first; it needs `bash` and `tar`. Workflows cannot choose it, `runs-on` is ignored, and Hangar never downloads an image itself. Jobs run one at a time.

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

`~/.hangar/`: `repos/*.git` and `hangar.db`. Set `HANGAR_HOME` to move it. To back up, copy the folder while Hangar is stopped.

## Security

The server listens on `127.0.0.1` only and has no HTTPS yet, so **do not expose the port** through a proxy, tunnel or container port mapping. See [SECURITY.md](SECURITY.md).

## Landing page

`site/index.html` is a standalone page with screenshots in `site/assets/`. Open it in a browser or host the `site` folder on any static host. It loads two fonts from Google Fonts and has a picker for three colour themes (Aurora, Candy, Daylight).

## Development

```
python -m unittest discover -s tests
```

The Actions tests that need containers are skipped without Docker and the job image.

The plan and the list of what comes next are in [docs/plans/2026-12-24-hangar.md](docs/plans/2026-12-24-hangar.md).
