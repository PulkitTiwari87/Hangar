# Security

Hangar 0.2 is for one person on their own machine.

## Actions run code

When Actions are enabled for a repository, **anyone who can reach the Hangar port can push a workflow and run any command as you**. There is no sandbox or container.

- They are off by default and can only be enabled from the command line.
- Jobs do not receive your tokens or keys as environment variables and get a temporary home folder. They can still read any file your account can read.
- Steps are stopped at the time limit, with their child processes.
- Do not enable Actions for code you have not read or do not trust.

## The server

**Protected against**

- Other machines: the server binds to `127.0.0.1` only.
- Web pages you visit: the `Host` header is checked (DNS rebinding), and writes need a JSON content type and a matching `Origin`.
- Hostile repository content: names, refs and paths are validated, the GUI renders text only, and the CLI strips terminal control characters.

**Not protected against**

- Other users or programs on the same computer. They can reach the port and can read, push and merge.
- Exposing the port to a network. There is no login or encryption.

Please report a vulnerability privately to the repository owner, not in a public issue.
