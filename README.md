# Hangar

Code hosting you run yourself, with a command line and a web GUI. Browsing, pull requests and issues also work on GitHub repositories (creating repositories does not).

A repository called `name` is hosted by you; `owner/name` is on GitHub.

- Push, clone and fetch with ordinary `git`
- Browse files, commits and diffs
- Pull requests with comments, reviews and merge (no working copy needed)
- Issues with labels
- Actions: run your `.github/workflows` on your own machine
- Code search, branches and compare, tags and releases, rendered README
- Accounts with sign-in and access tokens
- Tech stack of each repository: languages and tools
- Claude summaries and reviews of pull requests (optional)
- No framework and no database server

Hangar is a working name, and this is version 0.2: **it listens on your own machine only, and every account can read and write every repository.** It covers the everyday parts of GitHub, not all of it: there are no forks, stars, wikis, projects, packages, Pages or organisations.

## Requirements

Python 3.10 or newer, and git 2.38 or newer. Actions also need PyYAML (`pip install -e ".[actions]"`) and bash, which Git for Windows includes.

## Built with

| Part | Technology |
|---|---|
| Server, CLI, API | Python standard library (`http.server`, `argparse`, `urllib`) |
| Git hosting | the system `git` (smart HTTP, `merge-tree`) |
| Storage | SQLite |
| Web GUI | plain HTML, CSS and JavaScript, no build step |
| Actions | PyYAML and bash |
| AI review | Anthropic Python SDK (optional) |
| Tests | `unittest` |
| Design | Google Stitch |

## Start

```
pip install -e .
hangar user add alice --admin
hangar repo create my-project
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
hangar actions enable my-project
```

> **Once on, pushed workflows run on your computer, as you, without a sandbox.** Read [SECURITY.md](SECURITY.md).

They run when you push over HTTP, open or update a pull request, or merge one, while `hangar serve` is running. `hangar actions run my-project` runs the workflows that declare `workflow_dispatch`, in your terminal; add `--workflow ci.yml` to run any one of them. A push to the repository's folder path (instead of the `http://` address) does not trigger them.

Supported: `on` with `push`, `pull_request`, `workflow_dispatch` and branch filters; `jobs` with `needs` and `env`; `run` steps in bash; `actions/checkout` and `actions/setup-*` (your installed versions are used). Not supported, and reported as a failed run: `matrix`, `if`, `${{ }}` expressions, services, containers, other actions. `runs-on` is ignored.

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

The plan and the list of what comes next are in [docs/plans/2026-12-24-hangar.md](docs/plans/2026-12-24-hangar.md).
