# Security

Hangar 0.2 runs on one machine and listens there only.

## Actions run code

When Actions are enabled for a repository, **anyone with write access to it can run code**. Each job runs in a Docker container with no network, none of this computer's files or environment, no Docker socket, an unprivileged user without capabilities, a read-only system, and limits on memory, processors, processes and time. Nothing runs outside a container.

- They are off by default and can only be enabled from the command line.
- A container is not a virtual machine: a flaw in Docker or the kernel could let a job out. Docker Desktop puts its containers inside a virtual machine of its own.
- The image decides what a job has to work with. Choose `HANGAR_ACTIONS_IMAGE` as carefully as any software you install.
- On Linux, the account that runs Hangar needs access to Docker, which amounts to root on that machine.
- A job can use processor and memory up to its limits. Jobs run one at a time unless the server is started with `--jobs`; each one more may use that much again.

## The git workspace

A folder added with `hangar workspace add` can be read and changed, through git, by the one account it was added for, while signed in to the web page. Git runs that folder's hooks and filters as you: **add only folders you trust**. No web route adds a folder or takes git arguments, access tokens are refused, and writes need the page's own `Origin`. A commit is named by its hex id only, a conflict is saved only to a file that is in conflict and unchanged since it was shown, and actions that move a branch back need the commit the page was showing. The web console runs only read-only commands from a fixed table of commands and options, with external diff and textconv programs switched off; no argument may be absolute, contain `..` or point into `.git`.

## AI help

Only administrators, on their own workspace folders (or a person at the terminal), can send anything to Anthropic, and only after it is shown. Repository text is untrusted input: Claude gets no tools and its answer is only text that a person reads. Secret files are recognised by name and keys by shape, which cannot catch everything.

## Packages and Pages

Package files are stored under random names, served only as downloads, and never change once published. A published site is **public to anyone who can reach the server**; it is served from git (symbolic links are not followed) on its own host name, which serves no API, git or application page.

## The server

**Protected against**

- Other machines: the server binds to `127.0.0.1` only. Others reach it only through a proxy you set up, with `--url` naming the public `https` address; then only that host name is answered, cookies are `Secure` and the workspace is off.
- People and programs without an account: every API call and git request needs a sign-in cookie or an access token.
- Password guessing: passwords are stored as scrypt hashes, and sign-in locks for five minutes after five wrong tries. Sessions and tokens are stored only as SHA-256 hashes.
- Web pages you visit: the `Host` header is checked (DNS rebinding), writes need a JSON content type and a matching `Origin`, and the session cookie is `HttpOnly` and `SameSite=Strict`.
- Changing code between review and merge: the GUI merges only the commit it showed. A queued pull request is dropped if its branch changes, and the access of whoever queued it is checked again when it lands.
- Pushing to a protected branch over HTTP: refused for everyone. Approvals count only for the current commit, from people other than the author.
- Pull requests from forks starting Actions, and pushes that forge a pull request or edit the wiki: those refs refuse pushes.
- Use of your GitHub token or Anthropic account by others: only administrators can reach those through the server.
- Reading or changing other people's repositories: every request is checked against the account's role on that repository. A repository you may not read answers like one that does not exist.
- Hostile repository content: names, refs and paths are validated, the GUI renders text only, and the CLI strips terminal control characters.

**Not protected against**

- Server administrators: they can read and change every repository, private ones included.
- Learning that a name is taken: creating a repository with an existing name says so.
- Copies: anyone who can read a repository can fork it and share the fork as they like. Removing their access later does not remove the copy.
- Merging a pull request from a fork while Actions are on runs that code in a job container. The proposer needs only read access.
- Anyone who can read your files: the `hangar` command and the data folder need no sign-in.
- Writing to a repository's folder on disk, which goes round branch protection, and `hangar` commands run there, which can change the protection itself.
- A proxy set up wrongly: Hangar has no TLS of its own and trusts the proxy on its machine for the client address. See [docs/deploy.md](docs/deploy.md).
- Running out of disk or being flooded with requests: there are size and time limits on each request, but no quotas or rate limits.
- Other servers on the same host name: without a public address, a browser sends the session cookie to any port on `127.0.0.1`.
- A job that breaks out of its container, through a flaw in Docker or the kernel. Leave Actions off for people you do not trust.

Please report a vulnerability privately to the repository owner, not in a public issue.
