# Contributing

- Run `python -m unittest discover -s tests` before sending a change.
- Keep changes small: one topic per pull request.
- Prefer the standard library. A new dependency needs a concrete reason.
- Behaviour changes come with a test.
- Anything from a repository, a user or GitHub is untrusted: pass `git` arguments as a list after validating them, and never insert it into the GUI as HTML.
- Both backends (`local.py`, `github.py`) offer the same method names. Change them together.
