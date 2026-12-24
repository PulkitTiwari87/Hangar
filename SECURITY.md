# Security

Hangar 0.2 runs on one machine and listens there only.

## Actions run code

When Actions are enabled for a repository, **anyone with an account who can push can run any command as you**. There is no sandbox or container.

- They are off by default and can only be enabled from the command line.
- Jobs do not receive your tokens or keys as environment variables and get a temporary home folder. They can still read any file your account can read.
- Steps are stopped at the time limit, with their child processes.
- Do not enable Actions for code you have not read or do not trust.

## The server

**Protected against**

- Other machines: the server binds to `127.0.0.1` only.
- People and programs without an account: every API call and git request needs a sign-in cookie or an access token.
- Password guessing: passwords are stored as scrypt hashes, and sign-in locks for five minutes after five wrong tries. Sessions and tokens are stored only as SHA-256 hashes.
- Web pages you visit: the `Host` header is checked (DNS rebinding), writes need a JSON content type and a matching `Origin`, and the session cookie is `HttpOnly` and `SameSite=Strict`.
- Use of your GitHub token or Anthropic account by others: only administrators can reach those through the server.
- Hostile repository content: names, refs and paths are validated, the GUI renders text only, and the CLI strips terminal control characters.

**Not protected against**

- Anyone who has an account: there are no per-repository permissions yet, so every account can read, push and merge everywhere.
- Anyone who can read your files: the `hangar` command and the data folder need no sign-in.
- Exposing the port to a network. There is no HTTPS yet.
- Other servers on the same host name: a browser sends the session cookie to any port on `127.0.0.1`.
- Actions: where they are enabled, a job runs as you, so it can read `hangar.db` or create an administrator. The limits on accounts above do not hold against it.

Please report a vulnerability privately to the repository owner, not in a public issue.
